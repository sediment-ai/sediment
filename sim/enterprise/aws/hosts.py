# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build the private handoff from the control plane, never from a DSN."""

import re
import json
from pathlib import Path
from .guard import REGION, check


def manifest(session, plan, job):
    check(
        plan.get("drill") is False and not job.get("drill"), "drill has no host access"
    )
    if plan["workload"] in ("day", "qualification"):
        check(
            plan.get("strategy") == "publication"
            and job.get("workload") == plan["workload"]
            and job.get("revision") == plan["revision"]
            and plan["pools"] == [2, 3, 2],
            "missing publication reservation",
        )
    cf = session.client("cloudformation")
    arn = job["stack"]
    check(
        arn and job["inventory"] == "CREATE_COMPLETE" and not job["stop"],
        "stack unavailable",
    )
    template = json.loads(Path(__file__).with_name("workload.json").read_text())
    sizes = template["Mappings"]["Sizes"][plan["Profile"]]
    rows = cf.describe_stack_resources(StackName=arn)["StackResources"]
    ids = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in rows
        if r["StackId"] == arn
    }
    check(
        {
            r["LogicalResourceId"]: r["ResourceType"]
            for r in rows
            if r["StackId"] == arn and r["ResourceStatus"] == "CREATE_COMPLETE"
        }
        == {k: v["Type"] for k, v in template["Resources"].items()},
        "unexpected stack graph",
    )
    run = plan["Run"]

    def owned(tags):
        return all(
            tags.get(k) == v
            for k, v in dict(
                Ownership=job["ownership"],
                Campaign=plan["campaign"],
                Run=run,
                Expiry=str(job["deadline"]),
            ).items()
        )

    check(ids["Database"] == "sed543-" + run, "unexpected database")
    db = session.client("rds").describe_db_instances(
        DBInstanceIdentifier=ids["Database"]
    )["DBInstances"][0]
    tags = {t["Key"]: t["Value"] for t in db["TagList"]}
    check(
        db["DBSubnetGroup"]["VpcId"] == ids["Network"]
        and not db["PubliclyAccessible"]
        and db["StorageEncrypted"]
        and db["StorageType"] == "gp3"
        and db["AvailabilityZone"] == plan["PrimaryZone"]
        and db["Engine"] == "postgres"
        and db["EngineVersion"].startswith("17.")
        and db["DBParameterGroups"][0]["DBParameterGroupName"] == "default.postgres17"
        and owned(tags)
        and db["DBInstanceClass"] == sizes["DB"]
        and db["AllocatedStorage"] == plan["Scratch"]
        and not db["MultiAZ"]
        and db["DBName"] == "sediment"
        and db["DBInstanceStatus"] == "available"
        and db["MasterUserSecret"]["SecretStatus"] == "active"
        and db["MasterUserSecret"]["SecretArn"].startswith(
            f"arn:aws:secretsmanager:{REGION}:{plan['account']}:secret:rds!"
        )
        and re.fullmatch(
            rf"sed543-{run}\.[a-z0-9]+\.eu-west-2\.rds\.amazonaws\.com",
            db["Endpoint"]["Address"],
        )
        and db["Endpoint"]["Port"] == 5432,
        "unexpected database configuration",
    )
    hosts = session.client("ec2").describe_instances(
        InstanceIds=[ids["API"], ids["Generator"]]
    )
    machines = {
        i["InstanceId"]: i
        for reservation in hosts["Reservations"]
        for i in reservation["Instances"]
    }
    for role, address in (("API", "10.78.1.10"), ("Generator", "10.78.1.11")):
        i = machines[ids[role]]
        check(
            i["VpcId"] == ids["Network"]
            and re.fullmatch("i-[0-9a-f]{17}", ids[role])
            and owned({t["Key"]: t["Value"] for t in i["Tags"]})
            and i["InstanceType"] == sizes[role]
            and i["State"]["Name"] == "running"
            and i["SubnetId"] == ids["Primary"]
            and i["MetadataOptions"]["HttpTokens"] == "required"
            and i["ImageId"] == plan["Image"]
            and i["PrivateIpAddress"] == address
            and "PublicIpAddress" not in i,
            "foreign host",
        )
    result = dict(
        region=REGION,
        account=plan["account"],
        campaign=plan["campaign"],
        run=run,
        owner=[plan["account"], plan["campaign"], run],
        target="disposable",
        start=job["start"],
        deadline=job["deadline"],
        pools=plan["pools"],
        cohort=plan["workload"]
        if plan["workload"] in ("day", "qualification")
        else None,
        generator="10.78.1.11",
        api="10.78.1.10",
        host=db["Endpoint"]["Address"],
    )

    return result, ids, db["MasterUserSecret"]["SecretArn"]


WORKLOADS = {
    "smoke": (20, 10, 4, 2),
    "sustained": (87, 900, 48, 4),
    "double": (174, 300, 32, 4),
    "retention": (5, 30, 450, 5),
}


