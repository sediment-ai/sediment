# SPDX-License-Identifier: AGPL-3.0-or-later
"""Corroborate a scheduled delete against the account audit trail."""

import json
from datetime import datetime
from .guard import check, REGION
from .rescue import clean, timestamp


def drill_proof(job, audit, pulse, trail, plan, actor):
    receipt = job.get("receipt")
    check(
        receipt
        and job["drill"]
        and job["inventory"] == "DELETE_COMPLETE"
        and clean(audit)
        and audit["status"] == "DELETE_COMPLETE"
        and audit.get("stack") == job["stack"] == receipt["stack"] == pulse.get("stack")
        and pulse.get("ownership") == audit["ownership"] == job["ownership"]
        and pulse.get("receipt") == receipt
        and not audit.get("fallback")
        and receipt["reason"] == "expiry"
        and receipt["actor"] == actor
        and job["deadline"] - 120 <= receipt["at"] <= job["deadline"]
        and audit["scans"][0]["at"] >= receipt["at"]
        and plan["independent_review"] == receipt["request"]
        and plan.get("client_loss_verified") is True,
        "missing watchdog proof",
    )
    events = []
    for page in trail.get_paginator("lookup_events").paginate(
        LookupAttributes=[dict(AttributeKey="EventName", AttributeValue="DeleteStack")],
        StartTime=job["start"],
        EndTime=job["cleared"] + 60,
    ):
        for entry in page["Events"]:
            event = json.loads(entry["CloudTrailEvent"])
            if (event.get("requestParameters") or {}).get("stackName") in (
                job["stack"],
                "sed543-" + plan["Run"],
            ):
                events.append(event)
    check(len(events) == 1, "ambiguous deletion")
    e = events[0]
    check(
        e["eventSource"] == "cloudformation.amazonaws.com"
        and e["eventName"] == "DeleteStack"
        and e["awsRegion"] == REGION
        and e["recipientAccountId"] == plan["account"]
        and e["requestParameters"]["stackName"] == receipt["stack"]
        and abs(datetime.fromisoformat(e["eventTime"]).timestamp() - receipt["at"])
        <= 45
        and e["requestID"] == receipt["request"]
        and not e.get("errorCode")
        and e["userIdentity"]["sessionContext"]["sessionIssuer"]["arn"] == actor,
        "unverified deletion actor",
    )


def reconcile_deleted(cf, job, audit, plan, now):
    """Recover only a failed create observed through its unique, deleted ARN."""
    arn = audit["stack"]
    run = plan["Run"]
    account = plan["account"]
    check(
        job["stack"] is None
        and not job.get("receipt")
        and job["stop"]
        and job.get("inventory") == "absent"
        and clean(audit)
        and audit["status"] == "DELETE_COMPLETE"
        and timestamp(audit["scans"][1]["at"]) <= now
        and audit["ownership"] == job["ownership"]
        and plan.get("reconcile_deleted") == arn
        and not plan.get("independent_review")
        and now < plan["approved_until"] <= now + 3600
        and arn.startswith(
            f"arn:aws:cloudformation:{REGION}:{account}:stack/sed543-{run}/"
        ),
        "unapproved partial creation",
    )
    stack = cf.describe_stacks(StackName=arn)["Stacks"][0]
    tags = {row["Key"]: row["Value"] for row in stack["Tags"]}
    check(
        stack["StackId"] == arn
        and stack["StackStatus"] == "DELETE_COMPLETE"
        and stack["RoleARN"]
        in (
            f"arn:aws:iam::{account}:role/sed543-stack",
            f"arn:aws:iam::{account}:role/sed543-rescue-stack",
        )
        and all(
            tags.get(k) == v
            for k, v in dict(
                Ownership=job["ownership"],
                Run=run,
                Campaign=plan["campaign"],
                Expiry=str(job["deadline"]),
            ).items()
        ),
        "unowned deleted stack",
    )
    events = [
        e
        for page in cf.get_paginator("describe_stack_events").paginate(StackName=arn)
        for e in page["StackEvents"]
        if e["StackId"] == arn
        and e["ResourceType"] == "AWS::CloudFormation::Stack"
        and e.get("PhysicalResourceId") == arn
    ]
    created = [
        e
        for e in events
        if e["ResourceStatus"] == "CREATE_IN_PROGRESS"
        and e.get("ClientRequestToken") == job["ownership"]
    ]
    deleted = [e for e in events if e["ResourceStatus"] == "DELETE_COMPLETE"]
    check(
        len(created) == len(deleted) == 1
        and not any(e["ResourceStatus"] == "CREATE_COMPLETE" for e in events)
        and job["start"]
        <= created[0]["Timestamp"].timestamp()
        <= deleted[0]["Timestamp"].timestamp()
        <= audit["scans"][0]["at"]
        <= now,
        "missing failed creation history",
    )
    job.update(
        stack=arn,
        inventory="DELETE_COMPLETE",
        cleared=max(timestamp(job["cleared"]), timestamp(audit["scans"][0]["at"])),
        reconciled_failure=True,
        creation_event=created[0]["EventId"],
        deletion_event=deleted[0]["EventId"],
    )
