#!/usr/bin/python3 -I
"""A stand-in for the aws CLI, for examples/secret-sources/pvebakery-aws.py's tests (test_secret_wrappers.py): only

    aws --region eu-west-1 --profile pvebakery secretsmanager get-secret-value --secret-id=<id> --output json
    aws --region eu-west-1 --profile pvebakery ssm get-parameter --with-decryption --name=<name> --output json

the way the wrapper calls them, with AWS_PAGER empty; it refuses any other call (exit 2). The name (a parameter's
without its leading /) picks what happens, with the CLI's own exit status (254 a service error, 255 a connection
error) and error text:

    example/db        a JSON object, {"username": USERNAME, "password": VALUE, "port": 5432}
    example/plain     VALUE                                  example/binary    a binary secret (Secrets Manager)
    example/missing   not found                              example/denied…   access denied, naming it
    example/busy      throttled                              example/offline   no connection
    example/hang      never answers                          example/huge      70 KiB
    example/trailing  VALUE and a newline                    example/nocreds   no credentials: Roles Anywhere
                                                                                 unreachable
    example/surrogate {"bad": "\\ud800"}, a lone surrogate
A Secrets Manager ARN reads the secret its name part names; any other name isn't found."""
import json
import os
import sys
import time

VALUE = "correct-horse-battery-staple"
USERNAME = "web-admin"
ARN = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:{}-AbCdEf"
CALLS = {("secretsmanager", "get-secret-value"): ("--secret-id=", "GetSecretValue"),
         ("ssm", "get-parameter", "--with-decryption"): ("--name=", "GetParameter")}


def error(code, operation, text, status=254):
    print(f"\nAn error occurred ({code}) when calling the {operation} operation: {text}", file=sys.stderr)
    return status


def main(args):
    head, rest = args[:4], args[4:]
    call = next((c for c in CALLS if tuple(rest[:len(c)]) == c), None)
    if head != ["--region", "eu-west-1", "--profile", "pvebakery"] or call is None or os.environ.get("AWS_PAGER") != "":
        print(f"aws stub: an unexpected call: {args}", file=sys.stderr)
        return 2
    option, operation = CALLS[call]
    rest = rest[len(call):]
    if len(rest) != 3 or not rest[0].startswith(option) or rest[1:] != ["--output", "json"]:
        print(f"aws stub: an unexpected call: {args}", file=sys.stderr)
        return 2
    name = rest[0].removeprefix(option)
    ssm = call[0] == "ssm"
    what = name.removeprefix("/") if ssm else name.split(":secret:")[-1].removesuffix("-AbCdEf")
    values = {"example/db": json.dumps({"username": USERNAME, "password": VALUE, "port": 5432}),
              "example/plain": VALUE, "example/trailing": VALUE + "\n", "example/huge": "x" * 70 * 1024,
              "example/surrogate": '{"bad": "\\ud800"}'}
    if what in values:
        if ssm:
            doc = {"Parameter": {"Name": name, "Type": "SecureString", "Value": values[what], "Version": 3}}
        else:
            doc = {"ARN": ARN.format(name), "Name": name, "VersionId": "v3", "SecretString": values[what],
                   "VersionStages": ["AWSCURRENT"]}
        print(json.dumps(doc, indent=4, ensure_ascii=False))
    elif what == "example/binary" and not ssm:
        print(json.dumps({"ARN": ARN.format(name), "Name": name, "SecretBinary": "AAEC"}, indent=4))
    elif what == "example/busy":
        return error("ThrottlingException", operation + " (reached max retries: 2)", "Rate exceeded")
    elif what == "example/offline":
        print(f'\nCould not connect to the endpoint URL: "https://{call[0]}.eu-west-1.amazonaws.com/"',
              file=sys.stderr)
        return 255
    elif what == "example/nocreds":
        print("\nError when retrieving credentials from custom-process: 2026/12/15 10:00:00 RequestError: send "
              "request failed\ncaused by: Post \"https://rolesanywhere.eu-west-1.amazonaws.com/sessions\": dial tcp: "
              "lookup rolesanywhere.eu-west-1.amazonaws.com: no such host", file=sys.stderr)
        return 255
    elif what.startswith("example/denied"):
        return error("AccessDeniedException", operation, "User: arn:aws:sts::123456789012:assumed-role/pvebakery/"
                     f"node1 is not authorized to perform this operation on resource: {name}")
    elif what == "example/hang":
        time.sleep(3600)
    elif ssm:
        return error("ParameterNotFound", operation, "")
    else:
        return error("ResourceNotFoundException", operation, "Secrets Manager can't find the specified secret.")
    return 0


sys.exit(main(sys.argv[1:]))
