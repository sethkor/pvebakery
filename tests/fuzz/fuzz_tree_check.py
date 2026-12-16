"""Fuzz harness: the tree check (schema.check_all) on one document of a tree that is otherwise examples/hello.

Each input is one document of that tree: its first line names which (a path from TARGETS, such as
recipes/hello/1.0.0.yml; any other first line picks one from its bytes), and the rest is written there as the file's
bytes, then check_all reads the whole tree. A refusal (config.Invalid, and so Problems) is the check working; anything
else that escapes it (another exception, a hang past libFuzzer's -timeout) is a finding. That's stricter than
`pvebakery check`, which reports a TypeError, KeyError, AttributeError or ValueError escaping check_all as a malformed
file: one escaping means a check is missing.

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
BASE = os.path.join(REPO, "examples", "hello")
# The example site config, as CI's `pvebakery check` of each example uses: set before pvebakery is imported
os.environ["PVEBAKERY_CONFIG"] = os.path.join(REPO, "examples", "pvebakery.yaml")
os.environ["PVEBAKERY_MOUNTS"] = ""
os.environ["PVEBAKERY_NODE"] = "node1"
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "lib"))

with atheris.instrument_imports():
    import yaml  # noqa: F401  (instrumented here, so the fuzzer sees its branches)
    from pvebakery import config, schema

TARGETS = tuple(sorted(
    os.path.relpath(os.path.join(d, f), BASE)
    for d, _, files in os.walk(BASE) for f in files if f.endswith(".yml")))
ROOT = tempfile.mkdtemp(prefix="fuzz-tree-")
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)   # on an exit through Python; libFuzzer's own may leave it
shutil.copytree(BASE, ROOT, dirs_exist_ok=True)


def target(data):
    """(path in the tree, the document's bytes) for one input."""
    first, _, doc = data.partition(b"\n")
    name = first.decode("utf-8", "replace").strip()
    if name not in TARGETS:
        name = TARGETS[sum(first) % len(TARGETS)]
    return name, doc


def TestOneInput(data):
    name, doc = target(data)
    path = os.path.join(ROOT, name)
    with open(os.path.join(BASE, name), "rb") as f:
        original = f.read()
    with open(path, "wb") as f:
        f.write(doc)
    try:
        schema.check_all(ROOT)
    except config.Invalid:
        pass   # the check refused it, as documented
    finally:
        with open(path, "wb") as f:
            f.write(original)


def main():
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
