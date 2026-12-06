#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Loopback HTTPS CONNECT proxy for grok on Termux.

grok's static front end cannot resolve names on Android (no /etc/resolv.conf);
Termux's Python resolves through Android's resolver. The proxy:
- listens on 127.0.0.1 only and accepts CONNECT to port 443 only;
- dials only public (is_global) addresses, checking the address it dials, so
  other apps on the phone cannot use it to reach loopback or the LAN;
- never sees TLS plaintext and never logs request headers.

usage: grok-dns-proxy.py --port N [--pidfile FILE] [--log FILE]
  --port 0 binds a free port; the bound port is written to the pidfile as
  "PID PORT" (atomically).
"""
import asyncio
import ipaddress
import os
import signal
import socket
import sys
import time

ALLOWED_PORTS = {443}
IDLE_TIMEOUT = 600.0      # close a tunnel when neither direction moved this long
POLL = 30.0               # read poll interval used to check the idle time
HEADER_TIMEOUT = 30.0
CONNECT_TIMEOUT = 30.0
MAX_TUNNELS = 128
LOG_CAP = 256 * 1024

LOG_PATH = None


def log(msg):
    if not LOG_PATH:
        return
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_CAP:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))
    except OSError:
        pass


def is_global_ip(ip):
    """True only for public unicast addresses (IPv4-mapped checked as IPv4)."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


ALLOW_IP = is_global_ip   # tests may replace this


async def close_writer(w):
    try:
        w.close()
        await asyncio.wait_for(w.wait_closed(), 5)
    except Exception:
        pass


async def respond_and_close(w, status):
    try:
        w.write(("HTTP/1.1 %s\r\nConnection: close\r\n\r\n" % status).encode())
        await w.drain()
    except Exception:
        pass
    await close_writer(w)


class Idle(Exception):
    pass


async def pump(reader, writer, last):
    while True:
        try:
            data = await asyncio.wait_for(reader.read(65536), POLL)
        except asyncio.TimeoutError:
            if time.monotonic() - last[0] > IDLE_TIMEOUT:
                raise Idle()
            continue
        if not data:
            if writer.can_write_eof():
                writer.write_eof()
            return
        writer.write(data)
        await writer.drain()
        last[0] = time.monotonic()


async def tunnel(creader, cwriter, ureader, uwriter):
    last = [time.monotonic()]
    tasks = [asyncio.ensure_future(pump(creader, uwriter, last)),
             asyncio.ensure_future(pump(ureader, cwriter, last))]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    for t in pending:
        if any(d.exception() is not None for d in done if not d.cancelled()):
            t.cancel()
    if pending:
        await asyncio.wait(pending)
    for t in tasks:
        if not t.cancelled():
            t.exception()  # mark retrieved
    await close_writer(uwriter)
    await close_writer(cwriter)


async def resolve(host, port):
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen = []
    for _fam, _t, _p, _c, sa in infos:
        ip = sa[0]
        if ip not in seen:
            seen.append(ip)
    return seen


async def handle(creader, cwriter, sem):
    async with sem:
        try:
            head = await asyncio.wait_for(creader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except Exception:
            await close_writer(cwriter)
            return
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(parts) != 3 or parts[0].upper() != "CONNECT":
            await respond_and_close(cwriter, "405 Method Not Allowed")
            return
        host, _, port_s = parts[1].rpartition(":")
        host = host.strip("[]")
        try:
            port = int(port_s)
        except ValueError:
            port = -1
        if not host or port not in ALLOWED_PORTS:
            await respond_and_close(cwriter, "403 Forbidden")
            return
        try:
            addrs = await asyncio.wait_for(resolve(host, port), CONNECT_TIMEOUT)
        except Exception as e:
            log("resolve %s failed: %s" % (host, type(e).__name__))
            await respond_and_close(cwriter, "502 Bad Gateway")
            return
        allowed = [a for a in addrs if ALLOW_IP(a)]
        if not allowed:
            log("refused %s:%d (no public address)" % (host, port))
            await respond_and_close(cwriter, "403 Forbidden")
            return
        upstream = None
        for ip in allowed:
            try:
                upstream = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
                break
            except Exception as e:
                log("connect %s:%d via %s failed: %s" % (host, port, ip, type(e).__name__))
        if upstream is None:
            await respond_and_close(cwriter, "502 Bad Gateway")
            return
        try:
            cwriter.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await cwriter.drain()
        except Exception:
            await close_writer(upstream[1])
            await close_writer(cwriter)
            return
        await tunnel(creader, cwriter, upstream[0], upstream[1])


def write_pidfile(path, port):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        f.write("%d %d\n" % (os.getpid(), port))
    os.replace(tmp, path)


def remove_own_pidfile(path):
    try:
        with open(path) as f:
            pid = f.read().split()[0]
        if pid == str(os.getpid()):
            os.unlink(path)
    except (OSError, IndexError):
        pass


async def serve(port, pidfile=None, ready=None):
    sem = asyncio.Semaphore(MAX_TUNNELS)
    server = await asyncio.start_server(lambda r, w: handle(r, w, sem), "127.0.0.1", port)
    bound = server.sockets[0].getsockname()[1]
    if pidfile:
        write_pidfile(pidfile, bound)
    if ready is not None:
        ready(bound)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    log("listening on 127.0.0.1:%d" % bound)
    try:
        async with server:
            await stop.wait()
    finally:
        if pidfile:
            remove_own_pidfile(pidfile)
        log("stopped")


def parse(argv):
    opts = {"--port": None, "--pidfile": None, "--log": None}
    it = iter(argv)
    for a in it:
        if a not in opts:
            raise SystemExit("usage: grok-dns-proxy.py --port N [--pidfile FILE] [--log FILE]")
        opts[a] = next(it, None)
    if opts["--port"] is None or not opts["--port"].isdigit() or int(opts["--port"]) > 65535:
        raise SystemExit("--port must be 0..65535")
    return int(opts["--port"]), opts["--pidfile"], opts["--log"]


def main(argv):
    global LOG_PATH
    port, pidfile, LOG_PATH = parse(argv)
    # Inherited descriptors (a caller's lock or pipe) must not be held open by
    # this long-lived process; done before asyncio creates its own.
    os.closerange(3, 1024)
    try:
        asyncio.run(serve(port, pidfile))
    except OSError as e:
        sys.stderr.write("grok-dns-proxy: %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
