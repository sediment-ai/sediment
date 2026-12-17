# SPDX-License-Identifier: AGPL-3.0-or-later
"""No SDK or credential lookup on the default demonstration path."""

import argparse
import hashlib
import json
from pathlib import Path
import time
from .hosts import drive

from .audit import inventory, settle
from .guard import REGION, RATES, check, identity, load, reserve, save, tick

TEMPLATE = Path(__file__).with_name("workload.json")
PARAMETERS = ("Image", "Run", "Profile", "Scratch", "PrimaryZone", "SecondaryZone")


def gate(job, now):
    check(
        not job["stop"]
        and job["start"] <= job["heartbeat"] <= now
        and now - job["heartbeat"] < 90
        and now + 120 < job["deadline"]
        and job.get("inventory") == "absent",
        "missing watchdog or occupied target",
    )


def validate(plan, book, account, now):
    identity(account, plan["region"], plan["campaign"], plan["Run"])
    check(
        plan["account"] == account == book["account"]
        and plan["campaign"] == book["campaign"]
        and plan["target"] == "disposable"
        and plan["approval"] == f"launch-{plan['Run']}"
        and now < plan["approved_until"] <= now + 3600,
        "unapproved target",
    )
    check(
        plan["Image"] == book["image"]
        and plan["digest"]
        == book["digest"]
        == hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
        and plan["Profile"] in ("smoke", "campaign")
        and plan["Scratch"] in (32, 128, 512)
        and (plan["PrimaryZone"], plan["SecondaryZone"])
        == ("eu-west-2a", "eu-west-2b"),
        "unapproved resources",
    )
    check(
        plan["pools"] in ([1, 5, 5], [2, 3, 2], [1, 6, 6], [2, 3, 3], [4, 2, 1]),
        "unapproved pool ceiling",
    )
    if not book.get("drill_passed"):
        check(
            plan["phase"] == "smoke"
            and plan["Profile"] == "smoke"
            and plan["Scratch"] == 32
            and plan["seconds"] <= 3600
            and plan.get("drill") is True,
            "client loss drill required",
        )
    check(plan["prices"]["reviewed"] is True, "unreviewed prices")


