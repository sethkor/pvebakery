"""A recipe version's expectsSecrets against its launch templates' secrets: `check` fails a two-slots or same-identity
template that doesn't supply one (in `secrets`, in any form, or named in secretsSuppliedElsewhere), naming both files;
the recipe version compared is the template's pin's, else the one its pipeline builds. Run:
tests/run.sh tests/test_expects_secrets.py"""
import json
import os
import shutil
from unittest import mock

import bakery
import yaml
from bakery import pk

RECIPE = "recipes/hello/1.0.0.yml"
TEMPLATES = ("launch-templates/hello.yml", "launch-templates/hello-same.yml")   # recipe hello's two-slots, same-id


class ExpectsSecrets(bakery.TreeCase):
    def expects(self, *names, rel=RECIPE):
        self.edit(rel, lambda d: d.update(expectsSecrets=list(names)))

    def templates(self, **kw):
        for lt in TEMPLATES:
            self.edit(lt, lambda d: d.update(**kw))

    def problems(self):
        with self.assertRaises(pk.Invalid) as cm:
            pk.check_all(self.root)
        return str(cm.exception).splitlines()

    def test_none_declared_or_an_empty_list_passes(self):
        pk.check_all(self.root)
        self.expects()
        pk.check_all(self.root)

    def test_a_template_missing_one_fails_naming_both_files(self):
        self.expects("db-password", "app.env")
        self.edit(TEMPLATES[0], lambda d: d.update(secrets=["app.env"]))
        lines = self.problems()
        self.assertIn(f"{TEMPLATES[0]}: secrets: {RECIPE} expects db-password in /etc/pvebakery/secrets/, which this "
                      "template's secrets don't supply: add each, or name it in secretsSuppliedElsewhere if a "
                      "launchHook, or the image's own code (from its data volume, say), puts it there", lines)
        self.assertIn(f"{TEMPLATES[1]}: secrets: {RECIPE} expects db-password, app.env in /etc/pvebakery/secrets/, "
                      "which this template's secrets don't supply: add each, or name it in secretsSuppliedElsewhere "
                      "if a launchHook, or the image's own code (from its data volume, say), puts it there", lines,
                      "every template of the recipe, each naming every name it misses")

    def test_supplied_in_each_form_passes(self):
        bakery.patch(self, "SECRET_SOURCES", {
            "op": {"type": "command", "argv": ["/usr/local/sbin/op", "{ref}"], "timeout": 30, "env": {}}})
        self.expects("db-password", "deploy-key", "api-token")
        self.templates(secrets=["db-password", {"from": "app/deploy", "as": "deploy-key"},
                                {"source": "op", "ref": "op://site/app/token", "as": "api-token"}])
        pk.check_all(self.root)
        self.templates(secrets=["db-password", "deploy-key", "api-token", "extra"])   # more than it expects: fine
        pk.check_all(self.root)

    def test_by_its_name_in_the_guest_not_its_file(self):
        """A {from, as} entry supplies its `as` name, never its `from` path's."""
        self.expects("deploy")
        self.templates(secrets=[{"from": "deploy", "as": "key"}])
        self.assertIn(f"{TEMPLATES[0]}: secrets: {RECIPE} expects deploy in", "\n".join(self.problems()))

    def test_supplied_elsewhere_passes(self):
        self.expects("db-password", "app.env")
        self.templates(secrets=["app.env"], secretsSuppliedElsewhere=["db-password"])
        pk.check_all(self.root)
        self.templates(secrets=[], secretsSuppliedElsewhere=["app.env", "db-password"])
        pk.check_all(self.root)

    def test_a_bad_supplied_elsewhere_fails(self):
        for bad, msg in (
                (["other"], f"secretsSuppliedElsewhere: {RECIPE} doesn't expect other (its expectsSecrets: "
                            "db-password)"),
                (["db-password", "other"], f"{RECIPE} doesn't expect other"),
                (["db-password", "db-password"], "secretsSuppliedElsewhere: each name once"),
                ("db-password", "secretsSuppliedElsewhere: a list of names"),
                (["a/b"], "secretsSuppliedElsewhere: a list of names"),
                ([1], "secretsSuppliedElsewhere: a list of names")):
            self.setUp()
            self.expects("db-password")
            self.edit(TEMPLATES[1], lambda d, b=bad: d.update(secretsSuppliedElsewhere=b))
            self.fails(msg)
        self.setUp()
        self.edit(TEMPLATES[1], lambda d: d.update(secretsSuppliedElsewhere=["db-password"]))
        self.fails(f"{TEMPLATES[1]}: secretsSuppliedElsewhere: {RECIPE} doesn't expect db-password (its "
                   "expectsSecrets: none)")
        self.setUp()
        self.expects("db-password")
        self.edit(TEMPLATES[1], lambda d: d.update(secrets=["db-password"], secretsSuppliedElsewhere=["db-password"]))
        self.fails("secretsSuppliedElsewhere: db-password is in secrets too: name each in one of them")

    def test_supplied_elsewhere_is_a_two_slots_or_same_identity_templates_key(self):
        for lt in ("launch-templates/hello-pool.yml", "launch-templates/runner-ephemeral.yml"):
            self.setUp()
            self.edit(lt, lambda d: d.update(secretsSuppliedElsewhere=["x"]))
            self.fails(f"{lt}: unknown key secretsSuppliedElsewhere")

    def test_a_recipes_expects_secrets_schema(self):
        for bad, msg in (("db-password", "expectsSecrets: a list of names"),
                         (["a/b"], "expectsSecrets: a list of names"),
                         (["a b"], "expectsSecrets: a list of names"),
                         ([{"as": "x"}], "expectsSecrets: a list of names"),
                         (["x", "x"], "expectsSecrets: each name once"),
                         (["lib64"], "expectsSecrets: lib64 is named like a directory of code")):
            self.setUp()
            self.edit(RECIPE, lambda d, b=bad: d.update(expectsSecrets=b))
            lines = self.problems()
            self.assertIn(msg, "\n".join(lines))
            self.assertFalse([ln for ln in lines if ln.startswith(TEMPLATES)], "a failed recipe version isn't "
                             f"compared with its templates: {lines}")

    def test_the_version_compared_is_the_pins_else_the_pipelines(self):
        """hello-dispatcher is pinned to hello-files 1.0.0's image. With pipeline hello-files moved on to 1.0.1,
        which expects a new secret, the pinned template is held to 1.0.0's list, and unpinned to 1.0.1's. Its warm
        pool, which has no secrets, isn't compared."""
        lt = "launch-templates/hello-dispatcher.yml"
        with open(os.path.join(self.root, "recipes/hello-files/1.0.0.yml"), encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        self.put("recipes/hello-files/1.0.1.yml", {**doc, "version": "1.0.1", "expectsSecrets": ["new-one"]})
        self.edit("pipelines/hello-files.yml", lambda d: d.update(recipe="hello-files/1.0.1"))
        self.expects("hello-dispatcher-token", "pool-key", rel="recipes/hello-files/1.0.0.yml")
        pk.check_all(self.root)
        self.edit(lt, lambda d: d.pop("pin"))
        self.fails(f"{lt}: secrets: recipes/hello-files/1.0.1.yml expects new-one")
        self.edit(lt, lambda d: d.update(secretsSuppliedElsewhere=["new-one"]))
        pk.check_all(self.root)

    def test_a_pinned_version_that_failed_its_check_isnt_compared(self):
        """Pipeline hello-files on 1.0.1, hello-dispatcher pinned to 1.0.0, whose expectsSecrets is malformed: 1.0.0's
        own problem is reported, and the dispatcher gets no line of its own."""
        with open(os.path.join(self.root, "recipes/hello-files/1.0.0.yml"), encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        self.put("recipes/hello-files/1.0.1.yml", {**doc, "version": "1.0.1"})
        self.edit("pipelines/hello-files.yml", lambda d: d.update(recipe="hello-files/1.0.1"))
        self.edit("recipes/hello-files/1.0.0.yml", lambda d: d.update(expectsSecrets=[{"as": "x"}]))
        lines = self.problems()
        self.assertIn("recipes/hello-files/1.0.0.yml: expectsSecrets: a list of names", "\n".join(lines))
        self.assertFalse([ln for ln in lines if ln.startswith("launch-templates/hello-dispatcher.yml")], lines)

    def test_a_pin_to_a_version_no_longer_in_the_tree_isnt_compared(self):
        lt = "launch-templates/hello-dispatcher.yml"
        self.expects("new-one", rel="recipes/hello-files/1.0.0.yml")
        self.fails(f"{lt}: secrets: recipes/hello-files/1.0.0.yml expects new-one")
        self.edit(lt, lambda d: d.update(pin="img-hello-files-0.9.0-1.qcow2", secretsSuppliedElsewhere=["gone"]))
        pk.check_all(self.root)

    def test_test_secrets_arent_compared(self):
        """The test phase runs the image alone (healthCheck.baked): a pipeline's testSecrets needn't supply them."""
        self.expects("db-password")
        self.templates(secrets=["db-password"])
        self.edit("pipelines/hello.yml", lambda d: d.update(testSecrets=["other"]))
        pk.check_all(self.root)


class PublishedImage(bakery.TreeCase):
    """`check`'s warning (never a failure) for a template that isn't pinned, compared with its recipe's newest published
    image (this node's manifests, config.LIB/images/<recipe>/), when that image is of another version than the
    pipeline builds: the guest runs it until the next build. No manifests, or one of the same version: no warning."""

    def setUp(self):
        super().setUp()
        self.lib = os.path.join(self.root, "lib")
        bakery.patch(self, "LIB", self.lib)

    def publish(self, version, *names, build=1, created="2026-12-01T00:00:00Z", raw=None):
        d = os.path.join(self.lib, "images", "hello")
        os.makedirs(d, exist_ok=True)
        m = {"file": f"{pk.IMAGE_PREFIX}-hello-{version}-{build}.qcow2", "created": created}
        if names:
            m["expectsSecrets"] = list(names)
        with open(os.path.join(d, f"{version}-{build}.json"), "w", encoding="utf-8") as f:
            json.dump(m if raw is None else raw, f)
        return m["file"]

    def expects(self, *names):
        self.edit(RECIPE, lambda d: d.update(expectsSecrets=list(names)))

    def warnings(self):
        return pk.published_image_warnings(pk.check_all(self.root))   # check_all passes: never a failure

    def test_an_older_published_image_expecting_a_secret_warns(self):
        image = self.publish("0.9.0", "legacy-token")
        self.assertEqual([f"{lt}: {image}, the newest published image of hello, which the guest runs until the "
                          "pipeline's next build, expects legacy-token in /etc/pvebakery/secrets/, which this template "
                          "doesn't supply" for lt in TEMPLATES], self.warnings())

    def test_supplied_or_named_elsewhere_doesnt(self):
        self.publish("0.9.0", "legacy-token", "app.env")
        self.expects("app.env")
        for lt in TEMPLATES:
            self.edit(lt, lambda d: d.update(secrets=["legacy-token", "app.env"]))
        self.assertEqual([], self.warnings())
        self.edit(TEMPLATES[0], lambda d: d.update(secrets=["app.env"], secretsSuppliedElsewhere=["legacy-token"]))
        with self.assertRaises(pk.Invalid):   # the recipe file's rule is unchanged: the build ends the warning instead
            pk.check_all(self.root)

    def test_only_the_newest_published_image_counts(self):
        self.publish("0.9.0", "legacy-token", created="2026-11-01T00:00:00Z")
        self.publish("1.0.0", created="2026-12-01T00:00:00Z")   # the pipeline's version, built since
        self.assertEqual([], self.warnings())
        # an older version published since
        self.publish("0.9.0", "legacy-token", build=2, created="2026-12-02T00:00:00Z")
        self.assertEqual(2, len(self.warnings()))

    def test_the_same_version_or_a_pin_isnt_compared(self):
        self.publish("1.0.0", "only-in-the-manifest")   # immutable versions: the recipe file says it all
        self.assertEqual([], self.warnings())
        self.publish("0.9.0", "legacy-token", created="2026-12-02T00:00:00Z")
        for lt in TEMPLATES:
            self.edit(lt, lambda d: d.update(pin=f"{pk.IMAGE_PREFIX}-hello-1.0.0-1.qcow2"))
        self.assertEqual([], self.warnings())

    def test_unreadable_or_odd_manifests_give_no_warning(self):
        self.publish("0.9.0", raw=["not", "a", "manifest"])
        self.assertEqual([], self.warnings())
        shutil.rmtree(os.path.join(self.lib, "images", "hello"))
        self.publish("0.9.0", raw={"file": f"{pk.IMAGE_PREFIX}-hello-0.9.0-1.qcow2", "expectsSecrets": "token"})
        self.assertEqual([], self.warnings(), "expectsSecrets not a list")
        tree = pk.check_all(self.root)
        with mock.patch.object(pk.module("distribution").os, "listdir", side_effect=PermissionError("denied")):
            self.assertEqual([], pk.published_image_warnings(tree), "not root on the node")
