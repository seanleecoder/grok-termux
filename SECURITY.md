# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
**Security → Report a vulnerability** on this repository
([private vulnerability reporting](https://docs.github.com/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)).
Do not open a public issue for a vulnerability.

Include the grok-termux version (`grok --termux-status`, first line), the
grok version, your Android and Termux versions, and steps to reproduce.
Never include `~/.grok/auth.json`, `~/.grok/termux/proxy.token` or other
credentials.

Vulnerabilities in grok itself belong to xAI, not this project.

## Supported versions

Only the latest release is supported.

## Scope

In scope, for example:

- The Landlock guard: any way grok or a process it starts can issue
  `landlock_create_ruleset`, `landlock_add_rule` or `landlock_restrict_self`,
  or start without the seccomp filter (`libexec/grok-seccomp-exec.py`,
  `bin/grok`).
- The loopback proxy (`libexec/grok-dns-proxy.py`): reaching a non-public
  address or a port other than 443, bypassing the token when proxy
  authentication is on, logging request headers or the token, or making it
  crash or exhaust resources.
- The wrapper's file handling: the update, rollback and recovery paths,
  symlink or race issues in `~/.grok`, file modes set by `install.py`, and
  the in-place runtime patch (`libexec/interp-patch.py`).

## Accepted risks (documented, not vulnerabilities)

- grok's own sandbox is off: commands grok runs have the full permissions of
  the Termux app.
- Without proxy authentication, any app on the phone can use the proxy to
  reach public addresses on port 443 as Termux.
- The `.sha256` the install instructions check comes from the same server as
  the binary.
- grok-termux patches and runs xAI's binary on a platform xAI does not
  support; a grok update can change behavior this project relies on.
