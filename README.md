# Standalone Python Package Harness

Domain-neutral, reproducible Python package harness for spec-driven development (SDD) and test-driven development (TDD). The scaffold intentionally contains no target-specific transport, parser, schema, or storage code.

## Prerequisites

- Python `>=3.12`
- [`uv`](https://docs.astral.sh/uv/) package manager
- [`just`](https://github.com/casey/just) command runner
- [`gitleaks`](https://github.com/gitleaks/gitleaks) secret scanner (required by `just check`)
- `git`

## Quick Start

```bash
# Install pinned public PyPI dependencies
uv sync --frozen

# Run the full verification gate (ruff, basedpyright, gitleaks, pytest)
just check
```

## CLI Usage

The bare harness exposes only `--help` and `--version`. Add target-specific arguments with the first approved spec in `docs/specs/`.

```bash
# Run through the module entry point
uv run python -m source_canary --help

# Or use the installed console script
uv run source-canary --help
```

## Exit Codes

The complete contract is defined in `src/source_canary/exit_codes.py`.

| Exit Code | Symbol | Meaning |
| :--- | :--- | :--- |
| `0` | `SUCCESS` | Command completed successfully. |
| `1` | `SCHEMA_ERROR` | Record failed strict schema validation. |
| `3` | `EMPTY_BATCH` | Zero records extracted. |
| `64` | `EX_USAGE` | Invalid CLI arguments or missing target inputs. |
| `69` | `EX_UNAVAILABLE` | Required transport or runtime dependency unavailable. |

Codes `1`, `3`, and `69` are reserved for the domain pipeline added after the first spec.

## Development Workflow

1. Write the feature spec in `docs/specs/<feature>.md` and obtain operator approval before implementing.
2. Add a sanitized offline fixture under `tests/fixtures/`.
3. Write failing tests first, then implement the green-state parser and schema.
4. Add target-specific `preview` and `run` recipes once the CLI surface is defined.
5. Run `just check` before handoff.

## Layout

```text
.
├── docs/specs/                 # Gate 1 specs (empty until the first feature)
├── src/source_canary/
│   ├── __init__.py
│   ├── __main__.py             # python -m source_canary
│   ├── cli.py                  # argparse boundary
│   └── exit_codes.py           # 0, 1, 3, 64, 69
├── tests/test_cli.py           # harness smoke tests
├── justfile                    # check, lint, fmt, typecheck, secrets, test
├── pyproject.toml
└── uv.lock
```

## Local-Only Files

`AGENTS.md` and `proposal/` are local agent/bidding artifacts. `just new-pkg` adds both to `.git/info/exclude`; they must never be committed or delivered. Keep them out of `.gitignore` so the delivered repository stays clean.

## Container Execution

```bash
docker build -t source-canary:latest .
docker run --rm source-canary:latest --help
```
