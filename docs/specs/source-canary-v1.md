# Specification: `source-canary` v1 — Extraction Contract Observability CLI

- **Status:** Draft (Gate 1 — Pending Operator Approval)
- **Version:** `1.0.0`
- **Package:** `source-canary` (`python -m source_canary` / `source-canary`)
- **Target Runtime:** Python `>=3.12`

---

## 1. Purpose & Problem Statement

Downstream web scrapers, regulatory monitors, and ETL pipelines silently degrade or fail when upstream HTML DOM structures or JSON API payloads drift. **`source-canary`** is a standalone extraction contract observability CLI that probes declared data sources against versioned extraction contracts (`sources.toml`), classifies source health into a deterministic 5-state model, records historical runs and structural drift events in SQLite (`canary.db`), and emits machine-readable pre-flight artifacts (`out/sources.json`, `out/changes.json`) alongside human-readable daily Markdown reports (`out/reports/YYYY-MM-DD.md`).

### Locked Stack Decisions

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| HTTP Transport | `httpx` (synchronous `httpx.Client`) | Deterministic streaming boundary checks, custom transport injection (`httpx.MockTransport`) for 100% offline tests, zero async loop overhead. |
| HTML Parsing | `selectolax` (`LexborHTMLParser`) | Fast CSS selector querying and DOM subtree traversal for item-invariant HTML skeleton hashing. |
| Config & Contracts | `pydantic>=2.8.0` (Pydantic v2) + `tomllib` | Strict schema validation for `sources.toml`, extracted records, and JSON output artifacts. |
| Persistence | Stdlib `sqlite3` (`PRAGMA user_version = 1`) | Zero-configuration transactional persistence for baselines, conditional HTTP headers (`ETag` / `Last-Modified`), probe history, and drift events. |
| Removed / Excluded | No `pyarrow`; drop `pytest-asyncio` | Lightweight observability package with no Parquet output; purely synchronous execution and test suite. |

---

## 2. Non-Goals (v1)

The following are explicitly out of scope for v1:

1. **Web / Astro UI:** All human-facing output is terminal tables and static Markdown reports (`out/reports/YYYY-MM-DD.md`).
2. **Headless Browser Rendering:** No Playwright, Selenium, or JS runtime execution; only static HTTP responses (`html` and `json`) are probed.
3. **Automated LLM Selector or Schema Repair:** Drift is detected, diffed, and reported deterministically; no LLM API calls are made.
4. **Built-in Daemon or Scheduler:** `source-canary` runs as a finite CLI command invoked interactively, in CI, or by an external scheduler (`cron`, `systemd`, GitHub Actions).

---

## 3. Architecture & Data Flow

```mermaid
flowchart TD
    A["sources.toml + .env"] --> B["Boundary & Config Validator"]
    B --> C["Sync HTTP Probe (httpx + 304 Cache)"]
    C --> D["Tiered Extractor (selectolax / JSON)"]
    D --> E["Item-Invariant Skeleton Hasher"]
    E --> F["5-State Health Evaluator"]
    F --> G["SQLite Store (canary.db)"]
    G --> H["Artifacts (sources.json, changes.json, YYYY-MM-DD.md)"]
```

### Package Layout

```text
.
├── docs/specs/
│   └── source-canary-v1.md         # This specification
├── sources.toml                    # 3 production source profiles (JSON + HTML)
├── src/source_canary/
│   ├── __init__.py
│   ├── __main__.py                 # python -m source_canary entry point
│   ├── artifacts.py                # Atomic writers for sources.json, changes.json, reports/YYYY-MM-DD.md
│   ├── cli.py                      # argparse CLI (validate, check, report, list)
│   ├── config.py                   # tomllib loader, .env interpolation, URL & allowlist validation
│   ├── db.py                       # sqlite3 schema, migrations (user_version = 1), transactional queries
│   ├── evaluator.py                # 5-state classification, 304 carry-forward, drift diff computation
│   ├── exit_codes.py               # Canonical exit codes (0, 1, 3, 64, 69) & batch precedence resolver
│   ├── extract.py                  # Tiered HTML/JSON extraction, field validation, skeleton hashing
│   ├── http.py                     # Sync httpx client, rate limiter, host allowlist, size & magic-byte guards
│   └── models.py                   # Pydantic v2 models for config, probe results, drift events, and outputs
└── tests/
    ├── fixtures/                   # Sanitized offline HTML & JSON payloads (baseline, changed, degraded, broken)
    ├── test_cli.py
    ├── test_config.py
    ├── test_db.py
    ├── test_evaluator.py
    ├── test_extract.py
    └── test_http.py
```

---

## 4. CLI Contract & Exit Code Precedence

### 4.1 Subcommands

```text
source-canary [--version] [--help] <subcommand> [options]
```

#### 1. `source-canary validate`

