"""The executable scripts run through their own #! line.

Linux passes everything after the interpreter path as one argument, so
`python3 -I -B` in a #! line fails ("Unknown option: - "); flags must be
combined (`-IB`).
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PYTHON = "/data/data/com.termux/files/usr/bin/python3"
BASH = "/data/data/com.termux/files/usr/bin/bash"
SCRIPTS = ["install.py", "libexec/grok-dns-proxy.py", "libexec/grok-seccomp-exec.py",
           "libexec/interp-patch.py", "tests/make_elf.py"]


def shebang(rel):
    with open(os.path.join(REPO, rel), "rb") as f:
        return f.readline().decode().rstrip("\n")


class ShebangTest(unittest.TestCase):
    def test_python_shebangs_have_one_argument(self):
        for rel in SCRIPTS:
            line = shebang(rel)
            self.assertTrue(line.startswith("#!" + PYTHON), rel)
            self.assertLessEqual(len(line[2:].split()), 2, "%s: %r" % (rel, line))
            self.assertTrue(os.access(os.path.join(REPO, rel), os.X_OK), rel)

    def test_wrapper_shebang(self):
        self.assertEqual(shebang("bin/grok"), "#!" + BASH)

    @unittest.skipUnless(os.access(PYTHON, os.X_OK), "Termux python3 not present")
    def test_scripts_run_through_their_shebang(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        runs = [
            (["install.py", "--dry-run", "--home", d], 0),
            (["libexec/grok-dns-proxy.py", "--help"], 0),
            (["libexec/interp-patch.py"], 1),                     # usage error
            (["libexec/grok-seccomp-exec.py"], 97),               # usage error
            (["tests/make_elf.py", os.path.join(d, "elf")], 0),
        ]
        for argv, want in runs:
            p = subprocess.run([os.path.join(REPO, argv[0])] + argv[1:], capture_output=True, text=True,
                               timeout=30, env={"HOME": d, "PATH": "/usr/bin:/bin"})
            self.assertNotIn("Unknown option", p.stderr, argv)
            self.assertEqual(p.returncode, want, (argv, p.stderr))
        self.assertTrue(os.path.exists(os.path.join(d, "elf")))


if __name__ == "__main__":
    unittest.main()
