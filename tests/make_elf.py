#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Write a minimal (non-runnable) 64-bit ELF with a PT_INTERP field.

usage: make_elf.py PATH [INTERP]
"""
import os
import struct
import sys

GLIBC_INTERP = "/lib/ld-linux-aarch64.so.1"


def build(interp=GLIBC_INTERP, field=None):
    raw = interp.encode() + b"\0"
    field = field or len(raw)
    raw = raw.ljust(field, b"\0")
    phoff, phentsize, phnum = 64, 56, 1
    interp_off = phoff + phentsize * phnum
    ehdr = bytearray(64)
    ehdr[:4] = b"\x7fELF"
    ehdr[4], ehdr[5], ehdr[6] = 2, 1, 1          # 64-bit, little endian, version
    struct.pack_into("<HHI", ehdr, 16, 2, 183, 1)  # ET_EXEC, EM_AARCH64, EV_CURRENT
    struct.pack_into("<Q", ehdr, 0x20, phoff)
    struct.pack_into("<HHH", ehdr, 0x34, 64, phentsize, phnum)
    ph = struct.pack("<IIQQQQQQ", 3, 4, interp_off, 0, 0, field, field, 1)
    return bytes(ehdr) + ph + raw + b"\0" * 16


def main(argv):
    path = argv[0]
    interp = argv[1] if len(argv) > 1 else GLIBC_INTERP
    with open(path, "wb") as f:
        f.write(build(interp))
    os.chmod(path, 0o755)


if __name__ == "__main__":
    main(sys.argv[1:])
