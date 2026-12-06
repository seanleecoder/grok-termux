# AGENTS.md — grok-termux

Wrapper (`bin/grok`) and helpers (`libexec/`) that run the official static
grok binary natively on Termux. `install.py` deploys them to `~/.local/bin/grok`
and `~/.grok/termux/`; the live copies are what runs, so re-run the installer
after changing anything here.

## Rules

1. Run the suite before committing: `python3 -B -m unittest discover -s tests`
   through `agent-check --`. An empty collection is a failure.
2. Never let grok start outside `grok-seccomp-exec.py`: a Landlock syscall
   reaching the kernel can restart the author's phone. New code paths that
   execute the binary go through `guarded`.
3. `interp-patch.py` must open an already-patched file read-only only, and
   keep size and mtime when it writes.
4. Tests must not touch the real `/data/data/com.termux/gld`, `~/.grok` or the
   live proxy: use a throwaway `HOME` and `GROK_TERMUX_GLD`.
5. No credentials in logs or test output; never print `~/.grok/auth.json`.
