# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recover a single unassigned native job from the original CI attempt."""

import json
import os
import re
from dataclasses import dataclass
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode

REPO = "sediment-ai/sediment"
API = f"/repos/{REPO}"
ACQUISITION = (
    "The job was not acquired by Runner of type hosted even after multiple attempts"
)
QUEUE = "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."
NATIVE = {
    f"local-server / native ({os_name})": [os_name]
    for os_name in ("macos-15", "macos-15-intel")
}


@dataclass(frozen=True)
class Decision:
    reason: str
    job: int | None = None


def trusted(run):
    return (
        run.get("repository", {}).get("full_name") == REPO
        and run.get("head_repository", {}).get("full_name") == REPO
        and run.get("workflow_id") == 363168896
        and run.get("path") == ".github/workflows/ci.yml"
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("status") == "completed"
        and run.get("conclusion") == "failure"
        and run.get("run_attempt") == 1
        and re.fullmatch("[0-9a-f]{40}", run.get("head_sha", ""))
        and type(run.get("id")) is int
        and run["id"] > 0
    )


def candidate(run, jobs):
    if not trusted(run):
        return Decision("Outside trusted first-attempt CI failures")
    rows = jobs["jobs"]
    if not len(rows) == jobs.get("total_count") <= 100:
        return Decision("Incomplete job list")
    names = set()
    ids = set()
    cancelled = []
    for row in rows:
        name = row.get("name")
        job = row.get("id")
        if (
            not name
            or name in names
            or type(job) is not int
            or job <= 0
            or job in ids
            or row.get("run_id") != run["id"]
            or row.get("run_attempt") != 1
            or row.get("head_sha") != run["head_sha"]
            or row.get("status") != "completed"
        ):
            return Decision("Ambiguous job identity or status")
        names.add(name)
        ids.add(job)
        result = row.get("conclusion")
        steps = row.get("steps")
        if not isinstance(steps, list) or any(
            step.get("conclusion") not in ("success", "skipped") for step in steps
        ):
            return Decision("Missing steps or unexpected step outcome")
        if result == "success" and not any(
            step["conclusion"] == "success" for step in steps
        ):
            return Decision("Successful job without successful steps")
        if name == "test" and result != "success":
            return Decision("Required test gate did not pass")
        if result == "cancelled":
            cancelled.append(row)
        elif result != "success" and (name, result) != ("pytest", "skipped"):
            return Decision("Other unsuccessful job")
    if (
        not {"preflight", "suite", "compose-and-rehearsal", "test"} <= names
        or len(cancelled) != 1
    ):
        return Decision("Missing test gate or cancellation count differs from one")
    row = cancelled[0]
    job = row["id"]
    if (
        row["name"] not in NATIVE
        or row.get("labels") != NATIVE[row["name"]]
        or row.get("steps") != []
        or row.get("runner_id") != 0
        or row.get("runner_name") != ""
        or row.get("check_run_url") != f"https://api.github.com{API}/check-runs/{job}"
    ):
        return Decision("Cancellation is not an unassigned native macOS job")
    return Decision("Passed test gate and unassigned native macOS job", job)


def classify(run, jobs, annotations):
    target = candidate(run, jobs)
    if target.job is None:
        return target
    evidence = sorted(
        (a["path"], a["annotation_level"], a["message"]) for a in annotations
    )
    failure = (".github", "failure", ACQUISITION)
    if evidence not in ([failure], [failure, (".github", "notice", QUEUE)]):
        return Decision("Missing or conflicting hosted acquisition evidence")
    return Decision(f"{target.reason}. Confirmed failure — {ACQUISITION}", target.job)


def request(path, method="GET"):
    # No redirects or automatic retries, including on an ambiguous POST timeout.
    connection = HTTPSConnection("api.github.com", timeout=15)
    try:
        connection.request(
            method,
            API + path,
            headers={
                "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                "User-Agent": "sediment-ci-recovery",
                "X-GitHub-Api-Version": "2026-03-10",
            },
        )
        response = connection.getresponse()
        if response.status != (201 if method == "POST" else 200):
            raise RuntimeError(f"GitHub {method} returned HTTP {response.status}")
        if method == "GET":
            return json.load(response)
    finally:
        connection.close()


def first_delivery(run, recovery_id, api):
    # Concurrency serializes deliveries but cannot cover a lost POST response.
    # Elect the earliest recovery run even if CI still reports attempt one.
    query = urlencode({"created": ">=" + run["created_at"], "per_page": 100})
    page = api("/actions/workflows/ci-recovery.yml/runs?" + query)
    rows = page["workflow_runs"]
    if len(rows) != page["total_count"]:
        return False
    matching = {
        row["run_number"]: row["id"]
        for row in rows
        if row["display_title"] == f"Recover CI {run['id']}"
    }
    return bool(matching) and matching[min(matching)] == recovery_id


def recover(run, recovery_id, report, api=request):
    if not trusted(run):
        report.append("Skip — outside trusted first-attempt CI failures.")
        return
    path = f"/actions/runs/{run['id']}"
    link = f"https://github.com/{REPO}{path}"
    report.append(
        f"[CI {run['id']}, attempt 1]({link}/attempts/1) at `{run['head_sha']}`"
    )
    jobs = api(path + "/attempts/1/jobs?per_page=100")
    target = candidate(run, jobs)
    if target.job is None:
        report.append("Skip — " + target.reason)
        return
    job = target.job
    report.append(f"[Cancelled job {job}]({link}/job/{job})")
    outcome = classify(run, jobs, api(f"/check-runs/{job}/annotations?per_page=100"))
    if outcome.job is None:
        report.append("Skip — " + outcome.reason)
        return
    report.append("Eligible — " + outcome.reason)
    if not first_delivery(run, recovery_id, api):
        report.append("Skip — duplicate or incomplete recovery history.")
        return
    current = api(path)
    if (
        not trusted(current)
        or current["id"] != run["id"]
        or current["head_sha"] != run["head_sha"]
    ):
        report.append("Skip — CI identity, result or attempt changed.")
        return
    if api("/git/ref/heads/main")["object"]["sha"] != run["head_sha"]:
        report.append("Skip — main moved.")
        return
    report.append(f"Attempting one rerun of job {job}.")
    api(f"/actions/jobs/{job}/rerun", "POST")
    report.append("GitHub accepted the request (201). Check attempt 2 for the result.")


def main():
    report = ["## Native CI recovery"]
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        recover(event["workflow_run"], int(os.environ["GITHUB_RUN_ID"]), report)
    except Exception:
        report.append(
            "Stopped on metadata or API error. No further requests. Verify any attempted rerun manually."
        )
        raise
    finally:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            print(*report, sep="\n\n", file=summary)


if __name__ == "__main__":
    main()
