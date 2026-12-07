# Contributing

Thanks for helping. Bug reports, device reports and pull requests are welcome.

## Safety rules

These protect the phone you test on. Pull requests that break them will not
be merged.

1. **Never start the grok binary without the guard.** On some Android vendor
   kernels a Landlock syscall restarts the device. Every code path that runs
   the binary goes through `guarded` in `bin/grok`, which starts it under
   `libexec/grok-seccomp-exec.py`. Do not run `~/.grok/bin/grok` or
   `~/.grok/bin/agent-host` directly, and do not use the upstream `install.sh`.
2. `libexec/interp-patch.py` opens an already-patched file read-only only, and
   keeps size and mtime when it writes (grok re-unpacks otherwise).
3. Tests never touch the real `/data/data/com.termux/gld`, `~/.grok` or the
   running proxy: use a throwaway `HOME` and `GROK_TERMUX_GLD`, as the
   existing tests do.
4. No credentials in logs, test output or issues: never print
   `~/.grok/auth.json` or `~/.grok/termux/proxy.token`.

## Development

```bash
git clone https://github.com/seanleecoder/grok-termux.git
cd grok-termux
python3 -B -m unittest discover -s tests -v
python3 -I -B install.py          # deploy your working copy
```

The installed copies in `~/.local/bin` and `~/.grok/termux` are what runs:
re-run `install.py` after a change.

On Termux every test must run and pass; none may be skipped. Off Termux (a
laptop, CI) the wrapper tests are skipped with a reason and the rest must
pass. CI runs on Linux only, so describe in your pull request how you tested
on a phone, with the device, Android, Termux and grok versions.

Style: standard-library Python 3.11+, bash for the wrapper, no new
dependencies. Python #! lines combine flags (`python3 -IB`).

## Pull requests

- One change per pull request, with a test where it can have one.
- Update README.md when behavior or commands change, and add a line to
  CHANGELOG.md under "Unreleased".

## Reporting a device restart or crash

If a phone restarted while grok was running, say so in the issue with the
device model, Android version, kernel (`uname -r`) and what grok was doing.
Do not try to reproduce it without the guard.
