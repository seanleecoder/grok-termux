import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import make_elf  # noqa: E402

PATCHER = os.path.join(HERE, "..", "libexec", "interp-patch.py")
NEW = "/data/data/com.termux/gld"


def run(*args):
    p = subprocess.run([sys.executable, "-I", "-B", PATCHER, *args],
                       capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


class InterpPatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.elf = os.path.join(self.dir, "node")
        with open(self.elf, "wb") as f:
            f.write(make_elf.build())
        os.utime(self.elf, ns=(1_000_000_000_000_000_000, 1_234_567_890_123_456_789))
        self.st = os.stat(self.elf)

    def test_patch_keeps_size_and_mtime(self):
        rc, out, _ = run(self.elf, NEW)
        self.assertEqual(rc, 0)
        self.assertIn("patched", out)
        st = os.stat(self.elf)
        self.assertEqual(st.st_size, self.st.st_size)
        self.assertEqual(st.st_mtime_ns, self.st.st_mtime_ns)
        rc, out, _ = run("--check", self.elf, NEW)
        self.assertEqual((rc, out.strip()), (0, NEW))

    def test_already_patched_is_never_opened_for_writing(self):
        self.assertEqual(run(self.elf, NEW)[0], 0)
        os.chmod(self.elf, 0o555)  # any open for writing would now fail
        rc, out, err = run(self.elf, NEW)
        self.assertEqual(rc, 0, err)
        self.assertIn("already patched", out)

    def test_check_reports_unpatched(self):
        rc, out, _ = run("--check", self.elf, NEW)
        self.assertEqual(rc, 4)
        self.assertEqual(out.strip(), "/lib/ld-linux-aarch64.so.1")

    def test_unexpected_interpreter_is_not_touched(self):
        with open(self.elf, "wb") as f:
            f.write(make_elf.build("/system/bin/linker64"))
        before = read_bytes(self.elf)
        rc, _, err = run(self.elf, NEW)
        self.assertEqual(rc, 3)
        self.assertIn("expected", err)
        self.assertEqual(read_bytes(self.elf), before)

    def test_too_long_is_refused(self):
        rc, _, err = run(self.elf, "/" + "x" * 40)
        self.assertEqual(rc, 1)
        self.assertIn("longer", err)

    def test_not_elf_and_bounds(self):
        bad = os.path.join(self.dir, "bad")
        with open(bad, "wb") as f:
            f.write(b"#!/bin/sh\n")
        self.assertEqual(run(bad, NEW)[0], 3)
        trunc = os.path.join(self.dir, "trunc")
        with open(trunc, "wb") as f:
            f.write(make_elf.build()[:130])  # PT_INTERP points past the end
        rc, _, err = run(trunc, NEW)
        self.assertEqual(rc, 3)
        self.assertIn("out of bounds", err)

    def test_missing_expect_value_exits_cleanly(self):
        rc, _, err = run(self.elf, NEW, "--expect")
        self.assertEqual(rc, 1)
        self.assertIn("usage", err)
        self.assertNotIn("Traceback", err)

    def test_scan_lists_other_glibc_programs(self):
        rt = os.path.join(self.dir, "rt")
        for rel in ("node/bin/node", "deno/bin/deno", "cursor-worker/cursorsandbox", "extra/bin/tool"):
            p = os.path.join(rt, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            make_elf.main([p])
        rc, out, _ = run("--scan", rt)
        self.assertEqual(rc, 0)
        self.assertEqual(out.split(), ["extra/bin/tool"])


if __name__ == "__main__":
    unittest.main()
