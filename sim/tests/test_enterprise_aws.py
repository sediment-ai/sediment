# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sim.enterprise.aws.audit import INVENTORY, settle
from sim.enterprise.aws.bootstrap import render
from sim.enterprise.aws.control import TEMPLATE, gate, validate
from sim.enterprise.aws.guard import RATES, REGION, reserve, save, tick
from sim.enterprise.aws.report import public
from sim.enterprise.remote import target
from sim.reliability.cluster import InvariantError

CLEAN = dict.fromkeys((op[2] for op in INVENTORY), 0)
NOW = 1797465600
ACCOUNT = "0" * 12
RUN = "a" * 16
CAMPAIGN = "b" * 16


@pytest.fixture
def scenario():
    digest = hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
    book = dict(
        account=ACCOUNT,
        campaign=CAMPAIGN,
        image="ami-" + "1" * 17,
        digest=digest,
        active=None,
        overhead=100,
        runs={},
        alerts=[],
    )
    plan = dict(
        account=ACCOUNT,
        region=REGION,
        campaign=CAMPAIGN,
        Run=RUN,
        phase="smoke",
        seconds=2700,
        prices=dict(
            as_of=NOW,
            region=REGION,
            rates=RATES.copy(),
            sources=dict.fromkeys(RATES, "fixture"),
            reviewed=True,
        ),
        Profile="smoke",
        pools=[2, 3, 2],
        drill=True,
        Scratch=32,
        Image="ami-" + "1" * 17,
        digest=digest,
        PrimaryZone="eu-west-2a",
        SecondaryZone="eu-west-2b",
        target="disposable",
        approval="launch-" + RUN,
        approved_until=NOW + 300,
        revision="a" * 40,
    )
    validate(plan, book, ACCOUNT, NOW)
    return book, plan


@pytest.mark.parametrize(
    "key,value",
    [
        ("region", "us-east-1"),
        ("account", "1" * 12),
        ("target", "shared"),
        ("approved_until", NOW),
        ("approval", ""),
        ("Scratch", 1024),
        ("Image", "unapproved"),
        ("digest", "changed"),
    ],
)
def test_target(scenario, key, value):
    book, plan = scenario
    with pytest.raises(ValueError):
        validate(plan | {key: value}, book, ACCOUNT, NOW)


@pytest.mark.parametrize(
    "case", ["stale", "missing", "spent", "clock", "parallel", "negative"]
)
def test_budget(scenario, case):
    book, plan = scenario
    if case == "stale":
        plan["prices"]["as_of"] -= 8 * 86400
    if case == "missing":
        del plan["prices"]["rates"]["restore"]
    if case == "spent":
        book["overhead"] = 8600
    if case == "negative":
        book["overhead"] = -100
    if case == "clock":
        plan["seconds"] = 43201
    if case == "parallel":
        reserve(book, plan, NOW)
    with pytest.raises(ValueError):
        reserve(book, plan | {"Run": "c" * 16}, NOW)


def test_conditional_write(scenario):
    book, plan = scenario
    s3 = Mock()
    s3.put_object.side_effect = [None, RuntimeError("precondition")]
    reserve(book, plan, NOW)
    save(s3, "bucket", book, "v1")
    with pytest.raises(RuntimeError):
        save(s3, "bucket", book, "v1")
    assert all(c.kwargs["IfMatch"] == "v1" for c in s3.put_object.call_args_list)


def test_heartbeat(scenario):
    book, plan = scenario
    job = reserve(book, plan, NOW)
    with pytest.raises(ValueError):
        gate(job, NOW)
    job.update(inventory="absent", heartbeat=NOW)
    gate(job, NOW)
    with pytest.raises(ValueError):
        gate(job, NOW + 100)
    with pytest.raises(ValueError):
        gate(job, job["deadline"])


@pytest.mark.parametrize(
    "status", ["CREATE_IN_PROGRESS", "DELETE_FAILED", "CREATE_COMPLETE"]
)
def test_retry_foreign_and_settlement(scenario, status):
    book, plan = scenario
    job = reserve(book, plan, NOW)
    cf = Mock()
    arn = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/sed543-{RUN}/fixture"
    stack = dict(
        StackId=arn,
        StackStatus=status,
        RoleARN=f"arn:aws:iam::{ACCOUNT}:role/sed543-stack",
        Tags=[
            dict(Key=k, Value=v)
            for k, v in dict(
                Campaign="foreign",
                Ownership=job["ownership"],
                Run=RUN,
                Expiry=str(job["deadline"]),
            ).items()
        ],
    )
    cf.describe_stacks.return_value = {"Stacks": [stack]}
    now = job["deadline"] + 1
    with pytest.raises(ValueError):
        tick(cf, book, ACCOUNT, now, print)
    cf.delete_stack.assert_not_called()
    stack["Tags"][0]["Value"] = CAMPAIGN
    stack["Tags"][1]["Value"] = "copied-tags"
    with pytest.raises(ValueError):
        tick(cf, book, ACCOUNT, now, print)
    cf.delete_stack.assert_not_called()
    stack["Tags"][1]["Value"] = job["ownership"]
    cf.delete_stack.side_effect = [RuntimeError("busy"), None]
    with pytest.raises(RuntimeError):
        tick(cf, book, ACCOUNT, now, print)
    tick(cf, book, ACCOUNT, now, print)
    stack["StackStatus"] = "DELETE_COMPLETE"
    tick(cf, book, ACCOUNT, now, print)
    assert cf.delete_stack.call_count == 2
    cf.delete_stack.assert_called_with(StackName=arn)
    with pytest.raises(ValueError):
        settle(book, RUN, {"volumes": 1}, 500, now)
    settle(book, RUN, CLEAN, 500, now)
    assert not book["active"] and job["charge"] == 500


