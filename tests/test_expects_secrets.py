"""A recipe version's expectsSecrets against its launch templates' secrets: `check` fails a two-slots or same-identity
template that doesn't supply one (in `secrets`, in any form, or named in secretsSuppliedElsewhere), naming both files;
the recipe version compared is the template's pin's, else the one its pipeline builds. Run:
tests/run.sh tests/test_expects_secrets.py"""
import os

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
