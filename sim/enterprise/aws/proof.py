# SPDX-License-Identifier: AGPL-3.0-or-later
"""Corroborate a scheduled delete against the account audit trail."""

import json
from datetime import datetime
from .guard import check, REGION
from .rescue import clean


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