Validates `sources.toml` syntax, Pydantic contract invariants, URL boundary rules, host allowlist consistency, tier contiguity, cardinality bounds (`1 <= min_items <= warn_low_items <= max_items`), and required environment variable references without making network calls or opening SQLite.

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--json` — Emit validation result as JSON to `stdout`.

#### 2. `source-canary check`

Executes probes against enabled sources (or a filtered subset), persists results to SQLite, and writes all output artifacts (`out/sources.json`, `out/changes.json`, `out/reports/YYYY-MM-DD.md`).

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to SQLite database (default: `canary.db`).
- `--out-dir PATH` — Output directory for JSON and Markdown artifacts (default: `out`).
- `--source SLUG` — Probe only the specified source slug (repeatable; exits `64` if slug is unknown).
- `--strict` — Promote `changed` state from exit code `0` to exit code `3`.
- `--json` — Emit machine-readable check summary JSON to `stdout` instead of the human-readable table.

#### 3. `source-canary report`

Offline re-render of `out/reports/YYYY-MM-DD.md`, `out/sources.json`, and `out/changes.json` strictly from existing `canary.db` state and `sources.toml` without making any network requests.

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to existing SQLite database (default: `canary.db`).
- `--out-dir PATH` — Output directory for artifacts (default: `out`).
- `--date YYYY-MM-DD` — Target report date in UTC (default: date of most recent probe run in `canary.db`, or current UTC date if empty).
- `--json` — Emit report metadata and paths as JSON to `stdout`.

#### 4. `source-canary list`

Lists all configured sources from `sources.toml` along with their enabled flag, kind, URL, active tier count, and latest known status from `canary.db` (if present; reports `unprobed` when `canary.db` does not yet exist).

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to SQLite database (default: `canary.db`).
- `--json` — Emit configured source list as JSON to `stdout`.

### 4.2 Exit Codes & Batch Precedence

All exit codes are defined in `src/source_canary/exit_codes.py`:

| Exit Code | Constant | State / Trigger | Batch Precedence |
| :--- | :--- | :--- | :--- |
| `64` | `EXIT_EX_USAGE` | Invalid CLI flags, unknown `--source` slug, missing/malformed `sources.toml`, or invalid `--date`. | **1 (Highest)** |
| `1` | `EXIT_SCHEMA_ERROR` | Source state is `broken` (all selector tiers fail, required field/type validation fails, parse fails, or cardinality is out of bounds). | **2** |
| `69` | `EXIT_UNAVAILABLE` | Source state is `unavailable` (DNS/TLS/timeout failure, HTTP `429`/`5xx`/unexpected `4xx`, missing required header env var, boundary size/magic-byte rejection, or SQLite storage failure). | **3** |
| `3` | `EXIT_EMPTY_BATCH` | Source state is `degraded` (fallback tier `>= 2` matched, cardinality in warning band, or optional field dropped to `0%`), **or** state is `changed` with `--strict`. | **4** |
| `0` | `EXIT_SUCCESS` | All evaluated sources are `healthy`, or `changed` without `--strict`. | **5 (Lowest)** |

**Batch Precedence Rule:** `64 > 1 > 69 > 3 > 0`.
When `check` evaluates multiple sources, a failure in one source never aborts the batch. Every source is probed, evaluated, and recorded independently; the process exits with the highest-precedence code observed across the batch.

---

## 5. Five-State Observability Model

Each source probe produces exactly one canonical status:

| Status | Default Exit | `--strict` Exit | Defining Conditions | Drift Event Logged? | Updates Baseline? |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `healthy` | `0` | `0` | HTTP `200` (or `304` on healthy baseline); Tier 1 matches; `warn_low_items <= item_count <= max_items`; all required fields 100% valid; `skeleton_hash` matches prior baseline (or is initial baseline). | No | Yes (on initial baseline or `200` recovery) |
| `changed` | `0` | `3` | HTTP `200`; Tier 1 matches; all required fields 100% valid; `warn_low_items <= item_count <= max_items`; **but** `skeleton_hash` differs from prior baseline. | Yes (`severity = 'info'`, `drift_type = 'skeleton_changed'`) | Yes (new skeleton becomes active baseline after logging drift) |
| `degraded` | `3` | `3` | HTTP `200` (or `304` on degraded baseline); hard bounds (`min_items <= item_count <= max_items`) and required fields pass; **and** at least one degradation condition holds: (a) fallback `matched_tier >= 2`, (b) warning band `min_items <= item_count < warn_low_items`, or (c) optional field coverage dropped from `> 0.0` in baseline to `0.0`. | Yes (`severity = 'warning'`, `tier_fallback` / `cardinality_warning` / `optional_field_drop`) | No (preserves last healthy/changed Tier 1 baseline for comparison) |
| `broken` | `1` | `1` | HTTP `200` received, **and** at least one contract invariant failed: (a) HTML/JSON parse failure, (b) no tier matched any items (`item_count == 0`), (c) cardinality out of bounds (`item_count < min_items` or `item_count > max_items`), or (d) any `required = true` field had coverage `< 1.0` or failed type/pattern validation. | Yes (`severity = 'critical'`, `parse_error` / `no_tier_match` / `cardinality_out_of_bounds` / `schema_validation_failed`) | No |
| `unavailable` | `69` | `69` | Transport/infrastructure failure before contract evaluation: network timeout/connection error, HTTP `429` / `5xx` / non-200/304 status, unexpanded required `${ENV_VAR}` header for that source, response exceeding `max_response_bytes`, binary/invalid magic bytes at boundary, or SQLite write error. | Yes, on transition from non-unavailable state (`severity = 'critical'`, `drift_type = 'transport_unavailable'`) | No |

---

## 6. Core Mechanics

### 6.1 Item-Invariant Contract Skeleton Hashing

A contract skeleton hash captures the structural topology of the matched container and its internal fields while remaining invariant to item count fluctuations and text/value turnover.

#### HTML Skeleton Hash (`kind = "html"`)

1. Parse response text with `selectolax.lexbor.LexborHTMLParser`.
2. Using the matched container tier's CSS selector, select all container nodes $C_1, \dots, C_n$.
3. For each container node $C_i$:
   - Record the normalized container root signature:
     `container:<tag><sorted_classes>` (where `<sorted_classes>` are static CSS class tokens sorted alphabetically and joined with `.`, stripping purely numeric or hash-like tokens matching `/^[0-9]+$/`).
   - Traverse descendant elements within $C_i$ up to `max_skeleton_depth = 6`. For each element, emit its relative tag path from $C_i$ without positional indices (e.g., `div.dataset-content > h3.dataset-heading > a[href]`), keeping only:
     - Lowercase tag name.
     - Sorted CSS class tokens (`.class-a.class-b`).
     - Presence (attribute name only, never the attribute value) of structural extraction attributes inside `[...]`, sorted alphabetically, from the set `{"href", "src", "datetime", "content", "itemprop", "role", "type"}` plus any `data-*` attribute name or attribute explicitly referenced by a configured field.
   - For each configured field $F$ in the source profile, if $F$'s selector matches within $C_i$, emit a binding token:
     `field:<field_name>:<matched_tag><sorted_classes>@<attr>`.
4. Compute the **set union** of all structural path strings across $C_1, \dots, C_n$ and sort lexicographically to produce `skeleton_paths: list[str]`.
5. Compute `skeleton_hash = hashlib.sha256("\n".join(skeleton_paths).encode("utf-8")).hexdigest()`.

#### JSON Skeleton Hash (`kind = "json"`)

1. Parse response bytes with `json.loads`.
2. Resolve the matched tier's `items_path` (dot-separated path, e.g., `results` or `filings.recent`) and normalize items into a sequence of item dictionaries according to `items_mode`:
   - `items_mode = "objects"` (default): The resolved value must be a non-empty `list` of `dict` objects.
   - `items_mode = "columnar"`: The resolved value must be a `dict` mapping column names to parallel `list` values (as in SEC EDGAR `filings.recent`). Project virtual row dicts `[{col: values[i] for col, values in table.items()}]` across $i \in [0, \text{len})$.
3. Across all extracted item dicts:
   - Recursively walk keys and nested structures up to depth `6` to collect `(key_path, json_type)` pairs:
     - Nested objects use dot notation (`parent.child`).
     - Arrays collapse element indices to `[]` (`tickers[]` or `authors[].name`) so variable array lengths do not alter the skeleton.
     - Primitive types map to `"bool"`, `"int"`, `"float"`, `"str"`, `"null"`; empty containers map to `"list"` or `"object"`. (`bool` is checked before `int`).
   - **Nullable Normalization:** If a `key_path` appears with a concrete non-null type $T \neq \text{"null"}$ in at least one item and `"null"` in another item within the same payload, drop `(key_path, "null")` so optional fields that are intermittently null across items do not cause false skeleton drift.
4. Format the **set union** of normalized pairs as `"<key_path>:<json_type>"`, sort lexicographically to produce `skeleton_paths: list[str]`, and compute:
   `skeleton_hash = hashlib.sha256("\n".join(skeleton_paths).encode("utf-8")).hexdigest()`.

### 6.2 Conditional HTTP & `304 Not Modified` Baseline Carry-Forward

1. Before issuing an HTTP request for source `slug`, query `canary.db` for the latest baseline run (`status IN ('healthy', 'changed', 'degraded')` with a non-null `skeleton_hash`).
2. **No Prior Baseline:** If no baseline row exists for `slug`, strip conditional headers and perform an unconditional `GET`.
3. **Prior Baseline Exists:** Attach `If-None-Match: <etag>` (if baseline `etag` is non-null) and `If-Modified-Since: <last_modified>` (if baseline `last_modified` is non-null).
4. **On `304 Not Modified` Response:**
   - Do not parse the empty body.
   - Carry forward the prior baseline's `matched_tier`, `item_count`, `field_coverage_json`, `skeleton_hash`, `skeleton_paths_json`, `etag` (updated if response includes a new `ETag`), and `last_modified`.
   - Re-evaluate the carried-forward metrics against the current `sources.toml` contract bounds:
     - If `matched_tier == 1` and `warn_low_items <= item_count <= max_items` and required fields have `1.0` coverage, status is `healthy`.
     - If `matched_tier >= 2` or `min_items <= item_count < warn_low_items`, status is `degraded`.
   - Insert a new row in `probe_runs` with `http_status = 304`, `not_modified = 1`, and `response_bytes = 0`.

### 6.3 Boundary Validation, Rate Limiting, Host Allowlist & Error Isolation

1. **URL & Host Allowlist Validation:**
   - All source URLs must use `https://`, contain a valid ASCII/IDNA hostname, include no embedded credentials (`user:pass@`), and must not target loopback (`localhost`, `127.0.0.0/8`, `::1`), link-local (`169.254.0.0/16`), or RFC1918 private networks.
   - The effective host allowlist is the union of `[settings].allowed_hosts` in `sources.toml` and the validated hostnames of enabled profiles. Any request or redirect to a host outside this allowlist is blocked before socket connection and classified as `unavailable` (or `64` during `validate`).
