#!/data/data/com.termux/files/usr/bin/python3 -IB
"""Loopback HTTPS CONNECT proxy for grok on Termux.

grok's static front end cannot resolve names on Android (no /etc/resolv.conf);
Termux's Python resolves through Android's resolver. The proxy:
- listens on 127.0.0.1 only and accepts CONNECT to port 443 only;
- dials only public (is_global) addresses, checking the address it dials, so
  other apps on the phone cannot use it to reach loopback or the LAN (an
  IPv4-mapped or well-known-prefix NAT64 address is judged by its IPv4 address);
- races the resolved addresses RFC 8305 style (families interleaved, a new
  attempt every CONNECT_STAGGER seconds or as soon as one fails), so a network
  whose IPv6 or NAT64 path is down still connects over IPv4 at once;
- never sees TLS plaintext and never logs request headers;
- with --auth-file, refuses requests whose Proxy-Authorization (Basic, any user
  name) does not carry the token in that file, so other apps on the phone
  cannot use it.

usage: grok-dns-proxy.py --port N [--pidfile FILE] [--log FILE] [--auth-file FILE]
  --port 0 binds a free port; the bound port is written to the pidfile as
  "PID PORT" (atomically).
"""
import asyncio
import base64
import binascii
from contextlib import asynccontextmanager
import hmac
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
CONNECT_TIMEOUT = 30.0    # for the whole connection race, not for each address
CONNECT_STAGGER = 0.25    # RFC 8305 connection attempt delay
MAX_CONNECT_ADDRS = 16
MAX_TUNNELS = 128
MAX_SLOT_WAITERS = 128
SLOT_WAIT_TIMEOUT = 2.0
LOG_CAP = 256 * 1024
LOG_HOST_MAX = 255

LOG_PATH = None
AUTH_TOKEN = None         # bytes; None = no authentication
USAGE = "usage: grok-dns-proxy.py --port N [--pidfile FILE] [--log FILE] [--auth-file FILE]"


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


def printable(text, cap=LOG_HOST_MAX):
    """Client-supplied text made safe for one log line: escaped and capped."""
    out = "".join(c if c.isprintable() and c != "\\" else repr(c)[1:-1] for c in text[:cap])
    return out + ("...(%d chars)" % len(text) if len(text) > cap else "")


def authorized(head, token):
    """True if a Proxy-Authorization: Basic header carries token as its password."""
    for line in head.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if not sep or name.strip().lower() != b"proxy-authorization":
            continue
        scheme, _, cred = value.strip().partition(b" ")
        if scheme.lower() != b"basic":
            return False
        try:
            raw = base64.b64decode(cred.strip(), validate=True)
        except (binascii.Error, ValueError):
            return False
        return hmac.compare_digest(raw.partition(b":")[2], token)
    return False


NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")   # RFC 6052 well-known prefix


def is_global_ip(ip):
    """True only for public unicast addresses.

    IPv4-mapped and well-known-prefix NAT64 addresses are checked as the IPv4
    address they carry: Python counts 64:ff9b::7f00:1 (NAT64 for 127.0.0.1) as
    global. A network-specific NAT64 prefix cannot be recognized and is not.
    """
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in NAT64_PREFIX:
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return addr.is_global and not addr.is_multicast


ALLOW_IP = is_global_ip   # tests may replace this


def abort(w):
    try:
        w.transport.abort()
    except Exception:
        pass


async def close_writer(w, now=False):
    """Close w; abort it (no flush to a stalled peer) when asked or when closing hangs."""
    if now:
        abort(w)
        return
    try:
        w.close()
        await asyncio.wait_for(w.wait_closed(), 5)
    except asyncio.TimeoutError:
        abort(w)
    except Exception:
        pass


async def respond_and_close(w, status, extra=""):
    try:
        w.write(("HTTP/1.1 %s\r\n%sConnection: close\r\n\r\n" % (status, extra)).encode())
        await asyncio.wait_for(w.drain(), HEADER_TIMEOUT)
    except Exception:
        pass
    await close_writer(w)


class Idle(Exception):
    pass


async def drain(writer, last):
    task = asyncio.create_task(writer.drain())
    try:
        while True:
            done, _ = await asyncio.wait((task,), timeout=POLL)
            if done:
                task.result()
                return
            if time.monotonic() - last[0] > IDLE_TIMEOUT:
                raise Idle()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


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
        await drain(writer, last)
        last[0] = time.monotonic()


