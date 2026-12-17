# SPDX-License-Identifier: AGPL-3.0-or-later
"""Account-wide read-only checks in the dedicated, otherwise empty region."""

from .guard import check


def inventory(session):
    result = {}
    for service, operation, key in (
        ("ec2", "describe_instances", "Reservations"),
        ("ec2", "describe_volumes", "Volumes"),
        ("ec2", "describe_snapshots", "Snapshots"),
        ("ec2", "describe_addresses", "Addresses"),
        ("ec2", "describe_network_interfaces", "NetworkInterfaces"),
        ("ec2", "describe_vpc_endpoints", "VpcEndpoints"),
        ("ec2", "describe_vpcs", "Vpcs"),
        ("rds", "describe_db_instances", "DBInstances"),
        ("rds", "describe_db_snapshots", "DBSnapshots"),
        ("rds", "describe_db_instance_automated_backups", "DBInstanceAutomatedBackups"),
        ("rds", "describe_db_subnet_groups", "DBSubnetGroups"),
        ("logs", "describe_log_groups", "logGroups"),
        ("secretsmanager", "list_secrets", "SecretList"),
    ):
        client = session.client(service)
        options = {"OwnerIds": ["self"]} if key == "Snapshots" else {}
        if key == "SecretList":
            options["IncludePlannedDeletion"] = True
        if client.can_paginate(operation):
            pages = client.get_paginator(operation).paginate(**options)
        else:
            page = getattr(client, operation)(**options)
            check(
                not page.get("NextToken") and not page.get("Marker"),
                "incomplete inventory",
            )
            pages = [page]
        rows = [item for page in pages for item in page[key]]
        if key == "Reservations":
            rows = [
                i
                for row in rows
                for i in row["Instances"]
                if i["State"]["Name"] != "terminated"
            ]
        if key == "Vpcs":
            rows = [row for row in rows if not row["IsDefault"]]
        if key == "DBSubnetGroups":
            rows = [row for row in rows if row["DBSubnetGroupName"] != "default"]
        result[key] = len(rows)
    return result


def settle(book, run, counts, actual, now):
    j = book["runs"][run]
    check(
        book["active"] == run
        and j["stop"]
        and now > j["deadline"]
        and j["inventory"] in ("absent", "DELETE_COMPLETE")
        and counts
        and not any(counts.values()),
        "cleanup pending",
    )
    check(type(actual) is int and actual >= 0, "missing cost")
    j["actual"] = actual
    j["charge"] = max(actual, j["charge"])
    j["settled"] = now
    book["active"] = None
