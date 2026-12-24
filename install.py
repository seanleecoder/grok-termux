#!/data/data/com.termux/files/usr/bin/python3 -IB
"""Install or update the grok-termux wrapper and helpers.

  python3 -I -B install.py

Copies bin/grok to ~/.local/bin/grok (and a reference copy to
~/.grok/termux/grok-wrapper.bak for the wrapper's integrity check) and the
libexec helpers to ~/.grok/termux/. When the proxy script changed, a running
proxy is stopped so that the next grok starts the new one. Then it checks
~/.grok/config.toml and prints the settings to add; it never edits that file.

Requires Python 3.11 or newer.
"""
import os
from pathlib import Path
import re
import shutil
import signal
import sys

REPO = Path(__file__).resolve().parent
LIB = Path("/data/data/com.termux/files/usr/lib")
HELPERS = ("grok-seccomp-exec.py", "interp-patch.py", "grok-dns-proxy.py")
# "" for the commands grok runs: the loopback proxy is for grok itself and only
# allows port 443 (curl, git, pip and Node treat an empty value as unset).
PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "NODE_USE_ENV_PROXY")


def copy(source, target, mode):
    staged = target.with_name(".%s.%d" % (target.name, os.getpid()))
    shutil.copyfile(source, staged)
    staged.chmod(mode)
    staged.replace(target)


def stop_proxy(termux):
    """Stop the proxy started from termux, if one runs."""
    try:
        pid = int((termux / "proxy.pid").read_text().split()[0])
        args = Path("/proc/%d/cmdline" % pid).read_bytes().split(b"\0")
        if os.fsencode(termux / "grok-dns-proxy.py") in args:
            os.kill(pid, signal.SIGTERM)
            print("install: stopped the loopback proxy; the next grok starts the updated one")
    except (OSError, ValueError, IndexError):
        pass


def termux_exec(ld_preload):
    """The termux-exec library Termux's login chose, else its default."""
    for path in re.split(r"[:\s]+", ld_preload):
        if re.fullmatch(re.escape(str(LIB)) + r"/libtermux-exec[^/]*\.so", path):
            return path
    return str(LIB / "libtermux-exec-ld-preload.so")


def missing_settings(config, library):
    """The config.toml lines, by table, that are absent or have another value."""
    cli, env = config.get("cli", {}), config.get("env", {})
    lines = {"cli": [], "env": []}
    if cli.get("auto_update") is not False:
        lines["cli"].append("auto_update = false")
    current = env.get("LD_PRELOAD", "")
    if "libtermux-exec" not in current or not os.path.isfile(current):
        lines["env"].append('LD_PRELOAD = "%s"' % library)
    lines["env"] += ['%s = ""' % name for name in PROXY_VARS if env.get(name) != ""]
    return {table: entries for table, entries in lines.items() if entries}


def main(argv):
    if argv:
        print(__doc__.strip())
        return 0 if argv[0] in ("-h", "--help") else 2
    try:
        import tomllib
    except ModuleNotFoundError:
        sys.exit("install: Python 3.11 or newer is required (this is %d.%d)" % sys.version_info[:2])
    grok = Path.home() / ".grok"
    termux, command = grok / "termux", Path.home() / ".local/bin/grok"
    for directory in (grok, termux):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    command.parent.mkdir(parents=True, exist_ok=True)
    proxy = termux / "grok-dns-proxy.py"
    changed = not proxy.exists() or proxy.read_bytes() != (REPO / "libexec" / proxy.name).read_bytes()
    for name in HELPERS:
        copy(REPO / "libexec" / name, termux / name, 0o700)
    if changed:
        stop_proxy(termux)
    copy(REPO / "bin/grok", termux / "grok-wrapper.bak", 0o600)
    copy(REPO / "bin/grok", command, 0o700)
    print("install: installed %s and the helpers in %s" % (command, termux))

    config = grok / "config.toml"
    try:
        settings = tomllib.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        missing = missing_settings(settings, termux_exec(os.environ.get("LD_PRELOAD", "")))
    except (ValueError, TypeError, AttributeError) as error:
        sys.exit("install: cannot check %s (%s); fix it and run install.py again" % (config, error))
    if missing:
        print("install: grok is not ready. Set these in %s, under the existing table if there is one:"
              % config)
        for table, entries in missing.items():
            print("\n[%s]\n%s" % (table, "\n".join(entries)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
