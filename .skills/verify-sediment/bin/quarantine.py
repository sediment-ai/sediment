# SPDX-License-Identifier: AGPL-3.0-or-later
"""Observe Quarantine through independent inventory, audit and training reads."""

import hashlib
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from uuid import UUID

from jsonschema import Draft202012Validator
from sediment_capture import sign_payload

from model_report_history import (
    FIXTURES,
    entry_point,
    logged_in_server,
    post_decision,
    save,
    unique_object,
)


def require(condition):
    if not condition:
        raise ValueError("proof mismatch")


def decode(data):
    return json.loads(data, object_pairs_hook=unique_object)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def receipt(client, path, body, headers, log):
    response = client.post(
        path, content=body, headers={"Content-Type": "application/json", **headers}
    )
    print("POST", path, response.status_code, file=log)
    response.raise_for_status()
    result = decode(response.content)
    require(result["stored"] is True)
    return str(UUID(result["fact_id"]))


def training_inputs(home, client, credentials, keys, calls, log, org):
    work = home / "work"
    work.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=work,
            env={
                "HOME": str(home),
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
            },
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("commit", "--allow-empty", "-m", "base")
    events = []
    for name, call in calls.items():
        before = git("rev-parse", "HEAD")
        filename = name + ".py"
        payload = call["payload"]
        (work / filename).write_text(
            payload["response"]["choices"][0]["message"]["content"]
        )
        git("add", filename)
        git("commit", "-m", name)
        head = git("rev-parse", "HEAD")
        repo = "fixture/synthetic"
        body = json.dumps(
            dict(
                ref="refs/heads/main",
                before=before,
                after=head,
                repository=dict(full_name=repo, id=101, clone_url=str(work)),
            )
        ).encode()
        receipt(
            client,
            "/ingest/github/push",
            body,
            {
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": sign_payload(
                    body, keys["SEDIMENT_GITHUB_WEBHOOK_SECRET"]
                ),
            },
            log,
        )
        events.extend(
            [
                dict(
                    kind="session_commit_observation",
                    repo=repo,
                    session_id=name,
                    commit_sha=head,
                    repository_provider="github",
                    repository_host="github.com",
                    repository_id="101",
                ),
                dict(
                    kind="developer_decision",
                    agent_harness="claude-code",
                    session_id=name,
                    call_ref_kind="model_call",
                    call_ref_id=payload["litellm_call_id"],
                    tool_name="Edit",
                    file_path=filename,
                    verdict_kind="explicit_accept",
                    occurred_at=datetime.now(UTC).isoformat(),
                ),
            ]
        )
    # Push refresh runs in the background. Wait for the final commit before
    # freezing evidence, even on a slow checkout.
    from sediment_derive import MirrorManager, RepositoryIdentity, RepositoryKey

    mirrors = MirrorManager(str(home / ".sediment/server/mirror"))
    key = RepositoryKey(org, RepositoryIdentity("github", "github.com", "101"))
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        mirror = mirrors.open_repository(key)
        if mirror:
            try:
                git("--git-dir", str(mirror.path), "cat-file", "-e", head + "^{commit}")
            except subprocess.CalledProcessError:
                pass
            else:
                break
        time.sleep(0.1)
    else:
        raise TimeoutError("mirror refresh")
    return post_decision(
        client,
        credentials,
        json.dumps(dict(schema_version=1, events=events)).encode(),
        {"stored": 4, "duplicates": 0, "skipped": {}, "retryable_skips": 0},
        log,
    )


def observe(run, operator, ids, actual, history, *, sft):
    counts = [
        line.split()[1:]
        for line in run("facts").splitlines()
        if line.split()[:1] == ["inference_calls"]
    ]
    (pair,) = counts
    total, visible = map(int, pair)
    actual["total"].append(total)
    actual["visible"].append(visible)
    lines = operator("quarantine-log", "--all").splitlines()
    summary = lines.pop()
    revision = len(lines)
    require(summary == f"{revision} rows; quarantine_revision: {revision}")
    require(lines[: len(history)] == history)
    actions = []
    for line in lines:
        stamp, action, key, reason = line.split()
        datetime.fromisoformat(stamp)
        require(key == "inference_calls/" + ids["target"] and reason == "verify")
        require(action in ("quarantine", "release"))
        actions.append(action)
    history[:] = lines
    actual["revision"].append(revision)
    actual["actions"].append(actions)
    members = []
    for name, fact_id in ids.items():
        inventory = decode(run("evidence", "inventory", name))
        found = [row["inference_call_id"] for row in inventory["calls"]]
        require(
            inventory["found"] is bool(found or sft) and inventory["session_id"] == name
        )
        for field in (
            "quarantine_revision",
            "visible_inference_calls",
            "quarantined_inference_calls",
        ):
            require(type(inventory[field]) is int)
        require(inventory["quarantine_revision"] == revision)
        require(found in ([], [fact_id]))
        require(
            inventory["visible_inference_calls"] == len(found)
            and inventory["quarantined_inference_calls"]
            == int(inventory["found"]) - len(found)
        )
        if found:
            members.append(name)
    return sorted(members)


def fingerprint(directory):
    return digest(
        {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in directory.iterdir()
        }
    )


