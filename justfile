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
