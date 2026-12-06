import importlib.util
import os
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


if __name__ == "__main__":
    unittest.main()