async def tunnel(creader, cwriter, ureader, uwriter):
    last = [time.monotonic()]
    tasks = [asyncio.ensure_future(pump(creader, uwriter, last)),
             asyncio.ensure_future(pump(ureader, cwriter, last))]
    failed = True  # also when this task is cancelled (shutdown)
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        if pending:  # FIRST_EXCEPTION returned early: one direction failed
            for t in pending:
                t.cancel()
            await asyncio.wait(pending)
        failed = any(t.cancelled() or t.exception() is not None for t in tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)  # also marks exceptions retrieved
        await close_writer(uwriter, now=failed)
        await close_writer(cwriter, now=failed)


async def resolve(host, port):
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen = []
    for _fam, _t, _p, _c, sa in infos:
        ip = sa[0]
        if ip not in seen:
            seen.append(ip)
    return seen


def family_of(ip):
    return socket.AF_INET6 if ":" in ip else socket.AF_INET


def interleave_addrs(addrs):
    """The resolver's first address first, then families alternating, each in resolver order (RFC 8305)."""
    if not addrs:
        return []
    first = family_of(addrs[0])
    same = [a for a in addrs if family_of(a) == first]
    other = [a for a in addrs if family_of(a) != first]
    out = []
    for i in range(max(len(same), len(other))):
        out += same[i:i + 1] + other[i:i + 1]
    return out[:MAX_CONNECT_ADDRS]


async def dial(ip, port):
    """Connect to one vetted IP literal: no name resolution can change the address dialed."""
    return await asyncio.open_connection(ip, port, family=family_of(ip), flags=socket.AI_NUMERICHOST)


async def drop_attempts(tasks):
    """Cancel connection attempts and abort any that connected anyway."""
    for t in tasks:
        t.cancel()
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for t in tasks:
            if t.done() and not t.cancelled() and t.exception() is None:
                abort(t.result()[1])


async def connect_any(host, port, addrs):
    """(reader, writer) of the first address in addrs to connect, or None.

    A new attempt starts every CONNECT_STAGGER seconds or as soon as one fails;
    CONNECT_TIMEOUT bounds the whole race. Every address in addrs must already
    have passed ALLOW_IP: it is dialed as is.
    """
    order = interleave_addrs(addrs)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CONNECT_TIMEOUT
    pending = {}     # task -> address
    errors = {}      # address -> exception name of a failed attempt
    winner = None
    started = 0
    try:
        while winner is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if started < len(order):
                ip = order[started]
                started += 1
                pending[asyncio.ensure_future(dial(ip, port))] = ip
            if not pending:
                break
            wait = min(CONNECT_STAGGER, remaining) if started < len(order) else remaining
            done, _ = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                ip = pending.pop(t)
                if t.exception() is not None:
                    errors[ip] = type(t.exception()).__name__
                elif winner is None:
                    winner = (ip, t.result())
                else:
                    abort(t.result()[1])
    finally:
        try:
            await drop_attempts(list(pending))
        except BaseException:
            if winner is not None:
                abort(winner[1][1])
            raise
    attempted = order[:started]
    if winner is None:
        for ip in attempted:
            log("connect %s:%d via %s failed: %s" % (printable(host), port, ip, errors.get(ip, "TimeoutError")))
        return None
    if errors:
        log("connect %s:%d via %s after %d failed (%s)" % (
            printable(host), port, winner[0], len(errors),
            ", ".join("%s: %s" % (ip, errors[ip]) for ip in attempted if ip in errors)))
    return winner[1]


class TunnelSlots:
    def __init__(self):
        self.sem = asyncio.Semaphore(MAX_TUNNELS)
        self.waiters = 0

    @asynccontextmanager
    async def acquire(self):
        if self.sem.locked() and self.waiters >= MAX_SLOT_WAITERS:
            yield False
            return
        acquired = False
        try:
            self.waiters += 1
            try:
                async with asyncio.timeout(SLOT_WAIT_TIMEOUT):
                    await self.sem.acquire()
                    acquired = True
            except TimeoutError:
                pass
            finally:
                self.waiters -= 1
            yield acquired
        finally:
            if acquired:
                self.sem.release()


