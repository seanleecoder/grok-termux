import importlib.util
import math
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("install", os.path.join(HERE, "..", "install.py"))
inst = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inst)

GROK_WRITTEN = """[cli]
channel = "unified"
installer = "internal"

[cli.channels.unified]
binary = "agent-host"

[[cli.channels.unified.sources]]
url = "https://x.ai/cli/unified"
auth = "anonymous"

[models]
default = "auto-smart[optimize_for=intelligence]"

[ui]
permission_mode = "auto"
"""


class EditConfigTest(unittest.TestCase):
    def test_adds_missing_keys_and_keeps_grok_keys(self):
        new, notes = inst.edit_config(GROK_WRITTEN)
        doc = tomllib.loads(new)
        self.assertIs(doc["cli"]["auto_update"], False)
        self.assertEqual(doc["cli"]["channel"], "unified")
        self.assertEqual(doc["cli"]["channels"]["unified"]["sources"][0]["url"], "https://x.ai/cli/unified")
        self.assertEqual(doc["ui"]["permission_mode"], "auto")
        self.assertEqual(doc["env"]["LD_PRELOAD"], inst.TERMUX_EXEC)
        self.assertEqual(doc["env"]["HTTPS_PROXY"], "")
        self.assertEqual(doc["env"]["https_proxy"], "")
        self.assertEqual(doc["env"]["NODE_USE_ENV_PROXY"], "")
        self.assertNotIn("shell_environment_policy", doc)
        self.assertEqual(len([n for n in notes if n.startswith("added")]), 5)

    def test_idempotent(self):
        once, _ = inst.edit_config(GROK_WRITTEN)
        twice, notes = inst.edit_config(once)
        self.assertEqual(once, twice)
        self.assertEqual(notes, [])

    def test_existing_values_are_kept_and_reported(self):
        text = GROK_WRITTEN + '\n[env]\nLD_PRELOAD = "/other.so"\nHTTPS_PROXY = "http://corp:3128"\n'
        new, notes = inst.edit_config(text)
        doc = tomllib.loads(new)
        self.assertEqual(doc["env"]["LD_PRELOAD"], "/other.so")
        self.assertEqual(doc["env"]["HTTPS_PROXY"], "http://corp:3128")
        self.assertEqual(doc["env"]["https_proxy"], "")
        self.assertEqual(len([n for n in notes if "kept" in n]), 2)

    def test_empty_config(self):
        new, _ = inst.edit_config("")
        self.assertIs(tomllib.loads(new)["cli"]["auto_update"], False)

    def test_nan_values_do_not_prevent_safe_insertions(self):
        text = 'scalar = +nan\n[nested]\nvalues = [-nan, { inner = nan }]\nlabel = """one\u2028two"""\n'
        new, notes = inst.edit_config(text)
        doc = tomllib.loads(new)
        self.assertTrue(math.isnan(doc["scalar"]))
        self.assertTrue(math.isnan(doc["nested"]["values"][0]))
        self.assertTrue(math.isnan(doc["nested"]["values"][1]["inner"]))
        self.assertEqual(doc["nested"]["label"], "one\u2028two")
        self.assertIs(doc["cli"]["auto_update"], False)
        self.assertEqual(len([note for note in notes if note.startswith("added")]), 5)
        self.assertEqual(inst.edit_config(new), (new, []))

    def test_header_variants_dotted_inline_and_multiline(self):
        new, _ = inst.edit_config('[ env ] # mine\nFOO = "1"\n')
        doc = tomllib.loads(new)
        self.assertEqual(doc["env"]["FOO"], "1")
        self.assertEqual(doc["env"]["LD_PRELOAD"], inst.TERMUX_EXEC)
        self.assertEqual([l for l in new.splitlines() if l.lstrip().startswith("[") and "env" in l],
                         ["[ env ] # mine"])   # added under the existing header
        text = 'note = """\n[env]\n"""\n'
        new, _ = inst.edit_config(text)
        doc = tomllib.loads(new)
        self.assertEqual(doc["note"], "[env]\n")
        self.assertEqual(doc["env"]["LD_PRELOAD"], inst.TERMUX_EXEC)
        for text in ('env.FOO = "bar"\n', 'env = { FOO = "bar" }\n'):
            new, notes = inst.edit_config(text)
            doc = tomllib.loads(new)
            self.assertEqual(doc["env"], {"FOO": "bar"}, text)
            self.assertIs(doc["cli"]["auto_update"], False, text)
            self.assertTrue(any("by hand" in n for n in notes), notes)

    def test_missing_home_value_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as home:
            p = subprocess.run([sys.executable, "-I", "-B", os.path.join(HERE, "..", "install.py"), "--home"],
                               env=dict(os.environ, HOME=home, GROK_TERMUX_GLD=os.path.join(home, "gld")),
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 1)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(os.listdir(home), [])


if __name__ == "__main__":
    unittest.main()
