"""Fuzz harness: a `file` secret source's file (secretsrc._file_value), read for the ref REF.

Each input is the whole file's bytes, written to a file of mode 600 (as a file source must be) and read as a resolve
reads it. A refusal (secretsrc._Failed: not UTF-8, not YAML, not a mapping, a ref twice, no such ref, a value that
isn't a non-empty string) is the parser working; anything else that escapes it (another exception, a hang past
libFuzzer's -timeout) is a finding, though a resolve would report it as "not read (<type>)".

Needs atheris (tests/fuzz/requirements.txt); fuzz.yml runs it weekly. tests/run.sh never collects it. CONTRIBUTING.md
says how to run it and what to do with a finding.
"""
import atexit
import os
import shutil
import sys
import tempfile

import atheris

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The example site config: set before pvebakery is imported
os.environ["PVEBAKERY_CONFIG"] = os.path.join(REPO, "examples", "pvebakery.yaml")
os.environ["PVEBAKERY_MOUNTS"] = ""
os.environ["PVEBAKERY_NODE"] = "node1"
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "lib"))

with atheris.instrument_imports():
    import yaml  # noqa: F401  (instrumented here, so the fuzzer sees its branches)
    from pvebakery import secretsrc

REF = "app/db-password"   # the seeds (corpus/file_source/) hold it, so the fuzzer starts from files that have it
DIR = tempfile.mkdtemp(prefix="fuzz-file-source-")
atexit.register(shutil.rmtree, DIR, ignore_errors=True)   # on an exit through Python; libFuzzer's own may leave it
PATH = os.path.join(DIR, "secrets.yaml")
SPEC = {"type": "file", "path": PATH}


def TestOneInput(data):
    fd = os.open(PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    try:
        value = secretsrc._file_value(SPEC, REF)
    except secretsrc._Failed:
        return   # refused, as documented
    if not isinstance(value, str) or not value:
        raise AssertionError(f"_file_value returned {type(value).__name__}, not a non-empty string")


def main():
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
