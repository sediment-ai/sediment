# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build the private handoff from the control plane, never from a DSN."""

import time
from .guard import REGION, check


def manifest(session, plan, job):
    cf = session.client("cloudformation")
    arn = job["stack"]
    check(
        arn and job["inventory"] == "CREATE_COMPLETE" and not job["stop"],
        "stack unavailable",
    )
    rows = cf.describe_stack_resources(StackName=arn)["StackResources"]
    ids = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in rows
        if r["StackId"] == arn
    }
    run = plan["Run"]
    check(ids["Database"] == "sed543-" + run, "unexpected database")
    db = session.client("rds").describe_db_instances(
        DBInstanceIdentifier=ids["Database"]
    )["DBInstances"][0]
    tags = {t["Key"]: t["Value"] for t in db["TagList"]}
    check(
        db["DBSubnetGroup"]["VpcId"] == ids["Network"]
        and not db["PubliclyAccessible"]
        and db["StorageEncrypted"]
        and db["Engine"] == "postgres"
        and db["EngineVersion"].startswith("17.")
        and db["DBParameterGroups"][0]["DBParameterGroupName"] == "default.postgres17"
        and tags.get("Campaign") == plan["campaign"]
        and tags.get("Run") == run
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
        generator="10.78.1.11",
        api="10.78.1.10",
        host=db["Endpoint"]["Address"],
    )

    return result, ids, db["MasterUserSecret"]["SecretArn"]


def drive(session, plan, job, config, evidence):
    import json
    import secrets
    import subprocess
    from .report import public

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

    shared = dict(
        manifest=m, token=secrets.token_hex(32), runtime=secrets.token_hex(32)
    )
    admin = json.loads(
        session.client("secretsmanager").get_secret_value(SecretId=secret)[
            "SecretString"
        ]
    )["password"]
    python = "/opt/sediment/.venv/bin/python"
    subprocess.run(
        ssh(
            "Generator",
            f"cd /opt/sediment && sudo -n {python} -m sim.enterprise.aws.host generator",
        ),
        input=json.dumps(dict(shared, admin=admin)).encode(),
        check=True,
        timeout=150,
    )
    process = subprocess.Popen(
        ssh("API", f"cd /opt/sediment && exec {python} -m sim.enterprise.aws.host api"),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        process.stdin.write(json.dumps(shared).encode())
        process.stdin.close()
        workers, size, overflow = m["pools"]
        workloads = {
            "smoke": "--rate 20 --duration 10 --disk-gib 4 --memory-gib 2",
            "sustained": "--rate 87 --duration 900 --disk-gib 48 --memory-gib 4",
            "double": "--rate 174 --duration 300 --disk-gib 32 --memory-gib 4",
            "retention": "--weeks 24 --weekly 100 --turns 100 --rate 5 --duration 30 --disk-gib 450 --memory-gib 5",
        }
        args = workloads[plan["workload"]]
        command = f"""set -eu
cd /opt/sediment
umask 077
ssh -F /run/sed543/ssh_config -o ExitOnForwardFailure=yes -fNT -L 127.0.0.1:18080:127.0.0.1:18080 api
curl -fsS --retry 20 --retry-connrefused --retry-delay 2 http://127.0.0.1:18080/health >/dev/null
{python} -m sim.enterprise --private-generator --mode mixed --workers {workers} --pool-size {size} --overflow {overflow} --writers 8 --setup 600 {args} --execute --output /run/sed543/result/raw.json 2>/run/sed543/result/private.log || test -s /run/sed543/result/raw.json
cat /run/sed543/result/raw.json"""
        raw = subprocess.check_output(
            ssh("Generator", command),
            timeout=max(1, job["deadline"] - time.time() - 120),
        )
        record = public(json.loads(raw))
        with evidence.open("x") as file:
            print(json.dumps(record, allow_nan=False, sort_keys=True), file=file)
        check(record.get("status") == "PASS", "failed qualification")
    finally:
        process.terminate()
        process.wait(timeout=10)
