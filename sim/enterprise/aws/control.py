# SPDX-License-Identifier: AGPL-3.0-or-later
"""No SDK or credential lookup on the default demonstration path."""

import argparse
import hashlib
import re
import json
from pathlib import Path
import time
import sys
from .hosts import drive
from . import publication
from .matrix import forecast, reduced
from .proof import drill_proof, reconcile_deleted
from .rescue import read, require_clear, clean, timestamp

from .audit import inventory, settle, complete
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
    check(
        type(plan["Scratch"]) is int and all(type(n) is int for n in plan["pools"]),
        "invalid numeric fields",
    )
    check(
        type(plan["drill"]) is bool and type(plan["approved_until"]) is int,
        "invalid approval",
    )
    check(re.fullmatch("[0-9a-f]{40}", plan["revision"]), "missing approved revision")
    if plan["drill"] or book.get("drill_passed") is not True:
        check(
            plan["phase"] == "smoke"
            and plan["Profile"] == "smoke"
            and plan["Scratch"] == 32
            and plan["seconds"] <= 3600
            and plan.get("drill") is True,
            "client loss drill required",
        )
    quotes(plan["prices"])


def approved(s3, bucket, plan, action):
    # Only the independent reviewer can create these objects.
    key = f"sed543/approvals/{plan['campaign']}/{plan['Run']}/{action}.json"
    obj = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=plan["account"])

    def canonical(value):
        return json.dumps(value, sort_keys=True, allow_nan=False)

    check(
        canonical(json.loads(obj["Body"].read())) == canonical(plan),
        "reviewed plan mismatch",
    )