def operate(action, plan, config, evidence):
    import boto3

    session = boto3.Session(region_name=REGION)
    account = session.client("sts").get_caller_identity()["Account"]
    check(account == plan["account"] and plan["region"] == REGION, "unexpected account")
    bucket = "sed543-" + account
    s3 = session.client("s3")
    check(
        s3.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled",
        "ledger unprotected",
    )
    book, etag = load(s3, bucket)
    run = plan["Run"]
    check(
        account == plan["account"] == book["account"]
        and book["campaign"] == plan["campaign"]
        and plan["region"] == REGION,
        "foreign ledger",
    )
    identity(account, REGION, book["campaign"], run)
    cf = session.client("cloudformation")
    if action in ("inventory", "settle", "launch"):
        counts = inventory(session)
        print(json.dumps(counts))
        if action == "inventory":
            return
        if action == "settle":
            settle(book, run, counts, plan["actual_cents"], int(time.time()))
            if book["runs"][run].get("drill") and plan.get("independent_review"):
                check(
                    book["runs"][run].get("expired")
                    and book["runs"][run].get("stack")
                    and plan["independent_review"] == run,
                    "drill evidence required",
                )
                book["drill_passed"] = True
            save(s3, bucket, book, etag)
            return
        check(not any(counts.values()), "region occupied")
    if action == "launch":
        now = int(time.time())
        validate(plan, book, account, now)
        check(type(plan["drill"]) is bool, "invalid drill flag")
        if not plan["drill"]:
            check(
                config
                and config.is_absolute()
                and config.is_file()
                and evidence
                and not evidence.exists(),
                "private SSH configuration and fresh evidence path required",
            )
            check(
                plan["workload"]
                in {
                    "smoke": ("smoke",),
                    "sustained": ("sustained", "double"),
                    "retention": ("retention",),
                }.get(plan["phase"], ()),
                "unsupported workload",
            )
            check(
                plan["Scratch"]
                >= {"smoke": 32, "sustained": 128, "retention": 512}[plan["phase"]],
                "insufficient storage",
            )
        job = reserve(book, plan, now)
        job["drill"] = plan.get("drill") is True
        job["digest"] = plan["digest"]
        job["parameters"] = {k: plan[k] for k in PARAMETERS}
        save(s3, bucket, book, etag)
    else:
        check(book["active"] == run, "wrong run")
        if action == "status":
            j = book["runs"][run]
            print(
                json.dumps(
                    {
                        k: v
                        for k, v in j.items()
                        if k not in ("stack", "parameters", "prices")
                    }
                )
            )
            return
    try:
        if action == "launch":
            for _ in range(20):
                time.sleep(5)
                book, _ = load(s3, bucket)
                job = book["runs"][run]
                if job["heartbeat"]:
                    break
            now = int(time.time())
            validate(plan, book, account, now)
            gate(job, now)
            check(book["active"] == run, "lost reservation")
            tags = dict(Campaign=book["campaign"], Run=run, Expiry=str(job["deadline"]))
            cf.create_stack(
                StackName="sed543-" + run,
                TemplateBody=TEMPLATE.read_text(),
                Parameters=[
                    dict(ParameterKey=k, ParameterValue=str(plan[k]))
                    for k in PARAMETERS
                ],
                Tags=[dict(Key=k, Value=v) for k, v in tags.items()],
                OnFailure="DELETE",
                TimeoutInMinutes=30,
                RoleARN=f"arn:aws:iam::{account}:role/sed543-stack",
            )
            while True:
                time.sleep(10)
                book, _ = load(s3, bucket)
                job = book["runs"][run]
                now = int(time.time())
                check(
                    book["active"] == run
                    and not job["stop"]
                    and now - job["heartbeat"] < 100
                    and now + 120 < job["deadline"],
                    "watchdog lost",
                )
                if job["inventory"] == "CREATE_COMPLETE":
                    break
                check(
                    job["inventory"] in ("absent", "CREATE_IN_PROGRESS"), "build failed"
                )
            if job["drill"]:
                print("Drill ready. Interrupt this client externally.", flush=True)
                time.sleep(max(0, job["deadline"] - time.time()))
                return
            drive(session, plan, job, config, evidence)
    finally:
        book, etag = load(s3, bucket)
        check(book["active"] == run, "lost reservation")
        book["runs"][run]["stop"] = True
        save(s3, bucket, book, etag)
        tick(cf, book, account, int(time.time()), print)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["demo", "launch", "status", "abort", "inventory", "settle"],
        default="demo",
        nargs="?",
    )
    parser.add_argument("--approved", type=Path)
    parser.add_argument("--ssh-config", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.action == "demo":
        now = 1797465600
        book = dict(active=None, campaign="a" * 16, runs={}, overhead=100)
        for index, (phase, hours) in enumerate(
            [("smoke", 1)] * 2 + [("sustained", 1)] * 4 + [("retention", 4)]
        ):
            job = reserve(
                book,
                dict(
                    account="0" * 12,
                    campaign=book["campaign"],
                    Run=f"{index:016x}",
                    region=REGION,
                    phase=phase,
                    seconds=hours * 3600,
                    prices=dict(as_of=now, region=REGION, rates=RATES),
                ),
                now,
            )
            print(phase, hours, job["charge"], job["prior"] + job["charge"])
            book["active"] = None
    else:
        check(
            args.approved and not args.approved.stat().st_mode & 0o077,
            "private approval required",
        )
        operate(
            args.action,
            json.loads(args.approved.read_text()),
            args.ssh_config,
            args.evidence,
        )


if __name__ == "__main__":
    main()
