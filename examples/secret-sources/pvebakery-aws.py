#!/usr/bin/python3 -I
"""pvebakery secret source: AWS Secrets Manager or Systems Manager Parameter Store. Reference wrapper
(docs/secret-sources.md).

    argv: [/usr/local/sbin/pvebakery-aws, secretsmanager|ssm, <aws options>…, "{ref}"]
    ref:  <secret id or ARN>[#<json key>]      (secretsmanager)
          <parameter name>[#<json key>]        (ssm: a SecureString is decrypted)

The options between the service and the ref go to the aws CLI as they are (--region, --profile), so one wrapper
serves several accounts. Prints the current value exactly, with no newline added; with #<json key>, that key of a
JSON value. Exit 75 when AWS is unreachable, throttling or failing on its side (judged from stderr: the CLI exits 254
for every service error and 255 for a connection error), 1 for anything else. PVEBAKERY_AWS_CLI names the aws
binary (default: aws, on PATH)."""
import json
import os
import re
import subprocess
import sys

CALLS = {   # service: (the aws command, how a name is passed, where the value is in the answer)
    "secretsmanager": (["secretsmanager", "get-secret-value"], "--secret-id=", ("SecretString",)),
    "ssm": (["ssm", "get-parameter", "--with-decryption"], "--name=", ("Parameter", "Value")),
}
# A failure worth trying again (judged from stderr). A service error ("An error occurred (<code>) when calling …")
# is judged by its code alone, so a name or ARN quoted in its message can't sway it: throttling and AWS's own 5xx
# errors. Anything else (no code) is judged by the network's words, the endpoint's or, through credential_process,
# IAM Roles Anywhere's. A wrong guess changes nothing in the guest, but "try again" also skips the source's other
# refs for the rest of the run, so only a clear sign counts.
SERVICE_ERROR = re.compile(r"An error occurred \((\w+)\) when calling")
TEMPORARY_CODES = {"Throttling", "ThrottlingException", "ThrottledException", "TooManyRequestsException",
                   "RequestLimitExceeded", "ServiceUnavailable", "ServiceUnavailableException", "InternalServiceError",
                   "InternalServiceErrorException", "InternalServerError", "InternalFailure", "RequestTimeout",
                   "RequestTimeoutException"}
NETWORK = ("Could not connect to the endpoint URL", "Connect timeout", "Read timeout", "Connection was closed",
           "no such host", "i/o timeout", "connection refused", "connection reset", "TLS handshake timeout",
           "Temporary failure in name resolution", "Name or service not known", "network is unreachable")


def fail(text):
    """Say why on stderr (never the value, nor an exception's text from code that saw it) and exit 1."""
    print(text, file=sys.stderr)
    return 1


def temporary(err):
    """Whether the CLI's stderr <err> says to try again."""
    codes = SERVICE_ERROR.findall(err)
    if codes:
        return codes[-1] in TEMPORARY_CODES
    return any(t.lower() in err.lower() for t in NETWORK)


def main(args):
    if len(args) < 2 or args[0] not in CALLS:
        return fail(f"usage: pvebakery-aws {'|'.join(CALLS)} [aws options…] <id>[#<json key>]")
    service, *opts, ref = args
    command, name_option, where = CALLS[service]
    name, hash_, key = ref.partition("#")   # '#' can't be in a secret's or a parameter's name
    if not name or (hash_ and not key):
        return fail(f"{ref}: a name, then optionally # and a JSON key")
    aws = os.environ.get("PVEBAKERY_AWS_CLI") or "aws"
    # Arguments, no shell; the name joined to its option, so one starting with '-' can't be read as an option.
    try:
        p = subprocess.run([aws, *opts, *command, name_option + name, "--output", "json"], capture_output=True,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, AWS_PAGER=""), check=False)
    except OSError as e:
        return fail(f"can't run {aws}: {e.strerror}")
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace")
        sys.stderr.write(err[-2000:])
        return 75 if temporary(err) else 1
    found = False
    try:
        value = json.loads(p.stdout.decode("utf-8"))
        for k in where:
            value = value[k]
        found = True
        if key:
            value = json.loads(value)[key]
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
    except (ValueError, KeyError, TypeError, IndexError):   # their text could quote the value: never print it
        if found and key:
            return fail(f"{ref}: not a JSON object with the key {key}")
        return fail(f"{ref}: no string value in the answer (a binary secret: store it as base64 text)")
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:   # a lone surrogate from a JSON \ud800 escape; its text quotes the value
        return fail(f"{ref}: a value that can't be written as UTF-8")
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
