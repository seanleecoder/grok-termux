#!/data/data/com.termux/files/usr/bin/python3 -IB
"""Install or uninstall the grok-termux wrapper and helpers.

  python3 -I -B install.py [--home DIR] [--dry-run]
  python3 -I -B install.py --uninstall [--home DIR] [--dry-run]

Install copies bin/grok to ~/.local/bin/grok (and a reference copy to
~/.grok/termux/grok-wrapper.bak for the wrapper's integrity check) and the
libexec helpers to ~/.grok/termux/, adds the keys below to ~/.grok/config.toml
where missing (grok's own keys are left alone), enforces 0700 on ~/.grok and
~/.grok/termux, and warns about anything else grok needs. When the proxy
script changes, a running proxy is stopped so that the next grok starts the
new one. It does not download or install the grok binary itself.

Uninstall stops the loopback proxy, removes ~/.local/bin/grok (only if it is
the installed wrapper), ~/.grok/termux and the loader link, and removes from
config.toml only the keys install added with their values unchanged. It
leaves the grok binary, your login and grok's own settings in ~/.grok.

Requires Python 3.11 or newer.
"""
import copy
import math
import os
import re
import shutil
import signal
import stat
import sys
import time

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11: reported by main() after argument parsing
    tomllib = None

REPO = os.path.dirname(os.path.abspath(__file__))
PREFIX = "/data/data/com.termux/files/usr"
GLIBC_LD = PREFIX + "/glibc/lib/ld-linux-aarch64.so.1"
DEFAULT_GLD = "/data/data/com.termux/gld"
# Termux's own login preloads libtermux-exec-ld-preload.so, else libtermux-exec.so.
TERMUX_EXEC_NAMES = ("libtermux-exec-ld-preload.so", "libtermux-exec.so")
TERMUX_EXEC = PREFIX + "/lib/" + TERMUX_EXEC_NAMES[0]
HELPERS = ("grok-seccomp-exec.py", "interp-patch.py", "grok-dns-proxy.py")
# Set to "" for the commands grok runs (curl, git, pip, Node treat empty as unset):
# the loopback proxy is for grok itself and only allows port 443. grok 2.0.13's
# background service refuses [shell_environment_policy], so [env] is used.
PROXY_VARS = ["HTTPS_PROXY", "https_proxy", "NODE_USE_ENV_PROXY"]
LD_PRELOAD_COMMENT = ("Termux: grok runs without termux-exec (its glibc Node cannot preload it); "
                      "the commands it runs get it back.")


def wanted(termux_exec=TERMUX_EXEC):
    """(table, key, TOML value text, python value, comment) for each key install adds.

    termux_exec None leaves out [env] LD_PRELOAD (no termux-exec library found)."""
    w = [("cli", "auto_update", "false", False,
          "Termux: updates only through `grok --termux-update` (patches and checks them).")]
    if termux_exec:
        w.append(("env", "LD_PRELOAD", toml_string(termux_exec), termux_exec, LD_PRELOAD_COMMENT))
    w += [("env", v, '""', "", "Termux: the loopback DNS proxy is for grok itself; commands it runs resolve natively.")
          for v in PROXY_VARS]
    return w


def toml_string(s):
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"')


def say(msg):
    print("install: " + msg)


def find_termux_exec(ld_preload, prefix=PREFIX):
    """The termux-exec library commands grok runs should preload, or None.

    An existing $PREFIX/lib/libtermux-exec*.so already in LD_PRELOAD wins (Termux's
    login chose it for this device), then the names Termux's login tries."""
    lib = os.path.join(prefix, "lib")
    for p in re.split(r"[:\s]+", ld_preload or ""):
        name = os.path.basename(p)
        if (os.path.dirname(p) == lib and name.startswith("libtermux-exec") and name.endswith(".so")
                and os.path.isfile(p)):
            return p
    for name in TERMUX_EXEC_NAMES:
        p = os.path.join(lib, name)
        if os.path.isfile(p):
            return p
    return None


def platform_warnings(home, path_env, machine, prefix=PREFIX, glibc_ld=GLIBC_LD):
    """Things grok-termux needs that install cannot fix; tests pass their own values."""
    out = []
    if machine != "aarch64":
        out.append("this is %s, not aarch64: grok-seccomp-exec.py refuses to start grok here" % machine)
    if not os.path.isdir(prefix):
        out.append("%s is missing: grok-termux runs only in Termux (com.termux)" % prefix)
    elif not os.path.exists(glibc_ld):
        out.append("Termux glibc is missing: pkg install glibc-repo && pkg install glibc-runner")
    agent = os.path.join(home, ".grok", "bin", "agent-host")
    if not os.path.isfile(agent):
        out.append("%s is missing: put the grok binary in place (README, Install step 2)" % agent)
    local_bin = os.path.normpath(os.path.join(home, ".local", "bin"))
    grok_bin = os.path.normpath(os.path.join(home, ".grok", "bin"))
    dirs = [os.path.normpath(d) for d in (path_env or "").split(":") if d]
    if local_bin not in dirs:
        out.append('%s is not on PATH: add  export PATH="$HOME/.local/bin:$PATH"  to ~/.bashrc' % local_bin)
    if grok_bin in dirs:
        out.append("%s is on PATH: remove it, it starts grok without the Landlock guard" % grok_bin)
    return out


