import contextlib
import importlib.util
import io
import math
import stat
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import unittest.mock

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

    def test_without_termux_exec_ld_preload_is_left_out(self):
        new, notes = inst.edit_config("", None)
        doc = tomllib.loads(new)
        self.assertNotIn("LD_PRELOAD", doc["env"])
        self.assertEqual(doc["env"]["HTTPS_PROXY"], "")
        self.assertEqual(len([n for n in notes if n.startswith("added")]), 4)

    def test_unedit_removes_only_unchanged_install_keys(self):
        base = GROK_WRITTEN + '\n[env]\nFOO = "keep"\n'
        added, _ = inst.edit_config(base, "/data/data/com.termux/files/usr/lib/libtermux-exec.so")
        changed = added.replace('HTTPS_PROXY = ""', 'HTTPS_PROXY = "http://corp:3128"')
        new, notes = inst.unedit_config(changed)
        doc = tomllib.loads(new)
        self.assertNotIn("auto_update", doc["cli"])
        self.assertEqual(doc["cli"]["channel"], "unified")
        self.assertEqual(doc["env"], {"FOO": "keep", "HTTPS_PROXY": "http://corp:3128"})
        self.assertEqual(new.count("# Termux:"), 1)   # the kept HTTPS_PROXY keeps its comment
        self.assertTrue(any("not install's value" in n for n in notes), notes)
        self.assertEqual(inst.unedit_config(new)[0], new)
        self.assertEqual(tomllib.loads(inst.unedit_config(inst.edit_config("")[0])[0] or "\n"),
                         {"cli": {}, "env": {}})

    def test_unedit_keeps_foreign_ld_preload(self):
        new, notes = inst.unedit_config('[env]\nLD_PRELOAD = "/other.so"\n')
        self.assertEqual(tomllib.loads(new)["env"]["LD_PRELOAD"], "/other.so")


class FindTermuxExecTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.prefix = self.tmp.name
        os.mkdir(os.path.join(self.prefix, "lib"))

    def lib(self, *names):
        for n in names:
            open(os.path.join(self.prefix, "lib", n), "w").close()
        return [os.path.join(self.prefix, "lib", n) for n in names]

    def test_order(self):
        find = lambda lp=None: inst.find_termux_exec(lp, self.prefix)
        self.assertIsNone(find())
        old, = self.lib("libtermux-exec.so")
        self.assertEqual(find(), old)
        plain, direct = self.lib("libtermux-exec-ld-preload.so", "libtermux-exec-direct-ld-preload.so")
        self.assertEqual(find(), plain)
        self.assertEqual(find("/x/other.so:" + direct), direct)
        self.assertEqual(find("/x/other.so " + direct), direct)
        self.assertEqual(find(os.path.join(self.prefix, "lib", "libtermux-exec-gone.so")), plain)
        self.assertEqual(find("/elsewhere/libtermux-exec.so"), plain)


class PlatformWarningsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.prefix = os.path.join(self.tmp.name, "usr")
        self.ld = os.path.join(self.prefix, "ld.so")
        os.makedirs(os.path.join(self.home, ".grok", "bin"))
        os.makedirs(self.prefix)
        open(self.ld, "w").close()
        open(os.path.join(self.home, ".grok", "bin", "agent-host"), "w").close()

    def warn(self, path, machine="aarch64"):
        return " | ".join(inst.platform_warnings(self.home, path, machine, self.prefix, self.ld))

    def test_ready(self):
        self.assertEqual(self.warn(self.home + "/.local/bin:/usr/bin"), "")

    def test_each_warning(self):
        good = self.home + "/.local/bin"
        self.assertIn("not aarch64", self.warn(good, "x86_64"))
        self.assertIn("not on PATH", self.warn("/usr/bin"))
        self.assertIn("Landlock guard", self.warn(good + ":" + self.home + "/.grok/bin"))
        self.assertIn("Landlock guard", self.warn(self.home + "/.grok/bin/:" + good))
        os.unlink(self.ld)
        self.assertIn("pkg install glibc-repo && pkg install glibc-runner", self.warn(good))
        os.unlink(os.path.join(self.home, ".grok", "bin", "agent-host"))
        self.assertIn("put the grok binary in place", self.warn(good))
        self.assertIn("runs only in Termux",
                      " ".join(inst.platform_warnings(self.home, good, "aarch64", self.prefix + "-gone", self.ld)))


