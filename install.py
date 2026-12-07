#!/data/data/com.termux/files/usr/bin/python3 -I -B
"""Install the grok-termux wrapper and helpers into a home directory.

  python3 -I -B install.py [--home DIR] [--dry-run]

Installs bin/grok to ~/.local/bin/grok (and a reference copy to
~/.grok/termux/grok-wrapper.bak for the wrapper's integrity check), the
libexec helpers to ~/.grok/termux/, adds the keys below to ~/.grok/config.toml
where missing (grok's own keys are left alone), and enforces 0700 on ~/.grok
and ~/.grok/termux. It does not download or install the grok binary itself.
"""
import copy
import math
import os
import re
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


def header_re(table):
    """A [table] header line, also [ table ], ["table"] or with a trailing comment."""
    names = "|".join(re.escape(q % table) for q in ("%s", '"%s"', "'%s'"))
    return re.compile(r"^\s*\[\s*(?:%s)\s*\]\s*(?:#.*)?$" % names)


def candidates(lines, table, entry):
    """Places to add entry: under each matching header line, then a new table at the end."""
    pat = header_re(table)
    for i, line in enumerate(lines):
        if pat.match(line):
            yield lines[:i + 1] + entry + lines[i + 1:]
    tail = list(lines)
    if tail and tail[-1].strip():
        tail.append("")
    yield tail + ["[%s]" % table] + entry


def toml_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(toml_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(toml_equal(a, b) for a, b in zip(left, right))
    return left == right


def edit_config(text):
    """Return (new_text, notes). Inserts missing keys; never rewrites existing ones.

    Each insertion is kept only if the result parses to the previous document plus
    exactly that key (so it cannot land in a multiline string or redefine a table);
    a key that cannot be added that way is reported for adding by hand.
    Raises tomllib.TOMLDecodeError if text itself is not valid TOML."""
    doc = tomllib.loads(text) if text.strip() else {}
    # Unicode line separators inside TOML strings are data.
    lines = text.removesuffix("\n").split("\n") if text else []
    notes = []
    for table, key, value_text, value, comment in WANTED:
        tbl = doc.get(table)
        if isinstance(tbl, dict) and key in tbl:
            if not toml_equal(tbl[key], value):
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
        want = None
        if tbl is None or isinstance(tbl, dict):
            want = copy.deepcopy(doc)
            want.setdefault(table, {})[key] = value
        for cand in (candidates(lines, table, entry) if want is not None else ()):
            try:
                got = tomllib.loads("\n".join(cand) + "\n")
            except tomllib.TOMLDecodeError:
                continue
            if toml_equal(got, want):
                lines, doc = cand, got
                notes.append("added [%s] %s" % (table, key))
                break
        else:
            notes.append("[%s] %s could not be added safely: add `%s = %s` to [%s] by hand"
                         % (table, key, key, value_text, table))
    new = "\n".join(lines) + "\n"
    tomllib.loads(new)  # must still parse
    return new, notes


def main(argv):
    home = os.environ["HOME"]
    dry = False
    it = iter(argv)
    for a in it:
        if a == "--home":
            home = next(it, None)
            if home is None:
                sys.exit(__doc__)
        elif a == "--dry-run":
            dry = True
        else:
            sys.exit(__doc__)
    gh = os.path.join(home, ".grok")
    t = os.path.join(gh, "termux")
    binpath = os.path.join(home, ".local", "bin", "grok")
    cfg = os.path.join(gh, "config.toml")

    text = open(cfg).read() if os.path.exists(cfg) else ""
    try:
        new, notes = edit_config(text)
    except tomllib.TOMLDecodeError as e:
        sys.exit("install: %s is not valid TOML (%s); fix it first, nothing was installed" % (cfg, e))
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
