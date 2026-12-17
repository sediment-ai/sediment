# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sim.enterprise.aws.audit import settle
from sim.enterprise.aws.bootstrap import render
from sim.enterprise.aws.control import TEMPLATE, gate, validate
from sim.enterprise.aws.guard import RATES, REGION, reserve, save, tick
from sim.enterprise.aws.report import public
from sim.enterprise.remote import target
from sim.reliability.cluster import InvariantError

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
        image="fixture",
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
        seconds=3600,
        prices=dict(as_of=NOW, region=REGION, rates=RATES.copy(), reviewed=True),
        Profile="smoke",
        pools=[2, 3, 2],
        drill=True,
        Scratch=32,
        Image="fixture",
        digest=digest,
        PrimaryZone="eu-west-2a",
        SecondaryZone="eu-west-2b",
        target="disposable",
        approval="launch-" + RUN,
        approved_until=NOW + 300,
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
        Tags=[
            dict(Key=k, Value=v)
            for k, v in dict(
                Campaign="foreign", Run=RUN, Expiry=str(job["deadline"])
            ).items()
        ],
    )
    cf.describe_stacks.return_value = {"Stacks": [stack]}
    now = job["deadline"] + 1
    with pytest.raises(ValueError):
        tick(cf, book, ACCOUNT, now, print)
    cf.delete_stack.assert_not_called()
    stack["Tags"][0]["Value"] = CAMPAIGN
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
    settle(book, RUN, {"volumes": 0}, 500, now)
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
