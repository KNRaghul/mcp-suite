## What and why

<!-- What does this change, and why is it needed? Link the issue: Fixes #123 -->

## How it was tested

<!-- Commands you ran and what they printed. New behaviour needs a new test. -->

## Checklist

- [ ] `ruff check .` and `ruff format --check .` pass
- [ ] `mypy src/ tests/ scripts/` passes
- [ ] `pytest` passes (and `scripts/verify_stdio.py` if transports or servers changed)
- [ ] No `print()` / stdout writes in `src/mcp_suite/`
- [ ] README of the affected server and `CHANGELOG.md` (*Unreleased*) updated
- [ ] No secrets, tokens or real hostnames in code, tests or fixtures
