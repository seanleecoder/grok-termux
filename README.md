# grok-termux

Run Grok Build (the unified `grok` CLI from x.ai, formerly Cursor) natively in
[Termux](https://termux.dev) on an unrooted Android phone (aarch64), without
proot, signed in with a Cursor or Grok account.

Upstream supports only macOS and glibc Linux. The official `linux-aarch64`
binary is static and runs on Android, but three things stop it from working
as shipped. This repository is a wrapper and three small helpers that fix
them:

| Problem on Termux | Fix |
| --- | --- |
| grok's sandbox uses Landlock, and on the author's phone a Landlock kernel defect restarts the device | `grok-seccomp-exec.py` starts grok under a seccomp filter that makes `landlock_create_ruleset/add_rule/restrict_self` fail with `ENOSYS` for grok and every process it starts; `GROK_SANDBOX=off` as well |
| grok unpacks a glibc Node (its background service) and Deno into `~/.grok/runtime`, and re-unpacks them when their size or mtime changes | `interp-patch.py` rewrites their `PT_INTERP` in place, same size and mtime, to `/data/data/com.termux/gld`, a symlink to Termux's glibc loader (`pkg install glibc-repo glibc-runner`) |
| the static front end resolves DNS through `/etc/resolv.conf`, which Android does not have | `grok-dns-proxy.py`, a loopback HTTPS CONNECT proxy in Termux Python (Android's resolver); port 443 and public addresses only |
| glibc Node cannot have the bionic termux-exec in `LD_PRELOAD` | grok runs without it; `~/.grok/config.toml` `[env]` gives it back to the commands grok runs and empties the proxy variables for them (grok 2.0.13's background service refuses `[shell_environment_policy]`) |

## Install

1. Prerequisites: `pkg install python glibc-repo && pkg install glibc-runner`.
2. Put the official binary in grok's own layout (the upstream `install.sh`
   executes the binary unguarded and edits shell rc files, so it is not used):

   ```bash
   v=$(curl -fsSL https://x.ai/cli/unified/latest); o=agent-host-$v-linux-aarch64
   mkdir -p ~/.grok/downloads ~/.grok/bin && cd ~/.grok/downloads
   curl -fsSLO https://x.ai/cli/unified/$o.gz && curl -fsSLO https://x.ai/cli/unified/$o.sha256
   gunzip -f $o.gz && echo "$(cut -d' ' -f1 $o.sha256)  $o" | sha256sum -c && chmod 755 $o
   ln -sfn ../downloads/$o ~/.grok/bin/agent-host && ln -sfn agent-host ~/.grok/bin/grok
   ```

   and the update channel in `~/.grok/config.toml`:

   ```toml
   [cli]
   channel = "unified"
   installer = "internal"

   [cli.channels.unified]
   binary = "agent-host"
   sources = [
       { url = "https://x.ai/cli/unified", auth = "anonymous" },
       { url = "https://storage.googleapis.com/grok-build-public-artifacts/cli/unified", auth = "anonymous" },
   ]
   ```
3. `python3 -I -B install.py` installs `~/.local/bin/grok`, the helpers in
   `~/.grok/termux/`, and adds `[cli] auto_update = false` and `[env]`
   (`LD_PRELOAD`, empty `HTTPS_PROXY`/`https_proxy`/`NODE_USE_ENV_PROXY`) to `~/.grok/config.toml` where
   missing (`--dry-run` shows what it would add). `~/.local/bin` must come
   before `~/.grok/bin` on `PATH` (the latter should not be on `PATH` at all).
4. `grok login` (device code; choose your account), then `grok`.

## Use

```
grok ...                 # as upstream
grok --termux-status     # read-only: wrapper, binary, loader link, proxy, runtime patch state, selftests
grok --termux-update     # grok update, then re-unpack + patch + smoke test; restores the old binary on failure
grok --termux-rollback   # switch to the previous binary (~/.grok/downloads or ~/.grok/termux/rollback)
```

grok's Node service reads `https_proxy` itself, so its https traffic also goes
through the proxy and Android's resolver (Private DNS, VPN); no extra setting
is needed.

## Limits

- Not supported by x.ai; an update can break it (`--termux-update` checks and
  rolls back). Runtime patching relies on grok's unpack check being size and
  mtime; a hash check upstream would defeat it. It also relies on
  `grok local-admission unpack` printing the runtime directory (2.0.13 does);
  if a release stops, starts fail with "unpack did not report a runtime
  directory" and `grok --termux-rollback` returns to the previous version.
- grok's own sandbox is off; Landlock is blocked, not emulated. Commands grok
  runs have your full Termux permissions.
- MCP servers, hooks and language servers start with grok's whole
  environment (no termux-exec, proxy variables set): give them absolute
  interpreter paths, not `#!/usr/bin/env` scripts.
- The proxy is reachable by other apps on the phone (Android loopback is
  shared); it only dials public addresses on port 443.

## Uninstall

`grok logout`; `kill $(cut -d' ' -f1 ~/.grok/termux/proxy.pid)`; remove
`~/.local/bin/grok`, `~/.grok` and `/data/data/com.termux/gld`.

## Tests

`python3 -B -m unittest discover -s tests` (on Termux through `agent-check --`).
The wrapper tests use a fake grok binary in a throwaway `HOME` and the
test-only link `/data/data/com.termux/gldt`.