def submission(plan):
    return hashlib.sha256(
        json.dumps(plan, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def creation_grant(session, s3, bucket, plan):
    """Verify the exact installed per-run grant. IAM checks time at request processing."""
    from .iam import policies

    iam = session.client("iam")
    expected = policies(plan)
    for role, key in (
        ("sed543-controller", "controller"),
        ("sed543-stack", "service"),
        ("sed543-rescue-stack", "rescue"),
    ):
        document = iam.get_role_policy(RoleName=role, PolicyName="campaign")[
            "PolicyDocument"
        ]
        check(
            document == expected[key], "unverified expiring grant or execution envelope"
        )
    request = s3.get_object(
        Bucket=bucket,
        Key=f"sed543/requests/{plan['campaign']}/{plan['Run']}",
        ExpectedBucketOwner=plan["account"],
    )
    check(
        request["Body"].read(65) == submission(plan).encode(),
        "submission mismatch",
    )
    check(
        plan.get("provider_review") is True and plan.get("image_review") is True,
        "deployment prerequisites unverified",
    )


def controller_identity(account, arn):
    check(
        re.fullmatch(
            rf"arn:aws:sts::{account}:assumed-role/sed543-controller/[^/]+", arn
        ),
        "trusted controller required",
    )


def abort(s3, bucket, cf, account, campaign, run):
    for attempt in range(4):
        book, etag = load(s3, bucket)
        check(
            book["account"] == account
            and book["campaign"] == campaign
            and book["active"] == run,
            "lost reservation",
        )
        book["runs"][run]["stop"] = True
        try:
            save(s3, bucket, book, etag)
        except s3.exceptions.ClientError as exc:
            if attempt == 3 or exc.response["Error"]["Code"] not in (
                "PreconditionFailed",
                "ConditionalRequestConflict",
            ):
                raise
            continue
        tick(cf, book, account, int(time.time()), print)
        return


def independent(table, run, job, now):
    audit = read(table, "audit-" + run)
    check(
        audit
        and audit["ownership"] == job["ownership"]
        and not audit["stop"]
        and 0 <= now - timestamp(audit["at"]) < 120,
        "secondary watchdog unavailable",
    )
    return audit


def watch_stack(cf, plan, caller):
    arn = plan["watch"]
    check(
        arn.startswith(
            f"arn:aws:cloudformation:{REGION}:{plan['account']}:stack/watch-{plan['campaign']}/"
        ),
        "foreign control stack",
    )
    stack = cf.describe_stacks(StackName=arn)["Stacks"][0]
    params = {x["ParameterKey"]: x["ParameterValue"] for x in stack["Parameters"]}
    check(
        stack["StackId"] == arn
        and stack["StackStatus"] == "CREATE_COMPLETE"
        and params["Account"] == plan["account"]
        and params["Campaign"] == plan["campaign"],
        "unverified control stack",
    )
    reviewer = params["Reviewer"]
    check(
        reviewer.startswith(f"arn:aws:iam::{plan['account']}:role/")
        and caller.startswith(f"arn:aws:sts::{plan['account']}:assumed-role/")
        and caller.split("/")[1] != reviewer.split("/")[-1],
        "separate reviewer role required",
    )
    return arn


def lease(book):
    run = book["active"]
    job = book["runs"][run]
    return dict(
        id="lease-" + run,
        account=book["account"],
        campaign=book["campaign"],
        ownership=job["ownership"],
        start=job["start"],
        deadline=job["deadline"],
        create_until=job.get("create_until", job["start"]),
    )


def register(table, book):
    table.put_item(Item=lease(book), ConditionExpression="attribute_not_exists(id)")


def repair(table, book, etag, plan, counts, now):
    run = plan["Run"]
    check(
        book["active"] == run
        and not book.get("retired")
        and complete(counts)
        and plan["repair_etag"] == etag
        and plan["lease"] == lease(book)
        and now < plan["approved_until"] <= now + 3600,
        "unapproved lease repair",
    )
    job = book["runs"][run]
    check(
        job["stop"]
        and job["stack"] is None
        and job.get("inventory") == "absent"
        and not job.get("receipt")
        and not job.get("settled")
        and job["start"] < job["deadline"] < now
        and job["start"] <= job["cleared"] <= now
        and job["charge"] >= job["reservation"] > 0,
        "unsafe repair state",
    )
    pulse = read(table, "pulse-" + run)
    check(
        pulse
        and pulse["ownership"] == job["ownership"]
        and pulse["stop"]
        and pulse["stack"] is None
        and not pulse.get("receipt")
        and job["deadline"] <= timestamp(pulse["at"]) <= now
        and now - timestamp(pulse["at"]) < 120
        and not read(table, "audit-" + run)
        and not read(table, "lease-" + run),
        "conflicting recovery evidence",
    )
    register(table, book)


def operate(action, plan, config, evidence):
    import boto3

    session = boto3.Session(region_name=REGION)
    principal = session.client("sts").get_caller_identity()
    account = principal["Account"]
    check(account == plan["account"] and plan["region"] == REGION, "unexpected account")
    controller_identity(account, principal["Arn"])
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
    table = session.resource("dynamodb").Table("sed543-" + book["campaign"])
    if action in ("launch", "settle", "retire", "repair"):
        approved(s3, bucket, plan, action)
        watch = watch_stack(cf, plan, principal["Arn"])
    if action in ("inventory", "settle", "launch", "retire", "repair"):
        counts = inventory(session)
        print(json.dumps(counts))
        if action == "inventory":
            return
        if action == "repair":
            repair(table, book, etag, plan, counts, int(time.time()))
            return
        if action == "retire":
            check(not book["active"] and complete(counts), "campaign active")
            require_clear(table, book)
            check(plan["retire"] == watch, "unapproved retirement")
            book["retired"] = True
            save(s3, bucket, book, etag)
            cf.delete_stack(StackName=watch)
            cf.get_waiter("stack_delete_complete").wait(StackName=watch)
            resources = cf.list_stack_resources(StackName=watch)
            check(
                not resources.get("NextToken")
                and all(
                    r["ResourceStatus"] == "DELETE_COMPLETE"
                    or (
                        r["LogicalResourceId"] in ("Journal", "Records", "Protection")
                        and r["ResourceStatus"] == "DELETE_SKIPPED"
                    )
                    for r in resources["StackResourceSummaries"]
                ),
                "manual control cleanup required",
            )
            return
        if action == "settle":
            job = book["runs"][run]
            audit = read(table, "audit-" + run)
            check(
                job["create_until"] < min(job["deadline"], int(time.time())),
                "creation authority outstanding",
            )
            if job["stack"] is None and audit.get("stack"):
                reconcile_deleted(cf, job, audit, plan, int(time.time()))
            check(
                clean(audit)
                and timestamp(audit["scans"][0]["at"]) >= job["create_until"]
                and timestamp(audit["scans"][1]["at"]) <= int(time.time())
                and audit.get("ownership") == job["ownership"]
                and audit.get("stack") == job["stack"],
                "missing independent inventories",
            )
            if job.get("drill") and plan.get("independent_review"):
                role = cf.describe_stack_resource(
                    StackName=watch, LogicalResourceId="WatchRole"
                )["StackResourceDetail"]["PhysicalResourceId"]
                drill_proof(
                    job,
                    audit,
                    read(table, "pulse-" + run),
                    session.client("cloudtrail"),
                    plan,
                    f"arn:aws:iam::{account}:role/{role}",
                )
                book["drill_passed"] = True
                job["reviewed"] = True
            if book.get("strategy") == "publication":
                publication.review(job, plan)
            settle(book, run, counts, plan["actual_cents"], int(time.time()))
            job["audits"] = [timestamp(scan["at"]) for scan in audit["scans"]]
            save(s3, bucket, book, etag)
            return
        check(complete(counts), "region occupied")
    if action == "launch":
        check(not book.get("retired"), "campaign retired")
        check(plan["Run"] not in book["runs"] and not book["active"], "duplicate run")
        require_clear(table, book)
        now = int(time.time())
        validate(plan, book, account, now)
        check(
            plan["overhead"] == book["overhead"]
            and plan["prior"] == sum(j["charge"] for j in book["runs"].values()),
            "stale reviewed balance",
        )
        if not plan["drill"]:
            check(
                plan["scope"]
                == (
                    "publication"
                    if book.get("strategy") == "publication"
                    else "single-trial"
                ),
                "full matrix unavailable",
            )
            check(
                plan["seconds"]
                == {
                    "smoke": 2700,
                    "sustained": 3600,
                    "double": 3600,
                    "retention": 14400,
                }.get(plan["workload"])
                if book.get("strategy") != "publication"
                else plan["workload"] in ("smoke", "qualification", "day"),
                "wrong duration",
            )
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
                    "sustained": ("sustained", "double", "qualification"),
                    "day": ("day",),
                    "retention": ("retention",),
                }.get(plan["phase"], ()),
                "unsupported workload",
            )
            check(
                plan["Scratch"]
                >= {"smoke": 32, "sustained": 128, "retention": 512, "day": 512}[
                    plan["phase"]
                ],
                "insufficient storage",
            )
        if plan["drill"]:
            check(
                plan["scope"] == "drill-only" and plan["seconds"] == 2700,
                "invalid drill",
            )
        creation_grant(session, s3, bucket, plan)
        now = int(time.time())
        validate(plan, book, account, now)
        check(
            plan["approved_until"] <= now + min(900, plan["seconds"] - 120),
            "creation grant too long",
        )
        job = reserve(book, plan, now)
        job["create_until"] = plan["approved_until"]
        ownership = job["ownership"]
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
                        if k not in ("stack", "parameters", "prices", "ownership")
                    }
                )
            )
            return
    try:
        if action == "launch":
            register(table, book)
            for _ in range(24):
                time.sleep(5)
                book, _ = load(s3, bucket)
                job = book["runs"][run]
                if job["heartbeat"] and read(table, "audit-" + run):
                    break
            now = int(time.time())
            validate(plan, book, account, now)
            gate(job, now)
            check(
                independent(table, run, job, now)["status"] == "absent",
                "occupied recovery target",
            )
            check(job["ownership"] == ownership, "reservation changed")
            check(book["active"] == run, "lost reservation")
            template = TEMPLATE.read_bytes()
            check(
                hashlib.sha256(template).hexdigest() == job["digest"] == plan["digest"],
                "template changed",
            )
            tags = dict(
                Ownership=job["ownership"],
                Campaign=book["campaign"],
                Run=run,
                Expiry=str(job["deadline"]),
            )
            check(
                time.time() < job["create_until"] == plan["approved_until"],
                "expired creation",
            )
            created = cf.create_stack(
                StackName="sed543-" + run,
                TemplateBody=template.decode(),
                ClientRequestToken=job["ownership"],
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
                    and 0 <= now - job["heartbeat"] < 100
                    and now + 120 < job["deadline"],
                    "watchdog lost",
                )
                recovery = independent(table, run, job, now)
                if (
                    job["inventory"] == "CREATE_COMPLETE"
                    and recovery["status"] == "CREATE_COMPLETE"
                ):
                    check(
                        job["stack"] == created["StackId"] == recovery["stack"],
                        "stack pin mismatch",
                    )
                    break
                check(
                    job["inventory"]
                    in ("absent", "CREATE_IN_PROGRESS", "CREATE_COMPLETE"),
                    "build failed",
                )
            if job["drill"]:
                print("Drill ready. Interrupt this client externally.", flush=True)
                time.sleep(max(0, job["deadline"] - time.time()))
                return

            def monitor():
                current, _ = load(s3, bucket)
                live = current["runs"][run]
                at = int(time.time())
                check(
                    current["active"] == run
                    and live["stack"] == job["stack"]
                    and not live["stop"]
                    and 0 <= at - live["heartbeat"] < 120
                    and at + 120 < job["deadline"],
                    "primary watchdog unavailable",
                )
                check(
                    independent(table, run, live, at)["stack"] == job["stack"],
                    "recovery lost stack",
                )

            result = drive(session, plan, job, config, evidence, monitor)
            if book.get("strategy") == "publication":
                monitor()
                current, etag = load(s3, bucket)
                live = current["runs"][run]
                check(
                    current["active"] == run
                    and not live["stop"]
                    and live["ownership"] == job["ownership"]
                    and live["stack"] == job["stack"]
                    and time.time() + 120 < live["deadline"],
                    "late evidence",
                )
                live["evidence"] = publication.evidence(result)
                if live["workload"] == "qualification":
                    live["model"] = publication.sizing(result)
                save(s3, bucket, current, etag)
    finally:
        abort(s3, bucket, cf, account, plan["campaign"], run)


