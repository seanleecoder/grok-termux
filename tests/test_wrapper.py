"""Integration tests of bin/grok with a fake grok binary in a throwaway HOME.

The fake binary is a bash script started through the real seccomp launcher;
the loader link goes to a temporary path (GROK_TERMUX_GLD), and the real
proxy helper is started in the throwaway HOME and stopped afterwards.
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BASH = "/data/data/com.termux/files/usr/bin/bash"
TEST_GLD = "/data/data/com.termux/gldt"  # never the real /data/data/com.termux/gld

FAKE = r"""#!/data/data/com.termux/files/usr/bin/bash
V=@VERSION@
echo "$*" >> "$HOME/calls.log"
case "${1:-}" in
  --version)
    [ -e "$HOME/.grok/downloads/broken-$V" ] && exit 1
    echo "grok $V (fake) [unified]" ;;
  local-admission)
    d="$HOME/.grok/runtime/hash-$V"
    mkdir -p "$d/node/bin" "$d/deno/bin"
    [ -f "$d/node/bin/node" ] || @PY@ -I -B @MAKE_ELF@ "$d/node/bin/node"
    [ -f "$d/deno/bin/deno" ] || @PY@ -I -B @MAKE_ELF@ "$d/deno/bin/deno"
    echo "$d" ;;
  agent-host) exit 0 ;;
  leader) exit 0 ;;
  update)
    if [ -n "${FAKE_CLOBBER:-}" ]; then
      echo '#!/bin/sh' > "$HOME/.local/bin/grok.new" && mv -f "$HOME/.local/bin/grok.new" "$HOME/.local/bin/grok"
    fi
    case "${FAKE_UPDATE:-none}" in
      none) echo "already up to date" ;;
      good|bad)
        n=agent-host-2.0.0-linux-aarch64
        sed "s/^V=.*/V=2.0.0/" "$0" > "$HOME/.grok/downloads/$n"
        chmod 755 "$HOME/.grok/downloads/$n"
        [ "$FAKE_UPDATE" = bad ] && touch "$HOME/.grok/downloads/broken-2.0.0"
        [ -n "${FAKE_PRUNE:-}" ] && rm -f "$HOME/.grok/downloads/agent-host-1.0.0-linux-aarch64"
        ln -sfn "../downloads/$n" "$HOME/.grok/bin/agent-host" ;;
    esac ;;
  *)
    echo "ARGS $*"
    grep -E '^(NoNewPrivs|Seccomp):' /proc/self/status
    env | grep -E '^(GROK_SANDBOX|HTTPS_PROXY|NO_PROXY|LD_PRELOAD|NODE_USE_ENV_PROXY)=' | sort ;;
esac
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


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="gw")
        self.gh = os.path.join(self.home, ".grok")
        self.t = os.path.join(self.gh, "termux")
        os.makedirs(os.path.join(self.gh, "downloads"))
        os.makedirs(os.path.join(self.gh, "bin"))
        self.write_fake("1.0.0")
        os.symlink("../downloads/agent-host-1.0.0-linux-aarch64", os.path.join(self.gh, "bin", "agent-host"))
        subprocess.run([sys.executable, "-I", "-B", os.path.join(REPO, "install.py"), "--home", self.home],
                       check=True, capture_output=True)
        # The link must fit the 26-character PT_INTERP field: a test-only short path.
        self.gld = TEST_GLD
        if os.path.lexists(self.gld):
            os.unlink(self.gld)
        self.env = {"HOME": self.home, "PATH": os.path.join(self.home, ".local", "bin") + ":" + os.environ["PATH"],
                    "TMPDIR": os.environ.get("TMPDIR", "/data/data/com.termux/files/usr/tmp"),
                    "GROK_TERMUX_GLD": self.gld, "LD_PRELOAD": "/data/data/com.termux/files/usr/lib/libtermux-exec-direct-ld-preload.so"}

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

    def grok(self, *args, extra=None, check=True):
        env = dict(self.env, **(extra or {}))
        p = subprocess.run([os.path.join(self.home, ".local", "bin", "grok"), *args], env=env,
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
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

    def test_second_start_does_not_unpack_again(self):
        self.grok("a")
        self.grok("b")
        self.assertEqual(sum(1 for c in self.calls() if c.startswith("local-admission")), 1)

    def test_deleted_runtime_is_unpacked_and_patched_again(self):
        self.grok("a")
        shutil.rmtree(os.path.join(self.gh, "runtime"))
        self.grok("b")
        self.assertEqual(self.interp(self.node()), self.gld)

    def test_existing_no_proxy_is_kept(self):
        out = self.grok("x", extra={"NO_PROXY": "corp.example"}).stdout
        self.assertIn("NO_PROXY=corp.example,127.0.0.1,localhost,::1", out)

    def test_node_env_proxy_opt_in(self):
        open(os.path.join(self.t, "node-env-proxy"), "w").close()
        self.assertIn("NODE_USE_ENV_PROXY=1", self.grok("x").stdout)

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
        self.assertEqual(sum(1 for c in self.calls() if c.startswith("local-admission")), 1)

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
        with open(os.path.join(self.t, "proxy.pid"), "w") as f:
            f.write("%d %d\n" % (os.getpid(), free_port()))
        self.grok("b")
        pid = int(read(os.path.join(self.t, "proxy.pid")).split()[0])
        self.assertNotEqual(pid, os.getpid())
        self.assertIn(pid, self.proxy_pids())

    # --- status / rollback / update -----------------------------------------------------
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


if __name__ == "__main__":
    unittest.main()
