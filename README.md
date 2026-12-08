# grok-termux

Run the `grok` command-line tool from xAI's Grok Build natively in
[Termux](https://termux.dev) on an unrooted aarch64 Android phone, without
proot, signed in with a Grok or Cursor account.

> **Unofficial.** grok-termux is an independent community project. It is not
> affiliated with, endorsed by or supported by xAI. "Grok" and "Grok Build"
> are trademarks of their owners. This repository contains no xAI software:
> you download the official binary from xAI yourself, under xAI's terms.
> Running it on Android, patching its unpacked runtime and turning off its
> sandbox are unsupported by xAI and at your own risk.

The [Grok Build CLI](https://docs.grok.com/build/whats-new) (2.x, which
merged the Grok CLI and the Cursor CLI) does not support Android. Its
official `linux-aarch64` binary is static and runs there, but four things stop it from working as shipped. This repository
is a wrapper and three small helpers that fix them:

| Problem on Termux | Fix |
| --- | --- |
| grok's sandbox uses Landlock; on some Android vendor kernels a Landlock call restarts the device (observed on a Samsung Galaxy SM-S942B, Android 17, kernel 6.12.69-android16) | `grok-seccomp-exec.py` starts grok under a seccomp filter that makes `landlock_create_ruleset/add_rule/restrict_self` fail with `ENOSYS` for grok and every process it starts; `GROK_SANDBOX=off` as well |
| grok unpacks a glibc Node (its background service) and Deno into `~/.grok/runtime`, and re-unpacks them when their size or mtime changes | `interp-patch.py` rewrites their `PT_INTERP` in place, same size and mtime, to `/data/data/com.termux/gld`, a symlink to Termux's glibc loader (`glibc-runner`) |
| the static front end resolves DNS through `/etc/resolv.conf`, which Android does not have | `grok-dns-proxy.py`, a loopback HTTPS CONNECT proxy in Termux Python (Android's resolver); port 443 and public addresses only; it tries IPv6 and IPv4 addresses side by side, so a network with a broken IPv6 or NAT64 path still works |
| glibc Node cannot have Termux's bionic `termux-exec` in `LD_PRELOAD` | grok runs without it; `~/.grok/config.toml` `[env]` gives it back to the commands grok runs and empties the proxy variables for them |

## Security

Read this before installing.

- **grok's own sandbox is off.** Landlock is blocked, not emulated, so the
  commands grok runs (shell, git, package managers, MCP servers) have your
  full Termux permissions and can read everything Termux can, including
  `~/.grok/auth.json`. Use grok's permission prompts accordingly.
- **The loopback proxy is shared.** Android's loopback interface is shared by
  all apps, so any app on the phone can connect to the proxy. It only dials
  public addresses on port 443, but traffic an app sends through it leaves
  the phone as Termux's traffic, so per-app firewall or VPN rules for that
  app do not apply to it. `grok --termux-proxy-auth on` makes the proxy
  require a per-install token (see [Proxy authentication](#proxy-authentication)).
- **The download check is an integrity check.** The `.sha256` file comes from
  the same server as the binary, so it detects a corrupted download, not a
  compromised server.
- The wrapper turns off grok's telemetry (`GROK_TELEMETRY_ENABLED=0`) and its
  background auto-updater; updates go through `grok --termux-update`.

Report vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

## Requirements

- An aarch64 (arm64) Android phone; no root.
- Termux from [F-Droid](https://f-droid.org/packages/com.termux/) or
  [GitHub](https://github.com/termux/termux-app/releases) (package
  `com.termux`). The Google Play build is not tested.
- Python 3.11 or newer (Termux's `python` package), `git`, `curl`,
  `glibc-repo` and `glibc-runner`.
- Tested with grok 2.0.13 on a Samsung Galaxy SM-S942B (Android 17),
  termux-exec 2.5.0 and Python 3.14. Later grok releases may need changes;
  `grok --termux-update` checks a new version and rolls back if it fails.

## Install

1. Packages (glibc-runner is only available once glibc-repo is installed):

   ```bash
   pkg upgrade
   pkg install git python curl glibc-repo
   pkg install glibc-runner
   ```

2. This repository:

   ```bash
   git clone https://github.com/seanleecoder/grok-termux.git ~/grok-termux
   ```

3. The official binary, in grok's own layout. The upstream `install.sh`
   runs the binary unguarded and edits shell startup files, so it is not
   used. The subshell keeps your shell in its current directory:

   ```bash
   (
     set -e
     v=$(curl -fsSL https://x.ai/cli/unified/latest)
     [[ "$v" =~ ^[0-9A-Za-z._-]+$ ]] || { echo "unexpected version: $v" >&2; exit 1; }
     o="agent-host-$v-linux-aarch64"
     mkdir -p ~/.grok/downloads ~/.grok/bin
     cd ~/.grok/downloads
     curl -fsSLO "https://x.ai/cli/unified/$o.gz"
     curl -fsSLO "https://x.ai/cli/unified/$o.sha256"
     gunzip -f "$o.gz"
     echo "$(cut -d' ' -f1 "$o.sha256")  $o" | sha256sum -c
     chmod 755 "$o"
     ln -sfn "../downloads/$o" ~/.grok/bin/agent-host
     ln -sfn agent-host ~/.grok/bin/grok
   )
   ```

4. grok's update channel in `~/.grok/config.toml`. If the file does not
   exist yet, this creates it; if it does, add the same lines by hand:

   ```bash
   [ -e ~/.grok/config.toml ] || cat > ~/.grok/config.toml <<'EOF'
   [cli]
   channel = "unified"
   installer = "internal"

   [cli.channels.unified]
   binary = "agent-host"
   sources = [
       { url = "https://x.ai/cli/unified", auth = "anonymous" },
       { url = "https://storage.googleapis.com/grok-build-public-artifacts/cli/unified", auth = "anonymous" },
   ]
   EOF
   ```

5. `~/.local/bin` first on `PATH` (`~/.grok/bin` must not be on `PATH` at
   all: the `grok` there runs without the Landlock guard), then the wrapper:

   ```bash
   echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
   export PATH="$HOME/.local/bin:$PATH"
   python3 -I -B ~/grok-termux/install.py
   ```

   This installs `~/.local/bin/grok`, the helpers in `~/.grok/termux/`, and
   adds `[cli] auto_update = false` and `[env]` (`LD_PRELOAD` = your
   termux-exec library, empty `HTTPS_PROXY`/`https_proxy`/`NODE_USE_ENV_PROXY`)
   to `~/.grok/config.toml` where missing; the previous file is kept as
   `config.toml.bak-termux`. When the proxy script changed, a running proxy
   is stopped so the next `grok` starts the new one. `--dry-run` shows what it
   would do. It warns about anything else that is missing.

6. Check, sign in, start:

   ```bash
   grok --termux-status   # both selftests must PASS
   grok login             # device code; choose your account
   grok
   ```

## Use

```
grok ...                        # as upstream
grok --termux-status            # read-only: wrapper, binary, loader link, proxy, runtime patch state, selftests
grok --termux-update            # grok update, then re-unpack + patch + smoke test; restores the old binary on failure
grok --termux-rollback          # switch to the previous binary (~/.grok/downloads or ~/.grok/termux/rollback)
grok --termux-proxy-auth on|off # require a per-install token at the loopback proxy (off by default)
```

Do not run `grok update` directly: the auto-update switch is off, and
`--termux-update` also patches and checks the new version.

The wrapper sets, for grok and everything it starts: `GROK_SANDBOX=off`,
`GROK_DISABLE_AUTOUPDATER=1`, `GROK_TELEMETRY_ENABLED=0`, `TMPDIR` (if
unset), `SSL_CERT_FILE` (Termux's CA bundle), `BROWSER=termux-open-url` (for
`grok login`), `HTTPS_PROXY`/`https_proxy` (the loopback proxy; grok's Node
service reads them too, so its traffic also uses Android's resolver, Private
DNS and VPN) and `NO_PROXY` (loopback added); it removes `LD_PRELOAD`.

### Proxy authentication

`grok --termux-proxy-auth on` writes a random token to
`~/.grok/termux/proxy.token` (mode 0600), restarts the proxy so that it
refuses requests without the token as the Basic proxy password, and stops
grok's background service so it restarts with the new proxy URL. The token
is never printed or logged. `off` removes it. It is off by default: grok's
front end was checked to send the credentials, but not every network path of
grok's Node service has been; if something stops connecting, turn it off.

## Troubleshooting

- `grok: command not found`, or `--termux-status` warns that `grok` on PATH
  is not the guarded wrapper: fix `PATH` as in Install step 5.
- `Termux glibc is missing`: `pkg install glibc-repo && pkg install glibc-runner`.
- `unpack did not report a runtime directory`: a grok release changed how it
  unpacks its runtime. `grok --termux-rollback` returns to the previous
  version; please open an issue with the grok version.
- `update recovery pending`: an update was interrupted;
  `grok --termux-rollback` finishes the recovery.
- Network errors: see `~/.grok/termux/proxy.log` and `proxy.err` (they never
  contain request headers or tokens). `connect HOST via IP after N failed`
  means some of a host's addresses are unreachable from this network (often
  its IPv6 or NAT64 path) and another one was used.
- When reporting a problem, include `grok --termux-status` output, never
  `~/.grok/auth.json` or `proxy.token`.

## Limits

- Not supported by xAI; an update can break it (`--termux-update` checks and
  rolls back). Runtime patching relies on grok's unpack check being size and
  mtime; a hash check upstream would defeat it. It also relies on
  `grok local-admission unpack` printing the runtime directory (2.0.13 does).
- MCP servers, hooks and language servers start with grok's whole
  environment (no termux-exec, proxy variables set): give them absolute
  interpreter paths, not `#!/usr/bin/env` scripts.
- Other glibc programs grok might unpack are reported by `--termux-status`
  but not patched.

## Uninstall

```bash
grok leader kill                                  # stop grok's background service
python3 -I -B ~/grok-termux/install.py --uninstall
```

This stops the proxy and removes `~/.local/bin/grok` (if it is the installed
wrapper), `~/.grok/termux` (helpers, logs, rollback copies), the loader link
`/data/data/com.termux/gld`, and the `config.toml` keys install added
(unchanged ones only; the file is backed up as `config.toml.bak-termux`).
It keeps the grok binary, your login and grok's settings. To remove those
too: `grok logout`, then `rm -rf ~/.grok ~/.local/bin/grok`.

## Tests

```bash
python3 -B -m unittest discover -s tests -v
```

On Termux every test runs (none may be skipped). Elsewhere the Termux-only
wrapper tests are skipped with a reason and the rest run. The wrapper tests
use a fake grok binary in a throwaway `HOME` and the test-only link
`/data/data/com.termux/gldt`; no test touches `~/.grok` or the real proxy.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).
MIT licensed; see [LICENSE](LICENSE).
