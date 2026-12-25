"""install.py in a throwaway HOME."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

REPO = Path(__file__).resolve().parents[1]
GROK_WRITTEN = '[cli]\nchannel = "unified"\n\n[ui]\npermission_mode = "auto"\n'


class InstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="gi")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.termux = self.home / ".grok/termux"
        self.config = self.home / ".grok/config.toml"

    def install(self, *args, code=0):
        p = subprocess.run([sys.executable, "-I", "-B", str(REPO / "install.py"), *args], capture_output=True,
                           text=True, timeout=30, env={"HOME": str(self.home), "PATH": os.environ["PATH"]})
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def library(self):
        """An existing library name on any machine: the check only looks at the file."""
        path = self.home / "libtermux-exec-test.so"
        path.touch()
        return path

    def settings(self, output):
        """The printed snippet: everything after the message that ends in a colon."""
        return output.split("if there is one:\n", 1)[1]

    def test_help_and_unknown_options_install_nothing(self):
        self.assertIn("config.toml", self.install("--help"))
        self.install("--uninstall", code=2)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_copies_files_and_never_edits_the_config(self):
        self.config.parent.mkdir(mode=0o755)
        self.config.write_text(GROK_WRITTEN)
        output = self.install(code=1)
        self.assertEqual(self.config.read_text(), GROK_WRITTEN)
        self.assertEqual({p.name for p in self.termux.iterdir()},
                         {"grok-seccomp-exec.py", "interp-patch.py", "grok-dns-proxy.py", "grok-wrapper.bak"})
        command = self.home / ".local/bin/grok"
        self.assertEqual(command.read_bytes(), (REPO / "bin/grok").read_bytes())
        self.assertEqual((self.termux / "grok-wrapper.bak").read_bytes(), command.read_bytes())
        for path in (command, self.home / ".grok", self.termux, self.termux / "grok-dns-proxy.py"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700, path)
        self.assertEqual(tomllib.loads(self.settings(output))["cli"], {"auto_update": False})

    def test_the_printed_settings_satisfy_the_check(self):
        printed = tomllib.loads(self.settings(self.install(code=1)))
        self.assertEqual(sorted(printed["env"]), ["HTTPS_PROXY", "LD_PRELOAD", "NODE_USE_ENV_PROXY", "https_proxy"])
        text = 'env = { LD_PRELOAD = "%s", HTTPS_PROXY = "", https_proxy = "", NODE_USE_ENV_PROXY = "" }\n'
        self.config.write_text(text % self.library() + "cli.auto_update = false\n")
        self.assertNotIn("not ready", self.install())
        self.config.write_text((text % self.library()).replace('HTTPS_PROXY = ""', 'HTTPS_PROXY = "http://x"', 1)
                               + "cli.auto_update = true\n")
        self.assertEqual(tomllib.loads(self.settings(self.install(code=1))),
                         {"cli": {"auto_update": False}, "env": {"HTTPS_PROXY": ""}})

    def test_the_library_termux_chose_is_suggested(self):
        lib = "/data/data/com.termux/files/usr/lib/"
        for preload, expected in ((lib + "libtermux-exec-direct-ld-preload.so", "libtermux-exec-direct-ld-preload.so"),
                                  ("/other/libtermux-exec.so", "libtermux-exec-ld-preload.so")):
            self.assertEqual(self.suggest(preload), lib + expected)

    def suggest(self, preload):
        code = "import runpy, sys; print(runpy.run_path(sys.argv[1])['termux_exec'](sys.argv[2]))"
        return subprocess.run([sys.executable, "-I", "-B", "-c", code, str(REPO / "install.py"), preload],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_a_broken_config_is_reported(self):
        self.config.parent.mkdir()
        for text in ("[cli\n", 'env = "x"\n'):
            self.config.write_text(text)
            self.assertIn("cannot check", self.install(code=1))

    def test_only_a_changed_proxy_script_stops_the_running_proxy(self):
        self.install(code=1)
        proxy = self.termux / "grok-dns-proxy.py"
        child = subprocess.Popen([sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()", str(proxy)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(child.communicate)
        self.addCleanup(child.kill)
        child.stdout.readline()
        (self.termux / "proxy.pid").write_text("%d 4242\n" % child.pid)
        self.assertNotIn("stopped", self.install(code=1))
        self.assertIsNone(child.poll())
        proxy.write_text("# an older version\n")
        self.assertIn("stopped the loopback proxy", self.install(code=1))
        self.assertNotEqual(child.wait(5), 0)

    def test_a_stale_pidfile_never_stops_another_process(self):
        self.install(code=1)
        other = subprocess.Popen([sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(other.communicate)
        self.addCleanup(other.kill)
        other.stdout.readline()
        (self.termux / "proxy.pid").write_text("%d 4242\n" % other.pid)
        (self.termux / "grok-dns-proxy.py").write_text("# an older version\n")
        self.assertNotIn("stopped", self.install(code=1))
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
