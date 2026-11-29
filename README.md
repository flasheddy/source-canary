# source-canary

[![Verify](https://github.com/flasheddy/source-canary/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/source-canary/actions/workflows/ci.yml)

`source-canary` is a standalone extraction contract observability CLI for public HTML and JSON sources. It probes declared endpoints against versioned contracts in `sources.toml`, classifies each source into one of five deterministic health states, records probe history and structural drift in SQLite, and emits pre-flight JSON plus daily Markdown reports so operators can detect upstream changes before downstream pipelines break.

```mermaid
flowchart TD
    Config["sources.toml + .env"] --> Validate["Validate contracts"]
    Validate --> Probe["Probe HTML / JSON"]
    Probe --> Evaluate["Classify five states"]
    Evaluate --> Store["Persist to canary.db"]
    Store --> JSON["sources.json + changes.json"]
    Store --> Report["Daily Markdown report"]
```

## Quickstart

### Prerequisites

- Python `>=3.12`
- [`uv`](https://docs.astral.sh/uv/) for dependency and command management
- [`just`](https://github.com/casey/just) for repository recipes
- [`gitleaks`](https://github.com/gitleaks/gitleaks) for the secret scan in `just check`
- `git`

### Install and configure

From a fresh clone, install the pinned public dependencies and create the local environment file:

```bash
git clone https://github.com/flasheddy/source-canary.git
cd source-canary
uv sync --frozen
cp .env.example .env
```

`SEC_USER_AGENT` must be a real contact string that identifies your application and a reachable contact, for example:

```dotenv
SEC_USER_AGENT="ExampleApp operations@example.com"
```

The SEC EDGAR profile sends this value as its `User-Agent`. Replace the placeholder with an accurate contact before probing; the sample value in `.env.example` is not a usable contact. `.env` is listed in `.gitignore` and must never be committed.

Validate the configuration without network access or a database:

```bash
uv run source-canary validate
```

```text
configuration valid: 3 source(s)
```

## CLI Usage

### `check`

Probe every enabled source, persist results to `canary.db`, and write all three artifacts:

```bash
uv run source-canary check
```

Representative healthy output:

```text
Slug                   Status   Tier  Items  HTTP  Exit
datagov_datasets       healthy  1     24     200   0
fedreg_documents       healthy  1     20     200   0
sec_edgar_submissions  healthy  1     1024   200   0
```

Probe one source and treat a `changed` result as a failure for CI:

```bash
uv run source-canary check --source datagov_datasets --strict
```

Representative output when that source is healthy:

```text
Slug              Status   Tier  Items  HTTP  Exit
datagov_datasets  healthy  1     24     200   0
```

`--strict` only changes the outcome for `changed`: without it the process exits `0`; with it the process exits `3`. A filtered run probes only the selected source, but the artifacts still describe every configured source and merge prior state from `canary.db` for sources that were not selected.

### `report`

Re-render artifacts from persisted state without any network requests:

```bash
uv run source-canary report
```

```text
report date: 2026-11-29
wrote: out/sources.json
wrote: out/changes.json
wrote: out/reports/2026-11-29.md
```

Re-render one historical day:

```bash
uv run source-canary report --date 2026-11-28
```

```text
report date: 2026-11-28
wrote: out/reports/2026-11-28.md
```

Historical mode reads only `probe_runs` and `drift_events` recorded on that UTC date and writes only the dated Markdown report. It never overwrites `out/sources.json` or `out/changes.json`.

### `list`

List every configured source and its latest persisted status:

```bash
uv run source-canary list
```

```text
Slug                   Name                                        Enabled  Kind  URL                                                                Tiers  Latest
datagov_datasets       Data.gov Catalog Dataset Listing            yes      html  https://catalog.data.gov/                                          2      unprobed
fedreg_documents       Federal Register Documents API              yes      json  https://www.federalregister.gov/api/v1/documents.json?per_page=20  1      unprobed
sec_edgar_submissions  SEC EDGAR Company Submissions (Apple Inc.)  yes      json  https://data.sec.gov/submissions/CIK0000320193.json                1      unprobed
```

`list` reports `unprobed` when `canary.db` does not exist and does not create the database.

### Module entry point

```bash
uv run python -m source_canary --help
```

```text
usage: source-canary [-h] [--version] {validate,check,report,list} ...

Extraction contract observability for declared data sources.

positional arguments:
  {validate,check,report,list}
    validate            Validate the configuration without probing or opening
                        the database.
    check               Probe enabled sources, persist results, and write
                        artifacts.
    report              Re-render artifacts and reports from persisted state.
    list                List configured sources and their latest known status.

options:
  -h, --help            show this help message and exit
  --version             show program's version number and exit
```

### Repository recipes

`just preview` performs a live, bounded smoke check of all three sources. It makes real HTTP requests and writes `canary-preview.db` plus artifacts under `out/preview/`:

> **Live network warning:** `just preview` requires network access and contacts the upstream services. It is intentionally excluded from `just check` and must not run in offline CI.

```bash
just preview
```

The recipe runs:

```bash
uv run source-canary check --db canary-preview.db --out-dir out/preview
```

Representative healthy output:

```text
Slug                   Status   Tier  Items  HTTP  Exit
datagov_datasets       healthy  1     24     200   0
fedreg_documents       healthy  1     20     200   0
sec_edgar_submissions  healthy  1     1024   200   0
```

Artifacts land in `out/preview/sources.json`, `out/preview/changes.json`, and `out/preview/reports/YYYY-MM-DD.md`.

Pass arbitrary arguments to the CLI through the `run` recipe:

```bash
just run list
```

```text
Slug                   Name                                        Enabled  Kind  URL                                                                Tiers  Latest
datagov_datasets       Data.gov Catalog Dataset Listing            yes      html  https://catalog.data.gov/                                          2      unprobed
fedreg_documents       Federal Register Documents API              yes      json  https://www.federalregister.gov/api/v1/documents.json?per_page=20  1      unprobed
sec_edgar_submissions  SEC EDGAR Company Submissions (Apple Inc.)  yes      json  https://data.sec.gov/submissions/CIK0000320193.json                1      unprobed
```

## Output Artifacts

`check` and default `report` write three deterministic artifacts, using atomic temporary-file replacement:

- `out/sources.json` — the pre-flight contract manifest for every configured source, including its bounds, tiers, fields, summary counts, readiness, and latest state.
- `out/changes.json` — the deduplicated drift and state-change feed ordered by `event_id`.
- `out/reports/YYYY-MM-DD.md` — the human-readable daily report with batch summary, health matrix, field coverage, and drift log.

The complete schemas, field constraints, and synthetic examples are in [data_dictionary.md](data_dictionary.md).

## Configuration

`sources.toml` has one `[settings]` table and one `[sources.<slug>]` table per source.

- `[settings]` defines the default `user_agent`, `timeout_seconds`, `min_interval_seconds`, `max_response_bytes`, and the `allowed_hosts` allowlist.
- Each source declares `name`, an `https://` `url`, `kind` (`html` or `json`), `enabled`, cardinality bounds (`min_items`, `warn_low_items`, `max_items`), ordered `tiers`, and `fields`.
- HTML fields select inside a container and read either text or an attribute. JSON fields use dot paths; `items_mode = "columnar"` projects parallel column arrays into rows.
- Header values of the form `"${ENV_VAR}"` are expanded from the process environment or the gitignored `.env` file. A missing or empty required value makes that source unavailable (exit `69`).

The three initial profiles are:

| Slug | Upstream | Kind | Tiers | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `fedreg_documents` | Federal Register Documents API | `json` | 1 | `results` array; requires `document_number`, `title`, `type`, `publication_date`, and `html_url`. |
| `sec_edgar_submissions` | SEC EDGAR Company Submissions (Apple Inc.) | `json` | 1 | Columnar `filings.recent`; sends `SEC_USER_AGENT`; requires `accessionNumber`, `filingDate`, `form`, and `primaryDocument`. |
| `datagov_datasets` | Data.gov Catalog Dataset Listing | `html` | 2 | Tier 1 selects `li.organization-datasets__item`; tier 2 falls back to `div.dataset-content`. |

### Tier fallback

Tiers are contiguous and ordered from `1` to `N`. Tier 1 is the primary contract. If tier 1 matches no items, the extractor tries tier 2, then later tiers. A match on tier 2 or higher is a `degraded` result (`tier_fallback`, exit `3`). If no tier matches, the source is `broken` (`no_tier_match`, exit `1`).

### Five health states

| State | Default exit | `--strict` exit | Meaning |
| :--- | :--- | :--- | :--- |
| `healthy` | `0` | `0` | Tier 1 matched, cardinality is at or above the warning threshold and within bounds, required fields are fully covered, and the skeleton matches the active baseline. |
| `changed` | `0` | `3` | The contract otherwise passes, but the structural skeleton differs from the active baseline. |
| `degraded` | `3` | `3` | A fallback tier matched, cardinality fell into the warning band, or an optional field that the baseline covered dropped to zero coverage. |
| `broken` | `1` | `1` | Parsing failed, no tier matched, cardinality left the hard bounds, a required field lost coverage, or columnar arrays were ragged. |
| `unavailable` | `69` | `69` | A transport, boundary, environment, or storage failure occurred before contract evaluation. |

`changed` exits `0` unless `--strict` is set. The state is informational and rotates the baseline immediately, so the next run with the same structure evaluates as `healthy`.

### Conditional requests and `304 Not Modified`

The probe sends `If-None-Match` and `If-Modified-Since` only when the configuration did not change, a baseline exists, the latest run is `healthy`, `changed`, or `degraded`, and the latest run stored an `ETag` or `Last-Modified` value. On `304 Not Modified`, the latest metrics are carried forward, a new probe row is stored with `not_modified = 1` and `response_bytes = 0`, and the same five-state evaluator runs against the active baseline. Consecutive unchanged failures are deduplicated in `drift_events`.

### Baselines and configuration changes

The first evaluated run establishes a baseline when none exists, including a degraded first result. `changed` replaces the baseline with the new run so the change is recorded once. `degraded`, `broken`, and `unavailable` preserve the prior baseline; a later recovery can establish a fresh one. Changing any contract parameter covered by `config_hash` clears the baseline, forces an unconditional request, and records a `config_changed` event; a healthy or degraded result then establishes a new baseline.

## Exit Codes

| Exit code | Meaning |
| :--- | :--- |
| `0` | Success: all probed sources are healthy, or changed without `--strict`. |
| `1` | Contract error: at least one source is broken. |
| `3` | Degraded: at least one source is degraded, or changed with `--strict`. |
| `64` | Usage or configuration error: invalid arguments, unknown or disabled source slug, invalid date, or invalid `sources.toml`. |
| `69` | Unavailable: network, boundary, environment, runtime, or storage failure. |

When a batch contains several outcomes, precedence is `64 > 1 > 69 > 3 > 0`. One failing source does not stop the remaining sources from being probed.

## Databases

`check` uses `canary.db` by default; `report` and `list` read it when present but do not create it. Use `--db PATH` to select another file.

The `preview` recipe uses the separate `canary-preview.db` and writes artifacts to `out/preview/`, so a live smoke check never mixes with the default `canary.db` state.

## Development

Run the canonical offline gate before handoff:

```bash
just check
```

This runs `lint`, `typecheck`, `secrets`, and `test`. Network access is not required. `just fmt` formats the source tree.

## Container

The image contains the CLI and its dependencies and defaults to `--help`:

```bash
docker build -t source-canary:latest .
docker run --rm source-canary:latest --help
```

The image does not include `sources.toml`, a `.env` file, or credentials. Mount a configuration and provide `SEC_USER_AGENT` in the environment before running a live `check`.

## License

Released under the [MIT License](LICENSE).
