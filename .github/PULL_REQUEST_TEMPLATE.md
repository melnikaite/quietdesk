## Summary

<!-- What does this change do, and why? Link an issue if there is one. -->

## Checklist

- [ ] `uv run pytest` passes
- [ ] `uv run ruff check .` passes
- [ ] No secrets, tokens, or real credentials included (check `git diff` carefully)
- [ ] Code/comments/UI strings/commit messages are in English (public repo)
- [ ] New behavior respects: read has no side effects; outbound sends always
      go through an explicit preview → Send step (see `CLAUDE.md`)

## Test plan

<!-- How did you verify this? Manual steps, new tests added, etc. -->