def atomic_copy(src, dst, mode):
    tmp = "%s.tmp.%d" % (dst, os.getpid())
    shutil.copyfile(src, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dst)


def atomic_write(path, text, mode):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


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


def split_lines(text):
    # Unicode line separators inside TOML strings are data.
    return text.removesuffix("\n").split("\n") if text else []


def edit_config(text, termux_exec=TERMUX_EXEC):
    """Return (new_text, notes). Inserts missing keys; never rewrites existing ones.

    Each insertion is kept only if the result parses to the previous document plus
    exactly that key (so it cannot land in a multiline string or redefine a table);
    a key that cannot be added that way is reported for adding by hand.
    Raises tomllib.TOMLDecodeError if text itself is not valid TOML."""
    doc = tomllib.loads(text) if text.strip() else {}
    lines = split_lines(text)
    notes = []
    for table, key, value_text, value, comment in wanted(termux_exec):
        tbl = doc.get(table)
        if isinstance(tbl, dict) and key in tbl:
            if not toml_equal(tbl[key], value):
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


def unedit_config(text, prefix=PREFIX):
    """Return (new_text, notes): remove the keys install adds, where they still hold
    install's value and sit on their own `key = value` line. Each removal is kept only
    if the result parses to the previous document minus exactly that key; install's
    comment line directly above it goes too. Anything else is left and reported."""
    doc = tomllib.loads(text) if text.strip() else {}
    lines = split_lines(text)
    notes = []
    lib = os.path.join(prefix, "lib") + "/"
    for table, key, _vt, value, comment in wanted("") + [("env", "LD_PRELOAD", None, None, LD_PRELOAD_COMMENT)]:
        tbl = doc.get(table)
        if not isinstance(tbl, dict) or key not in tbl:
            continue
        cur = tbl[key]
        ours = (isinstance(cur, str) and cur.startswith(lib + "libtermux-exec") and cur.endswith(".so")
                if key == "LD_PRELOAD" else toml_equal(cur, value))
        if not ours:
            notes.append("[%s] %s = %r is not install's value: left in place" % (table, key, cur))
            continue
        want = copy.deepcopy(doc)
        del want[table][key]
        line_re = re.compile(r"^\s*%s\s*=" % re.escape(key))
        for i, line in enumerate(lines):
            if not line_re.match(line):
                continue
            start = i - 1 if i > 0 and lines[i - 1].strip() == "# " + comment else i
            cand = lines[:start] + lines[i + 1:]
            try:
                got = tomllib.loads("\n".join(cand) + "\n")
            except tomllib.TOMLDecodeError:
                continue
            if toml_equal(got, want):
                lines, doc = cand, got
                notes.append("removed [%s] %s" % (table, key))
                break
        else:
            notes.append("[%s] %s could not be removed safely: remove it by hand" % (table, key))
    new = "\n".join(lines) + "\n" if lines else ""
    if new.strip():
        tomllib.loads(new)  # must still parse
    return new, notes


def proxy_pid(t):
    """PID of the running proxy started from t, or None."""
    try:
        with open(os.path.join(t, "proxy.pid")) as f:
            pid = int(f.read().split()[0])
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            args = f.read().split(b"\0")
    except (OSError, ValueError, IndexError):
        return None
    return pid if os.fsencode(os.path.join(t, "grok-dns-proxy.py")) in args else None


def stop_proxy(pid):
    """SIGTERM the proxy and give it time to remove its pidfile."""
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not os.path.exists("/proc/%d" % pid):
                break
            time.sleep(0.1)
    except OSError as e:
        say("could not stop the proxy: %s" % e)
        return False
    return True