def quotes(prices):
    check(
        prices["reviewed"] is True
        and set(prices["sources"]) == RATES.keys()
        and all(isinstance(s, str) and s.strip() for s in prices["sources"].values()),
        "missing reviewed regional quotes",
    )


def preflight(plan, now):
    prices = plan["prices"]
    quotes(prices)
    check(
        plan.get("provider_review") is True and plan.get("image_review") is True,
        "deployment prerequisites unverified",
    )
    report = forecast(prices, now, plan["overhead"], plan["prior"])
    if plan.get("strategy") == "publication":
        report = publication.forecast(prices, now, plan["overhead"])
    print(json.dumps(report, indent=2))
    check(
        plan["scope"] == "drill-only" and plan["prior"] == 0, "full campaign infeasible"
    )
    book = dict(
        account=plan["account"],
        campaign=plan["campaign"],
        active=None,
        runs={},
        overhead=plan["overhead"],
    )
    check(
        plan["drill"] is True
        and plan["phase"] == "smoke"
        and plan["seconds"] == 2700
        and plan["approved_until"] <= now + 900,
        "only the drill is eligible",
    )
    book.update(
        strategy=plan.get("strategy", "standard"),
        image=plan["Image"],
        digest=plan["digest"],
    )
    validate(plan, book, plan["account"], now)
    reserve(book, plan, now)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "demo",
            "preflight",
            "submission",
            "launch",
            "status",
            "abort",
            "inventory",
            "settle",
            "retire",
            "repair",
            "reduced",
            "publication",
        ],
        default="demo",
        nargs="?",
    )
    parser.add_argument("--approved", type=Path)
    parser.add_argument("--ssh-config", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.action in ("reduced", "publication"):
        now = 1797465600
        prices = dict(as_of=now, region=REGION, rates=RATES)
        overhead = 100
        if args.approved:
            plan = json.loads(args.approved.read_text())
            prices = plan["prices"]
            quotes(prices)
            check(plan["prior"] == 0, "forecast requires a fresh campaign")
            overhead = plan["overhead"]
            now = int(time.time())
        model = publication.forecast if args.action == "publication" else reduced
        print(json.dumps(model(prices, now, overhead), indent=2))
    elif args.action == "demo":
        now = 1797465600
        prices = dict(as_of=now, region=REGION, rates=RATES)
        print(json.dumps(forecast(prices, now, 100), indent=2))
    else:
        check(
            args.approved and not args.approved.stat().st_mode & 0o077,
            "private approval required",
        )
        if args.action == "submission":
            sys.stdout.write(submission(json.loads(args.approved.read_text())))
            return
        if args.action == "preflight":
            plan = json.loads(args.approved.read_text())
            preflight(plan, int(time.time()))
            return
        operate(
            args.action,
            json.loads(args.approved.read_text()),
            args.ssh_config,
            args.evidence,
        )


if __name__ == "__main__":
    main()
