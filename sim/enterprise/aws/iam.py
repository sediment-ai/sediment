# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render per-run policy proposals offline. No IAM client or policy attachment."""

import json
import re
import sys
import os
from datetime import UTC, datetime
from pathlib import Path

from .bootstrap import render
from .guard import REGION, check, identity


def policies(plan):
    account, campaign, run = plan["account"], plan["campaign"], plan["Run"]
    identity(account, REGION, campaign, run)
    check(re.fullmatch("ami-[a-f0-9]{17}", plan["Image"]), "image required")
    regional = f"{REGION}:{account}"
    role = f"arn:aws:iam::{account}:role/"
    stack = f"arn:aws:cloudformation:{regional}:stack/sed543-{run}/*"
    watch = f"arn:aws:cloudformation:{regional}:stack/watch-{campaign}/*"
    table = f"arn:aws:dynamodb:{regional}:table/sed543-{campaign}"
    bucket = f"arn:aws:s3:::sed543-{account}"
    journal = bucket + "/sed543/ledger.json"
    approval = bucket + f"/sed543/approvals/{campaign}/{run}/*"
    ec2 = f"arn:aws:ec2:{regional}:"
    rds = f"arn:aws:rds:{regional}:"
    managed_arn = f"arn:aws:secretsmanager:{regional}:secret:rds!*"
    sizes = json.loads(Path(__file__).with_name("workload.json").read_text())[
        "Mappings"
    ]["Sizes"][plan["Profile"]]
    check(
        plan["Scratch"] in (32, 128, 512) and type(plan["approved_until"]) is int,
        "invalid envelope",
    )
    cutoff = datetime.fromtimestamp(plan["approved_until"], UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    expires = {"aws:CurrentTime": cutoff}
    request = bucket + f"/sed543/requests/{campaign}/{run}"
    tags = {"aws:ResourceTag/Campaign": campaign, "aws:ResourceTag/Run": run}
    requested = {k.replace("ResourceTag", "RequestTag"): v for k, v in tags.items()}

    def allow(actions, resource, **conditions):
        rule = dict(Effect="Allow", Action=actions.split(), Resource=resource)
        if conditions:
            rule["Condition"] = conditions
        return rule

    def policy(*rules):
        return dict(Version="2012-10-17", Statement=list(rules))

    statements = render()["Resources"]["RecoveryRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    inventory = next(
        rule for rule in statements if "ec2:DescribeVolumes" in rule["Action"]
    )
    region = {"aws:RequestedRegion": REGION}
    read = allow(
        "ec2:DescribeAvailabilityZones ec2:DescribeVpcEndpointServices ec2:DescribeSubnets ec2:DescribeSecurityGroups ec2:DescribeVpcAttribute ec2:DescribeInstanceAttribute ec2:DescribeImages ec2:DescribeTags rds:ListTagsForResource rds:DescribeDBParameterGroups",
        "*",
        StringEquals=region,
    )
    cleanup = [
        inventory,
        read,
        allow(
            "ec2:TerminateInstances ec2:DeleteVpcEndpoints ec2:DeleteSubnet ec2:DeleteVpc ec2:DeleteSecurityGroup ec2:RevokeSecurityGroupIngress ec2:RevokeSecurityGroupEgress",
            [
                ec2 + k + "/*"
                for k in ("instance", "vpc-endpoint", "subnet", "vpc", "security-group")
            ],
            StringEquals=tags,
        ),
        allow(
            "rds:DeleteDBInstance rds:DeleteDBSubnetGroup",
            [rds + "db:sed543-" + run, rds + "subgrp:sed543-" + run + "-*"],
            StringEquals=tags,
        ),
        allow(
            "secretsmanager:DeleteSecret secretsmanager:DescribeSecret",
            managed_arn,
            StringEquals={"aws:CalledViaLast": "rds.amazonaws.com"},
        ),
    ]
    operator = [
        inventory,
        allow("s3:GetBucketVersioning", bucket),
        allow("s3:GetObject", [journal, approval, request]),
        allow("s3:PutObject", journal, Null={"s3:if-match": "false"}),
        allow("dynamodb:GetItem dynamodb:Scan", table),
        allow(
            "cloudformation:DescribeStacks cloudformation:DescribeStackEvents cloudformation:DescribeStackResource cloudformation:DescribeStackResources",
            [stack, watch],
        ),
    ]
    lease_write = allow(
        "dynamodb:PutItem",
        table,
        **{"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["lease-" + run]}},
    )
    result = dict(
        controller_trust=dict(
            Version="2012-10-17",
            Statement=[
                dict(
                    Effect="Allow",
                    Principal={"AWS": role + "sed543-runner-" + campaign},
                    Action="sts:AssumeRole",
                )
            ],
        ),
        initialize=policy(
            allow("s3:PutObject", journal, StringEquals={"s3:if-none-match": "*"})
        ),
        launcher=policy(
            allow(
                "s3:PutObject",
                request,
                StringEquals={"s3:if-none-match": "*"},
                DateLessThan=expires,
            )
        ),
        trust=dict(
            Version="2012-10-17",
            Statement=[
                dict(
                    Effect="Allow",
                    Principal={"Service": "cloudformation.amazonaws.com"},
                    Action="sts:AssumeRole",
                    Condition={
                        "StringEquals": {"aws:SourceAccount": account},
                        "ArnLike": {"aws:SourceArn": stack},
                    },
                )
            ],
        ),
        rescue=policy(*cleanup),
        service=policy(
            *cleanup,
            allow(
                "iam:PassRole",
                role + f"watch-{campaign}-SessionRole-*",
                StringEquals={"iam:PassedToService": "ec2.amazonaws.com"},
            ),
            allow(
                "ec2:CreateVpc ec2:CreateSubnet ec2:CreateSecurityGroup ec2:CreateVpcEndpoint",
                ec2 + "*",
                StringEquals=region | requested,
            ),
            allow(
                "ec2:CreateTags",
                ec2 + "*",
                StringEquals=region
                | requested
                | {
                    "ec2:CreateAction": [
                        "CreateVpc",
                        "CreateSubnet",
                        "CreateSecurityGroup",
                        "CreateVpcEndpoint",
                        "RunInstances",
                    ]
                },
            ),
            allow("ec2:RunInstances", f"arn:aws:ec2:{REGION}::image/" + plan["Image"]),
            allow(
                "ec2:RunInstances",
                ec2 + "instance/*",
                StringEquals=requested
                | {
                    "ec2:InstanceType": [sizes["API"], sizes["Generator"]],
                    "ec2:MetadataHttpTokens": "required",
                },
            ),
            allow(
                "ec2:RunInstances",
                ec2 + "volume/*",
                StringEquals=requested | {"ec2:VolumeType": "gp3"},
                Bool={"ec2:Encrypted": "true"},
                NumericEquals={"ec2:VolumeSize": sorted({32, plan["Scratch"]})},
            ),
            allow("ec2:RunInstances", ec2 + "network-interface/*", StringEquals=region),
            allow(
                "ec2:CreateSubnet ec2:CreateSecurityGroup ec2:CreateVpcEndpoint",
                [ec2 + k + "/*" for k in ("vpc", "subnet", "security-group")],
                StringEquals=tags,
            ),
            allow(
                "ec2:ModifyVpcAttribute ec2:ModifySubnetAttribute ec2:AuthorizeSecurityGroupIngress ec2:AuthorizeSecurityGroupEgress ec2:RunInstances",
                [ec2 + t + "/*" for t in ("vpc", "subnet", "security-group")],
                StringEquals=tags,
            ),
            allow(
                "rds:CreateDBSubnetGroup rds:AddTagsToResource",
                [rds + "db:sed543-" + run, rds + "subgrp:sed543-" + run + "-*"],
                StringEquals=requested,
            ),
            allow(
                "rds:CreateDBInstance",
                rds + "db:sed543-" + run,
                StringEquals=requested
                | {"rds:DatabaseClass": sizes["DB"], "rds:DatabaseEngine": "postgres"},
                NumericEquals={"rds:StorageSize": plan["Scratch"]},
                Bool={"rds:StorageEncrypted": "true", "rds:MultiAz": "false"},
            ),
            allow(
                "rds:CreateDBInstance",
                [
                    rds + "subgrp:sed543-" + run + "-*",
                    rds + "pg:default.postgres17",
                    rds + "og:default:postgres-17",
                ],
            ),
            allow(
                "kms:DescribeKey",
                f"arn:aws:kms:{regional}:key/*",
                **{
                    "ForAnyValue:StringEquals": {
                        "kms:ResourceAliases": "alias/aws/secretsmanager"
                    }
                },
            ),
            allow(
                "secretsmanager:CreateSecret secretsmanager:TagResource",
                managed_arn,
                StringEquals={"aws:CalledViaLast": "rds.amazonaws.com"},
            ),
        ),
        controller=policy(
            *operator,
            allow("ec2:DescribeAvailabilityZones", "*", StringEquals=region),
            allow(
                "iam:GetRolePolicy",
                [
                    role + k
                    for k in (
                        "sed543-controller",
                        "sed543-stack",
                        "sed543-rescue-stack",
                    )
                ],
            ),
            dict(
                Effect="Deny",
                Action=["cloudformation:CreateStack"],
                Resource=stack,
                Condition={"DateGreaterThanEquals": expires},
            ),
            lease_write,
            allow(
                "cloudformation:CreateStack",
                stack,
                DateLessThan=expires,
                StringEquals=requested
                | {
                    "cloudformation:RoleArn": role + "sed543-stack",
                    "aws:RequestedRegion": REGION,
                },
            ),
            allow(
                "iam:PassRole",
                role + "sed543-stack",
                StringEquals={"iam:PassedToService": "cloudformation.amazonaws.com"},
            ),
            allow("cloudformation:DeleteStack", stack, StringEquals=tags),
            allow("cloudtrail:LookupEvents", "*", StringEquals=region),
        ),
        measurement_only=policy(
            allow("ssm:StartSession", ec2 + "instance/*", StringEquals=tags),
            allow(
                "ssm:StartSession",
                f"arn:aws:ssm:{REGION}::document/AWS-StartSSHSession",
            ),
            allow(
                "secretsmanager:GetSecretValue",
                managed_arn,
                StringEquals={
                    "secretsmanager:ResourceTag/aws:rds:primaryDBInstanceArn": rds
                    + "db:sed543-"
                    + run
                },
            ),
        ),
        reviewer=policy(
            allow("s3:PutObject", approval, StringEquals={"s3:if-none-match": "*"}),
            allow("s3:GetObject", journal),
            allow("dynamodb:GetItem", table),
        ),
        retirement=policy(
            allow(
                "cloudformation:DeleteStack cloudformation:ListStackResources", watch
            ),
        ),
    )

    # The stack can provision for at most its 30-minute build timeout after
    # the last admissible submission. Preserve independent cleanup permissions.
    build_until = datetime.fromtimestamp(plan["approved_until"] + 1800, UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    for rule in result["service"]["Statement"][len(cleanup) :]:
        rule.setdefault("Condition", {})["DateLessThan"] = {
            "aws:CurrentTime": build_until
        }
    return result


def write_private(plan, path):
    data = policies(plan)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as output:
        json.dump(data, output, indent=2)


if __name__ == "__main__":
    check(len(sys.argv) == 2, "supply a new private policy file")
    write_private(json.load(sys.stdin), sys.argv[1])
