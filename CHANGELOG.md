# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- `install.py` only copies files. It checks `~/.grok/config.toml` and prints the
  settings to add instead of editing the file, and exits 1 while some are missing.

### Fixed

- When a grok release was replaced under the same file name, `grok --termux-rollback`
  could not return to the earlier build, and the next `grok --termux-update` overwrote
  its backup, even when there was nothing to update.

### Removed

- `install.py --uninstall`, `--dry-run` and `--home`. The README lists the commands
  to uninstall.
- `grok --termux-proxy-auth` and the proxy's token check. It was off by default.
  If you had turned it on, any app on the phone can use the loopback proxy again,
  for public addresses on port 443 only. You can delete `~/.grok/termux/proxy.token`.

## [0.1.1] - 2026-12-22

### Fixed

- The loopback proxy tried a host's addresses one at a time with 30 seconds
  each, so on a network whose IPv6 (NAT64) path is down, grok timed out before
  any IPv4 address was tried (`grok usage`: "the operation timed out"). It now
  races the addresses RFC 8305 style: families interleaved, a new attempt every
  0.25 s or as soon as one fails, one 30 s limit for the whole race. It still
  dials only the vetted address literals.
- `install.py` stops a running proxy when the proxy script changed; before, the
  wrapper kept using the old proxy until it exited.

### Security

- The proxy refused IPv4-mapped loopback and LAN addresses but not their
  well-known-prefix NAT64 forms (`64:ff9b::7f00:1`, `64:ff9b::c0a8:101`), which
  Python counts as global. NAT64 addresses are now judged by the IPv4 address
  they carry.

Older entries are in the [GitHub releases](https://github.com/seanleecoder/grok-termux/releases).
