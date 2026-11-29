"""Create (or update) a dev test user and print an ID token. Works on Windows too.

    python scripts/create_test_user.py bursar@example.com bursar
    python scripts/create_test_user.py approver@example.com bursar finance_approver --school SCH-001
    python scripts/create_test_user.py parent@example.com parent --guardian GRD-00981

Dev stage only: needs the SchoolSharedStack TestClientId output. Prompts for the password
without echoing it. Prints only the ID token, so it can be captured:

    $TOKEN = python scripts/create_test_user.py bursar@example.com bursar    (PowerShell)
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys

import boto3
from botocore.exceptions import ClientError

GROUPS = ("admin", "staff", "parent", "bursar", "finance_approver")


def output(key: str) -> str | None:
    stack = boto3.client("cloudformation").describe_stacks(StackName="SchoolSharedStack")["Stacks"][
        0
    ]
    return next((o["OutputValue"] for o in stack.get("Outputs", []) if o["OutputKey"] == key), None)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("email")
    parser.add_argument("groups", nargs="+", choices=GROUPS)
    parser.add_argument("--school", default="SCH-001")
    parser.add_argument("--guardian", help="parents: the records service's guardian ID (immutable)")
    args = parser.parse_args()
    if not re.fullmatch(r"SCH-\d{3}", args.school):
        sys.exit("school must look like SCH-001")

    pool, client = output("UserPoolId"), output("TestClientId")
    if not client or client == "None":
        sys.exit("no TestClientId output (not the dev stage?)")
    password = getpass.getpass(f"Password for {args.email}: ")
    cognito = boto3.client("cognito-idp")
    try:
        cognito.admin_get_user(UserPoolId=pool, Username=args.email)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "UserNotFoundException":
            raise
        cognito.admin_create_user(
            UserPoolId=pool,
            Username=args.email,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": args.email},
                {"Name": "email_verified", "Value": "true"},
                {"Name": "custom:school_id", "Value": args.school},
                *(
                    [{"Name": "custom:guardian_id", "Value": args.guardian}]
                    if args.guardian
                    else []
                ),
            ],
        )
        print(f"Created {args.email} ({args.school})", file=sys.stderr)
    cognito.admin_set_user_password(
        UserPoolId=pool, Username=args.email, Password=password, Permanent=True
    )
    for group in args.groups:
        cognito.admin_add_user_to_group(UserPoolId=pool, Username=args.email, GroupName=group)
    result = cognito.initiate_auth(
        ClientId=client,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": args.email, "PASSWORD": password},
    )
    print(result["AuthenticationResult"]["IdToken"])


if __name__ == "__main__":
    main()
