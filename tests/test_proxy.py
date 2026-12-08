import asyncio
import base64
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = os.path.join(HERE, "..", "libexec", "grok-dns-proxy.py")
spec = importlib.util.spec_from_file_location("grok_dns_proxy", PROXY)
gp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gp)


def read(path):
    with open(path) as f:
        return f.read()


class AddressFilterTest(unittest.TestCase):
    def test_is_global(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "192.168.1.10", "10.0.0.1",
                   "172.16.0.1", "169.254.1.1", "fe80::1%wlan0", "fd00::1", "0.0.0.0",
                   "224.0.0.1", "100.64.0.1", "not-an-ip"):
            self.assertFalse(gp.is_global_ip(ip), ip)
        for ip in ("1.1.1.1", "2606:4700::6812:1250", "::ffff:1.1.1.1"):
            self.assertTrue(gp.is_global_ip(ip), ip)

    def test_nat64_is_judged_by_its_ipv4_address(self):
        # RFC 6052 well-known prefix: Python itself calls all of these global.
        for ip in ("64:ff9b::7f00:1", "64:ff9b::c0a8:101", "64:ff9b::a00:1", "64:ff9b::",
                   "64:ff9b::e000:1", "64:ff9b::a9fe:101", "64:ff9b:1::a00:1"):
            self.assertFalse(gp.is_global_ip(ip), ip)
        for ip in ("64:ff9b::35c:81b7", "64:ff9b::101:101"):
            self.assertTrue(gp.is_global_ip(ip), ip)


class InterleaveTest(unittest.TestCase):
    def test_families_alternate_from_the_first_one(self):
        v6 = ["2001:db8::1", "2001:db8::2", "2001:db8::3"]
        v4 = ["192.0.2.1", "192.0.2.2", "192.0.2.3"]
        self.assertEqual(gp.interleave_addrs(v6 + v4),
                         ["2001:db8::1", "192.0.2.1", "2001:db8::2", "192.0.2.2", "2001:db8::3", "192.0.2.3"])
        self.assertEqual(gp.interleave_addrs(v4[:1] + v6 + v4[1:]),
                         ["192.0.2.1", "2001:db8::1", "192.0.2.2", "2001:db8::2", "192.0.2.3", "2001:db8::3"])
        self.assertEqual(gp.interleave_addrs(v6[:1] + v4), ["2001:db8::1", "192.0.2.1", "192.0.2.2", "192.0.2.3"])
        self.assertEqual(gp.interleave_addrs(v4), v4)
        self.assertEqual(gp.interleave_addrs([]), [])

    def test_capped(self):
        addrs = ["192.0.2.%d" % i for i in range(1, 40)]
        self.assertEqual(gp.interleave_addrs(addrs), addrs[:gp.MAX_CONNECT_ADDRS])


class FakeWriter:
    def __init__(self, ip):
        self.ip = ip
        self.transport = Mock()