def accept(raw, plan):
    from sim.enterprise import validate

    if plan["workload"] in ("day", "qualification"):
        from sim.enterprise.day import options, proof, COHORTS

        name = plan["workload"]
        expected = vars(options(name))
        schedule = proof(COHORTS[name])
        check(
            plan.get("strategy") == "publication"
            and plan["pools"] == [2, 3, 2]
            and raw["manifest"] == expected
            and all(raw.get(k) == v for k, v in schedule.items())
            and raw["outcomes"]
            == {
                "gateway_stored": schedule["calls"],
                "gateway_duplicate": schedule["planned_attempts"] - schedule["calls"],
            }
            and 0 < raw["verification_s"] <= (10500 if name == "day" else 600)
            and raw["measurement_s"] >= expected["duration"]
            and 0 < raw["wire_bytes"] <= 200 * 1024**3,
            "unexpected cohort",
        )
    else:
        rate, duration, disk, memory = WORKLOADS[plan["workload"]]
        retention = plan["workload"] == "retention"
        workers, pool_size, overflow = plan["pools"]
        expected = dict(
            workers=workers,
            pool_size=pool_size,
            overflow=overflow,
            disk_gib=disk,
            memory_gib=memory,
            rate=rate,
            duration=duration,
            mode="mixed",
            seed=539,
            writers=8,
            read_ms=500,
            export_ms=5000,
            weeks=24 if retention else 0,
            weekly=100,
            turns=100 if retention else 50,
            retry=0,
            interrupt=False,
            recovery=False,
            kill_worker=False,
        )
    check(
        raw.get("revision") == plan["revision"]
        and raw.get("environment") == "private-rds"
        and raw.get("version") == 2
        and re.fullmatch("[a-f0-9]{64}", raw.get("sha256", ""))
        and all(raw["manifest"].get(k) == v for k, v in expected.items()),
        "unexpected benchmark",
    )
    check(
        raw["checkout_peak"] == sum(w["checkout_peak"] for w in raw["workers"].values())
        and all(w["checkout_peak"] > 0 for w in raw["workers"].values())
        and raw["api_peak_sampled"] == raw["api_peak"]
        and raw["sft_control"]["rows"] > 0
        and (raw["manifest"]["weeks"] or raw["sft_control"] == raw["training"]["sft"]),
        "incomplete worker or training evidence",
    )
    check(validate(raw), "unverified result")


def drive(session, plan, job, config, evidence, monitor):
    import secrets
    import subprocess
    from .report import public

    monitor()
    m, ids, secret = manifest(session, plan, job)

    def ssh(role, command):
        return [
            "ssh",
            "-T",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
            "-F",
            str(config),
            ids[role],
            command,
        ]

    for role in ("Generator", "API"):
        revision = subprocess.check_output(
            ssh(
                role,
                "cd /opt/sediment && /opt/sediment/.venv/bin/python -I sim/enterprise/aws/revision.py",
            ),
            timeout=15,
        )
        check(revision.decode().strip() == plan["revision"], "wrong host revision")
    shared = dict(
        manifest=m, token=secrets.token_hex(32), runtime=secrets.token_hex(32)
    )
    monitor()
    admin = json.loads(
        session.client("secretsmanager").get_secret_value(SecretId=secret)[
            "SecretString"
        ]
    )["password"]
    python = "/opt/sediment/.venv/bin/python"
    subprocess.run(
        ssh(
            "Generator",
            f"cd /opt/sediment && sudo -n {python} -I /opt/sediment/sim/enterprise/aws/host.py generator",
        ),
        input=json.dumps(dict(shared, admin=admin)).encode(),
        check=True,
        timeout=150,
    )
    process = subprocess.Popen(
        ssh("API", f"cd /opt/sediment && exec {python} -m sim.enterprise.aws.host api"),
        stdin=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    try:
        process.stdin.write(json.dumps(shared).encode())
        process.stdin.close()
        workers, size, overflow = m["pools"]
        if m["cohort"]:
            runner = f"sim.enterprise.day --cohort {m['cohort']}"
        else:
            rate, duration, disk, memory = WORKLOADS[plan["workload"]]
            args = f"--rate {rate} --duration {duration} --disk-gib {disk} --memory-gib {memory}"
            if plan["workload"] == "retention":
                args += " --weeks 24 --weekly 100 --turns 100"
            runner = f"sim.enterprise --private-generator --mode mixed --workers {workers} --pool-size {size} --overflow {overflow} --writers 8 --setup 600 {args}"
        command = f"""set -eu
cd /opt/sediment
umask 077
test ! -e /run/sed543/result/raw.json
ssh -F /run/sed543/ssh_config -o ExitOnForwardFailure=yes -fNT -L 127.0.0.1:18080:127.0.0.1:18080 api
curl -fsS --retry 20 --retry-connrefused --retry-delay 2 http://127.0.0.1:18080/health >/dev/null
{python} -m {runner} --execute --output /run/sed543/result/raw.json 2>/dev/null || test -s /run/sed543/result/raw.json
cat /run/sed543/result/raw.json"""
        monitor()
        with subprocess.Popen(
            ssh("Generator", command), stdout=subprocess.PIPE
        ) as child:
            try:
                while True:
                    try:
                        raw, _ = child.communicate(timeout=30)
                        check(child.returncode == 0, "generator failed")
                        break
                    except subprocess.TimeoutExpired:
                        monitor()
            finally:
                if child.poll() is None:
                    child.kill()
        monitor()
        result = json.loads(raw)
        record = public(result)
        if record.get("status") == "PASS":
            try:
                accept(result, plan)
            except (
                ValueError,
                RuntimeError,
                KeyError,
                TypeError,
                AssertionError,
                IndexError,
                ArithmeticError,
            ):
                record["status"] = "FAIL"
        with evidence.open("x") as file:
            print(json.dumps(record, allow_nan=False, sort_keys=True), file=file)
        check(record.get("status") == "PASS", "failed qualification")
        return record
    finally:
        process.terminate()
        process.wait(timeout=10)
