#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Exec a program with Landlock syscalls blocked by a seccomp filter (AArch64 only).

The filter makes landlock_create_ruleset/add_rule/restrict_self (444/445/446)
fail with ENOSYS for the program and every process it starts, and returns
ENOSYS for any non-AArch64 syscall ABI. It fails closed: nothing is executed
unless no_new_privs and the filter are confirmed active.

Usage:
  grok-seccomp-exec.py [--argv0 NAME] [--exec-lock-fd FD] -- PROGRAM [ARGS...]
  grok-seccomp-exec.py --selftest-uname      # proves the BPF builder on uname
  grok-seccomp-exec.py --selftest-landlock   # read-only ABI version query only
"""
import ctypes
import os
import sys

AUDIT_ARCH_AARCH64 = 0xC00000B7
PR_SET_NO_NEW_PRIVS = 38
SYS_SECCOMP = 277
SYS_EXECVE = 221
SYS_UNAME = 160
SECCOMP_SET_MODE_FILTER = 1
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_ERRNO = 0x00050000
ENOSYS = 38
LANDLOCK_SYSCALLS = (444, 445, 446)
LANDLOCK_CREATE_RULESET_VERSION = 1

BPF_LD_W_ABS = 0x20
BPF_JEQ_K = 0x15
BPF_RET_K = 0x06


class SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]


class SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]


libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


def die(msg):
    sys.stderr.write("grok-seccomp-exec: %s\n" % msg)
    sys.exit(97)


def build(blocked):
    ret_enosys = SECCOMP_RET_ERRNO | ENOSYS
    prog = [
        (BPF_LD_W_ABS, 0, 0, 4),                    # A = seccomp_data.arch
        (BPF_JEQ_K, 1, 0, AUDIT_ARCH_AARCH64),      # aarch64 -> skip next
        (BPF_RET_K, 0, 0, ret_enosys),              # any other ABI -> ENOSYS
        (BPF_LD_W_ABS, 0, 0, 0),                    # A = seccomp_data.nr
    ]
    n = len(blocked)
    for i, nr in enumerate(blocked):
        # match -> jump to the ENOSYS return after the remaining checks and ALLOW
        prog.append((BPF_JEQ_K, n - i, 0, nr))
    prog.append((BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW))
    prog.append((BPF_RET_K, 0, 0, ret_enosys))
    arr = (SockFilter * len(prog))(*[SockFilter(*p) for p in prog])
    return arr


def status_field(name):
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith(name + ":"):
                return line.split(":", 1)[1].strip()
    return None


def install(blocked):
    if os.uname().machine != "aarch64":
        die("refusing: not aarch64")
    before = status_field("Seccomp_filters")
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        die("prctl(PR_SET_NO_NEW_PRIVS) failed errno=%d" % ctypes.get_errno())
    arr = build(blocked)
    fprog = SockFprog(len(arr), ctypes.cast(arr, ctypes.POINTER(SockFilter)))
    rc = libc.syscall(SYS_SECCOMP, SECCOMP_SET_MODE_FILTER, 0, ctypes.byref(fprog))
    if rc != 0:
        die("seccomp(SET_MODE_FILTER) failed errno=%d" % ctypes.get_errno())
    if status_field("NoNewPrivs") != "1":
        die("NoNewPrivs not set after prctl")
    if status_field("Seccomp") != "2":
        die("Seccomp mode is not 2 after install")
    after = status_field("Seccomp_filters")
    if before is not None and after is not None and int(after) != int(before) + 1:
        die("Seccomp_filters did not increase (%s -> %s)" % (before, after))


def probe(nr, *args):
    ctypes.set_errno(0)
    rc = libc.syscall(nr, *args)
    return rc, ctypes.get_errno()


def selftest_uname():
    buf = ctypes.create_string_buffer(6 * 65)
    rc0, _ = probe(SYS_UNAME, buf)
    if rc0 != 0:
        die("uname baseline failed before filter")
    install((SYS_UNAME,))
    rc, err = probe(SYS_UNAME, buf)
    if rc == -1 and err == ENOSYS:
        print("selftest-uname: PASS (baseline 0, filtered -1 ENOSYS)")
        return 0
    print("selftest-uname: FAIL rc=%d errno=%d" % (rc, err))
    return 1


def selftest_landlock():
    # Install the real filter FIRST; only then issue the read-only ABI query.
    install(LANDLOCK_SYSCALLS)
    rc, err = probe(444, None, ctypes.c_size_t(0), ctypes.c_uint(LANDLOCK_CREATE_RULESET_VERSION))
    if rc == -1 and err == ENOSYS:
        print("selftest-landlock: PASS (version query -> -1 ENOSYS)")
        return 0
    print("selftest-landlock: FAIL rc=%d errno=%d" % (rc, err))
    return 1


def run(argv0, argv):
    prog = argv[0]
    if "/" not in prog:
        die("PROGRAM must be a path")
    install(LANDLOCK_SYSCALLS)
    args = [argv0 or prog] + argv[1:]
    c_argv = (ctypes.c_char_p * (len(args) + 1))(*[os.fsencode(a) for a in args], None)
    env = ["%s=%s" % kv for kv in os.environ.items()]
    c_env = (ctypes.c_char_p * (len(env) + 1))(*[os.fsencode(e) for e in env], None)
    # Raw execve: bypasses any LD_PRELOAD exec hook in this process; the
    # environment (including LD_PRELOAD) is passed on unchanged to the program.
    libc.syscall(SYS_EXECVE, os.fsencode(prog), c_argv, c_env)
    die("execve %s failed errno=%d" % (prog, ctypes.get_errno()))


def main():
    a = sys.argv[1:]
    if a == ["--selftest-uname"]:
        return selftest_uname()
    if a == ["--selftest-landlock"]:
        return selftest_landlock()
    argv0 = None
    if a[:1] == ["--argv0"] and len(a) >= 2:
        argv0, a = a[1], a[2:]
    if a[:1] == ["--exec-lock-fd"] and len(a) >= 2:
        # Keep the wrapper's shared installation lock until the kernel opens
        # PROGRAM, then release it on exec rather than holding it in grok.
        try:
            fd = int(a[1])
            if fd < 3:
                raise ValueError("expected a descriptor above stderr")
            os.set_inheritable(fd, False)
        except (ValueError, OverflowError, OSError):
            die("invalid exec lock descriptor")
        a = a[2:]
    if a[:1] != ["--"] or len(a) < 2:
        die("usage: grok-seccomp-exec.py [--argv0 NAME] [--exec-lock-fd FD] -- PROGRAM [ARGS...]")
    run(argv0, a[1:])


if __name__ == "__main__":
    sys.exit(main())