class ConnectAnyTest(unittest.IsolatedAsyncioTestCase):
    """connect_any with dial() replaced: no socket is opened."""

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.log_path = os.path.join(d, "log")
        self.enterContext(patch.multiple(gp, LOG_PATH=self.log_path, CONNECT_STAGGER=0.05, CONNECT_TIMEOUT=5.0))
        self.dialed, self.cancelled, self.writers = [], [], []

    def fake_dial(self, behaviour):
        async def dial(ip, port):
            self.dialed.append(ip)
            try:
                result = await behaviour(ip)
            except asyncio.CancelledError:
                self.cancelled.append(ip)
                raise
            return result
        return dial

    def connected(self, ip):
        w = FakeWriter(ip)
        self.writers.append(w)
        return (Mock(), w)

    def log_lines(self):
        return read(self.log_path).splitlines() if os.path.exists(self.log_path) else []

    async def race(self, addrs, behaviour):
        with patch.object(gp, "dial", self.fake_dial(behaviour)):
            start = time.monotonic()
            result = await gp.connect_any("host.test", 443, addrs)
            return result, time.monotonic() - start

    async def test_dead_ipv6_falls_back_to_ipv4_at_once(self):
        async def behaviour(ip):
            if ":" in ip:
                await asyncio.sleep(100)   # black-holed, as on a broken NAT64 path
            return self.connected(ip)
        result, took = await self.race(["64:ff9b::1", "64:ff9b::2", "64:ff9b::3", "192.0.2.1"], behaviour)
        self.assertEqual(result[1].ip, "192.0.2.1")
        self.assertLess(took, 1)
        self.assertEqual(self.dialed, ["64:ff9b::1", "192.0.2.1"])
        self.assertEqual(self.cancelled, ["64:ff9b::1"])
        self.assertEqual(self.log_lines(), [])      # a cancelled loser is not a failure

    async def test_a_failure_starts_the_next_attempt_without_waiting(self):
        async def behaviour(ip):
            if ip == "2001:db8::1":
                raise ConnectionRefusedError()
            return self.connected(ip)
        with patch.object(gp, "CONNECT_STAGGER", 5.0):
            result, took = await self.race(["2001:db8::1", "192.0.2.1"], behaviour)
        self.assertEqual(result[1].ip, "192.0.2.1")
        self.assertLess(took, 1)
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(
            "connect host.test:443 via 192.0.2.1 after 1 failed (2001:db8::1: ConnectionRefusedError)"), lines)

    async def test_one_deadline_for_the_whole_race(self):
        async def behaviour(ip):
            await asyncio.sleep(100)
        addrs = ["2001:db8::1", "2001:db8::2", "192.0.2.1"]
        with patch.object(gp, "CONNECT_TIMEOUT", 0.3):
            result, took = await self.race(addrs, behaviour)
        self.assertIsNone(result)
        self.assertLess(took, 1)                    # not 3 x CONNECT_TIMEOUT
        self.assertEqual(sorted(self.cancelled), sorted(addrs))
        lines = self.log_lines()
        self.assertEqual([l.split(" ", 1)[1] for l in lines],
                         ["connect host.test:443 via %s failed: TimeoutError" % ip
                          for ip in ["2001:db8::1", "192.0.2.1", "2001:db8::2"]])

    async def test_only_started_attempts_are_logged_at_the_deadline(self):
        async def behaviour(ip):
            await asyncio.sleep(100)
        addrs = ["192.0.2.%d" % i for i in range(1, 11)]
        with patch.multiple(gp, CONNECT_TIMEOUT=0.12, CONNECT_STAGGER=0.05):
            result, _ = await self.race(addrs, behaviour)
        self.assertIsNone(result)
        self.assertLess(len(self.dialed), len(addrs))
        logged = [l.split(" via ")[1].split(" ")[0] for l in self.log_lines()]
        self.assertEqual(logged, self.dialed)

    async def test_all_fail_logs_each_address(self):
        async def behaviour(ip):
            raise OSError("unreachable")
        result, _ = await self.race(["2001:db8::1", "192.0.2.1"], behaviour)
        self.assertIsNone(result)
        self.assertEqual([l.split(" ", 1)[1] for l in self.log_lines()],
                         ["connect host.test:443 via 2001:db8::1 failed: OSError",
                          "connect host.test:443 via 192.0.2.1 failed: OSError"])

    async def test_a_second_connection_is_aborted(self):
        both = asyncio.Event()

        async def behaviour(ip):
            if len(self.dialed) == 2:
                both.set()
            await both.wait()
            return self.connected(ip)
        with patch.object(gp, "CONNECT_STAGGER", 0.01):
            result, _ = await self.race(["2001:db8::1", "192.0.2.1"], behaviour)
        self.assertEqual(len(self.writers), 2)
        loser = [w for w in self.writers if w is not result[1]]
        self.assertEqual(len(loser), 1)
        loser[0].transport.abort.assert_called_once()
        result[1].transport.abort.assert_not_called()

    async def test_cancelling_the_race_cancels_every_attempt(self):
        async def behaviour(ip):
            await asyncio.sleep(100)
        with patch.object(gp, "dial", self.fake_dial(behaviour)):
            task = asyncio.create_task(gp.connect_any("host.test", 443, ["2001:db8::1", "192.0.2.1", "192.0.2.2"]))
            while len(self.dialed) < 3:
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(sorted(self.cancelled), sorted(self.dialed))
        self.assertEqual(self.log_lines(), [])

    async def test_dial_uses_the_literal_address(self):
        with patch.object(gp.asyncio, "open_connection", AsyncMock(return_value=("r", "w"))) as oc:
            self.assertEqual(await gp.dial("2001:db8::1", 443), ("r", "w"))
            self.assertEqual(await gp.dial("192.0.2.1", 443), ("r", "w"))
        self.assertEqual(oc.await_args_list[0].args, ("2001:db8::1", 443))
        self.assertEqual(oc.await_args_list[0].kwargs, {"family": socket.AF_INET6, "flags": socket.AI_NUMERICHOST})
        self.assertEqual(oc.await_args_list[1].kwargs["family"], socket.AF_INET)


