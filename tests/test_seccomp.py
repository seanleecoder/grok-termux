"""grok-seccomp-exec.py: the BPF program, argument checks and (on aarch64) the filter itself.

Everything that installs a filter runs in a child process; the Landlock
syscalls are only ever issued after the filter is in place (--selftest-landlock).
"""
import importlib.util
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
EXEC = os.path.join(HERE, "..", "libexec", "grok-seccomp-exec.py")
spec = importlib.util.spec_from_file_location("grok_seccomp_exec", EXEC)
gs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gs)
AARCH64 = os.uname().machine == "aarch64"
SH = "/data/data/com.termux/files/usr/bin/sh" if os.path.exists("/data/data/com.termux/files/usr/bin/sh") else "/bin/sh"


def run_bpf(prog, arch, nr):
    """Interpret the three opcodes build() emits; return the filter's verdict."""
    pc = 0
    acc = 0
    data = {0: nr, 4: arch}
    while True:
        ins = prog[pc]
        code, jt, jf, k = ins.code, ins.jt, ins.jf, ins.k
        if code == gs.BPF_LD_W_ABS:
            acc = data[k]
            pc += 1
        elif code == gs.BPF_JEQ_K:
            pc += 1 + (jt if acc == k else jf)
        elif code == gs.BPF_RET_K:
            return k
        else:
            raise AssertionError("unexpected opcode %#x" % code)


def run(*args):
    return subprocess.run([sys.executable, "-I", "-B", EXEC, *args], capture_output=True, text=True, timeout=30)


class BpfTest(unittest.TestCase):
    def test_landlock_filter_verdicts(self):
        prog = gs.build(gs.LANDLOCK_SYSCALLS)
        enosys = gs.SECCOMP_RET_ERRNO | gs.ENOSYS
        for nr in gs.LANDLOCK_SYSCALLS:
            self.assertEqual(run_bpf(prog, gs.AUDIT_ARCH_AARCH64, nr), enosys, nr)
        for nr in (0, 63, 64, gs.SYS_EXECVE, gs.SYS_UNAME, 443, 447, 1000):
            self.assertEqual(run_bpf(prog, gs.AUDIT_ARCH_AARCH64, nr), gs.SECCOMP_RET_ALLOW, nr)
        for nr in (0, 444):  # any other ABI: ENOSYS
            self.assertEqual(run_bpf(prog, 0x40000028, nr), enosys)

    def test_single_syscall_filter(self):
        prog = gs.build((gs.SYS_UNAME,))
        self.assertEqual(run_bpf(prog, gs.AUDIT_ARCH_AARCH64, gs.SYS_UNAME), gs.SECCOMP_RET_ERRNO | gs.ENOSYS)
        self.assertEqual(run_bpf(prog, gs.AUDIT_ARCH_AARCH64, 444), gs.SECCOMP_RET_ALLOW)


class ArgumentTest(unittest.TestCase):
    def test_usage_errors_run_nothing(self):
        for args, msg in ((["--", "true"], "must be a path"),
                          (["--exec-lock-fd", "2", "--", SH], "invalid exec lock"),
                          (["--exec-lock-fd", "x", "--", SH], "invalid exec lock"),
                          (["--exec-lock-fd", "99999999999999999999", "--", SH], "invalid exec lock"),
                          ([SH, "-c", "true"], "usage"),
                          (["--"], "usage"),
                          ([], "usage")):
            p = run(*args)
            self.assertEqual(p.returncode, 97, args)
            self.assertIn(msg, p.stderr, args)

    def test_refuses_other_architectures_before_any_filter(self):
        # The machine check precedes prctl/seccomp, so this runs in-process safely.
        fake = os.uname_result(("Linux", "h", "r", "v", "x86_64"))
        with mock.patch.object(gs.os, "uname", return_value=fake), \
                mock.patch.object(gs, "libc") as libc, \
                mock.patch.object(gs.sys, "stderr") as err:
            with self.assertRaises(SystemExit) as cm:
                gs.install(gs.LANDLOCK_SYSCALLS)
        self.assertEqual(cm.exception.code, 97)
        self.assertIn("not aarch64", "".join(c.args[0] for c in err.write.call_args_list))
        libc.prctl.assert_not_called()
        libc.syscall.assert_not_called()


@unittest.skipUnless(AARCH64, "the filter is AArch64 only")
class FilterTest(unittest.TestCase):
    def test_selftests(self):
        for flag in ("--selftest-uname", "--selftest-landlock"):
            p = run(flag)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("PASS", p.stdout)

    def test_exec_runs_filtered_with_argv0_and_environment(self):
        p = subprocess.run([sys.executable, "-I", "-B", EXEC, "--argv0", "named", "--", SH, "-c",
                            'echo "$0 $MARK"; grep -E "^(NoNewPrivs|Seccomp):" /proc/self/status'],
                           capture_output=True, text=True, timeout=30, env=dict(os.environ, MARK="kept"))
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.split("\n")
        self.assertEqual(lines[0], "named kept")
        self.assertRegex(p.stdout, r"NoNewPrivs:\s*1")
        self.assertRegex(p.stdout, r"Seccomp:\s*2")

    def test_exec_lock_fd_is_not_inherited(self):
        r, w = os.pipe()
        try:
            p = subprocess.run([sys.executable, "-I", "-B", EXEC, "--exec-lock-fd", str(w), "--", SH, "-c",
                                "[ -e /proc/self/fd/%d ] && echo open || echo closed" % w],
                               capture_output=True, text=True, timeout=30, pass_fds=(w,))
        finally:
            os.close(r)
            os.close(w)
        self.assertEqual(p.stdout.strip(), "closed", p.stderr)


if __name__ == "__main__":
    unittest.main()