def test_private_generator():
    a = SimpleNamespace(
        mode="mixed",
        duration=30,
        setup=120,
        interrupt=False,
        kill_worker=False,
        recovery=False,
        workers=2,
        pool_size=3,
        overflow=2,
    )
    m = dict(
        account=ACCOUNT,
        campaign=CAMPAIGN,
        run=RUN,
        owner=[ACCOUNT, CAMPAIGN, RUN],
        region=REGION,
        target="disposable",
        host=f"sed543-{RUN}.fixture.eu-west-2.rds.amazonaws.com",
        start=NOW,
        deadline=NOW + 3600,
        api="10.78.1.10",
        generator="10.78.1.11",
        pools=[2, 3, 2],
    )
    target(a, m, NOW)
    for patch in (dict(host="postgres://shared"), dict(owner=[]), dict(deadline=NOW)):
        with pytest.raises(InvariantError):
            target(a, m | patch, NOW)
    a.recovery = True
    with pytest.raises(InvariantError):
        target(a, m, NOW)


def test_templates():
    resources = json.loads(TEMPLATE.read_text())["Resources"]
    assert len(resources) == 11
    db = resources["Database"]
    assert (
        db["DeletionPolicy"] == "Delete" and not db["Properties"]["PubliclyAccessible"]
    )
    assert db["Properties"]["DBParameterGroupName"] == "default.postgres17"
    for host in ("API", "Generator"):
        assert resources[host]["Properties"]["BlockDeviceMappings"][0]["Ebs"][
            "Encrypted"
        ]
    guard = render()["Resources"]
    assert guard["Clock"]["Properties"]["ScheduleExpression"] == "rate(1 minute)"
    assert "def handler" in guard["Watch"]["Properties"]["Code"]["ZipFile"]


def test_filter():
    assert "secret" not in json.dumps(
        public(
            dict(
                sha256="secret",
                account="secret",
                workers={"secret": {"cpu_s": "secret"}},
                manifest={"token": "secret"},
            )
        )
    )


def test_missing_stack_budget_and_alerts(scenario):
    book, plan = scenario
    job = reserve(book, plan, NOW)

    class Missing(Exception):
        response = {
            "Error": {"Code": "ValidationError", "Message": "Stack does not exist"}
        }

    cf = Mock()
    cf.exceptions.ClientError = Missing
    cf.describe_stacks.side_effect = Missing
    alerts = []
    tick(cf, book, ACCOUNT, NOW + 60, alerts.append)
    gate(job, NOW + 61)
    job["prior"] = 8999
    tick(cf, book, ACCOUNT, NOW + 120, alerts.append)
    assert job["stop"] and len(alerts) == 3
    tick(cf, book, ACCOUNT, NOW + 180, alerts.append)
    assert len(alerts) == 3
    cf.delete_stack.assert_not_called()


def test_drill_required(scenario):
    book, plan = scenario
    with pytest.raises(ValueError):
        validate(plan | {"drill": False}, book, ACCOUNT, NOW)


def test_remote_never_starts_local_cluster(monkeypatch, tmp_path):
    from sim.enterprise import __main__ as main
    from sim.enterprise import remote
    from contextlib import nullcontext

    for name in ("private_cluster", "server", "transport"):
        monkeypatch.setattr(
            main, name, lambda *args, **kwargs: pytest.fail("local control")
        )
    monkeypatch.setattr(main, "workspace", lambda: nullcontext(tmp_path))
    monkeypatch.setattr(main, "preflight", lambda *args: None)
    monkeypatch.setattr(remote, "CONFIG", tmp_path)
    with pytest.raises(FileNotFoundError):
        main.run(SimpleNamespace(), {}, remote=True)


def test_review_is_independent_and_exact(scenario):
    from io import BytesIO
    from sim.enterprise.aws.control import approved

    _, plan = scenario
    s3 = Mock()
    s3.get_object.side_effect = lambda **kwargs: dict(
        Body=BytesIO(json.dumps(plan).encode())
    )
    approved(s3, "bucket", plan, "launch")
    assert s3.get_object.call_args.kwargs == dict(
        Bucket="bucket",
        ExpectedBucketOwner=ACCOUNT,
        Key=f"sed543/approvals/{CAMPAIGN}/{RUN}/launch.json",
    )
    for edit in (
        dict(seconds=3599),
        dict(drill=1),
        dict(prices={}),
        dict(revision="0" * 40),
    ):
        with pytest.raises(ValueError, match="reviewed plan"):
            approved(s3, "bucket", plan | edit, "launch")


