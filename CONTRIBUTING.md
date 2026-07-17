# Contributing to quietdesk

quietdesk is a single-user, local-first tool with a fairly opinionated
design (see [`SPEC.md`](SPEC.md) and [`CLAUDE.md`](CLAUDE.md)) — please
open an issue to discuss anything nontrivial before sending a large PR.

## Development setup

```sh
git clone git@github.com:melnikaite/quietdesk.git
cd quietdesk
uv sync
```

You'll want a local OpenAI-compatible LLM server reachable at the URL in
`config.example.yaml` (`http://127.0.0.1:1240/v1` by default) for anything
that touches classification, routing, or the local model — most of the test
suite that depends on it will skip or use fakes if it's unreachable, but a
few tests do call it live to catch real integration issues.

## Running checks

```sh
uv run pytest         # full test suite
uv run ruff check .   # lint
```

Both must pass before a PR is merged. If you're touching `static/*`, also
sanity-check with `node --check static/app.js` (no build step, but it
should at least parse).

## Ground rules

The short version — see [`CLAUDE.md`](CLAUDE.md) for the full list:

- **English only** — code, comments, commit messages, UI strings, docs.
  This is a public repo.
- **Never commit secrets.** Real config and credentials live under
  `~/.quietdesk/`, never in the repo. `config.example.yaml` only ever holds
  placeholders.
- **Read never has side effects**; **outbound sends are never silent** —
  both are load-bearing invariants throughout the codebase, not just UI
  conventions. A change that violates either will be asked to change.
- Prefer small, focused PRs. Don't bundle a refactor with a feature unless
  the refactor is required to build the feature.
- No comments explaining *what* code does — only *why*, when it's
  non-obvious (a hidden constraint, a workaround for a specific bug, a
  surprising invariant).

## Commit messages

Describe the *why*, not a restatement of the diff. Keep the subject line
under ~70 characters.

## Reporting bugs / requesting features

Use the issue templates. For anything security-sensitive, see
[`SECURITY.md`](SECURITY.md) instead of opening a public issue.
