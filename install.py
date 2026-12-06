#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Install the grok-termux wrapper and helpers into a home directory.

  python3 -I -B install.py [--home DIR] [--dry-run]

Installs bin/grok to ~/.local/bin/grok (and a reference copy to
~/.grok/termux/grok-wrapper.bak for the wrapper's integrity check), the
libexec helpers to ~/.grok/termux/, adds the keys below to ~/.grok/config.toml
where missing (grok's own keys are left alone), and enforces 0700 on ~/.grok
and ~/.grok/termux. It does not download or install the grok binary itself.
"""
import os
import shutil
import stat
import sys
import tomllib

REPO = os.path.dirname(os.path.abspath(__file__))
PREFIX = "/data/data/com.termux/files/usr"
TERMUX_EXEC = PREFIX + "/lib/libtermux-exec-direct-ld-preload.so"
HELPERS = ("grok-seccomp-exec.py", "interp-patch.py", "grok-dns-proxy.py")
# Set to "" for the commands grok runs (curl, git, pip, Node treat empty as unset):
# the loopback proxy is for grok itself and only allows port 443. grok 2.0.13's
# background service refuses [shell_environment_policy], so [env] is used.
PROXY_VARS = ["HTTPS_PROXY", "https_proxy", "NODE_USE_ENV_PROXY"]

# (table, key, TOML value text, python value, comment)
WANTED = [
    ("cli", "auto_update", "false", False,
     "Termux: updates only through `grok --termux-update` (patches and checks them)."),
    ("env", "LD_PRELOAD", '"%s"' % TERMUX_EXEC, TERMUX_EXEC,
     "Termux: grok runs without termux-exec (its glibc Node cannot preload it); the commands it runs get it back."),
]
WANTED += [("env", v, '""', "", "Termux: the loopback DNS proxy is for grok itself; commands it runs resolve natively.")
           for v in PROXY_VARS]


def say(msg):
    print("install: " + msg)


def atomic_copy(src, dst, mode):
    tmp = "%s.tmp.%d" % (dst, os.getpid())
    shutil.copyfile(src, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dst)


def edit_config(text):
    """Return (new_text, notes). Inserts missing keys; never rewrites existing ones."""
    doc = tomllib.loads(text) if text.strip() else {}
    lines = text.splitlines()
    notes = []
    for table, key, value_text, value, comment in WANTED:
        tbl = doc.get(table)
        if isinstance(tbl, dict) and key in tbl:
            if tbl[key] != value:
                if isinstance(value, list) and isinstance(tbl[key], list):
                    missing = [v for v in value if v not in tbl[key]]
                    if missing:
                        notes.append("[%s] %s exists without %s: add them by hand" % (table, key, missing))
                else:
                    notes.append("[%s] %s = %r kept (expected %r)" % (table, key, tbl[key], value))
            continue
        entry = ["%s = %s" % (key, value_text)]
        if "# " + comment not in (l.strip() for l in lines):
            entry.insert(0, "# " + comment)
        header = "[%s]" % table
        idx = next((i for i, l in enumerate(lines) if l.strip() == header), None)
        if idx is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines += [header] + entry
        else:
            lines[idx + 1:idx + 1] = entry
        notes.append("added [%s] %s" % (table, key))
    new = "\n".join(lines) + "\n"
    tomllib.loads(new)  # must still parse
    return new, notes


def main(argv):
    home = os.environ["HOME"]
    dry = False
    it = iter(argv)
    for a in it:
        if a == "--home":
            home = next(it)
        elif a == "--dry-run":
            dry = True
        else:
            sys.exit(__doc__)
    gh = os.path.join(home, ".grok")
    t = os.path.join(gh, "termux")
    binpath = os.path.join(home, ".local", "bin", "grok")
    cfg = os.path.join(gh, "config.toml")

    text = open(cfg).read() if os.path.exists(cfg) else ""
    new, notes = edit_config(text)
    for n in notes:
        say(n)
    if dry:
        say("dry run: nothing written")
        return 0

    for d in (gh, t, os.path.dirname(binpath)):
        os.makedirs(d, exist_ok=True)
    for h in HELPERS:
        atomic_copy(os.path.join(REPO, "libexec", h), os.path.join(t, h), 0o700)
    atomic_copy(os.path.join(REPO, "bin", "grok"), os.path.join(t, "grok-wrapper.bak"), 0o600)
    atomic_copy(os.path.join(REPO, "bin", "grok"), binpath, 0o700)
    old_shell = os.path.join(t, "shell")
    if os.path.exists(old_shell):
        os.unlink(old_shell)
    if new != text:
        if text:
            shutil.copyfile(cfg, cfg + ".bak-termux")
        tmp = cfg + ".tmp.%d" % os.getpid()
        with open(tmp, "w") as f:
            f.write(new)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cfg)
    os.chmod(gh, 0o700)
    os.chmod(t, 0o700)
    loose = []
    for name in os.listdir(gh):
        p = os.path.join(gh, name)
        if name.startswith("auth") and os.path.isfile(p) and stat.S_IMODE(os.stat(p).st_mode) & 0o077:
            os.chmod(p, 0o600)
            loose.append(name)
    if loose:
        say("tightened to 0600: %s" % ", ".join(loose))
    say("installed wrapper %s and helpers in %s" % (binpath, t))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
