# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduled Lambda and conditional campaign journal. All amounts in US cents."""

import json
import os
import re
import time

REGION = "eu-west-2"
KEY = "sed543/ledger.json"
PHASES = dict(smoke=1000, sustained=2000, day=2000, retention=2000, contingency=2000)
RATES = dict(
    database=70,
    api=55,
    generator=30,
    storage=38,
    endpoints=8,
    io=5,
    transfer=10,
    logs=5,
    snapshots=12,
    restore=100,
    control=7,
)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def identity(account, region, campaign, run):
    check(
        region == REGION
        and re.fullmatch("[0-9]{12}", account)
        and all(re.fullmatch("[a-f0-9]{16}", x) for x in (campaign, run)),
        "invalid target",
    )


def price(prices, now):
    check(
        prices["region"] == REGION and 0 <= now - prices["as_of"] <= 7 * 86400,
        "stale prices",
    )
    rates = prices["rates"]
    check(
        rates.keys() == RATES.keys()
        and all(type(v) is int and v >= RATES[k] for k, v in rates.items()),
        "unpriced resource",
    )
    return sum(rates.values())


def reserve(book, plan, now):
    phase = plan["phase"]
    run = plan["Run"]
    identity(plan["account"], plan["region"], plan["campaign"], run)
    check(
        book["campaign"] == plan["campaign"]
        and not book["active"]
        and run not in book["runs"],
        "busy or reused",
    )
    rate = price(plan["prices"], now)
    seconds = plan["seconds"]
    check(type(seconds) is int and 300 <= seconds <= 43200, "unsafe duration")
    # Round up every started hour. Charge a fixed setup floor even for failed creates.
    cost = 100 + rate * ((seconds + 3599) // 3600)
    check(
        all(
            type(n) is int and n >= 0
            for n in [book["overhead"], *(j["charge"] for j in book["runs"].values())]
        ),
        "invalid costs",
    )
    prior = book["overhead"] + sum(x["charge"] for x in book["runs"].values())
    used = sum(x["charge"] for x in book["runs"].values() if x["phase"] == phase)
    limit = min(10000 - max(1000, rate * 2), 9000)
    check(used + cost <= PHASES[phase] and prior + cost <= limit, "budget exhausted")
    job = dict(
        phase=phase,
        charge=cost,
        start=now,
        rate=rate,
        prior=prior,
        deadline=now + min(seconds, 43200, (limit - prior - 100) * 3600 // rate),
        stop=False,
        heartbeat=0,
        stack=None,
    )
    job["prices"] = plan["prices"]
    book["active"] = run
    book["runs"][run] = job
    return job


def load(s3, bucket):
    res = s3.get_object(Bucket=bucket, Key=KEY)
    return json.loads(res["Body"].read()), res["ETag"]


def save(s3, bucket, book, etag):
    s3.put_object(
        Bucket=bucket,
        Key=KEY,
        Body=json.dumps(book).encode(),
        IfMatch=etag,
        ServerSideEncryption="AES256",
    )


def tick(cf, book, account, now, alert):
    run = book["active"]
    if not run:
        return
    campaign = book["campaign"]
    identity(account, REGION, campaign, run)
    j = book["runs"][run]
    if not j["stop"]:
        j["heartbeat"] = now
    projection = j["prior"] + 100 + (max(0, now - j["start"]) + 120) * j["rate"] // 3600
    was_stopped = j["stop"]
    j["stop"] |= (
        now < j["start"]
        or now + 120 >= min(j["deadline"], j["start"] + 43200)
        or projection >= min(9000, 10000 - 2 * j["rate"])
    )
    if (
        not was_stopped
        and j["stop"]
        and now + 120 >= j["deadline"]
        and j.get("inventory") == "CREATE_COMPLETE"
    ):
        j["expired"] = True
    name = "sed543-" + run
    try:
        stack = cf.describe_stacks(StackName=j["stack"] or name)["Stacks"][0]
    except cf.exceptions.ClientError as exc:
        err = exc.response["Error"]
        if err["Code"] != "ValidationError" or "does not exist" not in err["Message"]:
            raise
        j["inventory"] = "absent"
    else:
        tags = {x["Key"]: x["Value"] for x in stack["Tags"]}
        arn = stack["StackId"]
        check(
            arn.startswith(f"arn:aws:cloudformation:{REGION}:{account}:stack/{name}/")
            and j["stack"] in (None, arn)
            and tags.get("Campaign") == campaign
            and tags.get("Run") == run
            and tags.get("Expiry") == str(j["deadline"]),
            "foreign stack",
        )
        j["stack"] = arn
        status = stack["StackStatus"]
        j["inventory"] = status
        if j["stop"] and status not in ("DELETE_IN_PROGRESS", "DELETE_COMPLETE"):
            cf.delete_stack(StackName=arn)
    if j["inventory"] in ("DELETE_COMPLETE", "absent") and j["stop"]:
        j.setdefault("cleared", now)
        projection = min(
            projection,
            j["prior"]
            + 100
            + (max(0, j["cleared"] - j["start"]) + 120) * j["rate"] // 3600,
        )
    for threshold in (5000, 7500, 9000):
        if (
            max(projection, j["prior"] + j["charge"]) >= threshold
            and threshold not in book["alerts"]
        ):
            alert(f"Campaign projection reached USD {threshold // 100}")
            book["alerts"].append(threshold)


def handler(event, context):
    import boto3

    account = context.invoked_function_arn.split(":")[4]
    check(
        account == os.environ["ACCOUNT"] and os.environ["AWS_REGION"] == REGION,
        "wrong account",
    )
    s3 = boto3.client("s3")
    bucket = os.environ["BUCKET"]
    book, etag = load(s3, bucket)
    check(book["campaign"] == os.environ["CAMPAIGN"], "wrong campaign")
    if book["active"]:
        tick(
            boto3.client("cloudformation"),
            book,
            account,
            int(time.time()),
            lambda msg: boto3.client("sns").publish(
                TopicArn=os.environ["TOPIC"], Message=msg
            ),
        )
        save(s3, bucket, book, etag)