async def read_status(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head.split(b"\r\n", 1)[0].decode()


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = (gp.ALLOW_IP, set(gp.ALLOWED_PORTS), gp.IDLE_TIMEOUT, gp.POLL, gp.AUTH_TOKEN)
        self.mode = "echo"
        self.upstream_gone = asyncio.Event()
        self.upstream = await asyncio.start_server(self.serve_upstream, "127.0.0.1", 0)
        self.up_port = self.upstream.sockets[0].getsockname()[1]
        ready = asyncio.get_running_loop().create_future()
        self.proxy_task = asyncio.ensure_future(gp.serve(0, ready=ready.set_result))
        self.port = await asyncio.wait_for(ready, 5)

    async def asyncTearDown(self):
        self.proxy_task.cancel()
        try:
            await self.proxy_task
        except BaseException:
            pass
        self.upstream.close()
        gp.ALLOW_IP, gp.ALLOWED_PORTS, gp.IDLE_TIMEOUT, gp.POLL, gp.AUTH_TOKEN = self.saved

    async def serve_upstream(self, r, w):
        try:
            if self.mode == "echo":          # echo until EOF, then send a trailer and close
                data = b""
                while True:
                    chunk = await r.read(65536)
                    if not chunk:
                        break
                    data += chunk
                w.write(b"ECHO:" + data)
                await w.drain()
            elif self.mode == "stream":      # server-only stream for a while
                for i in range(8):
                    w.write(b"chunk%d;" % i)
                    await w.drain()
                    await asyncio.sleep(0.3)
            elif self.mode == "silent":
                await asyncio.sleep(10)
            elif self.mode == "flood":       # write until the proxy drops the connection
                try:
                    while True:
                        w.write(b"x" * 65536)
                        await w.drain()
                except (ConnectionError, OSError):
                    self.upstream_gone.set()
        finally:
            w.close()

    def allow_local(self):
        gp.ALLOW_IP = lambda ip: True
        gp.ALLOWED_PORTS = {self.up_port}

    async def connect(self, target, extra=b""):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            w.write(b"CONNECT %s HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (target.encode(), target.encode(), extra))
            await w.drain()
            return r, w, await read_status(r)
        except BaseException:
            w.close()
            raise

    async def test_refuses_non_connect(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(b"GET http://x/ HTTP/1.1\r\n\r\n")
        self.assertIn("405", await read_status(r))
        w.close()

    async def test_auth_token_required_when_set(self):
        self.allow_local()
        gp.AUTH_TOKEN = b"0123456789abcdefTOKEN"
        target = "127.0.0.1:%d" % self.up_port
        good = b"Proxy-Authorization: Basic %s\r\n" % base64.b64encode(b"grok:" + gp.AUTH_TOKEN)
        for extra in (b"", b"Proxy-Authorization: Basic %s\r\n" % base64.b64encode(b"grok:wrong"),
                      b"Proxy-Authorization: Bearer %s\r\n" % gp.AUTH_TOKEN,
                      b"Proxy-Authorization: Basic !!notbase64\r\n"):
            _, w, status = await self.connect(target, extra)
            self.assertIn("407", status, extra)
            w.close()
        r, w, status = await self.connect(target, good.replace(b"Proxy-Authorization", b"proxy-AUTHORIZATION"))
        self.assertIn("200", status)
        w.write(b"hi")
        w.write_eof()
        self.assertEqual(await asyncio.wait_for(r.read(), 5), b"ECHO:hi")
        w.close()

    async def test_no_auth_by_default(self):
        self.allow_local()
        _, w, status = await self.connect("127.0.0.1:%d" % self.up_port)
        self.assertIn("200", status)
        w.close()

    async def test_refuses_other_ports(self):
        _, w, status = await self.connect("example.com:80")
        self.assertIn("403", status)
        w.close()

    async def test_refuses_loopback_and_lan(self):
        for target in ("127.0.0.1:443", "localhost:443", "[::1]:443",
                       "[::ffff:127.0.0.1]:443", "192.168.1.10:443"):
            _, w, status = await self.connect(target)
            self.assertIn("403", status, target)
            w.close()

    async def test_falls_back_past_dead_addresses_end_to_end(self):
        self.allow_local()
        real_dial = gp.dial

        async def dial(ip, port):
            if ip != "127.0.0.1":
                await asyncio.sleep(100)   # unreachable NAT64 / IPv6 addresses
            return await real_dial(ip, port)
        resolved = AsyncMock(return_value=["64:ff9b::1", "64:ff9b::2", "64:ff9b::3", "127.0.0.1"])
        with patch.multiple(gp, dial=dial, resolve=resolved, CONNECT_STAGGER=0.05):
            start = time.monotonic()
            r, w, status = await self.connect("host.test:%d" % self.up_port)
            self.assertIn("200", status)
            self.assertLess(time.monotonic() - start, 1)
            w.write(b"hi")
            w.write_eof()
            self.assertEqual(await asyncio.wait_for(r.read(), 5), b"ECHO:hi")
            w.close()

    async def test_non_global_answers_are_never_dialed(self):
        gp.ALLOWED_PORTS = {self.up_port}
        dial = AsyncMock()
        resolved = AsyncMock(return_value=["127.0.0.1", "64:ff9b::7f00:1", "192.168.1.1"])
        with patch.multiple(gp, dial=dial, resolve=resolved):
            _, w, status = await self.connect("host.test:%d" % self.up_port)
            self.assertIn("403", status)
            w.close()
        dial.assert_not_awaited()

    async def test_half_close_delivers_full_response(self):
        self.allow_local()
        r, w, status = await self.connect("127.0.0.1:%d" % self.up_port)
        self.assertIn("200", status)
        w.write(b"hello")
        await w.drain()
        w.write_eof()
        self.assertEqual(await asyncio.wait_for(r.read(), 5), b"ECHO:hello")
        w.close()

    async def test_one_way_stream_outlives_idle_timeout(self):
        self.allow_local()
        gp.IDLE_TIMEOUT, gp.POLL = 1.0, 0.1
        self.mode = "stream"
        r, w, status = await self.connect("127.0.0.1:%d" % self.up_port)
        self.assertIn("200", status)
        t0 = time.monotonic()
        data = await asyncio.wait_for(r.read(), 10)   # client never writes
        self.assertGreater(time.monotonic() - t0, 1.5)
        self.assertEqual(data, b"".join(b"chunk%d;" % i for i in range(8)))
        w.close()

    async def test_idle_tunnel_closes(self):
        self.allow_local()
        gp.IDLE_TIMEOUT, gp.POLL = 0.5, 0.1
        self.mode = "silent"
        r, w, status = await self.connect("127.0.0.1:%d" % self.up_port)
        self.assertIn("200", status)
        t0 = time.monotonic()
        self.assertEqual(await asyncio.wait_for(r.read(), 5), b"")
        self.assertLess(time.monotonic() - t0, 3)
        w.close()


    async def test_stalled_reader_after_half_close_is_closed(self):
        self.allow_local()
        gp.IDLE_TIMEOUT, gp.POLL = 0.5, 0.1
        self.mode = "flood"
        r, w, status = await self.connect("127.0.0.1:%d" % self.up_port)
        self.assertIn("200", status)
        w.write_eof()                    # client half-closes and never reads again
        await asyncio.wait_for(self.upstream_gone.wait(), 10)
        w.close()

    async def test_reverse_progress_keeps_a_blocked_drain_alive(self):
        gp.IDLE_TIMEOUT, gp.POLL = 0.25, 0.02
        entered = asyncio.Event()
        released = asyncio.Event()

        async def stalled():
            entered.set()
            await released.wait()

        outgoing = Mock(drain=AsyncMock(side_effect=stalled), can_write_eof=Mock(return_value=False))
        incoming = Mock(drain=AsyncMock(), can_write_eof=Mock(return_value=False))
        source = asyncio.StreamReader()
        reverse = asyncio.StreamReader()
        last = [time.monotonic()]
        source.feed_data(b"blocked")
        source.feed_eof()
        tasks = [asyncio.create_task(gp.pump(source, outgoing, last)),
                 asyncio.create_task(gp.pump(reverse, incoming, last))]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for _ in range(12):
                reverse.feed_data(b"progress")
                await asyncio.sleep(0.03)
            self.assertFalse(tasks[0].done())
            self.assertGreater(incoming.drain.await_count, 1)
            released.set()
            reverse.feed_eof()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_silent_connections_and_slot_limit(self):
        self.allow_local()
        saved = gp.MAX_TUNNELS, gp.SLOT_WAIT_TIMEOUT
        gp.MAX_TUNNELS = 2
        gp.SLOT_WAIT_TIMEOUT = 0.15
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(gp.serve(0, ready=ready.set_result))
        writers = []
        try:
            port = await asyncio.wait_for(ready, 5)
            for _ in range(3):           # connected, no request yet
                writers.append((await asyncio.open_connection("127.0.0.1", port))[1])
            target = b"127.0.0.1:%d" % self.up_port
            statuses = []
            for _ in range(3):
                r, w = await asyncio.open_connection("127.0.0.1", port)
                writers.append(w)
                w.write(b"CONNECT " + target + b" HTTP/1.1\r\n\r\n")
                await w.drain()
                statuses.append(await read_status(r))
            self.assertIn("200", statuses[0])
            self.assertIn("200", statuses[1])
            self.assertIn("503", statuses[2])
        finally:
            gp.MAX_TUNNELS, gp.SLOT_WAIT_TIMEOUT = saved
            for w in writers:
                w.close()
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    async def test_userinfo_target_is_refused_before_logging(self):
        self.allow_local()
        fd, log_path = tempfile.mkstemp()
        os.close(fd)
        target = f"dummy-user:dummy-pass@127.0.0.1:{self.up_port}"   # placeholders, not credentials
        writers = []
        try:
            with patch.multiple(gp, LOG_PATH=log_path, MAX_TUNNELS=1, SLOT_WAIT_TIMEOUT=0.1):
                _, writer, status = await self.connect(target)   # idle proxy
                writers.append(writer)
                self.assertIn("403", status)
                ready = asyncio.get_running_loop().create_future()
                proxy = asyncio.create_task(gp.serve(0, ready=ready.set_result))
                try:
                    self.port = await asyncio.wait_for(ready, 5)
                    _, held, status = await self.connect(f"127.0.0.1:{self.up_port}")
                    writers.append(held)
                    self.assertIn("200", status)
                    _, writer, status = await self.connect(target)   # every slot taken
                    writers.append(writer)
                    self.assertIn("403", status)
                finally:
                    proxy.cancel()
                    await asyncio.gather(proxy, return_exceptions=True)
            text = read(log_path)
            self.assertNotIn("dummy-user", text)
            self.assertNotIn("dummy-pass", text)
        finally:
            for writer in writers:
                writer.close()
            os.unlink(log_path)

    async def test_burst_waits_for_a_slot_and_caps_the_queue(self):
        self.allow_local()
        with patch.multiple(gp, MAX_TUNNELS=1, MAX_SLOT_WAITERS=1):
            slots = gp.TunnelSlots()
            ready = asyncio.get_running_loop().create_future()
            with patch.object(gp, "TunnelSlots", return_value=slots):
                proxy = asyncio.create_task(gp.serve(0, ready=ready.set_result))
                self.port = await asyncio.wait_for(ready, 5)
            target = f"127.0.0.1:{self.up_port}"
            writers = []
            waiting = None

            async def wait_for_queue():
                while slots.waiters != 1:
                    await asyncio.sleep(0.01)

            try:
                _, first, status = await self.connect(target)
                writers.append(first)
                self.assertIn("200", status)
                waiting = asyncio.create_task(self.connect(target))
                await asyncio.wait_for(wait_for_queue(), 1)
                _, overflow, status = await self.connect(target)
                writers.append(overflow)
                self.assertIn("503", status)
                first.write_eof()
                _, admitted, status = await waiting
                writers.append(admitted)
                self.assertIn("200", status)

                waiting = asyncio.create_task(self.connect(target))
                await asyncio.wait_for(wait_for_queue(), 1)
                proxy.cancel()
                await asyncio.gather(proxy, return_exceptions=True)
                with self.assertRaises((asyncio.IncompleteReadError, ConnectionError)):
                    await waiting
                self.assertEqual(slots.waiters, 0)
                self.assertFalse(slots.sem.locked())
            finally:
                for writer in writers:
                    writer.close()
                proxy.cancel()
                if waiting is not None:
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
                await asyncio.gather(proxy, return_exceptions=True)


class HelpersTest(unittest.TestCase):
    def test_printable_escapes_and_caps(self):
        self.assertEqual(gp.printable("example.com"), "example.com")
        self.assertEqual(gp.printable("a\x1b[2Jb\nc\\"), "a\\x1b[2Jb\\nc\\\\")
        long = gp.printable("x" * 1000)
        self.assertTrue(long.startswith("x" * gp.LOG_HOST_MAX))
        self.assertTrue(long.endswith("...(1000 chars)"))

    def test_log_never_holds_control_characters(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        saved = gp.LOG_PATH
        gp.LOG_PATH = os.path.join(d, "log")
        try:
            gp.log("resolve %s failed" % gp.printable("evil\x1b]0;title\x07\x00host"))
        finally:
            gp.LOG_PATH = saved
        text = read(os.path.join(d, "log"))
        self.assertEqual(text.count("\n"), 1)
        self.assertFalse(any(c in text for c in "\x1b\x07\x00"))

    def test_options(self):
        def run(*args):
            return subprocess.run([sys.executable, "-I", "-B", PROXY, *args], capture_output=True, text=True)
        p = run("--help")
        self.assertEqual(p.returncode, 0)
        self.assertIn("usage:", p.stdout)
        for args in (["--port", "0", "--log"], ["--port", "0", "--pidfile"], ["--port", "0", "--auth-file"],
                     ["--port"], ["--bogus"], ["--port", "70000"]):
            p = run(*args)
            self.assertNotEqual(p.returncode, 0, args)
            self.assertNotIn("Traceback", p.stderr, args)

    def test_short_token_refused(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        tok = os.path.join(d, "token")
        with open(tok, "w") as f:
            f.write("short\n")
        p = subprocess.run([sys.executable, "-I", "-B", PROXY, "--port", "0", "--auth-file", tok],
                           capture_output=True, text=True, timeout=10)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("at least 16", p.stderr)
        self.assertNotIn("short", p.stderr.replace(tok, ""))


class ProcessTest(unittest.TestCase):
    def test_sigterm_stops_with_open_connection(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        pidfile = os.path.join(d, "proxy.pid")
        p = subprocess.Popen([sys.executable, "-I", "-B", PROXY, "--port", "0", "--pidfile", pidfile])
        s = None
        try:
            for _ in range(50):
                if os.path.exists(pidfile):
                    break
                time.sleep(0.1)
            port = int(read(pidfile).split()[1])
            s = socket.create_connection(("127.0.0.1", port))   # held open, no request
            time.sleep(0.3)
            p.terminate()
            p.wait(5)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            if s:
                s.close()
        self.assertFalse(os.path.exists(pidfile))

    def test_pidfile_written_and_removed_on_sigterm(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        pidfile, logf = os.path.join(d, "proxy.pid"), os.path.join(d, "proxy.log")
        p = subprocess.Popen([sys.executable, "-I", "-B", PROXY, "--port", "0",
                              "--pidfile", pidfile, "--log", logf])
        try:
            for _ in range(50):
                if os.path.exists(pidfile):
                    break
                time.sleep(0.1)
            pid, port = read(pidfile).split()
            self.assertEqual(int(pid), p.pid)
            self.assertGreater(int(port), 0)
        finally:
            p.terminate()
            p.wait(5)
        self.assertFalse(os.path.exists(pidfile))
        self.assertIn("listening", read(logf))

    def test_foreign_pidfile_is_left_alone(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        pidfile = os.path.join(d, "proxy.pid")
        p = subprocess.Popen([sys.executable, "-I", "-B", PROXY, "--port", "0", "--pidfile", pidfile])
        try:
            for _ in range(50):
                if os.path.exists(pidfile):
                    break
                time.sleep(0.1)
            with open(pidfile, "w") as f:      # a newer proxy took over
                f.write("1 1234\n")
        finally:
            p.terminate()
            p.wait(5)
        self.assertEqual(read(pidfile), "1 1234\n")


if __name__ == "__main__":
    unittest.main()