def test_abort_retries_fresh_heartbeat(monkeypatch, scenario):
    from copy import deepcopy
    from sim.enterprise.aws import control

    book, plan = scenario
    reserve(book, plan, NOW)
    concurrent = deepcopy(book)
    concurrent["runs"][RUN]["heartbeat"] = NOW + 1

    class Conflict(Exception):
        response = {"Error": {"Code": "PreconditionFailed"}}

    s3 = Mock()
    s3.exceptions.ClientError = Conflict
    s3.put_object.side_effect = [Conflict(), None]
    monkeypatch.setattr(
        control, "load", Mock(side_effect=[(book, "old"), (concurrent, "fresh")])
    )
    cleanup = Mock()
    monkeypatch.setattr(control, "tick", cleanup)
    control.abort(s3, "bucket", Mock(), ACCOUNT, CAMPAIGN, RUN)
    assert s3.put_object.call_args.kwargs["IfMatch"] == "fresh"
    job = json.loads(s3.put_object.call_args.kwargs["Body"])["runs"][RUN]
    assert job["stop"] and job["heartbeat"] == NOW + 1
    cleanup.assert_called_once()


def test_overhead_and_prices_cover_whole_run(scenario):
    book, plan = scenario
    with pytest.raises(ValueError, match="budget"):
        reserve(book | {"overhead": 561}, plan, NOW)
    plan["prices"]["as_of"] = NOW - 7 * 86400 + 1
    with pytest.raises(ValueError, match="expire"):
        reserve(book, plan, NOW)


def test_deleted_stack_requires_positive_evidence(scenario):
    book, plan = scenario
    j = reserve(book, plan, NOW)
    j.update(stop=True, stack="pinned", inventory="absent", cleared=NOW)
    with pytest.raises(ValueError):
        settle(book, RUN, CLEAN, 0, NOW + 3601)
    j.update(inventory="DELETE_COMPLETE", cleared=NOW + 7201)
    settle(book, RUN, CLEAN, 0, NOW + 7300)
    assert j["charge"] == 1120
    j["charge"] = 0
    with pytest.raises(ValueError, match="reduced"):
        reserve(book, plan | {"Run": "f" * 16}, NOW + 7300)


def test_worker_logs_exclude_warmup():
    from sim.enterprise.remote import measured_logs

    baseline = dict(processes={"1": {}}, offsets={"1": 7})
    final = dict(processes={"1": {}}, logs={"1": "42\nack\n20\nack\n"})
    assert measured_logs(baseline, final) == {"1": "20\nack\n"}
    for change in (dict(processes={"2": {}}), dict(logs={"1": "ack\n"})):
        with pytest.raises(InvariantError):
            measured_logs(baseline, final | change)


@pytest.mark.parametrize(
    "change",
    [
        {"revision": "b" * 40},
        {"environment": "local"},
        {"sha256": "bad"},
        {"manifest": {}},
        {"verified": 1},
    ],
)
def test_stale_or_incomplete_pass_rejected(scenario, change):
    from sim.enterprise.aws.hosts import accept

    _, plan = scenario
    report = dict(
        revision=plan["revision"],
        environment="private-rds",
        version=2,
        sha256="e" * 64,
        status="PASS",
        manifest=dict(
            workers=2,
            pool_size=3,
            overflow=2,
            disk_gib=4,
            memory_gib=2,
            rate=20,
            duration=10,
            mode="mixed",
            seed=539,
            writers=8,
            weeks=0,
            weekly=100,
            turns=50,
            retry=0,
            interrupt=False,
            recovery=False,
            kill_worker=False,
        ),
    )
    with pytest.raises((ValueError, KeyError)):
        accept(report | change, plan | {"workload": "smoke"})


def test_matrix_has_eight_sustained_trials_and_blocks_day(scenario):
    from sim.enterprise.aws.control import preflight
    from sim.enterprise.aws.matrix import forecast

    book, plan = scenario
    report = forecast(plan["prices"], NOW, 100)
    mixed = [s for s in report["slots"] if s["name"] == "mixed"]
    assert len({(s["workers"], s["hz"], s["repeat"]) for s in mixed}) == 8
    assert sum(s["cents"] for s in mixed) == 6240
    assert report["required"] == 20780 and report["cleanup"] == 1000
    assert report["totals"]["day"] == 3500 and not report["full_matrix_allowed"]
    with pytest.raises(ValueError, match="day blocked"):
        reserve(book, plan | dict(phase="day", seconds=28800), NOW)
    plan.update(
        overhead=100,
        prior=0,
        scope="drill-only",
        provider_review=True,
        image_review=True,
    )
    preflight(plan, NOW)
    with pytest.raises(ValueError, match="infeasible"):
        preflight(plan | dict(scope="full"), NOW)
    plan["prices"]["sources"].pop("logs")
    with pytest.raises(ValueError, match="quotes"):
        preflight(plan, NOW)


def test_inline_watchers_load_without_local_modules(tmp_path):
    import runpy

    resources = render()["Resources"]
    for name in ("Recovery", "Watch"):
        props = resources[name]["Properties"]
        path = tmp_path / f"{name}.py"
        path.write_text(props["Code"]["ZipFile"])
        namespace = runpy.run_path(str(path))
        assert callable(namespace[props["Handler"].split(".")[1]])
    assert "s3:" not in json.dumps(resources["RecoveryRole"])
    assert resources["Timer"]["Type"] == "AWS::Scheduler::Schedule"


