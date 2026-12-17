# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render per-run policy proposals offline. No IAM client or policy attachment."""

import json
import re
import sys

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
    secret = f"arn:aws:secretsmanager:{regional}:secret:rds!*"
    tags = {"aws:ResourceTag/Campaign": campaign, "aws:ResourceTag/Run": run}
    requested = {k.replace("ResourceTag", "RequestTag"): v for k, v in tags.items()}

    def allow(actions, resource, **conditions):
        rule = dict(Effect="Allow", Action=actions.split(), Resource=resource)
        if conditions:
            rule["Condition"] = conditions
        return rule

    def policy(*rules):
        return dict(Version="2012-10-17", Statement=rules)

    statements = render()["Resources"]["RecoveryRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    inventory = next(
        rule for rule in statements if "ec2:DescribeVolumes" in rule["Action"]
    )
    region = {"aws:RequestedRegion": REGION}
    read = allow(
        "ec2:DescribeSubnets ec2:DescribeSecurityGroups ec2:DescribeVpcAttribute ec2:DescribeInstanceAttribute ec2:DescribeImages ec2:DescribeTags rds:ListTagsForResource rds:DescribeDBParameterGroups",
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
            secret,
            StringEquals={"aws:CalledViaLast": "rds.amazonaws.com"},
        ),
    ]
    operator = [
        inventory,
        allow("s3:GetBucketVersioning", bucket),
        allow("s3:GetObject", [journal, approval]),
        allow("s3:PutObject", journal, Null={"s3:if-match": "false"}),
        allow("dynamodb:GetItem dynamodb:Scan", table),
        allow(
            "cloudformation:DescribeStacks cloudformation:DescribeStackResource cloudformation:DescribeStackResources",
            [stack, watch],
        ),
    ]
    lease_write = allow(
        "dynamodb:PutItem",
        table,
        **{"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["lease-" + run]}},
    )
    return dict(
        repair=policy(
            inventory,
            lease_write,
            allow("s3:GetBucketVersioning", bucket),
            allow("s3:GetObject", [journal, approval]),
            allow("dynamodb:GetItem", table),
            allow("cloudformation:DescribeStacks", watch),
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
                "ec2:CreateVpc ec2:CreateSubnet ec2:CreateSecurityGroup ec2:CreateVpcEndpoint ec2:CreateTags ec2:RunInstances",
                ec2 + "*",
                StringEquals=region | requested,
            ),
            allow("ec2:RunInstances", f"arn:aws:ec2:{REGION}::image/" + plan["Image"]),
            allow(
                "ec2:ModifyVpcAttribute ec2:ModifySubnetAttribute ec2:AuthorizeSecurityGroupIngress ec2:AuthorizeSecurityGroupEgress ec2:RunInstances",
                [ec2 + t + "/*" for t in ("vpc", "subnet", "security-group")],
                StringEquals=tags,
            ),
            allow(
                "rds:CreateDBInstance rds:CreateDBSubnetGroup rds:AddTagsToResource",
                [rds + "db:sed543-" + run, rds + "subgrp:sed543-" + run + "-*"],
                StringEquals=requested,
            ),
            allow(
                "secretsmanager:CreateSecret secretsmanager:TagResource",
                secret,
                StringEquals={"aws:CalledViaLast": "rds.amazonaws.com"},
            ),
        ),
        launcher=policy(
            *operator,
            lease_write,
            allow(
                "cloudformation:CreateStack",
                stack,
                StringEquals=requested
                | {"cloudformation:RoleArn": role + "sed543-stack"},
            ),
            allow(
                "iam:PassRole",
                role + "sed543-stack",
                StringEquals={"iam:PassedToService": "cloudformation.amazonaws.com"},
            ),
            allow("cloudformation:DeleteStack", stack, StringEquals=tags),
        ),
        measurement_only=policy(
            allow("ssm:StartSession", ec2 + "instance/*", StringEquals=tags),
            allow(
                "ssm:StartSession",
                f"arn:aws:ssm:{REGION}::document/AWS-StartSSHSession",
            ),
            allow(
                "secretsmanager:GetSecretValue",
                secret,
                StringEquals={
                    "secretsmanager:ResourceTag/aws:rds:primaryDBInstanceArn": rds
                    + "db:sed543-"
                    + run
                },
            ),
        ),
        reviewer=policy(
            allow("s3:PutObject", approval, Null={"s3:if-none-match": "false"}),
            allow("s3:GetObject", journal),
            allow("dynamodb:GetItem", table),
        ),
        settlement=policy(
            *operator, allow("cloudtrail:LookupEvents", "*", StringEquals=region)
        ),
        retirement=policy(
            *operator,
            allow(
                "cloudformation:DeleteStack cloudformation:ListStackResources", watch
            ),
        ),
    )


if __name__ == "__main__":
    print(json.dumps(policies(json.load(sys.stdin)), indent=2))