2. **Streamed Size Cap & Magic-Byte Sniffing:**
   - Responses are read via `httpx.Client.stream("GET", ...)`.
   - If the `Content-Length` header or cumulative streamed bytes exceed `max_response_bytes` (default `5_242_880` bytes / 5 MiB), the stream is closed immediately and the run is marked `unavailable`.
   - Before invoking `selectolax` or `json.loads`, inspect the first non-whitespace bytes:
     - Reject binary signatures (`%PDF-`, `PK\x03\x04`, `\x89PNG`, `\xff\xd8\xff`, `\x1f\x8b`, or embedded `\x00` bytes) -> mark `broken` (`parse_error`) or `unavailable` on non-text content-type.
     - For `kind = "json"`, first non-whitespace byte must be `{` or `[`.
     - For `kind = "html"`, payload must decode as UTF-8 (with replacement fallback only if declared) and contain `<` tag markup.
3. **Polite Rate Limiting:**
   - Track last request monotonic timestamp per hostname. Before sending a request to `host`, sleep for any remaining duration needed to satisfy `max(settings.min_interval_seconds, source.min_interval_seconds)` (default `1.0` second).
4. **Per-Source Error Isolation:**
   - The probe loop wraps each source's transport, extraction, evaluation, and SQLite transaction in a unified boundary handler. If source `A` fails with a network timeout, malformed payload, or database error, its state is recorded (`unavailable` or `broken`) and the batch continues to source `B`.
