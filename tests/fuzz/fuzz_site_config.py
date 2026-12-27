"""Fuzz harness: the site config (config.load_config), pvebakery.yaml.

Each input is the whole file's bytes. A refusal (config.ConfigError, which names the file, and the line where there is
one) is the loader working; anything else that escapes it (another exception, a hang past libFuzzer's -timeout) is a
finding: every command reads the config at start, so it would be a traceback instead of what's wrong. What loads has
its hints filled in too, as config.hint does, which must never fail on a config that passed.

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
# The example site config, for the import itself: set before pvebakery is imported
os.environ["PVEBAKERY_CONFIG"] = os.path.join(REPO, "examples", "pvebakery.yaml")
os.environ["PVEBAKERY_MOUNTS"] = ""
os.environ["PVEBAKERY_NODE"] = "node1"
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "lib"))

with atheris.instrument_imports():
    import yaml  # noqa: F401  (instrumented here, so the fuzzer sees its branches)
    from pvebakery import config

DIR = tempfile.mkdtemp(prefix="fuzz-site-config-")
atexit.register(shutil.rmtree, DIR, ignore_errors=True)   # on an exit through Python; libFuzzer's own may leave it
PATH = os.path.join(DIR, "pvebakery.yaml")


def TestOneInput(data):
    with open(PATH, "wb") as f:
        f.write(data)
    try:
        cfg = config.load_config(PATH)
    except config.ConfigError:
        return   # refused, as documented
    for key, value in cfg.items():
        if key.startswith("hints."):
            value.format(**dict.fromkeys(config.CONFIG[key][1][1:], "x"))


def main():
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
