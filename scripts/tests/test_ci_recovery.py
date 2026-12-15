# SPDX-License-Identifier: AGPL-3.0-or-later
"""Replay sanitized Actions metadata from original CI attempts."""

import json
from pathlib import Path

import pytest

from scripts import ci_recovery as recovery


@pytest.fixture
def sample(request):
    run_id = getattr(request, "param", 49516040655)
    return json.loads(
        (Path(__file__).parent / f"fixtures/ci_{run_id}.json").read_text()
    )


@pytest.mark.parametrize("label", ["macos-15", "macos-15-intel"])
def test_acquisition(sample, label):
    jobs = sample["jobs"]["jobs"]
    if label.endswith("intel"):
        jobs[1]["name"], jobs[3]["name"] = jobs[3]["name"], jobs[1]["name"]
        jobs[1]["labels"] = [label]
        sample["annotations"]["152442835212"].pop()
    assert recovery.classify(**sample).jobs == (152442835212,)


@pytest.mark.parametrize(
    "change",
    [
        {"event": "pull_request"},
        {"event": "workflow_dispatch"},
        {"event": "merge_group"},
        {"head_repository": {"full_name": "fork/sediment"}},
        {"repository": {}},
        {"head_branch": "feature"},
        {"path": ".github/workflows/release.yml"},
        {"workflow_id": 23},
        {"run_attempt": 2},
        {"status": "queued"},
        {"conclusion": "cancelled"},
        {"conclusion": "success"},
    ],
)
def test_ineligible_run(sample, change):
    sample["run"].update(change)
    assert recovery.classify(**sample).jobs == ()


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (-1, {"name": "other"}),
        (-1, {"conclusion": "failure"}),
        (-1, {"conclusion": "skipped"}),
        (0, {"conclusion": "failure"}),
        (0, {"conclusion": "timed_out"}),
        (0, {"conclusion": "cancelled"}),
        (0, {"name": "test"}),
        (0, {"name": "other"}),
        (0, {"steps": [{"conclusion": "failure"}]}),
        (-1, {"steps": []}),
        (1, {"name": "native (macos-15)"}),
        (1, {"labels": ["self-hosted"]}),
        (1, {"runner_id": 12}),
        (1, {"runner_name": "runner"}),
        (1, {"steps": [{"conclusion": "failure"}]}),
        (1, {"steps": None}),
        (1, {"conclusion": "failure"}),
        (1, {"run_attempt": 2}),
        (1, {"run_id": 42}),
        (1, {"head_sha": "other"}),
        (1, {"check_run_url": "https://example.org"}),
        (1, {"status": "in_progress"}),
    ],
)
def test_ineligible_jobs(sample, index, change):
    sample["jobs"]["jobs"][index].update(change)
    assert recovery.classify(**sample).jobs == ()


@pytest.mark.parametrize(
    "case", ["missing", "queue", "user", "mixed", "warning", "substring", "truncated"]
)
def test_ambiguous(sample, case):
    evidence = sample["annotations"]["152442835212"]
    user = dict(evidence[0], message="Cancelled by a user")
    if case == "missing":
        evidence.clear()
    elif case == "queue":
        evidence.pop(0)
    elif case == "user":
        evidence[0] = user
    elif case == "mixed":
        evidence.append(user)
    elif case == "warning":
        evidence[0]["annotation_level"] = "warning"
    elif case == "substring":
        evidence[0]["message"] += " (cancelled)"
    else:
        sample["jobs"]["total_count"] += 1
    assert recovery.classify(**sample).jobs == ()


@pytest.fixture
def responses(sample):
    run = sample["run"]
    return {
        f"/actions/runs/{run['id']}/attempts/1/jobs?per_page=100": sample["jobs"],
        **{
            f"/check-runs/{job}/annotations?per_page=100": values
            for job, values in sample["annotations"].items()
        },
        "/actions/workflows/ci-recovery.yml/runs?per_page=100": {
            "total_count": 2,
            "workflow_runs": [
                {
                    "display_title": f"Recover CI {run['id']}",
                    "run_number": n,
                    "id": 100 + n,
                }
                for n in (2, 1)
            ],
        },
        f"/actions/runs/{run['id']}": run.copy(),
        "/git/ref/heads/main": {"object": {"sha": run["head_sha"]}},
    }


@pytest.mark.parametrize("isolated", [False, True])
def test_simultaneous_events(sample, responses, isolated):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)
    posts = []

    def delivery(index):
        def api(path, method="GET"):
            if method == "POST":
                posts.append(path)
                return None
            if path.startswith("/actions/workflows/"):
                barrier.wait(timeout=5)
                if isolated:
                    row = responses[path]["workflow_runs"][1 - index]
                    return {"total_count": 1, "workflow_runs": [row]}
            return responses[path]

        recovery.recover(sample["run"], 101 + index, reports[index], api)

    reports = [[], []]
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(delivery, i) for i in range(2)]
        for future in futures:
            future.result()
    assert posts == ["/actions/jobs/152442835212/rerun"]
    assert "201" in reports[0][-1]
    assert "duplicate" in reports[1][-1]


@pytest.mark.parametrize(
    "change",
    [
        {"run_attempt": 2},
        {"status": "in_progress"},
        {"id": 12},
        {"head_sha": "0" * 40},
        {"event": "pull_request"},
        {"conclusion": "success"},
        {"path": "release.yml"},
        {"main": "1" * 40},
        {"total_count": 101},
    ],
)
def test_recheck(sample, responses, change):
    if "main" in change:
        responses["/git/ref/heads/main"]["object"]["sha"] = change["main"]
    elif "total_count" in change:
        responses["/actions/workflows/ci-recovery.yml/runs?per_page=100"].update(change)
    else:
        responses["/actions/runs/49516040655"].update(change)
    report = []
    recovery.recover(sample["run"], 101, report, lambda path: responses[path])
    assert "Skip" in report[-1]


