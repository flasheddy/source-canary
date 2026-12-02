set shell := ["bash", "-uc"]

# Default recipe: run the canonical verification gate.
[group("gate")]
default: check

# Run full canonical verification
[group("gate")]
check: lock lint typecheck secrets test

# Live bounded 3-source smoke check; network required; never part of check
[group("canary")]
preview:
    uv run --frozen --no-sync source-canary check --db canary-preview.db --out-dir out/preview

# Run the CLI with arbitrary arguments
[group("canary")]
run *args:
    uv run --frozen --no-sync source-canary {{ args }}

# Run offline test suite
[group("test")]
test *args:
    uv run --frozen --no-sync pytest {{ args }}

# Strict typechecking
[group("test")]
typecheck:
    uv run --frozen --no-sync basedpyright

# Auto-format source code
[group("toolchain")]
fmt:
    uv run --frozen --no-sync ruff format .

# Verify that uv.lock matches pyproject.toml without touching the environment
[group("toolchain")]
lock:
    uv lock --check

# Sync the exact locked environment (cold start)
[group("toolchain")]
sync:
    uv sync --frozen

# Fast linter check
[group("verify")]
lint:
    just --fmt --check
    uv run --frozen --no-sync ruff check .
    uv run --frozen --no-sync ruff format --check .

# Host-only markdown lint; intentionally excluded from `check` for CI parity
[group("verify")]
lint-md:
    rumdl fmt --check README.md data_dictionary.md

# Secret scan using gitleaks
[group("verify")]
secrets:
    gitleaks dir . --no-banner --redact --log-level warn
