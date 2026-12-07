"""Integration tests of bin/grok with a fake grok binary in a throwaway HOME.

The fake binary is a bash script started through the real seccomp launcher;
the loader link goes to a temporary path (GROK_TERMUX_GLD), and the real
proxy helper is started in the throwaway HOME and stopped afterwards.
"""
import fcntl
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import make_elf  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PREFIX = "/data/data/com.termux/files/usr"
BASH = PREFIX + "/bin/bash"
GLIBC_LD = PREFIX + "/glibc/lib/ld-linux-aarch64.so.1"
TEST_GLD = "/data/data/com.termux/gldt"  # never the real /data/data/com.termux/gld
TERMUX_READY = (os.uname().machine == "aarch64" and os.access(BASH, os.X_OK) and os.path.exists(GLIBC_LD)
                and os.access("/data/data/com.termux", os.W_OK))
SKIP_REASON = ("needs Termux on aarch64 with glibc-runner (%s, %s) and a writable /data/data/com.termux"
               % (BASH, GLIBC_LD))
# Any termux-exec library the device has; the wrapper must drop it either way.
TERMUX_EXEC = next((p for p in (PREFIX + "/lib/" + n for n in (
    "libtermux-exec-direct-ld-preload.so", "libtermux-exec-ld-preload.so", "libtermux-exec.so"))
    if os.path.exists(p)), PREFIX + "/lib/libtermux-exec-ld-preload.so")

FAKE = r"""#!/data/data/com.termux/files/usr/bin/bash
V=@VERSION@
echo "$*" >> "$HOME/calls.log"
[ -n "${FAKE_LOG_ENV:-}" ] && echo "$1 LD_PRELOAD=${LD_PRELOAD:-} GROK_SANDBOX=${GROK_SANDBOX:-} GROK_DISABLE_AUTOUPDATER=${GROK_DISABLE_AUTOUPDATER:-}" >> "$HOME/env.log"
case "${1:-}" in
  --version)
    [ -e "$HOME/.grok/downloads/broken-$V" ] && exit 1
    echo "grok $V (fake) [unified]" ;;
  local-admission)
    d="$HOME/.grok/runtime/hash-$V"
    [ -n "${FAKE_NESTED_RT:-}" ] && d="$HOME/.grok/runtime/sub/hash-$V"
    mkdir -p "$d/node/bin" "$d/deno/bin"
    [ -f "$d/node/bin/node" ] || @PY@ -I -B @MAKE_ELF@ "$d/node/bin/node"
    [ -f "$d/deno/bin/deno" ] || @PY@ -I -B @MAKE_ELF@ "$d/deno/bin/deno"
    [ "${FAKE_UNPACK_OUTPUT:-}" != missing ] && echo "$d"
    case "${FAKE_UNPACK_OUTPUT:-}" in
      trailing|missing) echo "unpack completed" ;;
      ambiguous) echo "$HOME/.grok/runtime/hash-leftover" ;;
    esac ;;
  agent-host)
    if [ "$V" = 2.0.0 ] && [ -n "${FAKE_WARM_FAIL:-}" ]; then exit 1; fi
    exit 0 ;;
  leader) exit 0 ;;
  update)
    if [ -n "${FAKE_CLOBBER:-}" ]; then
      echo '#!/bin/sh' > "$HOME/.local/bin/grok.new" && mv -f "$HOME/.local/bin/grok.new" "$HOME/.local/bin/grok"
    fi
    case "${FAKE_UPDATE:-none}" in
      none) echo "already up to date" ;;
      good|bad)
        n=agent-host-2.0.0-linux-aarch64
        [ -n "${FAKE_SAME_NAME:-}" ] && n=agent-host-1.0.0-linux-aarch64
        if [ -z "${FAKE_REUSE_DOWNLOAD:-}" ]; then
          sed "s/^V=.*/V=2.0.0/" "$0" > "$HOME/.grok/downloads/$n.tmp.$$"
          chmod 755 "$HOME/.grok/downloads/$n.tmp.$$"
          mv -Tf "$HOME/.grok/downloads/$n.tmp.$$" "$HOME/.grok/downloads/$n"
        fi
        [ "$FAKE_UPDATE" = bad ] && touch "$HOME/.grok/downloads/broken-2.0.0"
        [ -n "${FAKE_PRUNE:-}" ] && rm -f "$HOME/.grok/downloads/agent-host-1.0.0-linux-aarch64"
        if [ -n "${FAKE_PAUSE_BEFORE_LINK:-}" ]; then
          touch "$HOME/update-selected"
          while [ ! -e "$HOME/release" ]; do sleep 0.02; done
        fi
        ln -sfn "../downloads/$n" "$HOME/.grok/bin/agent-host"
        [ -n "${FAKE_PAUSE_BEFORE_LINK:-}" ] && touch "$HOME/update-linked"
        if [ -n "${FAKE_PAUSE_UPDATE:-}" ]; then
          touch "$HOME/update-selected"
          while [ ! -e "$HOME/release" ]; do sleep 0.02; done
        fi ;;
    esac ;;
  hold)
    touch "$HOME/grok-started"
    while [ ! -e "$HOME/release" ]; do sleep 0.02; done ;;
  *)
    echo "ARGS $*"
    grep -E '^(NoNewPrivs|Seccomp):' /proc/self/status
    env | grep -E '^(GROK_SANDBOX|HTTPS_PROXY|NO_PROXY|LD_PRELOAD|NODE_USE_ENV_PROXY)=' | sort ;;
esac
"""