def same_bytes(a, b):
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def uninstall(home, dry, gld):
    gh = os.path.join(home, ".grok")
    t = os.path.join(gh, "termux")
    binpath = os.path.join(home, ".local", "bin", "grok")
    cfg = os.path.join(gh, "config.toml")
    actions = []

    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
        try:
            new, notes = unedit_config(text)
        except tomllib.TOMLDecodeError as e:
            sys.exit("install: %s is not valid TOML (%s); fix it first, nothing was removed" % (cfg, e))
        for n in notes:
            say(n)
    else:
        text = new = ""
    pid = proxy_pid(t)
    if pid:
        actions.append("stop the loopback proxy (pid %d)" % pid)
    reference = os.path.join(t, "grok-wrapper.bak")
    wrapper_ours = False
    if os.path.lexists(binpath):
        for ref in (reference, os.path.join(REPO, "bin", "grok")):
            try:
                with open(binpath, "rb") as a, open(ref, "rb") as b:
                    if a.read() == b.read():
                        wrapper_ours = True
                        break
            except OSError:
                pass
        if wrapper_ours:
            actions.append("remove " + binpath)
        else:
            say("%s is not the installed wrapper: left in place" % binpath)
    if os.path.isdir(t):
        actions.append("remove %s (helpers, logs, rollback copies)" % t)
    gld_ours = os.path.islink(gld) and os.readlink(gld) == GLIBC_LD
    if gld_ours:
        actions.append("remove the loader link " + gld)
    for a in actions:
        say(("would " if dry else "") + a)
    if dry:
        say("dry run: nothing removed")
        return 0

    if pid:
        stop_proxy(pid)  # before the directory, and with it its pidfile, goes
    if new != text:
        atomic_copy(cfg, cfg + ".bak-termux", 0o600)
        atomic_write(cfg, new, 0o600)
    if wrapper_ours:
        os.unlink(binpath)
    if os.path.isdir(t):
        shutil.rmtree(t)
    if gld_ours:
        try:
            os.unlink(gld)
        except OSError as e:
            say("could not remove %s: %s" % (gld, e))
    say("uninstalled; the grok binary, your login and grok's settings in %s are kept" % gh)
    return 0


def main(argv):
    home = None
    dry = remove = False
    it = iter(argv)
    for a in it:
        if a in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        if a == "--home":
            home = next(it, None)
            if home is None:
                sys.exit(__doc__)
        elif a == "--dry-run":
            dry = True
        elif a == "--uninstall":
            remove = True
        else:
            sys.exit(__doc__)
    if tomllib is None:
        sys.exit("install: Python 3.11 or newer is required (this is %d.%d)" % sys.version_info[:2])
    home = home or os.environ.get("HOME")
    if not home:
        sys.exit("install: HOME is not set; pass --home DIR")
    if remove:
        return uninstall(home, dry, os.environ.get("GROK_TERMUX_GLD") or DEFAULT_GLD)

    gh = os.path.join(home, ".grok")
    t = os.path.join(gh, "termux")
    binpath = os.path.join(home, ".local", "bin", "grok")
    cfg = os.path.join(gh, "config.toml")

    termux_exec = find_termux_exec(os.environ.get("LD_PRELOAD"))
    text = ""
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            text = f.read()
    try:
        new, notes = edit_config(text, termux_exec)
    except tomllib.TOMLDecodeError as e:
        sys.exit("install: %s is not valid TOML (%s); fix it first, nothing was installed" % (cfg, e))
    for n in notes:
        say(n)
    warnings = platform_warnings(home, os.environ.get("PATH", ""), os.uname().machine)
    if termux_exec is None:
        warnings.append("no termux-exec library in %s/lib: [env] LD_PRELOAD not added "
                        "(pkg install termux-exec, then run install again)" % PREFIX)
    # A running proxy keeps its old code (the wrapper reuses any live proxy):
    # stop it when its script changes, so the next grok starts the new one.
    proxy_changed = not same_bytes(os.path.join(REPO, "libexec", "grok-dns-proxy.py"),
                                   os.path.join(t, "grok-dns-proxy.py"))
    if dry:
        pid = proxy_pid(t) if proxy_changed else None
        if pid:
            say("would stop the loopback proxy (pid %d): its script changes" % pid)
        for w in warnings:
            say("WARNING: " + w)
        say("dry run: nothing written")
        return 0

    for d in (gh, t):
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o700)
    os.makedirs(os.path.dirname(binpath), exist_ok=True)
    for h in HELPERS:
        atomic_copy(os.path.join(REPO, "libexec", h), os.path.join(t, h), 0o700)
    pid = proxy_pid(t) if proxy_changed else None   # after the copy: a restart gets the new script
    if pid and stop_proxy(pid):
        say("stopped the loopback proxy (pid %d); the next grok starts the updated one" % pid)
    atomic_copy(os.path.join(REPO, "bin", "grok"), os.path.join(t, "grok-wrapper.bak"), 0o600)
    atomic_copy(os.path.join(REPO, "bin", "grok"), binpath, 0o700)
    old_shell = os.path.join(t, "shell")
    if os.path.exists(old_shell):
        os.unlink(old_shell)
    if new != text:
        if text:
            atomic_copy(cfg, cfg + ".bak-termux", 0o600)
        atomic_write(cfg, new, 0o600)
    loose = []
    for name in os.listdir(gh):
        p = os.path.join(gh, name)
        if name.startswith("auth") and os.path.isfile(p) and stat.S_IMODE(os.stat(p).st_mode) & 0o077:
            os.chmod(p, 0o600)
            loose.append(name)
    if loose:
        say("tightened to 0600: %s" % ", ".join(loose))
    say("installed wrapper %s and helpers in %s" % (binpath, t))
    for w in warnings:
        say("WARNING: " + w)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
