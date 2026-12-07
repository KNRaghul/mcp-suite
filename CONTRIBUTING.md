# Contributing to MCP Suite

Thanks for helping! Bug reports, docs fixes and pull requests are all welcome.

## Ground rules

* Be kind. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
* **Security issues go through private reporting**, not public issues. See [SECURITY.md](SECURITY.md).
* For anything larger than a small fix, open an issue first so we can agree on the approach.

## Development setup

```bash
git clone https://github.com/KNRaghul/mcp-suite.git && cd mcp-suite
uv venv --python 3.11 .venv && uv pip install -e ".[dev]"
# or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
uvx pre-commit install         # optional: run ruff on every commit
```

Optional, for the live inference tests: install [Ollama](https://ollama.com) and pull a small
model, then point the tests at it with `LIVE_OLLAMA_MODEL=<name>`.

## Before you open a pull request

Run the same checks CI runs:

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy src/ tests/ scripts/
SKIP_LIVE_OLLAMA=1 .venv/bin/pytest          # what CI runs (no local model)
.venv/bin/pytest                             # full suite, including live Ollama tests
.venv/bin/python scripts/verify_stdio.py     # live stdio handshake + stdout purity audit
```

## Engineering rules (please keep them)

1. **stdout belongs to JSON-RPC.** Never `print()` in `src/mcp_suite/` (ruff rule
   `T20` enforces this). Log with `shared.log.get_logger(...)`, which writes to stderr.
2. **Every server keeps both transports**: stdio and `--transport streamable-http`.
3. **No mocks in production code.** Real SQLite, real `jsonschema`, real hardware probes.
   Test doubles belong in `tests/` only.
4. **Typed and documented tools.** `mypy --strict` must stay clean. Every tool needs full
   annotations and a docstring written for an LLM reader: what it does, when to call it,
   and what it returns.
5. **Tests with every change.** A bug fix needs a test that fails without the fix. A new
   tool needs an end-to-end test over a real stdio session.

## Commit and PR style

* Keep PRs small and focused. Explain *why* in the description.
* Use clear, imperative commit subjects ("Add resume support to local_batch").
* Update the relevant README and `CHANGELOG.md` (under *Unreleased*) when behaviour changes.

## Project layout

See the *Layout* section of the [README](README.md#layout). Each server lives in
`src/mcp_suite/servers/<name>/` with its own README. Shared helpers (logging, SQLite, transports) are in
`src/mcp_suite/shared/`.

## Releasing (maintainers)

1. Move the *Unreleased* notes in `CHANGELOG.md` under a new version heading.
2. Bump `__version__` in `src/mcp_suite/__init__.py` (the package version is read from it).
3. Tag `vX.Y.Z` and create a GitHub release from the changelog entry.