@pytest.fixture
def recovery(scenario, monkeypatch):
    from copy import deepcopy
    from sim.enterprise.aws import rescue
    from datetime import datetime, UTC

    book, plan = scenario
    job = reserve(book, plan, NOW)
    job["drill"] = True
    arn = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/sed543-{RUN}/xyz"
    actor = f"arn:aws:iam::{ACCOUNT}:role/primary"
    job.update(inventory="CREATE_COMPLETE", stack=arn)
    lease = dict(
        id="lease-" + RUN,
        account=ACCOUNT,
        campaign=CAMPAIGN,
        ownership=job["ownership"],
        start=NOW,
        deadline=job["deadline"],
    )
    rows = {lease["id"]: lease}
    table = Mock()
    table.get_item.side_effect = lambda Key, **kwargs: {
        "Item": deepcopy(rows.get(Key["id"], {}))
    }
    table.put_item.side_effect = lambda Item, **kwargs: rows.update(
        {Item["id"]: deepcopy(Item)}
    )
    table.scan.side_effect = lambda **kwargs: dict(Items=list(rows.values()))
    session = Mock()
    cf = session.client.return_value
    tags = dict(
        Campaign=CAMPAIGN,
        Run=RUN,
        Ownership=job["ownership"],
        Expiry=str(job["deadline"]),
    )
    stack = dict(
        StackId=arn,
        StackStatus="CREATE_COMPLETE",
        RoleARN=f"arn:aws:iam::{ACCOUNT}:role/sed543-stack",
        Tags=[dict(Key=k, Value=v) for k, v in tags.items()],
    )
    cf.describe_stacks.return_value = {"Stacks": [stack]}
    cf.delete_stack.return_value = dict(
        ResponseMetadata=dict(HTTPStatusCode=200, RequestId="request")
    )
    clock = job["deadline"] - 60
    event = dict(
        eventSource="cloudformation.amazonaws.com",
        eventName="DeleteStack",
        awsRegion=REGION,
        recipientAccountId=ACCOUNT,
        requestID="request",
        requestParameters=dict(stackName=arn),
        eventTime=datetime.fromtimestamp(clock, UTC).isoformat(),
        userIdentity=dict(sessionContext=dict(sessionIssuer=dict(arn=actor))),
    )
    plan.update(independent_review="request", client_loss_verified=True)
    counts = CLEAN.copy()
    monkeypatch.setattr(rescue, "inventory", lambda session: counts.copy())

    def secondary(now, notify=print):
        rescue.reconcile(session, table, lease, now, notify, ACCOUNT, CAMPAIGN)
        return rows["audit-" + RUN]

    return SimpleNamespace(**locals())


def test_original_false_positive_no_deletion(recovery):
    from sim.enterprise.aws.proof import drill_proof

    r = recovery
    r.stack["StackStatus"] = "DELETE_COMPLETE"
    tick(r.cf, r.book, ACCOUNT, r.clock, print, actor=r.actor)
    r.cf.delete_stack.assert_not_called()
    assert not r.job.get("receipt") and not r.job.get("expired")
    with pytest.raises(ValueError):
        drill_proof(r.job, r.secondary(r.clock), {}, r.cf, r.plan, r.actor)


@pytest.mark.parametrize(
    "case",
    [
        "positive",
        "manual",
        "one_scan",
        "too_close",
        "wrong_actor",
        "duplicate",
        "missing",
        "fallback",
        "unsigned",
        "wrong_request",
        "wrong_time",
    ],
)
def test_drill_proof(recovery, case):
    from sim.enterprise.aws.proof import drill_proof

    r = recovery
    tick(
        r.cf,
        r.book,
        ACCOUNT,
        r.clock,
        print,
        actor=None if case == "manual" else r.actor,
    )
    r.cf.delete_stack.assert_called_once_with(StackName=r.arn)
    r.stack["StackStatus"] = "DELETE_COMPLETE"
    tick(r.cf, r.book, ACCOUNT, r.clock + 60, print, actor=r.actor)
    pulse = dict(
        stack=r.arn,
        ownership=r.job["ownership"],
        receipt=r.job.get("receipt"),
        at=r.clock,
        stop=True,
    )
    r.rows["pulse-" + RUN] = pulse
    audit = r.secondary(r.clock + 60)
    if case != "one_scan":
        audit = r.secondary(r.clock + 120)
    if case == "too_close":
        audit["scans"][1]["at"] -= 1
    if case == "fallback":
        audit["fallback"] = {"request": "different"}
    if case == "unsigned":
        r.plan["client_loss_verified"] = False
    if case == "wrong_actor":
        r.event["userIdentity"]["sessionContext"]["sessionIssuer"]["arn"] = "manual"
    if case == "wrong_request":
        r.event["requestID"] = "different"
    if case == "wrong_time":
        r.event["eventTime"] = "2020-01-01T00:00:00Z"
    n = {"duplicate": 2, "missing": 0}.get(case, 1)
    r.cf.get_paginator.return_value.paginate.return_value = [
        dict(Events=[dict(CloudTrailEvent=json.dumps(r.event))] * n)
    ]
    args = (r.job, audit, pulse, r.cf, r.plan, r.actor)
    if case == "positive":
        drill_proof(*args)
    else:
        with pytest.raises(ValueError):
            drill_proof(*args)