5. **Filesystem & Resource Safety:**
   - Validate configuration and target paths before creating `out/` or `out/reports/` directories or opening `canary.db`.
   - Close `sqlite3.Connection` and `httpx.Client` deterministically via context managers, including on initialization failure.
   - Write `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md` via temporary sibling files (`.tmp-<pid>`) and `os.replace`, unlinking partial temp files inside a `except BaseException:` block before re-raising.

---

## 7. Configuration Schema (`sources.toml`)

### 7.1 Structure & Validation Rules

- `[settings]`:
  - `user_agent: str` — Default `User-Agent` header when a source does not override it.
  - `timeout_seconds: float` — Per-request HTTP timeout in seconds (`> 0`, default `15.0`).
  - `min_interval_seconds: float` — Minimum delay between requests to the same host (`>= 0`, default `1.0`).
  - `max_response_bytes: int` — Maximum response body size in bytes (`1024 <= max_response_bytes <= 10_485_760`, default `5_242_880`).
  - `allowed_hosts: list[str]` — Explicit allowlist of permitted upstream hostnames.
- `[sources.<slug>]`:
  - `name: str` — Human-readable display name.
  - `url: str` — HTTPS endpoint URL (host must be in `allowed_hosts`).
  - `kind: Literal["html", "json"]` — Extraction engine selector.
  - `enabled: bool` — Default `true`.
  - `items_mode: Literal["objects", "columnar"]` — Default `"objects"` (used when `kind = "json"`).
  - `min_items: int` — Hard lower bound (`>= 1`). Below this -> `broken`.
  - `warn_low_items: int` — Soft lower warning threshold (`>= min_items`). In `[min_items, warn_low_items)` -> `degraded`.
  - `max_items: int` — Hard upper bound (`>= warn_low_items`). Above this -> `broken`.
  - `headers: dict[str, str]` — Optional per-source headers. Values matching `"${ENV_VAR}"` are expanded from process environment / `.env`. If a required `${ENV_VAR}` is unset or empty at probe time (or remains the placeholder value), that source fails fast as `unavailable` with a clear diagnostic message.
  - `[[sources.<slug>.tiers]]`:
    - `tier: int` — 1-indexed contiguous priority (`1, 2, ...`). Tier 1 is the primary contract; Tier `>= 2` are fallback selectors.
    - `selector: str` — CSS container selector (for `kind = "html"`) or dot-separated `items_path` (for `kind = "json"`).
    - `description: str` — Short note describing the tier.
  - `[[sources.<slug>.fields]]`:
    - `name: str` — Field identifier (`[a-zA-Z_][a-zA-Z0-9_]*`).
    - `selector: str` — Relative CSS selector inside container (for `html`) or relative dot-key path inside item dict (for `json`).
    - `attr: str` — For `html` only: `"text"` (default, trimmed text content) or HTML attribute name (e.g., `"href"`, `"datetime"`, `"content"`). Omitted or `"value"` for `json`.
    - `field_type: Literal["string", "int", "float", "bool", "url", "iso_date", "regex"]` — Value type constraint.
    - `pattern: str | None` — Required when `field_type = "regex"`, optional regex filter for other string types.
    - `required: bool` — If `true`, 100% of extracted items must yield a non-empty valid value or the source is `broken`. If `false`, dropping from `> 0.0` baseline coverage to `0.0` marks the source `degraded`.