def export(home, run, operator, ids, calls, revision, org, hashes):
    bundle = f"bundle-{revision}"
    out = f"export-{revision}"
    require(not (home / bundle).exists() and not (home / out).exists())
    operator("derive", "--out", bundle)
    before = fingerprint(home / bundle)
    manifest = decode((home / bundle / "manifest.json").read_bytes())
    require(type(manifest["quarantine_revision"]) is int)
    require(len(manifest["files"]) == 6)
    require(
        {p.name for p in (home / bundle).iterdir()}
        == {"manifest.json", *(item["path"] for item in manifest["files"].values())}
    )
    require(manifest["org_id"] == org and manifest["quarantine_revision"] == revision)
    # Only derive gets the operator connection. A live export must fail even
    # when the current snapshot happens to match the frozen bundle.
    run("export", "sft", "--from", bundle, "--recipe", "sft_curated", "--out", out)
    hashes["exports"].append(fingerprint(home / out))
    require(before == fingerprint(home / bundle))
    hashes["original"].append(fingerprint(home / "bundle-0"))
    hashes["bundles"].append(before)
    require(len(set(hashes["bundles"])) == len(hashes["bundles"]))
    schema = decode(
        (FIXTURES.parents[2] / "schemas/training-rows/sft-sample/v3.json").read_bytes()
    )
    validator = Draft202012Validator(schema)
    members = []
    for path in (home / out).iterdir():
        require(
            path.name in ("sft.train.jsonl", "sft.eval.jsonl") and path.stat().st_size
        )
        for line in path.read_text().splitlines():
            row = decode(line)
            validator.validate(row)
            meta = row["metadata"]
            require(
                meta["org_id"] == org
                and meta["recipe_id"] == "sft_curated"
                and meta["eligibility_source"] == "explicit_accept"
            )
            require(type(meta["provenance"]["quarantine_revision"]) is int)
            require(
                meta["provenance"]["quarantine_revision"] == revision
                and meta["provenance"]["policy_digest"] == manifest["policy_digest"]
            )
            name = next(k for k, v in ids.items() if v == meta["completion_id"])
            payload = calls[name]["payload"]
            require(
                row["completion"] == [payload["response"]["choices"][0]["message"]]
                and row["prompt"] == payload["messages"]
            )
            require(path.name == f"sft.{meta['split']}.jsonl")
            # Only the Quarantine revision may change across exports.
            del meta["provenance"]["quarantine_revision"]
            row_digest = digest(row)
            require(hashes["rows"].setdefault(name, row_digest) == row_digest)
            members.append(name)
    require(members and len(members) == manifest["counts"]["attributed_completions"])
    return sorted(members)


def verify(home, bootstrap, evidence, manifest, comparison, log, fixture):
    calls = decode(fixture)
    require(set(calls) == {"target", "control"})
    require(len({digest(call["payload"]["response"]) for call in calls.values()}) == 2)
    sft = manifest["feature"] == "sft-export"
    actual = {key: [] for key in ("total", "visible", "revision", "actions", "members")}
    comparison["actual"] = actual
    hashes = {"membership": []}
    history = []
    with logged_in_server(home, bootstrap, manifest, log) as (
        run,
        client,
        credentials,
        url,
    ):

        def operator(*args):
            return run(
                *args,
                SEDIMENT_DATABASE_URL=url,
                SEDIMENT_ORG_ID=manifest["org"],
                SEDIMENT_MIRROR_PATH=str(home / ".sediment/server/mirror"),
            )

        keys = dict(line.split("=", 1) for line in credentials.read_text().splitlines())
        manifest["stage"] = "gateway"
        ids = {
            name: receipt(
                client,
                "/ingest/gateway",
                json.dumps(call).encode(),
                {
                    "Authorization": "Bearer "
                    + json.loads(keys["SEDIMENT_INGEST_TOKENS"])["gateway"]["token"]
                },
                log,
            )
            for name, call in calls.items()
        }
        require(len(set(ids.values())) == 2)
        if sft:
            manifest["stage"] = "training-inputs"
            actual["events"] = training_inputs(
                home, client, credentials, keys, calls, log, manifest["org"]
            )
            actual["rows"] = []
            hashes.update(original=[], bundles=[], exports=[], rows={})

        def snapshot():
            members = observe(run, operator, ids, actual, history, sft=sft)
            if sft:
                exported = export(
                    home,
                    run,
                    operator,
                    ids,
                    calls,
                    len(history),
                    manifest["org"],
                    hashes,
                )
                require(exported == members)
                actual["rows"].append(len(exported))
            actual["members"].append(members)
            hashes["membership"].append(digest([ids[name] for name in members]))

        snapshot()
        args = [
            "quarantine-inference-calls",
            "--session-id",
            "target",
            "--reason",
            "verify",
        ]
        if not sft:
            preview = operator(*args)
            require("model-call facts would be quarantined" in preview)
            actual["dry_run"] = int(preview.split()[0])
            snapshot()
        operator(*args, "--apply")
        snapshot()
        operator("release", "inference_calls", ids["target"], "--reason", "verify")
        snapshot()
        if sft:
            actual.update(frozen=len(set(hashes["original"])) == 1, schema_valid=True)
    if sft:
        manifest["stage"] = "integrity"
        # Later commands must not remove or rewrite earlier artifacts.
        for revision, bundle_hash, export_hash in zip(
            actual["revision"], hashes["bundles"], hashes["exports"], strict=True
        ):
            require(fingerprint(home / f"bundle-{revision}") == bundle_hash)
            require(fingerprint(home / f"export-{revision}") == export_hash)

    manifest["stage"] = "comparison"
    save(evidence / "digests.json", hashes)
    require(
        decode((evidence / "digests.json").read_bytes()) == hashes
        and actual == comparison["expected"]
    )


if __name__ == "__main__":
    entry_point(verify)