class MainTest(unittest.TestCase):
    """install.main() end to end in a throwaway HOME (works off Termux too)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.gh = os.path.join(self.home, ".grok")
        self.cfg = os.path.join(self.gh, "config.toml")

    def main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inst.main(["--home", self.home, *args])
        return rc, out.getvalue()

    def mode(self, *parts):
        return stat.S_IMODE(os.stat(os.path.join(self.home, *parts)).st_mode)

    def test_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(inst.main(["--help"]), 0)
        self.assertIn("--uninstall", out.getvalue())

    def test_old_python_is_refused_after_argument_parsing(self):
        saved, inst.tomllib = inst.tomllib, None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(inst.main(["--help"]), 0)
            with self.assertRaises(SystemExit) as cm:
                inst.main(["--home", self.home])
            self.assertIn("3.11", str(cm.exception.code))
        finally:
            inst.tomllib = saved
        self.assertEqual(os.listdir(self.home), [])

    def test_dry_run_writes_nothing(self):
        rc, out = self.main("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("added [cli] auto_update", out)
        self.assertIn("dry run", out)
        self.assertEqual(os.listdir(self.home), [])

    def test_invalid_toml_writes_nothing(self):
        os.makedirs(self.gh)
        with open(self.cfg, "w") as f:
            f.write("[cli\n")
        with self.assertRaises(SystemExit) as cm:
            self.main()
        self.assertIn("not valid TOML", str(cm.exception.code))
        self.assertEqual(os.listdir(self.gh), ["config.toml"])

    def test_fresh_install_modes_and_backup(self):
        os.makedirs(self.gh, mode=0o755)
        with open(self.cfg, "w") as f:
            f.write(GROK_WRITTEN)
        os.chmod(self.cfg, 0o644)
        with open(os.path.join(self.gh, "auth.json"), "w") as f:
            f.write("{}")
        os.chmod(os.path.join(self.gh, "auth.json"), 0o644)
        old_umask = os.umask(0o022)
        try:
            rc, out = self.main()
        finally:
            os.umask(old_umask)
        self.assertEqual(rc, 0)
        self.assertEqual(self.mode(".grok"), 0o700)
        self.assertEqual(self.mode(".grok", "termux"), 0o700)
        self.assertEqual(self.mode(".grok", "config.toml"), 0o600)
        self.assertEqual(self.mode(".grok", "config.toml.bak-termux"), 0o600)
        self.assertEqual(self.mode(".grok", "auth.json"), 0o600)
        self.assertEqual(self.mode(".local", "bin", "grok"), 0o700)
        for h in inst.HELPERS:
            self.assertEqual(self.mode(".grok", "termux", h), 0o700)
        with open(os.path.join(self.gh, "config.toml.bak-termux")) as f:
            self.assertEqual(f.read(), GROK_WRITTEN)
        self.assertIn("installed wrapper", out)
        self.assertIn("is not on PATH", out)     # the throwaway HOME is not on PATH
        rc, out = self.main()                    # idempotent
        self.assertNotIn("install: added", out)

    def test_uninstall(self):
        self.main()
        with open(self.cfg) as f:
            installed = f.read()
        with open(self.cfg, "a") as f:
            f.write('\n[ui]\npermission_mode = "auto"\n')
        gld = os.path.join(self.home, "gld")
        os.symlink(inst.GLIBC_LD, gld)
        rc, out = self.main("--uninstall", "--dry-run")
        self.assertIn("would remove", out)
        self.assertTrue(os.path.exists(os.path.join(self.home, ".local", "bin", "grok")))
        with unittest.mock.patch.dict(os.environ, {"GROK_TERMUX_GLD": gld}):
            rc, out = self.main("--uninstall")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".local", "bin", "grok")))
        self.assertFalse(os.path.exists(os.path.join(self.gh, "termux")))
        self.assertFalse(os.path.lexists(gld))
        with open(self.cfg) as f:
            doc = tomllib.loads(f.read())
        self.assertEqual(doc["ui"], {"permission_mode": "auto"})
        self.assertNotIn("auto_update", doc.get("cli", {}))
        self.assertEqual(doc.get("env", {}), {})
        with open(self.cfg + ".bak-termux") as f:
            self.assertIn(installed, f.read())

    def fake_proxy(self):
        """A process whose command line names the installed proxy script, with its pidfile."""
        t = os.path.join(self.gh, "termux")
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                 os.path.join(t, "grok-dns-proxy.py")])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        with open(os.path.join(t, "proxy.pid"), "w") as f:
            f.write("%d 4242\n" % proc.pid)
        for _ in range(50):   # until /proc shows the final command line
            if inst.proxy_pid(t) == proc.pid:
                break
            time.sleep(0.05)
        self.assertEqual(inst.proxy_pid(t), proc.pid)
        return proc

    def test_changed_proxy_script_stops_the_running_proxy(self):
        self.main()
        installed = os.path.join(self.gh, "termux", "grok-dns-proxy.py")
        with open(installed, "a") as f:
            f.write("# an older version\n")
        proc = self.fake_proxy()
        rc, out = self.main("--dry-run")
        self.assertIn("would stop the loopback proxy (pid %d)" % proc.pid, out)
        self.assertIsNone(proc.poll())
        rc, out = self.main()
        self.assertEqual(rc, 0)
        self.assertIn("stopped the loopback proxy (pid %d)" % proc.pid, out)
        self.assertIsNotNone(proc.wait(5))
        self.assertTrue(inst.same_bytes(installed, os.path.join(HERE, "..", "libexec", "grok-dns-proxy.py")))

    def test_unchanged_proxy_script_keeps_the_running_proxy(self):
        self.main()
        proc = self.fake_proxy()
        rc, out = self.main("--dry-run")
        self.assertNotIn("loopback proxy", out)
        rc, out = self.main()
        self.assertNotIn("loopback proxy", out)
        self.assertIsNone(proc.poll())

    def test_uninstall_keeps_a_foreign_wrapper_and_loader_link(self):
        self.main()
        binpath = os.path.join(self.home, ".local", "bin", "grok")
        with open(binpath, "w") as f:
            f.write("#!/bin/sh\necho mine\n")
        gld = os.path.join(self.home, "gld")
        os.symlink("/elsewhere", gld)
        with unittest.mock.patch.dict(os.environ, {"GROK_TERMUX_GLD": gld}):
            rc, out = self.main("--uninstall")
        self.assertIn("not the installed wrapper", out)
        self.assertTrue(os.path.exists(binpath))
        self.assertTrue(os.path.lexists(gld))


if __name__ == "__main__":
    unittest.main()