STUB_LAUNCHER = r"""import os, sys
a = sys.argv[1:]
if a == ["--selftest-uname"]:
    print("selftest-uname: PASS")
    sys.exit(0)
if a == ["--selftest-landlock"]:
    print("selftest-landlock: FAIL rc=0 errno=0")
    sys.exit(1)
with open(os.path.join(os.environ["HOME"], "stub.log"), "a") as f:
    f.write(" ".join(a) + "\n")
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def read(path):
    with open(path) as f:
        return f.read()


@unittest.skipUnless(TERMUX_READY, SKIP_REASON)
class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="gw")
        self.gh = os.path.join(self.home, ".grok")
        self.t = os.path.join(self.gh, "termux")
        self.active = Path(self.gh, "bin", "agent-host")
        self.pending = Path(self.t, "update.pending")
        os.makedirs(os.path.join(self.gh, "downloads"))
        os.makedirs(os.path.join(self.gh, "bin"))
        self.write_fake("1.0.0")
        os.symlink("../downloads/agent-host-1.0.0-linux-aarch64", os.path.join(self.gh, "bin", "agent-host"))
        # The link must fit the 26-character PT_INTERP field: a test-only short path.
        self.gld = TEST_GLD
        if os.path.lexists(self.gld):
            os.unlink(self.gld)
        self.env = {"HOME": self.home, "PATH": os.path.join(self.home, ".local", "bin") + ":" + os.environ["PATH"],
                    "TMPDIR": os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp"),
                    "GROK_TERMUX_GLD": self.gld, "LD_PRELOAD": TERMUX_EXEC}
        subprocess.run([sys.executable, "-I", "-B", os.path.join(REPO, "install.py")],
                       env=self.env, check=True, capture_output=True)

    def tearDown(self):
        self.stop_proxy()
        if os.path.lexists(TEST_GLD):
            os.unlink(TEST_GLD)
        shutil.rmtree(self.home, ignore_errors=True)

    def write_fake(self, version):
        p = os.path.join(self.gh, "downloads", "agent-host-%s-linux-aarch64" % version)
        text = (FAKE.replace("@VERSION@", version).replace("@PY@", sys.executable)
                .replace("@MAKE_ELF@", os.path.join(HERE, "make_elf.py")))
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, 0o755)

    def grok_process(self, *args, extra=None):
        env = dict(self.env, **(extra or {}))
        return subprocess.Popen([os.path.join(self.home, ".local", "bin", "grok"), *args], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                                start_new_session=True)

    def kill_group(self, child):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            child.kill()
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.wait(timeout=5)

    def grok(self, *args, extra=None, check=True):
        with self.grok_process(*args, extra=extra) as child:
            try:
                stdout, stderr = child.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                self.kill_group(child)
                raise
            p = subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)
        if check and p.returncode != 0:
            self.fail("grok %s -> %d\n%s\n%s" % (args, p.returncode, p.stdout, p.stderr))
        return p

    def proxy_pids(self):
        out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
        return [int(l.split()[0]) for l in out.splitlines()
                if os.path.join(self.t, "grok-dns-proxy.py") in l]

    def stop_proxy(self):
        for pid in self.proxy_pids():
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        time.sleep(0.2)

    def calls(self):
        try:
            return read(os.path.join(self.home, "calls.log")).splitlines()
        except FileNotFoundError:
            return []

    def node(self, version="1.0.0"):
        return os.path.join(self.gh, "runtime", "hash-" + version, "node", "bin", "node")

    def interp(self, path):
        return subprocess.run([sys.executable, "-I", "-B", os.path.join(REPO, "libexec", "interp-patch.py"),
                               "--check", path, self.gld], capture_output=True, text=True).stdout.strip()

    def download(self, version):
        return Path(self.gh, "downloads", f"agent-host-{version}-linux-aarch64")

    def override_tool(self, name, condition):
        command = shutil.which(name, path=self.env["PATH"])
        self.assertIsNotNone(command)
        directory = Path(self.home, "test-bin")
        directory.mkdir(exist_ok=True)
        shim = directory / name
        shim.write_text(f'#!{BASH}\n{condition}\nexec {shlex.quote(command)} "$@"\n')
        shim.chmod(0o755)
        self.env["PATH"] = f'{directory}:{self.env["PATH"]}'
        return shim

    def wait_for_fixture(self, name):
        path = Path(self.home, name)
        deadline = time.monotonic() + 10
        while not path.exists():
            if time.monotonic() >= deadline:
                self.fail(f"fixture did not create {path}")
            time.sleep(0.02)

    # --- normal start -------------------------------------------------------------------
    def test_run_is_guarded_patched_and_proxied(self):
        out = self.grok("hello").stdout
        self.assertIn("ARGS hello", out)
        self.assertIn("NoNewPrivs:\t1", out)
        self.assertIn("Seccomp:\t2", out)
        self.assertIn("GROK_SANDBOX=off", out)
        self.assertRegex(out, r"HTTPS_PROXY=http://127\.0\.0\.1:\d+")
        self.assertIn("NO_PROXY=127.0.0.1,localhost,::1", out)
        self.assertNotIn("LD_PRELOAD=", out)
        self.assertNotIn("NODE_USE_ENV_PROXY", out)
        self.assertEqual(os.readlink(self.gld), "/data/data/com.termux/files/usr/glibc/lib/ld-linux-aarch64.so.1")
        self.assertEqual(self.interp(self.node()), self.gld)
        self.assertEqual(len(self.proxy_pids()), 1)

    def test_repeat_start_resolves_runtime_without_rewriting_patched_node(self):
        self.grok("a")
        os.chmod(self.node(), 0o555)
        before = os.stat(self.node())
        self.grok("b")
        after = os.stat(self.node())
        self.assertEqual((after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                         (before.st_size, before.st_mtime_ns, before.st_ctime_ns))
        self.assertEqual(sum(c.startswith("local-admission") for c in self.calls()), 2)

    def test_deleted_runtime_is_unpacked_and_patched_again(self):
        self.grok("a")
        shutil.rmtree(os.path.join(self.gh, "runtime"))
        self.grok("b")
        self.assertEqual(self.interp(self.node()), self.gld)

    def test_existing_no_proxy_is_kept(self):
        out = self.grok("x", extra={"NO_PROXY": "corp.example"}).stdout
        self.assertIn("NO_PROXY=corp.example,127.0.0.1,localhost,::1", out)

    # --- proxy lifecycle ----------------------------------------------------------------
    def test_concurrent_starts_share_one_proxy(self):
        env = dict(self.env)
        procs = [subprocess.Popen([os.path.join(self.home, ".local", "bin", "grok"), "p%d" % i], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  stdin=subprocess.DEVNULL) for i in range(4)]
        outs = [p.communicate(timeout=60) for p in procs]
        for p, (o, e) in zip(procs, outs):
            self.assertEqual(p.returncode, 0, e)
        ports = {l for o, _ in outs for l in o.splitlines() if l.startswith("HTTPS_PROXY=")}
        self.assertEqual(len(ports), 1, ports)
        self.assertEqual(len(self.proxy_pids()), 1)
        self.assertEqual(sum(c.startswith("local-admission") for c in self.calls()), len(procs))
        self.assertEqual(self.interp(self.node()), self.gld)

    def test_running_grok_and_proxy_do_not_keep_installation_lock(self):
        with self.grok_process("hold") as child:
            try:
                self.wait_for_fixture("grok-started")
                directory = os.open(self.t, os.O_RDONLY)
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(directory)
            finally:
                Path(self.home, "release").touch()
                child.communicate(timeout=10)

    def test_killed_proxy_comes_back_on_same_port(self):
        self.grok("a")
        port1 = read(os.path.join(self.t, "proxy.port")).strip()
        self.stop_proxy()
        self.grok("b")
        self.assertEqual(read(os.path.join(self.t, "proxy.port")).strip(), port1)
        self.assertFalse(any(c.startswith("leader") for c in self.calls()))

    def test_occupied_port_moves_and_restarts_leader(self):
        self.grok("a")
        port1 = int(read(os.path.join(self.t, "proxy.port")))
        self.stop_proxy()
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port1))
        blocker.listen(1)
        try:
            self.grok("b")
        finally:
            blocker.close()
        port2 = int(read(os.path.join(self.t, "proxy.port")))
        self.assertNotEqual(port1, port2)
        self.assertIn("leader kill", self.calls())

    def test_stale_pidfile_with_foreign_pid_is_rejected(self):
        self.grok("a")
        self.stop_proxy()
        listener = socket.socket()   # the port answers, so only the cmdline check can reject it
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        try:
            with open(os.path.join(self.t, "proxy.pid"), "w") as f:
                f.write("%d %d\n" % (os.getpid(), listener.getsockname()[1]))
            self.grok("b")
        finally:
            listener.close()
        pid = int(read(os.path.join(self.t, "proxy.pid")).split()[0])
        self.assertNotEqual(pid, os.getpid())
        self.assertIn(pid, self.proxy_pids())

    def test_early_guarded_runs_have_base_env(self):
        extra = {"FAKE_LOG_ENV": "1"}
        self.grok("--termux-status", extra=extra)
        self.grok("a", extra=extra)
        lines = read(os.path.join(self.home, "env.log")).splitlines()
        self.assertTrue(any(l.startswith("--version ") for l in lines), lines)
        self.assertTrue(any(l.startswith("local-admission ") for l in lines), lines)
        for l in lines:
            self.assertIn("LD_PRELOAD= ", l)
            self.assertIn("GROK_SANDBOX=off ", l)
            self.assertTrue(l.endswith("GROK_DISABLE_AUTOUPDATER=1"), l)

    def test_unpatchable_leftover_runtime_does_not_block_start(self):
        self.grok("a")
        new_node = os.path.join(self.gh, "runtime", "hash-2.0.0", "node", "bin", "node")
        os.makedirs(os.path.dirname(new_node))
        with open(new_node, "wb") as f:
            f.write(make_elf.build("/lib/ld-musl-aarch64.so.1"))
        old_node = os.path.join(self.gh, "runtime", "hash-old", "node", "bin", "node")
        os.makedirs(os.path.dirname(old_node))
        with open(old_node, "wb") as f:
            f.write(make_elf.build()[:40])
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "good"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("1.0.0", os.readlink(os.path.join(self.gh, "bin", "agent-host")))
        self.assertIn("ARGS b", self.grok("b").stdout)

    def test_nested_runtime_dir_is_patched(self):
        self.grok("initial")
        self.grok("a", extra={"FAKE_NESTED_RT": "1"})
        node = os.path.join(self.gh, "runtime", "sub", "hash-1.0.0", "node", "bin", "node")
        self.assertEqual(self.interp(node), self.gld)
        self.assertEqual(self.interp(self.node()), self.gld)

    def test_unpack_uses_reported_runtime_with_other_directories_present(self):
        leftover = Path(self.node("leftover"))
        leftover.parent.mkdir(parents=True)
        leftover.write_bytes(make_elf.build())
        newer = time.time() + 100
        os.utime(leftover.parents[2], (newer, newer))

        for output, message in (("missing", "did not report"), ("ambiguous", "multiple runtime directories")):
            with self.subTest(output=output):
                p = self.grok("normal", extra={"FAKE_UNPACK_OUTPUT": output}, check=False)
                self.assertEqual(p.returncode, 1)
                self.assertIn(message, p.stderr)
                self.assertNotEqual(self.interp(self.node()), self.gld)
                self.assertNotEqual(self.interp(leftover), self.gld)
        self.assertNotIn("normal", self.calls())
        self.grok("normal", extra={"FAKE_UNPACK_OUTPUT": "trailing"})
        self.assertEqual(self.interp(self.node()), self.gld)
        self.assertNotEqual(self.interp(leftover), self.gld)

    # --- status / rollback / update -----------------------------------------------------
    def test_status_fails_and_skips_grok_when_selftest_fails(self):
        with open(os.path.join(self.t, "grok-seccomp-exec.py"), "w") as f:
            f.write(STUB_LAUNCHER)   # never starts grok: logs and exits
        p = self.grok("--termux-status", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("selftest-landlock: FAIL", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.home, "stub.log")))   # grok was not started

    def test_status_reports_missing_binary(self):
        self.download("1.0.0").chmod(0o644)
        p = self.grok("--termux-status", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("(NOT executable)", p.stdout)
        self.download("1.0.0").unlink()
        p = self.grok("--termux-status", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("binary:   MISSING", p.stdout)
        self.assertNotIn("--version", self.calls())

    def test_rollback_to_broken_candidate_keeps_current(self):
        self.grok("a")
        self.write_fake("2.0.0")
        open(os.path.join(self.gh, "downloads", "broken-2.0.0"), "w").close()
        newest = time.time() + 100
        os.utime(os.path.join(self.gh, "downloads", "agent-host-2.0.0-linux-aarch64"), (newest, newest))
        p = self.grok("--termux-rollback", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("1.0.0", os.readlink(os.path.join(self.gh, "bin", "agent-host")))

    def test_rollback_uses_validated_backup_when_download_differs(self):
        self.write_fake("0.9.0")
        download = self.download("0.9.0")
        backup = Path(self.t, "rollback", download.name)
        backup.parent.mkdir()
        shutil.copy2(download, backup)
        newest = time.time() + 100
        os.utime(backup, (newest, newest))
        download.write_text("#!/system/bin/sh\nexit 1\n")
        self.grok("--termux-rollback")
        self.assertEqual(download.read_bytes(), backup.read_bytes())
        self.assertEqual(self.active.resolve(), download.resolve())
        self.assertEqual(list(download.parent.glob(".rollback.*")), [])

    def test_rollback_cleans_temporary_link_when_activation_fails(self):
        self.write_fake("0.9.0")
        self.override_tool("mv", '[[ "${@: -1}" != "$HOME/.grok/bin/agent-host" ]] || exit 1')
        p = self.grok("--termux-rollback", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.active.resolve(), self.download("1.0.0").resolve())
        self.assertEqual(list(self.active.parent.glob("agent-host.tmp.*")), [])

    def test_update_keeps_and_uses_backup_of_current(self):
        self.grok("a")
        dl = os.path.join(self.gh, "downloads", "agent-host-1.0.0-linux-aarch64")
        original = read(dl)
        os.utime(dl, (time.time() - 1000, time.time() - 1000))
        os.makedirs(os.path.join(self.t, "rollback"))
        for v in ("1.1.0", "1.2.0"):   # two backups newer than the current binary
            with open(os.path.join(self.t, "rollback", "agent-host-%s-linux-aarch64" % v), "w") as f:
                f.write("#!/bin/sh\n")
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "bad", "FAKE_PRUNE": "1"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("1.0.0", os.readlink(os.path.join(self.gh, "bin", "agent-host")))
        self.assertEqual(read(dl), original)
        self.assertFalse(os.path.exists(os.path.join(self.gh, "downloads", "agent-host-2.0.0-linux-aarch64")))

    def test_failed_update_restore_kills_rejected_leader(self):
        self.grok("a")
        self.grok("--termux-update", extra={"FAKE_UPDATE": "bad"}, check=False)
        calls = self.calls()
        self.assertIn("leader kill", calls[calls.index("agent-host warm"):])

    def test_status_is_read_only(self):
        p = self.grok("--termux-status")
        self.assertIn("proxy:    not running", p.stdout)
        self.assertIn("selftest-landlock: PASS", p.stdout)
        self.assertEqual(self.proxy_pids(), [])
        self.assertFalse(os.path.exists(self.gld))
        self.assertFalse(any(c.startswith("local-admission") for c in self.calls()))

    def test_rollback_recovers_from_dangling_binary(self):
        self.grok("a")
        self.write_fake("0.9.0")
        old = os.path.join(self.gh, "downloads", "agent-host-0.9.0-linux-aarch64")
        os.utime(old, (time.time() - 100, time.time() - 100))
        os.remove(os.path.join(self.gh, "downloads", "agent-host-1.0.0-linux-aarch64"))
        p = self.grok("--termux-rollback")
        self.assertIn("switched to agent-host-0.9.0", p.stderr)
        self.assertIn("0.9.0", os.readlink(os.path.join(self.gh, "bin", "agent-host")))
        self.assertEqual(self.interp(self.node("0.9.0")), self.gld)

    def test_update_good(self):
        self.grok("a")
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "good"})
        self.assertIn("updated to agent-host-2.0.0", p.stderr)
        self.assertEqual(self.interp(self.node("2.0.0")), self.gld)
        self.assertTrue(os.path.exists(os.path.join(self.t, "rollback", "agent-host-1.0.0-linux-aarch64")))
        calls = self.calls()
        self.assertLess(calls.index("leader kill"), max(i for i, c in enumerate(calls) if c.startswith("local-admission")))

    def test_update_bad_is_restored(self):
        self.grok("a")
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "bad"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("restoring agent-host-1.0.0", p.stderr)
        self.assertIn("1.0.0", os.readlink(os.path.join(self.gh, "bin", "agent-host")))

    def test_rejected_update_preserves_preexisting_download(self):
        self.write_fake("2.0.0")
        cached = self.download("2.0.0").read_bytes()
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "good", "FAKE_REUSE_DOWNLOAD": "1",
                                               "FAKE_WARM_FAIL": "1"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.active.resolve(), self.download("1.0.0").resolve())
        self.assertEqual(self.download("2.0.0").read_bytes(), cached)

    def test_same_name_rejection_preserves_the_restored_download(self):
        download = self.download("1.0.0")
        original = download.read_bytes()
        other = Path(self.gh, "previous", download.name)
        other.parent.mkdir()
        download.rename(other)
        self.active.unlink()
        self.active.symlink_to(other)
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "bad", "FAKE_SAME_NAME": "1"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(download.read_bytes(), original)
        self.assertEqual(self.active.resolve(), download.resolve())
        self.assertIn("grok 1.0.0", self.grok("--version").stdout)

    def test_update_recovery_can_activate_the_backup_directly(self):
        old = self.download("1.0.0")
        self.override_tool("cp", '[[ "${@: -1}" != */downloads/.rollback.*/* ]] || exit 1')
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "bad", "FAKE_PRUNE": "1"}, check=False)
        self.assertEqual(p.returncode, 1)
        self.assertFalse(old.exists())
        self.assertEqual(self.active.resolve(), Path(self.t, "rollback", old.name).resolve())
        self.assertFalse(self.pending.exists())
        self.assertIn("grok 1.0.0", self.grok("--version").stdout)

    def test_pending_recovery_blocks_concurrent_start_retry_and_status(self):
        backup = Path(self.t, "rollback", self.download("1.0.0").name)
        shim = self.override_tool("mv", '[[ "${@: -1}" != "$HOME/.grok/bin/agent-host" ]] || exit 1')
        copy_shim = self.override_tool("cp", '[[ "${@: -1}" != */downloads/.rollback.*/* ]] || exit 1')
        options = {"FAKE_UPDATE": "bad", "FAKE_SAME_NAME": "1", "FAKE_PAUSE_UPDATE": "1"}
        with self.grok_process("--termux-update", extra=options) as update:
            try:
                self.wait_for_fixture("update-selected")
                marker = self.pending.read_bytes()
                previous = backup.read_bytes()
                with self.grok_process("concurrent") as concurrent:
                    Path(self.home, "release").touch()
                    _, start_error = concurrent.communicate(timeout=10)
                    self.assertEqual(concurrent.returncode, 1)
                    self.assertIn("update recovery pending", start_error)
                _, update_error = update.communicate(timeout=10)
                self.assertEqual(update.returncode, 1)
                self.assertIn("update recovery pending", update_error)
            finally:
                Path(self.home, "release").touch()
                update.communicate(timeout=10)
        calls = self.calls()
        self.assertNotIn("concurrent", calls)
        for command in ("--termux-update", "--termux-status"):
            p = self.grok(command, check=False)
            self.assertEqual(p.returncode, 1)
            self.assertIn("update recovery pending", p.stderr)
        self.assertEqual(self.calls(), calls)
        self.assertEqual(self.pending.read_bytes(), marker)
        self.assertEqual(backup.read_bytes(), previous)
        shim.unlink()
        copy_shim.unlink()
        self.grok("--termux-rollback")
        self.assertFalse(self.pending.exists())
        self.assertIn("grok 1.0.0", self.grok("--version").stdout)

    def test_update_that_pruned_old_download_rolls_back_from_backup(self):
        self.grok("a")
        self.grok("--termux-update", extra={"FAKE_UPDATE": "good", "FAKE_PRUNE": "1"})
        self.assertFalse(os.path.exists(os.path.join(self.gh, "downloads", "agent-host-1.0.0-linux-aarch64")))
        p = self.grok("--termux-rollback")
        self.assertIn("switched to agent-host-1.0.0", p.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.gh, "downloads", "agent-host-1.0.0-linux-aarch64")))

    def test_update_restores_clobbered_wrapper_even_without_new_version(self):
        self.grok("a")
        p = self.grok("--termux-update", extra={"FAKE_UPDATE": "none", "FAKE_CLOBBER": "1"}, check=False)
        self.assertIn("restored the guarded wrapper", p.stderr)
        self.assertEqual(read(os.path.join(self.home, ".local", "bin", "grok")),
                         read(os.path.join(REPO, "bin", "grok")))

    def test_interrupted_backup_leftover_does_not_displace_older_backup(self):
        self.grok("a")
        rollback = Path(self.t, "rollback")
        rollback.mkdir()
        older = rollback / "agent-host-0.9.0-linux-aarch64"
        older.write_text("#!/bin/sh\n")
        older.chmod(0o755)
        os.utime(older, (time.time() - 1000, time.time() - 1000))
        leftover = rollback / "agent-host-1.0.0-linux-aarch64.Ab12Cd34"   # mktemp name of a killed copy
        leftover.write_text("partial")
        self.grok("--termux-update", extra={"FAKE_UPDATE": "good"})
        self.assertTrue(older.exists())
        self.assertFalse(leftover.exists())

    def test_rollback_waits_for_an_updater_that_outlived_its_wrapper(self):
        self.grok("a")
        options = {"FAKE_UPDATE": "bad", "FAKE_PAUSE_BEFORE_LINK": "1"}
        with self.grok_process("--termux-update", extra=options) as update:
            try:
                self.wait_for_fixture("update-selected")
                update.kill()   # the wrapper alone, as subprocess.run(timeout=...) does
                update.wait(timeout=10)
                fd = os.open(self.t, os.O_RDONLY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                with self.grok_process("--termux-rollback") as rollback:
                    try:
                        time.sleep(0.5)
                        self.assertIsNone(rollback.poll())
                        Path(self.home, "release").touch()
                        _, error = rollback.communicate(timeout=30)
                        self.assertEqual(rollback.returncode, 0, error)
                    finally:
                        if rollback.poll() is None:
                            self.kill_group(rollback)
                self.wait_for_fixture("update-linked")
            finally:
                Path(self.home, "release").touch()
                self.kill_group(update)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.active.resolve(), self.download("1.0.0").resolve())
        self.assertIn("grok 1.0.0", self.grok("--version").stdout)

    def test_contended_lock_reports_the_wait(self):
        fd = os.open(self.t, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.grok_process("--termux-status") as status:
                try:
                    ready, _, _ = select.select([status.stderr], [], [], 10)
                    self.assertTrue(ready, "no notice while waiting for the lock")
                    self.assertIn("waiting for another grok operation", status.stderr.readline())
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    status.communicate(timeout=30)
                    self.assertEqual(status.returncode, 0)
                finally:
                    if status.poll() is None:
                        self.kill_group(status)
        finally:
            os.close(fd)

    def test_rollback_keeps_stdout_clean(self):
        self.write_fake("0.9.0")
        p = self.grok("--termux-rollback")
        self.assertIn("switched to agent-host-0.9.0", p.stderr)
        self.assertEqual(p.stdout, "")

    def test_status_reports_version(self):
        p = self.grok("--termux-status")
        self.assertRegex(p.stdout, r"^grok-termux \d+\.\d+\.\d+\n")
        self.assertIn("proxy auth: off", p.stdout)

    # --- proxy authentication --------------------------------------------------------
    def connect_status(self, port, extra=b""):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n%s\r\n" % extra)
            return s.recv(200).split(b"\r\n", 1)[0].decode()

    def proxy_args(self):
        pids = self.proxy_pids()
        self.assertEqual(len(pids), 1)
        with open("/proc/%d/cmdline" % pids[0], "rb") as f:
            return f.read().split(b"\0")

    def test_proxy_auth_on_and_off(self):
        self.grok("a")
        token_file = os.path.join(self.t, "proxy.token")
        p = self.grok("--termux-proxy-auth", "on")
        self.assertIn("proxy authentication on", p.stderr)
        self.assertIn("leader kill", self.calls())
        self.assertEqual(self.proxy_pids(), [])               # the old proxy was stopped
        self.assertEqual(os.stat(token_file).st_mode & 0o777, 0o600)
        token = read(token_file).strip()
        self.assertRegex(token, r"^[A-Za-z0-9]{32}$")

        out = self.grok("b").stdout
        port = int(read(os.path.join(self.t, "proxy.port")))
        self.assertIn("HTTPS_PROXY=http://grok:%s@127.0.0.1:%d\n" % (token, port), out)
        self.assertIn(b"--auth-file", self.proxy_args())
        self.assertIn("407", self.connect_status(port))
        status = self.grok("--termux-status").stdout
        self.assertIn("proxy auth: on", status)
        self.assertNotIn(token, status)
        self.grok("--termux-proxy-auth", "on")                 # idempotent: same token
        self.assertEqual(read(token_file).strip(), token)

        self.grok("--termux-proxy-auth", "off")
        self.assertFalse(os.path.exists(token_file))
        out = self.grok("c").stdout
        self.assertRegex(out, r"HTTPS_PROXY=http://127\.0\.0\.1:\d+\n")
        self.assertNotIn(b"--auth-file", self.proxy_args())

    def test_proxy_in_the_other_mode_is_replaced_at_start(self):
        self.grok("a")
        Path(self.t, "proxy.token").write_text("A" * 32 + "\n")   # switched without the command
        out = self.grok("b").stdout
        self.assertIn("HTTPS_PROXY=http://grok:%s@" % ("A" * 32), out)
        self.assertIn(b"--auth-file", self.proxy_args())
        self.assertIn("leader kill", self.calls())   # the old leader had the old URL

    def test_proxy_auth_usage(self):
        p = self.grok("--termux-proxy-auth", "maybe", check=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("usage: grok --termux-proxy-auth on|off", p.stderr)

    def test_status_reports_nested_runtime(self):
        self.grok("a", extra={"FAKE_NESTED_RT": "1"})
        p = self.grok("--termux-status")
        self.assertIn("runtime:  sub/hash-1.0.0 node/bin/node patched", p.stdout)


if __name__ == "__main__":
    unittest.main()
