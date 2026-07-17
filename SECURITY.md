# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for a security vulnerability. Instead,
use GitHub's private vulnerability reporting for this repository (Security
tab → "Report a vulnerability"), or email the maintainer directly if that's
unavailable. Include:

- A description of the vulnerability and its impact
- Steps to reproduce (a minimal repro is ideal)
- Any relevant logs or configuration (with secrets redacted)

You should get an initial response within a few days.

## Scope and design context

quietdesk is a **single-user, local-first application** with no
application-level authentication by design — it's meant to run on your own
machine, bound to `127.0.0.1`, with remote access (if any) handled at the
network layer (e.g. Tailscale), not by this app. Reports arguing "there's no
login screen" are expected behavior, not a vulnerability — see
[`SPEC.md`](SPEC.md) for the reasoning. Reports about the following ARE in
scope and welcome:

- Credentials (Slack tokens, Telegram session files, mail passwords, Graph
  refresh tokens) being written somewhere other than `~/.quietdesk/`, logged
  in plaintext, or otherwise exposed beyond their intended local storage
- Anything that could cause a message to be sent outward (Slack, Telegram,
  email) without the explicit preview → Send step described in
  [`README.md`](README.md)
- Anything that could mark a source message read without an explicit
  user action
- Injection vulnerabilities (SQL, command, path traversal) reachable from
  collected message content — remember that Slack/Telegram/email content is
  attacker-influenced input from quietdesk's point of view
- Dependency vulnerabilities with a realistic exploit path in this project's
  actual usage

## Supported versions

quietdesk is pre-1.0 and evolving quickly; only the latest commit on `main`
is supported. There is no LTS branch yet.