### 7.2 Initial 3 Locked Profiles (`sources.toml`)

```toml
[settings]
user_agent = "source-canary/0.1.0 (+https://github.com/example/source-canary)"
timeout_seconds = 15.0
min_interval_seconds = 1.0
max_response_bytes = 5242880
allowed_hosts = [
    "www.federalregister.gov",
    "data.sec.gov",
    "catalog.data.gov",
]

[sources.fedreg_documents]
name = "Federal Register Documents API"
url = "https://www.federalregister.gov/api/v1/documents.json?per_page=20"
kind = "json"
enabled = true
items_mode = "objects"
min_items = 5
warn_low_items = 15
max_items = 50

[[sources.fedreg_documents.tiers]]
tier = 1
selector = "results"
description = "Primary v1 documents results array"

[[sources.fedreg_documents.tiers]]
tier = 2
selector = "documents"
description = "Fallback root documents array alias"

[[sources.fedreg_documents.fields]]
name = "document_number"
selector = "document_number"
field_type = "string"
required = true

[[sources.fedreg_documents.fields]]
name = "title"
selector = "title"
field_type = "string"
required = true

[[sources.fedreg_documents.fields]]
name = "type"
selector = "type"
field_type = "string"
required = true

[[sources.fedreg_documents.fields]]
name = "publication_date"
selector = "publication_date"
field_type = "iso_date"
required = true

[[sources.fedreg_documents.fields]]
name = "html_url"
selector = "html_url"
field_type = "url"
required = true

[[sources.fedreg_documents.fields]]
name = "abstract"
selector = "abstract"
field_type = "string"
required = false

[sources.sec_edgar_submissions]
name = "SEC EDGAR Company Submissions (Apple Inc.)"
url = "https://data.sec.gov/submissions/CIK0000320193.json"
kind = "json"
enabled = true
items_mode = "columnar"
min_items = 50
warn_low_items = 200
max_items = 2000
headers = { User-Agent = "${SEC_USER_AGENT}" }

[[sources.sec_edgar_submissions.tiers]]
tier = 1
selector = "filings.recent"
description = "Primary columnar recent filings table"

[[sources.sec_edgar_submissions.tiers]]
tier = 2
selector = "recent"
description = "Fallback top-level recent filings table"

[[sources.sec_edgar_submissions.fields]]
name = "accessionNumber"
selector = "accessionNumber"
field_type = "string"
required = true

[[sources.sec_edgar_submissions.fields]]
name = "filingDate"
selector = "filingDate"
field_type = "iso_date"
required = true

[[sources.sec_edgar_submissions.fields]]
name = "form"
selector = "form"
field_type = "string"
required = true

[[sources.sec_edgar_submissions.fields]]
name = "primaryDocument"
selector = "primaryDocument"
field_type = "string"
required = true

[[sources.sec_edgar_submissions.fields]]
name = "reportDate"
selector = "reportDate"
field_type = "string"
required = false

[sources.datagov_datasets]
name = "Data.gov Catalog Dataset Listing"
url = "https://catalog.data.gov/dataset"
kind = "html"
enabled = true
min_items = 5
warn_low_items = 15
max_items = 50

[[sources.datagov_datasets.tiers]]
tier = 1
selector = "li.dataset-item"
description = "Primary CKAN dataset list item container"

[[sources.datagov_datasets.tiers]]
tier = 2
selector = "div.dataset-content"
description = "Fallback inner dataset content container"

[[sources.datagov_datasets.fields]]
name = "title"
selector = "h3.dataset-heading a, .dataset-heading a"
attr = "text"
field_type = "string"
required = true

[[sources.datagov_datasets.fields]]
name = "dataset_url"
selector = "h3.dataset-heading a, .dataset-heading a"
attr = "href"
field_type = "string"
required = true

[[sources.datagov_datasets.fields]]
name = "organization"
selector = "p.dataset-organization, span.organization-type, div.organization-type-wrap"
attr = "text"
field_type = "string"
required = false

[[sources.datagov_datasets.fields]]
name = "notes"
selector = "div.notes, div.dataset-notes"
attr = "text"
field_type = "string"
required = false
```

---

## 8. SQLite Storage Contract (`canary.db`)

Upon opening `canary.db`, the storage engine executes:

```sql
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA user_version = 1;
```

Every table, column order, type, nullability constraint, and check constraint below must be declared verbatim in `src/source_canary/db.py` and verified in tests.

### 8.1 Table: `sources`

Tracks registered source metadata, current configuration digest, latest status, and pointer to the active baseline probe run.