def test_secondary_survives_primary_loss_retries_and_orphans(recovery):
    from sim.enterprise.aws.rescue import require_clear

    r = recovery
    r.stack["StackStatus"] = "CREATE_IN_PROGRESS"
    r.secondary(NOW + 10)
    r.cf.delete_stack.assert_not_called()
    r.cf.delete_stack.side_effect = [
        PermissionError(),
        dict(ResponseMetadata=dict(RequestId="second")),
    ]
    with pytest.raises(PermissionError):
        r.secondary(NOW + 151)
    with pytest.raises(OSError):
        r.secondary(NOW + 211, Mock(side_effect=OSError("alert delivery")))
    assert r.rows["audit-" + RUN]["fallback"]["request"] == "second"
    assert r.cf.delete_stack.call_count == 2
    r.stack["StackStatus"] = "DELETE_COMPLETE"
    r.counts["Volumes"] = 1
    assert r.secondary(NOW + 271)["leftovers"]["Volumes"] == 1
    with pytest.raises(ValueError):
        require_clear(r.table, r.book)
    r.counts["Volumes"] = 0
    r.secondary(NOW + 331)
    with pytest.raises(ValueError):
        require_clear(r.table, r.book)
    r.secondary(NOW + 391)
    require_clear(r.table, r.book)
    assert all(c.args[0] == "cloudformation" for c in r.session.client.call_args_list)


def test_secondary_rejects_replacement(recovery):
    r = recovery
    r.secondary(NOW + 10)
    r.stack["StackId"] += "replacement"
    with pytest.raises(ValueError, match="foreign"):
        r.secondary(NOW + 200)
    r.cf.delete_stack.assert_not_called()


@pytest.mark.parametrize("before_lease", [True, False])
def test_mock_launch_client_loss_settle_and_retire(recovery, monkeypatch, before_lease):
    import sys
    from io import BytesIO
    from sim.enterprise.aws import control, guard

    r = recovery
    r.rows.clear()
    r.book.update(active=None, runs={})
    watch = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/watch-{CAMPAIGN}/fixture"
    r.plan.update(
        watch=watch,
        scope="drill-only",
        prior=0,
        overhead=100,
        provider_review=True,
        image_review=True,
    )
    approval = r.plan.copy()
    cf = r.cf
    session = r.session
    session.resource.return_value.Table.return_value = r.table
    sdk = Mock(
        Session=Mock(return_value=session),
        client=session.client,
        resource=session.resource,
    )
    monkeypatch.setitem(sys.modules, "boto3", sdk)
    monkeypatch.setattr(control, "inventory", lambda session: r.counts)
    monkeypatch.setattr(
        control,
        "time",
        SimpleNamespace(time=lambda: clock[0], sleep=lambda seconds: sleep(seconds)),
    )
    monkeypatch.setattr(guard, "time", control.time)
    for key, value in dict(
        ACCOUNT=ACCOUNT,
        ACTOR=r.actor,
        AWS_REGION=REGION,
        CAMPAIGN=CAMPAIGN,
        BUCKET="sed543-" + ACCOUNT,
        TABLE="t",
        TOPIC="fixture",
    ).items():
        monkeypatch.setenv(key, value)
    cf.get_caller_identity.return_value = dict(
        Account=ACCOUNT,
        Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/sed543-controller/runner",
    )
    cf.get_bucket_versioning.return_value = {"Status": "Enabled"}
    cf.describe_stack_resource.return_value = dict(
        StackResourceDetail=dict(PhysicalResourceId="primary")
    )
    from sim.enterprise.aws.iam import policies

    roles = policies(approval)
    cf.get_role_policy.side_effect = lambda RoleName, PolicyName: {
        "PolicyDocument": roles[
            {
                "sed543-controller": "controller",
                "sed543-stack": "service",
                "sed543-rescue-stack": "rescue",
            }[RoleName]
        ]
    }
    cf.get_object.side_effect = lambda Key, **kwargs: dict(
        ETag="version",
        Body=BytesIO(
            hashlib.sha256(json.dumps(approval, sort_keys=True).encode())
            .hexdigest()
            .encode()
            if "/requests/" in Key
            else json.dumps(r.book if Key == guard.KEY else approval).encode()
        ),
    )
    cf.put_object.side_effect = lambda Body, **kwargs: r.book.update(json.loads(Body))
    clock = [NOW]

    class Missing(Exception):
        response = {
            "Error": {"Code": "ValidationError", "Message": "Stack does not exist"}
        }

    cf.exceptions.ClientError = Missing

    def describe(StackName):
        if StackName == watch:
            params = dict(
                Account=ACCOUNT,
                Campaign=CAMPAIGN,
                Reviewer=f"arn:aws:iam::{ACCOUNT}:role/reviewer",
            )
            return dict(
                Stacks=[
                    dict(
                        StackId=watch,
                        StackStatus="CREATE_COMPLETE",
                        Parameters=[
                            dict(ParameterKey=k, ParameterValue=v)
                            for k, v in params.items()
                        ],
                    )
                ]
            )
        if not cf.create_stack.called:
            raise Missing
        return {"Stacks": [r.stack]}

    cf.describe_stacks.side_effect = describe

    def create(Tags, **kwargs):
        r.stack["Tags"] = Tags
        return dict(StackId=r.arn)

    cf.create_stack.side_effect = create

    def schedule(now):
        clock[0] = now
        guard.handler(
            dict(source="aws.events", account=ACCOUNT, region=REGION),
            SimpleNamespace(
                invoked_function_arn=f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:primary"
            ),
        )
        if "lease-" + RUN not in r.rows:
            return
        r.lease.update(r.rows["lease-" + RUN])
        r.secondary(now)

    class LostClient(Exception):
        pass

    def sleep(seconds):
        if seconds > 100:
            raise LostClient
        schedule(clock[0] + seconds)

    # Simulate process death, including losing the client's finally block.
    monkeypatch.setattr(control, "abort", Mock())
    if before_lease:
        write = r.table.put_item.side_effect
        r.table.put_item.side_effect = LostClient()
        with pytest.raises(LostClient):
            control.operate("launch", r.plan, None, None)
        r.table.put_item.side_effect = write
        schedule(NOW + 2701)
        assert r.book["active"] == RUN and "lease-" + RUN not in r.rows
        approval.update(
            lease=control.lease(r.book),
            repair_etag="version",
            approved_until=clock[0] + 300,
        )
        approval.pop("independent_review")
        approval.pop("client_loss_verified")
        cf.put_object.reset_mock()
        control.operate("repair", approval, None, None)
        cf.put_object.assert_not_called()
        cf.create_stack.assert_not_called()
        cf.delete_stack.assert_not_called()
        r.table.put_item.assert_called_with(
            Item=approval["lease"], ConditionExpression="attribute_not_exists(id)"
        )
        with pytest.raises(ValueError, match="conflicting"):
            control.operate("repair", approval, None, None)
        schedule(NOW + 2702)
        approval.update(actual_cents=0)
        with pytest.raises(ValueError, match="inventories"):
            control.operate("settle", approval, None, None)
        schedule(NOW + 2762)
        control.operate("settle", approval, None, None)
        assert not r.book.get("drill_passed") and not r.book["active"]
        assert r.book["runs"][RUN]["charge"] == 440
    else:
        with pytest.raises(LostClient):
            control.operate("launch", r.plan, None, None)
        cf.create_stack.assert_called_once()
        schedule(r.clock)
        cf.delete_stack.assert_called_once_with(StackName=r.arn)
        r.stack["StackStatus"] = "DELETE_COMPLETE"
        schedule(r.clock + 60)
        approval.update(actual_cents=100)
        with pytest.raises(ValueError, match="inventories"):
            control.operate("settle", approval, None, None)
        schedule(r.clock + 120)
        cf.get_paginator.return_value.paginate.return_value = [
            dict(Events=[dict(CloudTrailEvent=json.dumps(r.event))])
        ]
        control.operate("settle", approval, None, None)
        assert r.book["drill_passed"] and not r.book["active"]
        assert len(r.book["runs"][RUN]["audits"]) == 2
    approval.update(retire=watch)
    cf.list_stack_resources.return_value = dict(
        StackResourceSummaries=[
            dict(LogicalResourceId="Watch", ResourceStatus="DELETE_COMPLETE")
        ]
    )
    control.operate("retire", approval, None, None)
    cf.delete_stack.assert_called_with(StackName=watch)
    assert r.book["retired"]


