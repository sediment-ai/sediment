# SPDX-License-Identifier: AGPL-3.0-or-later
"""Secondary schedule. No journal, primary function or client dependency."""

import os
import time
from decimal import Decimal

from .guard import REGION, check, identity
from .audit import complete, inventory


def read(table, key):
    return table.get_item(Key={"id": key}, ConsistentRead=True).get("Item", {})


def leases(table):
    options = dict(ConsistentRead=True)
    while True:
        page = table.scan(**options)
        yield from (row for row in page["Items"] if row["id"].startswith("lease-"))
        if not page.get("LastEvaluatedKey"):
            return
        options["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def timestamp(value):
    """Normalize DynamoDB seconds without truncating malformed evidence."""
    check(
        (
            type(value) is int
            or (
                isinstance(value, Decimal)
                and value.is_finite()
                and value == value.to_integral_value()
            )
        )
        and 0 <= value <= 253402300799,
        "invalid evidence timestamp",
    )
    return int(value)


def clean(audit):
    scans = audit.get("scans", [])
    return (
        audit.get("status") in ("DELETE_COMPLETE", "absent")
        and len(scans) == 2
        and timestamp(scans[1]["at"]) - timestamp(scans[0]["at"]) >= 60
        and all(complete(s["counts"]) for s in scans)
    )


def require_clear(table, book):
    records = {entry["id"][6:]: entry for entry in leases(table)}
    check(records.keys() == book["runs"].keys(), "unreconciled lease")
    for run, lease in records.items():
        audit = read(table, "audit-" + run)
        check(
            lease["ownership"]
            == book["runs"][run]["ownership"]
            == audit.get("ownership")
            and clean(audit),
            "unresolved leftovers",
        )


def reconcile(session, table, lease, now, notify, account, campaign):
    run = lease["id"][6:]
    identity(account, REGION, campaign, run)
    check(
        lease["account"] == account and lease["campaign"] == campaign, "foreign lease"
    )
    key = "audit-" + run
    previous = read(table, key)
    check(not previous or previous["ownership"] == lease["ownership"], "foreign audit")
    pulse = read(table, "pulse-" + run)
    if pulse:
        check(pulse["ownership"] == lease["ownership"], "foreign pulse")
    deadline = min(timestamp(lease["deadline"]), timestamp(lease["start"]) + 43200)
    stale = now - timestamp(pulse.get("at", lease["start"])) > 150
    stop = (
        previous.get("stop", False)
        or stale
        or now >= deadline
        or pulse.get("stop", False)
    )
    pinned = previous.get("stack") or pulse.get("stack")
    cf = session.client("cloudformation")
    name = "sed543-" + run
    audit = dict(
        previous, id=key, ownership=lease["ownership"], at=now, stop=stop, stale=stale
    )
    try:
        stack = cf.describe_stacks(StackName=pinned or name)["Stacks"][0]
    except cf.exceptions.ClientError as exc:
        err = exc.response["Error"]
        if (
            pinned
            or err["Code"] != "ValidationError"
            or "does not exist" not in err["Message"]
        ):
            raise
        if clean(previous):
            return
        audit["status"] = "absent"
    else:
        arn = stack["StackId"]
        tags = {x["Key"]: x["Value"] for x in stack["Tags"]}
        check(
            arn.startswith(f"arn:aws:cloudformation:{REGION}:{account}:stack/{name}/")
            and pinned in (None, arn)
            and pulse.get("stack") in (None, arn)
            and stack.get("RoleARN")
            in (
                f"arn:aws:iam::{account}:role/sed543-stack",
                f"arn:aws:iam::{account}:role/sed543-rescue-stack",
            )
            and all(
                tags.get(k) == v
                for k, v in dict(
                    Ownership=lease["ownership"],
                    Run=run,
                    Campaign=campaign,
                    Expiry=str(timestamp(lease["deadline"])),
                ).items()
            ),
            "foreign recovery target",
        )
        status = stack["StackStatus"]
        if (
            clean(previous)
            and status == "DELETE_COMPLETE"
            and previous.get("stack") == arn
        ):
            return
        if previous.get("stack") != arn:
            audit.pop("scans", None)
        audit.update(stack=arn, status=status)
        if status != "DELETE_COMPLETE":
            audit.pop("scans", None)
        if clean(previous):
            # Invalidate the old scans before a fallible delete or inventory.
            table.put_item(
                Item=audit,
                ConditionExpression="#at = :old",
                ExpressionAttributeNames={"#at": "at"},
                ExpressionAttributeValues={":old": previous["at"]},
            )
            previous = dict(audit)
        # Give an accepted primary request time to become visible. Never
        # defer beyond the immutable deadline, even with a recorded receipt.
        receipt = pulse.get("receipt") or {}
        pending = (
            receipt.get("stack") == arn
            and receipt.get("reason") == "expiry"
            and now < deadline
            and not stale
        )
        if (
            stop
            and not pending
            and status not in ("DELETE_IN_PROGRESS", "DELETE_COMPLETE")
        ):
            response = cf.delete_stack(
                StackName=arn,
                RoleARN=f"arn:aws:iam::{account}:role/sed543-rescue-stack",
            )
            audit["fallback"] = dict(
                at=now, request=response["ResponseMetadata"]["RequestId"]
            )
    if (
        stop
        and now >= timestamp(lease.get("create_until", lease["start"]))
        and (
            audit["status"] == "DELETE_COMPLETE"
            or (audit["status"] == "absent" and now > deadline)
        )
    ):
        counts = inventory(session)
        audit["leftovers"] = counts
        scans = audit.setdefault("scans", [])
        if not complete(counts):
            scans.clear()
        elif not scans or now - scans[-1]["at"] >= 60:
            scans.append(dict(at=now, counts=counts))
    condition = "attribute_not_exists(id)" if not previous else "#at = :old"
    options = (
        {}
        if not previous
        else dict(
            ExpressionAttributeNames={"#at": "at"},
            ExpressionAttributeValues={":old": previous["at"]},
        )
    )
    table.put_item(Item=audit, ConditionExpression=condition, **options)
    if stale or audit.get("fallback") or any(audit.get("leftovers", {}).values()):
        notify("Independent cleanup activated or inventory unresolved")


def rescue(event, context):
    import boto3

    account = context.invoked_function_arn.split(":")[4]
    check(
        account == os.environ["ACCOUNT"] and os.environ["AWS_REGION"] == REGION,
        "wrong recovery account",
    )
    session = boto3.Session(region_name=REGION)
    table = session.resource("dynamodb").Table(os.environ["TABLE"])

    def notify(message):
        session.client("sns").publish(TopicArn=os.environ["TOPIC"], Message=message)

    failed = False
    for lease in leases(table):
        try:
            reconcile(
                session,
                table,
                lease,
                int(time.time()),
                notify,
                account,
                os.environ["CAMPAIGN"],
            )
        except Exception:
            failed = True
    if failed:
        notify("Independent cleanup failed. Inspect recovery evidence immediately.")
        raise RuntimeError("reconciliation failed")
