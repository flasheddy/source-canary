# source-canary

[![Verify](https://github.com/flasheddy/source-canary/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/source-canary/actions/workflows/ci.yml)

`source-canary` reads `sources.toml`, probes HTML and JSON endpoints against versioned response contracts, stores probe history and drift events in SQLite, and writes `sources.json`, `changes.json`, and dated Markdown reports.

## Quickstart

```bash
uv sync --frozen
cp .env.example .env
```

Set `SEC_USER_AGENT` in `.env` to a real contact string:

```dotenv
SEC_USER_AGENT="ExampleApp operations@example.com"
```

```bash
uv run source-canary validate
uv run source-canary check
```

## Usage

```bash
uv run source-canary validate
uv run source-canary check --strict
uv run source-canary report
uv run source-canary list
```

`validate` checks `sources.toml` without network access or a database. `check` probes enabled sources, persists results to `canary.db`, and writes artifacts under `out/`. `--strict` promotes `changed` from exit `0` to exit `3`.

Example `check` output; item counts depend on the upstream snapshot:

```text
Slug                   Status   Tier  Items  HTTP  Exit
datagov_datasets       healthy  1     <n>    200   0
fedreg_documents       healthy  1     <n>    200   0
sec_edgar_submissions  healthy  1     <n>    200   0
```

`report` and `list` open an existing database read-only; they never create or modify it. `report --date YYYY-MM-DD` writes only that day's Markdown report. If the database is missing, `report` still writes unprobed artifacts and `list` reports `unprobed`. Add `--json` to any command for machine-readable output, and run `source-canary <command> --help` for full flags.

Exit codes:

- `0`: all probed sources are healthy, or changed without `--strict`.
- `1`: at least one source is broken.
- `3`: at least one source is degraded, or changed with `--strict`.
- `64`: usage or configuration error.
- `69`: unavailable source, storage failure, or output/filesystem error.

Batch precedence is `64 > 1 > 69 > 3 > 0`; one failing source does not stop the others. The CLI has no scheduler or alerting; run it from cron, systemd, or CI and alert on the exit code or artifacts.

## Configuration and Artifacts

`sources.toml` defines global settings and one `[sources.<slug>]` entry per target, including the URL, payload kind, cardinality bounds, ordered tiers, and fields. Selector, validation, baseline, and `304` rules are in [`docs/specs/source-canary-v1.md`](docs/specs/source-canary-v1.md).

`check` and default `report` write `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md`. `sources.json` covers every configured source, including disabled and unprobed entries. `changes.json` is a cumulative, deduplicated drift and incident log; it can contain events older than the report date, and healthy recoveries are not appended. Schemas and field constraints are in [`data_dictionary.md`](data_dictionary.md).

## Development and Docker

```bash
just check      # offline gate: lock, lint, typecheck, secrets, tests
just preview    # live network smoke check; writes canary-preview.db and out/preview/
```

The image does not include `sources.toml` or `.env`; mount the config and pass `SEC_USER_AGENT`. The entrypoint is `source-canary`.

```bash
docker build -t source-canary .
docker run --rm --read-only \
  -v "$PWD/sources.toml:/app/sources.toml:ro" \
  -v "$PWD/out:/app/out" \
  -e SEC_USER_AGENT \
  source-canary check --db /app/out/canary.db --out-dir /app/out
```