def test_lost_response(sample, responses):
    posts = []

    def api(path, method="GET"):
        if method == "POST":
            posts.append(path)
            raise TimeoutError
        return responses[path]

    report = []
    with pytest.raises(TimeoutError):
        recovery.recover(sample["run"], 101, report, api)
    recovery.recover(sample["run"], 102, report, api)
    assert posts == ["/actions/jobs/152442835212/rerun"]


def test_privilege_boundary():
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[2] / ".github/workflows/ci-recovery.yml").read_text()
    )
    assert workflow[True] == {
        "workflow_run": {
            "workflows": ["CI"],
            "types": ["completed"],
            "branches": ["main"],
        }
    }
    assert workflow["permissions"] == {}
    assert workflow["concurrency"] == {
        "group": "native-recovery-${{ github.event.workflow_run.id }}",
        "cancel-in-progress": False,
    }
    job = workflow["jobs"]["recover"]
    assert job["permissions"] == {
        "actions": "write",
        "checks": "read",
        "contents": "read",
    }
    assert "github.run_attempt == 1" in job["if"]
    assert "github.event.workflow_run.run_attempt == 1" in job["if"]
    checkout, script = job["steps"]
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert not checkout["with"]["persist-credentials"]
    assert script["run"] == "python3 -I scripts/ci_recovery.py"


@pytest.mark.parametrize("status", [201, 403, 307])
def test_workflow_entrypoint(sample, responses, tmp_path, monkeypatch, status):
    from io import BytesIO
    from unittest.mock import MagicMock

    event = tmp_path / "event.json"
    summary = tmp_path / "summary"
    event.write_text(json.dumps({"workflow_run": sample["run"]}))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_RUN_ID", "101")
    monkeypatch.setenv("GITHUB_TOKEN", "mock")
    connection = MagicMock()
    monkeypatch.setattr(recovery, "HTTPSConnection", lambda host, timeout: connection)

    def response():
        method, path = connection.request.call_args.args
        assert path.startswith(recovery.API)
        route = path.removeprefix(recovery.API)
        data = responses[route] if method == "GET" else {}
        stream = BytesIO(json.dumps(data).encode())
        stream.status = 200 if method == "GET" else status
        return stream

    connection.getresponse.side_effect = response
    if status == 201:
        recovery.main()
    else:
        with pytest.raises(RuntimeError, match=str(status)):
            recovery.main()
    assert [
        call.args for call in connection.request.call_args_list if call.args[0] != "GET"
    ] == [("POST", recovery.API + "/actions/jobs/152442835212/rerun")]
    report = summary.read_text()
    assert "49516040655/attempts/1" in report
    assert recovery.ACQUISITION in report
    assert "Attempting one rerun of job 152442835212" in report
    assert ("accepted" in report) == (status == 201)


@pytest.mark.parametrize("sample", [49386183767], indirect=True)
@pytest.mark.parametrize(
    "case",
    ["both", "missing", "user", "failure", "started", "prior", "stale", "denied"],
)
def test_two_cancellations(sample, responses, case):
    jobs = sample["jobs"]["jobs"]
    evidence = sample["annotations"]
    assert recovery.classify(**sample).jobs == (152000597138, 152000597257)
    if case == "missing":
        evidence["152000597138"].clear()
    elif case == "user":
        evidence["152000597257"][0]["message"] = "Cancelled by user"
    elif case == "failure":
        next(j for j in jobs if j["name"] == "suite")["conclusion"] = "failure"
    elif case == "started":
        next(j for j in jobs if j["id"] == 152000597257)["steps"] = [
            {"conclusion": "success"}
        ]
    elif case == "prior":
        responses["/actions/runs/49386183767"]["run_attempt"] = 2
    elif case == "stale":
        responses["/git/ref/heads/main"]["object"]["sha"] = "0" * 40

    posts = []

    def api(path, method="GET"):
        if method == "POST":
            posts.append(path)
            if case == "denied":
                raise RuntimeError("403")
            return None
        return responses[path]

    report = []
    if case == "denied":
        with pytest.raises(RuntimeError, match="403"):
            recovery.recover(sample["run"], 101, report, api)
    else:
        recovery.recover(sample["run"], 101, report, api)
    if case in ("both", "denied"):
        assert posts == ["/actions/runs/49386183767/rerun-failed-jobs"]
        assert all(f"/job/{job}" in " ".join(report) for job in evidence)
    else:
        assert posts == []
        assert "Skip" in report[-1]


@pytest.mark.parametrize(
    ("previous", "eligible"),
    [
        ("", False),
        ("2026-12-15", False),
        ("2026-12-15T10:12:49Z", True),
        ("2026-12-15T10:12:50Z", False),
        ("2026-12-15T10:12:51Z", False),
    ],
)
def test_history_gap_before_previous_run(sample, responses, previous, eligible):
    current, other = responses["/actions/workflows/ci-recovery.yml/runs?per_page=100"][
        "workflow_runs"
    ]
    current["run_number"] = 105
    other.update(run_number=104, display_title="Recover CI 123", created_at=previous)
    assert (
        recovery.first_delivery(sample["run"], 102, responses.__getitem__) is eligible
    )