| Column Order | Column Name | SQLite Type | Nullability | Constraints / Description |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `slug` | `TEXT` | `NOT NULL` | `PRIMARY KEY` |
| 2 | `name` | `TEXT` | `NOT NULL` | Human-readable source name |
| 3 | `url` | `TEXT` | `NOT NULL` | Validated HTTPS endpoint URL |
| 4 | `kind` | `TEXT` | `NOT NULL` | `CHECK (kind IN ('html', 'json'))` |
| 5 | `enabled` | `INTEGER` | `NOT NULL` | `CHECK (enabled IN (0, 1))` |
| 6 | `min_items` | `INTEGER` | `NOT NULL` | `CHECK (min_items >= 1)` |
| 7 | `warn_low_items` | `INTEGER` | `NOT NULL` | `CHECK (warn_low_items >= min_items)` |
| 8 | `max_items` | `INTEGER` | `NOT NULL` | `CHECK (max_items >= warn_low_items)` |
| 9 | `config_hash` | `TEXT` | `NOT NULL` | SHA-256 hex digest of normalized source config |
| 10 | `last_status` | `TEXT` | `NULL` | `CHECK (last_status IS NULL OR last_status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 11 | `last_checked_at` | `TEXT` | `NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| 12 | `baseline_run_id` | `INTEGER` | `NULL` | Run ID of active baseline (`probe_runs.run_id`) |
| 13 | `updated_at` | `TEXT` | `NOT NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |

### 8.2 Table: `probe_runs`

Immutable log of every probe execution per source.

| Column Order | Column Name | SQLite Type | Nullability | Constraints / Description |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `run_id` | `INTEGER` | `NOT NULL` | `PRIMARY KEY AUTOINCREMENT` |
| 2 | `slug` | `TEXT` | `NOT NULL` | `REFERENCES sources(slug) ON DELETE CASCADE` |
| 3 | `checked_at` | `TEXT` | `NOT NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| 4 | `status` | `TEXT` | `NOT NULL` | `CHECK (status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 5 | `http_status` | `INTEGER` | `NULL` | HTTP response status code (`200`, `304`, `429`, `503`, etc.) or `NULL` on network error |
| 6 | `latency_ms` | `INTEGER` | `NOT NULL` | `CHECK (latency_ms >= 0)` |
| 7 | `response_bytes` | `INTEGER` | `NOT NULL` | `CHECK (response_bytes >= 0)` (`0` on `304 Not Modified` or network failure) |
| 8 | `not_modified` | `INTEGER` | `NOT NULL` | `DEFAULT 0 CHECK (not_modified IN (0, 1))` (`1` when `HTTP 304` carried baseline forward) |
| 9 | `etag` | `TEXT` | `NULL` | Upstream `ETag` header (or carried-forward value) |
| 10 | `last_modified` | `TEXT` | `NULL` | Upstream `Last-Modified` header (or carried-forward value) |
| 11 | `matched_tier` | `INTEGER` | `NULL` | `CHECK (matched_tier IS NULL OR matched_tier >= 1)` |
| 12 | `item_count` | `INTEGER` | `NOT NULL` | `DEFAULT 0 CHECK (item_count >= 0)` |
| 13 | `field_coverage_json` | `TEXT` | `NOT NULL` | JSON object mapping field name to coverage float (`0.0` to `1.0`) |
| 14 | `skeleton_hash` | `TEXT` | `NULL` | SHA-256 hex digest of item-invariant skeleton |
| 15 | `skeleton_paths_json` | `TEXT` | `NOT NULL` | `DEFAULT '[]'` — JSON array of sorted structural path tokens |
| 16 | `error_message` | `TEXT` | `NULL` | Diagnostic reason when `status IN ('broken', 'unavailable')` |

### 8.3 Table: `drift_events`

Records every structural shift, tier fallback, warning band entry, contract failure, or availability loss.

| Column Order | Column Name | SQLite Type | Nullability | Constraints / Description |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `event_id` | `INTEGER` | `NOT NULL` | `PRIMARY KEY AUTOINCREMENT` |
| 2 | `run_id` | `INTEGER` | `NOT NULL` | `REFERENCES probe_runs(run_id) ON DELETE CASCADE` |
| 3 | `slug` | `TEXT` | `NOT NULL` | `REFERENCES sources(slug) ON DELETE CASCADE` |
| 4 | `detected_at` | `TEXT` | `NOT NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| 5 | `severity` | `TEXT` | `NOT NULL` | `CHECK (severity IN ('info', 'warning', 'critical'))` |
| 6 | `drift_type` | `TEXT` | `NOT NULL` | `CHECK (drift_type IN ('skeleton_changed', 'tier_fallback', 'cardinality_warning', 'optional_field_drop', 'no_tier_match', 'cardinality_out_of_bounds', 'schema_validation_failed', 'parse_error', 'transport_unavailable'))` |
| 7 | `previous_status` | `TEXT` | `NULL` | Prior run status (`NULL` on first failure without prior run) |
| 8 | `current_status` | `TEXT` | `NOT NULL` | `CHECK (current_status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 9 | `previous_skeleton_hash` | `TEXT` | `NULL` | Baseline `skeleton_hash` prior to this event |
| 10 | `current_skeleton_hash` | `TEXT` | `NULL` | Observed `skeleton_hash` on this run |
| 11 | `previous_tier` | `INTEGER` | `NULL` | Baseline `matched_tier` prior to this event |
| 12 | `current_tier` | `INTEGER` | `NULL` | Observed `matched_tier` on this run |
| 13 | `added_paths_json` | `TEXT` | `NOT NULL` | `DEFAULT '[]'` — JSON array of skeleton paths added relative to baseline |
| 14 | `removed_paths_json` | `TEXT` | `NOT NULL` | `DEFAULT '[]'` — JSON array of skeleton paths removed relative to baseline |
| 15 | `details` | `TEXT` | `NOT NULL` | Human-readable summary of the drift or failure |

---

## 9. Output Artifacts Contract

### 9.1 `out/sources.json` (Agent Pre-Flight Contract & State Manifest)

Exposes both the active extraction contract and the latest health state so downstream scraping agents or orchestrators can inspect whether a source is safe to ingest (`agent_preflight_ok: true` when `status in ("healthy", "changed", "degraded")`) and which selector tier is currently active.

#### Top-Level Schema (`SourcesManifest`)

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | `str` | No | Literal `"1.0"` |
| `generated_at` | `str` | No | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| `summary` | `dict[str, int]` | No | Keys: `total`, `healthy`, `changed`, `degraded`, `broken`, `unavailable`, `unprobed` |
| `sources` | `list[SourceManifestEntry]` | No | Ordered lexicographically by `slug` |

#### Per-Source Entry (`SourceManifestEntry`)

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `slug` | `str` | No | Source identifier from `sources.toml` |
| `name` | `str` | No | Display name |
| `url` | `str` | No | Target endpoint URL |
| `kind` | `Literal["html", "json"]` | No | Extraction engine |
| `enabled` | `bool` | No | Whether source is active |
| `items_mode` | `Literal["objects", "columnar"]` | No | Item projection mode |
| `bounds` | `dict[str, int]` | No | `{"min_items": int, "warn_low_items": int, "max_items": int}` |
| `tiers` | `list[TierSpec]` | No | Ordered list of `{"tier": int, "selector": str, "description": str}` |
| `fields` | `list[FieldSpec]` | No | Configured fields (`name`, `selector`, `attr`, `field_type`, `pattern`, `required`) |
| `last_state` | `SourceLastState` | Yes | `null` only if never probed |

#### `SourceLastState` Object

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `run_id` | `int` | No | Latest `probe_runs.run_id` |
| `status` | `Literal["healthy", "changed", "degraded", "broken", "unavailable"]` | No | Latest 5-state classification |
| `agent_preflight_ok` | `bool` | No | `true` if `status in ("healthy", "changed", "degraded")`, else `false` |
| `active_tier` | `int` | Yes | Matched selector tier (`1..N`), or `null` on `broken`/`unavailable` |
| `active_selector` | `str` | Yes | CSS selector or JSON `items_path` of the matched tier |
| `checked_at` | `str` | No | ISO-8601 UTC timestamp |
| `http_status` | `int` | Yes | HTTP status code (`200`, `304`, etc.) |
| `not_modified` | `bool` | No | Whether `304 Not Modified` baseline carry-forward was used |
| `latency_ms` | `int` | No | Request duration in milliseconds |
| `item_count` | `int` | No | Extracted item count |
| `field_coverage` | `dict[str, float]` | No | Coverage ratio (`0.0..1.0`) per configured field |
| `skeleton_hash` | `str` | Yes | Active or observed SHA-256 skeleton hash |
| `baseline_skeleton_hash` | `str` | Yes | Current baseline SHA-256 skeleton hash from `sources.baseline_run_id` |
| `error_message` | `str` | Yes | Error message if `status in ("broken", "unavailable")` |

### 9.2 `out/changes.json` (Drift & State Change Feed)

Exposes structured drift events ordered chronologically by `event_id ASC` (or filtered to the target report date when rendered for a specific `--date`).

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | `str` | No | Literal `"1.0"` |
| `generated_at` | `str` | No | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| `report_date` | `str` | No | Target UTC date (`YYYY-MM-DD`) |
| `total_events` | `int` | No | Count of events in `events` (`>= 0`) |
| `events` | `list[DriftEventRecord]` | No | List of drift event objects |

Each `DriftEventRecord` contains:
`event_id` (`int`), `run_id` (`int`), `slug` (`str`), `detected_at` (`str`), `severity` (`"info" | "warning" | "critical"`), `drift_type` (`str`), `previous_status` (`str | null`), `current_status` (`str`), `previous_skeleton_hash` (`str | null`), `current_skeleton_hash` (`str | null`), `previous_tier` (`int | null`), `current_tier` (`int | null`), `added_paths` (`list[str]`), `removed_paths` (`list[str]`), and `details` (`str`).

### 9.3 `out/reports/YYYY-MM-DD.md` (Daily Observability Report)

Deterministic Markdown report generated by both `check` and `report`:

1. **Header & Batch Summary:** Report date, generation timestamp, overall batch status, and counts by state (`healthy`, `changed`, `degraded`, `broken`, `unavailable`).
2. **Source Health Matrix Table:**
   `| Slug | Kind | Status | Tier | Items | Bounds (min/warn/max) | HTTP | 304 | Skeleton Hash (short) | Checked At |`
3. **Field Coverage Breakdown Table:** Per-source field coverage percentages and required/optional flags.
4. **Drift & Incident Log:** Chronological breakdown of all `drift_events` recorded on `YYYY-MM-DD`, including old vs. new skeleton hashes, exact `added_paths` and `removed_paths` lists, fallback selector tiers triggered, and diagnostic error messages.

---

## 10. Offline Fixture Policy & Test Matrix (Gate 2)

### 10.1 Strict Fixture Hygiene

- All synthetic HTML and sanitized JSON test payloads must reside strictly under `tests/fixtures/`:
  - `tests/fixtures/fedreg_documents_healthy.json`
  - `tests/fixtures/fedreg_documents_changed.json` (extra key added to item schema; Tier 1 & required fields pass)
  - `tests/fixtures/fedreg_documents_degraded_tier2.json` (`results` renamed to `documents`, matching Tier 2)
  - `tests/fixtures/fedreg_documents_broken_schema.json` (missing required `publication_date` / invalid URL)
  - `tests/fixtures/sec_edgar_submissions_healthy.json` (columnar `filings.recent` payload)
  - `tests/fixtures/datagov_datasets_healthy.html` (CKAN `li.dataset-item` listing)
  - `tests/fixtures/datagov_datasets_changed.html` (new badge `span.dataset-badge` inside `li.dataset-item`; Tier 1 & fields intact)
  - `tests/fixtures/datagov_datasets_degraded_tier2.html` (`div.dataset-content` wrapper without `li.dataset-item`)
  - `tests/fixtures/datagov_datasets_broken.html` (empty catalog markup matching 0 tiers)
- Production code under `src/` and root `sources.toml` must never embed synthetic HTML or point to local fixture paths.
- All unit and integration tests under `tests/` must execute 100% offline using `httpx.MockTransport`.

### 10.2 Required Verification Scenarios

1. **Skeleton Hash Item-Invariance:**
   - HTML: Changing dataset titles, URLs, descriptions, and item counts (`15` vs `25` items) produces the exact same `skeleton_hash`; adding or removing a child element tag/class inside the item container deterministically shifts `skeleton_hash` and reports the exact `added_paths` / `removed_paths`.
   - JSON: Changing field values, array lengths, and item counts produces the exact same `skeleton_hash`; adding or removing a JSON property or changing a value's primitive type shifts `skeleton_hash`.
2. **5-State Classification & `--strict` Promotion:**
   - Verify `healthy` (`0`), `changed` (`0` default, `3` with `--strict`), `degraded` (`3` on Tier 2 fallback, warning cardinality band, or optional field drop), `broken` (`1` on 0 tier matches, cardinality out of bounds, required field missing/invalid, or malformed HTML/JSON), and `unavailable` (`69` on HTTP `429`/`503`, timeout, unexpanded `${SEC_USER_AGENT}`, size cap overflow, or binary magic bytes).
3. **`304 Not Modified` Baseline Carry-Forward:**
   - Verify first run without baseline never sends conditional headers.
   - Verify second run sends `If-None-Match` / `If-Modified-Since` from baseline; upon receiving `304`, records `not_modified = 1`, carries forward baseline `skeleton_hash`, `matched_tier`, `item_count`, and `field_coverage_json`, and exits `0`.
4. **Batch Error Isolation & Precedence (`64 > 1 > 69 > 3 > 0`):**
   - Verify mixed-state multi-source batches continue after individual source failures and return the highest-precedence exit code (`broken` + `unavailable` -> `1`; `unavailable` + `degraded` -> `69`; `degraded` + `healthy` -> `3`).
5. **SQLite & Exported Schema Contract Completeness:**
   - Assert exact table names (`sources`, `probe_runs`, `drift_events`), `PRAGMA user_version == 1`, exact column order, column types, `NOT NULL` constraints, `CHECK` constraints, and foreign key enforcement.
   - Assert every field and constraint of `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md` across `check`, `report`, `list`, and `validate` CLI entry points.

---

## 11. Deliverables After Gate 1 Approval

Once this specification is approved:

1. Update `pyproject.toml` and `uv.lock` (add `httpx`, `selectolax`; remove `pytest-asyncio`).
2. Add sanitized fixtures in `tests/fixtures/` and write the offline test suite first (TDD).
3. Implement `src/source_canary/` modules and root `sources.toml` with the 3 initial profiles.
4. Update `.env.example` with `SEC_USER_AGENT` and `HTTP_PROXY_URL`.
5. Add `preview` and `run` recipes to `justfile`.
6. Update `README.md` (with summary, compact Mermaid `flowchart TD`, Quickstart, concrete CLI commands/outputs, and exit code table) and `data_dictionary.md` (documenting `canary.db` tables, `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md`).
7. Pass `just check`.
