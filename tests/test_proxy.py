import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest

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


async def read_status(reader):
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    return head.split(b"\r\n", 1)[0].decode()


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.saved = (gp.ALLOW_IP, set(gp.ALLOWED_PORTS), gp.IDLE_TIMEOUT, gp.POLL)
        self.mode = "echo"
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
        gp.ALLOW_IP, gp.ALLOWED_PORTS, gp.IDLE_TIMEOUT, gp.POLL = self.saved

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
        finally:
            w.close()

    def allow_local(self):
        gp.ALLOW_IP = lambda ip: True
        gp.ALLOWED_PORTS = {self.up_port}

    async def connect(self, target):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(b"CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (target.encode(), target.encode()))
        await w.drain()
        return r, w, await read_status(r)

    async def test_refuses_non_connect(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(b"GET http://x/ HTTP/1.1\r\n\r\n")
        self.assertIn("405", await read_status(r))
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


class ProcessTest(unittest.TestCase):
    def test_pidfile_written_and_removed_on_sigterm(self):
        d = tempfile.mkdtemp()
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