def test_iam_separates_review_launch_and_recovery(scenario):
    from sim.enterprise.aws.iam import policies

    _, plan = scenario
    roles = policies(plan | {"Image": "ami-" + "1" * 17})

    def actions(role):
        return {a for s in roles[role]["Statement"] for a in s["Action"]}

    assert not actions("rescue").intersection(
        {"iam:PassRole", "ec2:RunInstances", "secretsmanager:GetSecretValue"}
    )
    assert "cloudformation:CreateStack" not in actions("reviewer")
    assert "secretsmanager:GetSecretValue" not in actions("launcher")
    assert "s3:PutObject" not in actions("measurement_only")
    assert all(
        "aws:ResourceTag/Run" in s["Condition"]["StringEquals"]
        for s in roles["rescue"]["Statement"]
        if "ec2:TerminateInstances" in s["Action"]
    )


@pytest.mark.parametrize(
    "failure",
    ["ownership", "deadline", "etag", "stale", "live", "inventory", "audit", "started"],
)
def test_repair_never_overrides_evidence(scenario, failure):
    from sim.enterprise.aws.control import lease, repair

    book, plan = scenario
    job = reserve(book, plan, NOW)
    now = job["deadline"] + 160
    job.update(stop=True, inventory="absent", cleared=now)
    plan.update(lease=lease(book), approved_until=now + 300, repair_etag="current")
    pulse = dict(ownership=job["ownership"], at=now, stack=None, stop=True)
    rows = {"pulse-" + RUN: pulse}
    counts = CLEAN.copy()
    if failure == "ownership":
        plan["lease"]["ownership"] = "foreign"
    if failure == "deadline":
        plan["lease"]["deadline"] += 1
    if failure == "etag":
        plan["repair_etag"] = "stale"
    if failure == "stale":
        pulse["at"] -= 121
    if failure == "live":
        job["deadline"] = now + 1
        plan["lease"] = lease(book)
    if failure == "inventory":
        counts["Volumes"] = 1
    if failure == "audit":
        rows["audit-" + RUN] = {"status": "absent"}
    if failure == "started":
        job["stack"] = "existing"
    table = Mock()
    table.get_item.side_effect = lambda Key, **kwargs: dict(
        Item=rows.get(Key["id"], {})
    )
    with pytest.raises(ValueError):
        repair(table, book, "current", plan, counts, now)
    table.put_item.assert_not_called()