async def handle(creader, cwriter, slots):
    upstream = None
    try:
        try:
            head = await asyncio.wait_for(creader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except Exception:
            await close_writer(cwriter)
            return
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(parts) != 3 or parts[0].upper() != "CONNECT":
            await respond_and_close(cwriter, "405 Method Not Allowed")
            return
        if AUTH_TOKEN is not None and not authorized(head, AUTH_TOKEN):
            log("refused a request without valid proxy credentials")
            await respond_and_close(cwriter, "407 Proxy Authentication Required",
                                    'Proxy-Authenticate: Basic realm="grok-termux"\r\n')
            return
        host, _, port_s = parts[1].rpartition(":")
        host = host.strip("[]")
        try:
            port = int(port_s)
        except ValueError:
            port = -1
        # authority-form has no userinfo; refuse it before anything can log it.
        if not host or "@" in host or port not in ALLOWED_PORTS:
            await respond_and_close(cwriter, "403 Forbidden")
            return
        # Incomplete and invalid requests never enter the bounded wait queue.
        async with slots.acquire() as acquired:
            if not acquired:
                log("refused %s:%d (all %d tunnels in use)" % (printable(host), port, MAX_TUNNELS))
                await respond_and_close(cwriter, "503 Service Unavailable")
                return
            try:
                addrs = await asyncio.wait_for(resolve(host, port), CONNECT_TIMEOUT)
            except Exception as e:
                log("resolve %s failed: %s" % (printable(host), type(e).__name__))
                await respond_and_close(cwriter, "502 Bad Gateway")
                return
            allowed = [a for a in addrs if ALLOW_IP(a)]
            if not allowed:
                log("refused %s:%d (no public address)" % (printable(host), port))
                await respond_and_close(cwriter, "403 Forbidden")
                return
            upstream = await connect_any(host, port, allowed)
            if upstream is None:
                await respond_and_close(cwriter, "502 Bad Gateway")
                return
            try:
                cwriter.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await asyncio.wait_for(cwriter.drain(), HEADER_TIMEOUT)
            except Exception:
                await close_writer(upstream[1], now=True)
                await close_writer(cwriter, now=True)
                return
            await tunnel(creader, cwriter, upstream[0], upstream[1])
    finally:  # cancelled (shutdown) or failed midway: drop what is still open
        for w in ([cwriter] + ([upstream[1]] if upstream else [])):
            if not w.is_closing():
                abort(w)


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
    slots = TunnelSlots()
    active = set()

    async def on_connect(r, w):
        task = asyncio.current_task()
        active.add(task)
        try:
            await handle(r, w, slots)
        finally:
            active.discard(task)

    server = await asyncio.start_server(on_connect, "127.0.0.1", port)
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
        await stop.wait()
    finally:
        # Python 3.12+ wait_closed() waits for every client: end them first.
        server.close()
        if hasattr(server, "abort_clients"):
            server.abort_clients()
        tasks = list(active)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(server.wait_closed(), 5)
        except Exception:
            pass
        if pidfile:
            remove_own_pidfile(pidfile)
        log("stopped")


def parse(argv):
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__.strip())
        raise SystemExit(0)
    opts = {"--port": None, "--pidfile": None, "--log": None, "--auth-file": None}
    it = iter(argv)
    for a in it:
        if a not in opts:
            raise SystemExit(USAGE)
        value = next(it, None)
        if not value:
            raise SystemExit("%s needs a value\n%s" % (a, USAGE))
        opts[a] = value
    if opts["--port"] is None or not opts["--port"].isdigit() or int(opts["--port"]) > 65535:
        raise SystemExit("--port must be 0..65535")
    return int(opts["--port"]), opts["--pidfile"], opts["--log"], opts["--auth-file"]


def read_token(path):
    with open(path, "rb") as f:
        token = f.read().strip()
    if len(token) < 16 or not token.isalnum():
        raise SystemExit("%s: the token must be at least 16 letters or digits" % path)
    return token


def main(argv):
    global LOG_PATH, AUTH_TOKEN
    port, pidfile, LOG_PATH, auth_file = parse(argv)
    if auth_file:
        AUTH_TOKEN = read_token(auth_file)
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
