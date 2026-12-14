"""What the container suites (test_build_lxc.py, test_refresh_lxc.py) share: Proxmox's Debian template cached in this
node's vztmpl, hello-ct's pipeline (enabled, its recipe pinned to 1.0.0 so names stay fixed) and its secret in the
secrets directory."""
import os

import bakery
from bakery import pk

SECRET = "s3cr3t-test-value\n"


class Lxc:
    """A mixin for bakery.BuildBase and its subclasses: lxc_setUp() after their setUp."""

    def lxc_setUp(self):
        os.makedirs(pk.VZTMPL_DIR, exist_ok=True)
        with open(os.path.join(pk.VZTMPL_DIR, bakery.LXC_PARENT["file"]), "wb") as f:
            f.write(b"TEMPLATE")
        self.node(vztmpl_dir=pk.VZTMPL_DIR)
        self.parent = dict(bakery.LXC_PARENT)
        t = bakery.tree()
        self.tree["pipelines"] = {"hello-ct": dict(t["pipelines"]["hello-ct"], recipe="hello-ct/1.0.0", enabled=True)}
        # hello-ct's distribution only: the lifecycle keeps the smallest keep of them all (keep-two's 2); every-node's 3
        self.tree["distribution"] = {"every-node": self.tree["distribution"]["every-node"]}
        self.secrets = os.path.join(self.d, "priv")
        os.makedirs(self.secrets)
        with open(os.path.join(self.secrets, "hello-ct-test-secret"), "w", encoding="utf-8") as f:
            f.write(SECRET)
        self.patch("SECRETS_DIR", self.secrets)

    def run_it(self, name="hello-ct"):
        return super().run_it(name)

    def image(self, name="img-hello-ct-1.0.0-1.tar.zst"):
        return os.path.join(pk.VZTMPL_DIR, name)
