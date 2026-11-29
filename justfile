set shell := ["bash", "-uc"]

# Run full canonical verification
check: lint typecheck secrets test

# Fast linter check
lint:
    uv run ruff check .
    uv run ruff format --check .

# Auto-format source code
fmt:
    uv run ruff format .

# Strict typechecking
typecheck:
    uv run basedpyright

# Secret scan using gitleaks
secrets:
    gitleaks dir . --no-banner --redact --log-level warn

# Run offline test suite
test *args:
    uv run pytest {{ args }}

# Live bounded 3-source smoke check; network required; never part of check
preview:
    uv run source-canary check --db canary-preview.db --out-dir out/preview

# Run the CLI with arbitrary arguments
run *args:
    uv run source-canary {{ args }}
