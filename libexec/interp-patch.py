#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Inspect or rewrite an ELF's PT_INTERP in place, keeping size and mtime.

grok re-unpacks its runtime when a file's recorded size or mtime differs, so
the loader path is rewritten inside the existing field and the mtime restored.

usage:
  interp-patch.py FILE NEW_INTERP [--expect OLD_INTERP]   patch (exit 0 = patched or already)
  interp-patch.py --check FILE NEW_INTERP                  exit 0 if patched, 4 if not
  interp-patch.py --scan DIR                               list ELFs still using OLD_INTERP

An already-patched file is only ever opened read-only, so a running
executable (ETXTBSY for writers) is never touched.
Exit codes: 0 ok, 1 error, 3 not applicable, 4 not patched (--check).
"""
import errno
import os
import struct
import sys

PT_INTERP = 3
GLIBC_INTERP = "/lib/ld-linux-aarch64.so.1"
KNOWN = ("node/bin/node", "deno/bin/deno", "cursor-worker/cursorsandbox")


class NotApplicable(Exception):
    pass


def err(msg):
    sys.stderr.write("interp-patch: %s\n" % msg)


def read_interp(path):
    """Return (interp, field_offset, field_size) without opening for write."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        hdr = f.read(64)
        if len(hdr) < 64 or hdr[:4] != b"\x7fELF" or hdr[4] != 2 or hdr[5] != 1:
            raise NotApplicable("not a 64-bit little-endian ELF")
        e_phoff, = struct.unpack_from("<Q", hdr, 0x20)
        e_phentsize, e_phnum = struct.unpack_from("<HH", hdr, 0x36)
        if e_phentsize < 56 or e_phoff + e_phnum * e_phentsize > size:
            raise NotApplicable("program headers out of bounds")
        for n in range(e_phnum):
            f.seek(e_phoff + n * e_phentsize)
            ph = f.read(e_phentsize)
            p_type, = struct.unpack_from("<I", ph, 0)
            if p_type != PT_INTERP:
                continue
            p_offset, = struct.unpack_from("<Q", ph, 8)
            p_filesz, = struct.unpack_from("<Q", ph, 32)
            if p_filesz == 0 or p_filesz > 4096 or p_offset + p_filesz > size:
                raise NotApplicable("PT_INTERP out of bounds")
            f.seek(p_offset)
            field = f.read(p_filesz)
            return field.split(b"\0", 1)[0].decode("utf-8", "replace"), p_offset, p_filesz
    raise NotApplicable("no PT_INTERP")


def patch(path, new, old):
    cur, off, filesz = read_interp(path)
    if cur == new:
        print("already patched")
        return 0
    if cur != old:
        err("%s: interpreter is %r, expected %r" % (path, cur, old))
        return 3
    nb = new.encode()
    if len(nb) + 1 > filesz:
        err("%s: new interpreter longer than the %d-byte field" % (path, filesz))
        return 1
    st = os.stat(path)
    try:
        with open(path, "r+b") as f:
            f.seek(off)
            f.write(nb + b"\0" * (filesz - len(nb)))
    except OSError as e:
        if e.errno == errno.ETXTBSY:
            err("%s: busy (running) and not yet patched" % path)
        else:
            err("%s: %s" % (path, e))
        return 1
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    if os.path.getsize(path) != st.st_size:
        err("%s: size changed" % path)
        return 1
    print("patched %s -> %s" % (old, new))
    return 0


def check(path, new):
    cur, _, _ = read_interp(path)
    print(cur)
    return 0 if cur == new else 4


def scan(root):
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            if rel in KNOWN or os.path.islink(p) or not os.access(p, os.X_OK):
                continue
            try:
                cur, _, _ = read_interp(p)
            except (NotApplicable, OSError):
                continue
            if cur == GLIBC_INTERP:
                print(rel)
    return 0


def main(argv):
    try:
        if argv[:1] == ["--check"] and len(argv) == 3:
            return check(argv[1], argv[2])
        if argv[:1] == ["--scan"] and len(argv) == 2:
            return scan(argv[1])
        old = GLIBC_INTERP
        if "--expect" in argv:
            i = argv.index("--expect")
            if i + 1 >= len(argv):
                err("usage: interp-patch.py FILE NEW_INTERP [--expect OLD] | --check FILE NEW | --scan DIR")
                return 1
            old = argv[i + 1]
            argv = argv[:i] + argv[i + 2:]
        if len(argv) != 2:
            err("usage: interp-patch.py FILE NEW_INTERP [--expect OLD] | --check FILE NEW | --scan DIR")
            return 1
        return patch(argv[0], argv[1], old)
    except NotApplicable as e:
        err("%s: %s" % (argv[-2] if len(argv) > 1 else "?", e))
        return 3
    except OSError as e:
        err(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