def test_reduced_uses_phase_admission_and_failure_charges(scenario):
    from sim.enterprise.aws.matrix import reduced

    book, plan = scenario
    report = reduced(plan["prices"], NOW, 100)
    assert report["totals"] == dict(smoke=980, sustained=1560, retention=1800)
    assert (
        report["required"] == 6120
        and report["failure_allowance"] == 780
        and report["cleanup"] == 1000
    )
    assert [
        (s["workers"], s["hz"], s["duration"])
        for s in report["slots"]
        if s["phase"] == "sustained"
    ] == [(2, 87, 900), (2, 174, 300)]
    assert not report["full_matrix_allowed"] and not report["retry_authorized"]
    with pytest.raises(ValueError, match="budget"):
        reduced(plan["prices"], NOW, 121)
    prices = plan["prices"]
    with pytest.raises(ValueError, match="budget"):
        reduced(prices | dict(rates=prices["rates"] | dict(control=18)), NOW, 100)
    with pytest.raises(ValueError, match="expire"):
        reduced(prices | dict(as_of=NOW - 7 * 86400 + 20000), NOW, 100)
    for index in range(2):
        # A failed first attempt with a zero bill still consumes its slot.
        run = f"{index:016x}"
        job = reserve(book, plan | dict(Run=run, phase="sustained", seconds=3600), NOW)
        job.update(stop=True, inventory="absent", cleared=NOW + 1)
        settle(book, run, CLEAN, 0, NOW + 3601)
        assert job["charge"] == 780 and job["phase"] == "sustained"
    with pytest.raises(ValueError, match="budget"):
        reserve(book, plan | dict(phase="sustained", seconds=3600), NOW + 3602)


def test_launcher_cannot_mutate_or_create(scenario):
    from sim.enterprise.aws.iam import policies
    from sim.enterprise.aws.control import controller_identity
    from datetime import datetime

    _, plan = scenario
    roles = policies(plan)
    (submit,) = roles["launcher"]["Statement"]
    assert submit["Action"] == ["s3:PutObject"]
    assert submit["Resource"].endswith(f"/requests/{CAMPAIGN}/{RUN}")
    assert submit["Condition"]["StringEquals"] == {"s3:if-none-match": "*"}
    assert "sed543-runner-" + CAMPAIGN in json.dumps(roles["controller_trust"])
    for name in ("launcher", "reviewer", "root"):
        with pytest.raises(ValueError):
            controller_identity(
                ACCOUNT, f"arn:aws:sts::{ACCOUNT}:assumed-role/{name}/user"
            )
    grants = [
        r
        for r in roles["controller"]["Statement"]
        if "cloudformation:CreateStack" in r["Action"]
    ]
    assert len(grants) == 2
    for rule in grants:
        op = "DateLessThan" if rule["Effect"] == "Allow" else "DateGreaterThanEquals"
        assert (
            datetime.fromisoformat(rule["Condition"][op]["aws:CurrentTime"]).timestamp()
            == plan["approved_until"]
        )
    protection = render()["Resources"]["Protection"]["Properties"]["PolicyDocument"][
        "Statement"
    ]
    assert any(
        r["Effect"] == "Deny"
        and "sed543-controller" in json.dumps(r)
        and "WatchRole" in json.dumps(r)
        for r in protection
    )


@pytest.mark.parametrize(
    "mutation", ["grant", "request", "provider_review", "image_review"]
)
def test_creation_rejects_unbound_authority(scenario, mutation):
    from io import BytesIO
    from sim.enterprise.aws.iam import policies
    from sim.enterprise.aws.control import creation_grant, submission

    _, plan = scenario
    plan.update(provider_review=True, image_review=True)
    if mutation.endswith("review"):
        plan[mutation] = False
    session = Mock()
    roles = policies(plan)
    if mutation == "grant":
        roles["controller"]["Statement"].pop()
    session.client.return_value.get_role_policy.side_effect = (
        lambda RoleName, PolicyName: {
            "PolicyDocument": roles[
                {
                    "sed543-controller": "controller",
                    "sed543-stack": "service",
                    "sed543-rescue-stack": "rescue",
                }[RoleName]
            ]
        }
    )
    s3 = Mock()
    s3.get_object.return_value = dict(
        Body=BytesIO(b"invalid" if mutation == "request" else submission(plan).encode())
    )
    with pytest.raises(ValueError):
        creation_grant(session, s3, "bucket", plan)


def test_late_create_reopens_clean_audit(recovery):
    from sim.enterprise.aws.rescue import clean

    r = recovery

    class Missing(Exception):
        response = {
            "Error": {"Code": "ValidationError", "Message": "Stack does not exist"}
        }

    r.cf.exceptions.ClientError = Missing
    r.cf.describe_stacks.side_effect = Missing()
    r.secondary(r.clock + 61)
    assert clean(r.secondary(r.clock + 121))
    r.cf.describe_stacks.side_effect = None
    r.stack["StackStatus"] = "CREATE_IN_PROGRESS"
    audit = r.secondary(r.clock + 181)
    assert not clean(audit) and audit["stack"] == r.arn
    r.cf.delete_stack.assert_called_once_with(
        StackName=r.arn, RoleARN=f"arn:aws:iam::{ACCOUNT}:role/sed543-rescue-stack"
    )
    r.stack["StackStatus"] = "DELETE_COMPLETE"
    assert not clean(r.secondary(r.clock + 241))
    assert clean(r.secondary(r.clock + 301))


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "foreign",
        "missing",
        "wrong_token",
        "qualify",
        "other_arn",
        "completed",
    ],
)
def test_partial_creation_requires_reviewed_deleted_arn(recovery, case):
    from datetime import UTC, datetime
    from decimal import Decimal
    from sim.enterprise.aws.proof import reconcile_deleted

    r = recovery
    r.job.update(stack=None, inventory="absent", stop=True, cleared=r.clock)
    r.stack["StackStatus"] = "DELETE_COMPLETE"
    r.secondary(r.clock + 60)
    audit = r.secondary(r.clock + 120)
    for scan in audit["scans"]:
        scan["at"] = Decimal(scan["at"])
    plan = dict(r.plan, reconcile_deleted=r.arn, approved_until=r.clock + 300)
    plan.pop("independent_review")
    events = [
        dict(
            StackId=r.arn,
            PhysicalResourceId=r.arn,
            ResourceType="AWS::CloudFormation::Stack",
            ResourceStatus=status,
            ClientRequestToken=r.job["ownership"],
            EventId=status,
            Timestamp=datetime.fromtimestamp(NOW + seconds, UTC),
        )
        for status, seconds in (("CREATE_IN_PROGRESS", 10), ("DELETE_COMPLETE", 60))
    ]
    if case == "foreign":
        r.stack["Tags"][0]["Value"] = "foreign"
    if case == "missing":
        events.pop()
    if case == "wrong_token":
        events[0]["ClientRequestToken"] = "foreign"
    if case == "qualify":
        plan.update(independent_review=True)
    if case == "other_arn":
        plan["reconcile_deleted"] += "x"
    if case == "completed":
        events.append(dict(events[0], ResourceStatus="CREATE_COMPLETE"))
    r.cf.get_paginator.return_value.paginate.return_value = [dict(StackEvents=events)]
    if case != "success":
        with pytest.raises(ValueError):
            reconcile_deleted(r.cf, r.job, audit, plan, r.clock + 130)
        assert r.job["stack"] is None
        return
    reconcile_deleted(r.cf, r.job, audit, plan, r.clock + 130)
    settle(r.book, RUN, CLEAN, 0, r.clock + 130)
    s3 = Mock()
    save(s3, "bucket", r.book, "etag")
    persisted = json.loads(s3.put_object.call_args.kwargs["Body"])["runs"][RUN]
    assert type(persisted["cleared"]) is int and persisted["cleared"] == r.clock + 60
    assert r.job["reconciled_failure"] and r.job["charge"] >= 440
    assert not r.book.get("drill_passed") and not r.job.get("reviewed")


def test_policy_output_private_and_bounded(scenario, tmp_path, capsys):
    from sim.enterprise.aws.iam import write_private

    _, plan = scenario
    output = tmp_path / "policy.json"
    write_private(dict(plan, password="do-not-print", token="do-not-print"), output)
    assert capsys.readouterr() == ("", "")
    assert "do-not-print" not in output.read_text()
    assert output.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        write_private(plan, output)
    rules = json.loads(output.read_text())["service"]["Statement"]
    assert any("ec2:DescribeAvailabilityZones" in r["Action"] for r in rules)
    runs = [r for r in rules if "ec2:RunInstances" in r["Action"]]
    assert all(r["Resource"] != "*" for r in runs)
    for resource in (
        "network-interface",
        "instance",
        "volume",
        "subnet",
        "security-group",
        "image",
    ):
        assert any(resource + "/" in str(r["Resource"]) for r in runs)
    (volume,) = [r for r in runs if "volume/*" in r["Resource"]]
    assert volume["Condition"]["NumericEquals"]["ec2:VolumeSize"] == [32]
    (instance,) = [r for r in runs if "instance/*" in r["Resource"]]
    assert set(instance["Condition"]["StringEquals"]["ec2:InstanceType"]) == {
        "m7i.large",
        "c7i.large",
    }


def test_git_trust_scoped_to_one_checkout(tmp_path):
    import subprocess
    from sim.enterprise.aws.revision import checked_head

    root = tmp_path / "image"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    assert len(checked_head(root)) == 40
    (root / "extra").touch()
    with pytest.raises(ValueError, match="dirty"):
        checked_head(root)


def test_dynamodb_timestamp_validation():
    from decimal import Decimal
    from sim.enterprise.aws.rescue import timestamp

    assert type(timestamp(Decimal("1797465600.00"))) is int
    for value in (
        True,
        1.5,
        -1,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("1797465600.5"),
        "1",
    ):
        with pytest.raises(ValueError, match="timestamp"):
            timestamp(value)


def test_only_service_can_describe_default_password_key_during_build(scenario):
    from datetime import datetime
    from sim.enterprise.aws.iam import policies

    _, plan = scenario
    db = json.loads(TEMPLATE.read_text())["Resources"]["Database"]["Properties"]
    assert db["ManageMasterUserPassword"] and "MasterUserSecret" not in db
    grants = [
        (name, rule)
        for name, doc in policies(plan).items()
        for rule in doc["Statement"]
        if any(action.startswith("kms:") for action in rule["Action"])
    ]
    ((name, rule),) = grants
    assert name == "service" and rule["Action"] == ["kms:DescribeKey"]
    assert rule["Resource"] == f"arn:aws:kms:{REGION}:{ACCOUNT}:key/*"
    condition = rule["Condition"]
    assert condition["ForAnyValue:StringEquals"] == {
        "kms:ResourceAliases": "alias/aws/secretsmanager"
    }
    assert (
        datetime.fromisoformat(condition["DateLessThan"]["aws:CurrentTime"]).timestamp()
        == plan["approved_until"] + 1800
    )
