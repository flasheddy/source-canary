# Specification: `source-canary` v1 — Extraction Contract Observability CLI

- **Status:** Final (Gate 1 — Approved; Amendment 1)
- **Version:** `0.1.0`
- **Package:** `source-canary` (`python -m source_canary` / `source-canary`)
- **Target Runtime:** Python `>=3.13`

---

## 1. Purpose & Problem Statement

Downstream web scrapers, regulatory monitors, and ETL pipelines silently degrade or fail when upstream HTML DOM structures or JSON API payloads drift. **`source-canary`** is a standalone extraction contract observability CLI that probes declared data sources against versioned extraction contracts (`sources.toml`), classifies source health into a deterministic 5-state model, records historical runs and structural drift events in SQLite (`canary.db`), and emits machine-readable pre-flight artifacts (`out/sources.json`, `out/changes.json`) alongside human-readable daily Markdown reports (`out/reports/YYYY-MM-DD.md`).

### Locked Stack Decisions

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| HTTP Transport | `httpx` (synchronous `httpx.Client`) | Deterministic streaming boundary checks, manual per-hop redirect validation, custom transport injection (`httpx.MockTransport`) for 100% offline tests, zero async loop overhead. |
| HTML Parsing | `selectolax` (`LexborHTMLParser`) | Fast CSS selector querying and DOM subtree traversal for item-invariant HTML skeleton hashing. |
| Config & Contracts | `pydantic>=2.8.0` (Pydantic v2) + `tomllib` | Strict schema validation for `sources.toml`, extracted records, and JSON output artifacts. |
| Persistence | Stdlib `sqlite3` (`PRAGMA user_version = 1`) | Zero-configuration transactional persistence for baselines, conditional HTTP headers (`ETag` / `Last-Modified`), probe history, and deduplicated drift events. |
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
    B --> C["Sync HTTP Probe (httpx + 304 Gate)"]
    C --> D["Tiered Extractor (selectolax / JSON)"]
    D --> E["Item-Invariant Skeleton Hasher"]
    E --> F["Unified 5-State Evaluator"]
    F --> G["SQLite Store (canary.db)"]
    G --> H["Artifacts (sources.json, changes.json, YYYY-MM-DD.md)"]
```

### Package Layout

```text
.
├── docs/specs/
│   └── source-canary-v1.md         # This specification (Final)
├── sources.toml                    # 3 production source profiles (JSON + HTML)
├── src/source_canary/
│   ├── __init__.py
│   ├── __main__.py                 # python -m source_canary entry point
│   ├── artifacts.py                # Atomic writers for sources.json, changes.json, reports/YYYY-MM-DD.md
│   ├── cli.py                      # argparse CLI (validate, check, report, list)
│   ├── config.py                   # tomllib loader, .env interpolation, header/URL & allowlist validation
│   ├── db.py                       # Stable storage façade; re-exports the modules below
│   ├── db_errors.py                # Storage exception hierarchy (StorageError and subclasses)
│   ├── db_rows.py                  # Row models, JSON column codecs, drift-signature matching
│   ├── db_schema.py                # user_version, DDL, table columns, and select projections
│   ├── db_store.py                 # Connection lifecycle, transactions, queries, drift dedupe
│   ├── evaluator.py                # Unified 5-state evaluator (200 & 304), baseline rotation, drift diffing
│   ├── exit_codes.py               # Canonical exit codes (0, 1, 3, 64, 69) & batch precedence resolver
│   ├── extract.py                  # Tiered HTML/JSON extraction, columnar validation, skeleton hashing
│   ├── http.py                     # Sync httpx client, rate limiter, per-hop redirect guard, Retry-After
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

Validates `sources.toml` syntax, Pydantic contract invariants, forbidden headers (`Authorization`, `Cookie`, `Proxy-Authorization`, `Set-Cookie`), URL boundary rules, host allowlist consistency, tier contiguity (`1..N`), cardinality bounds (`1 <= min_items <= warn_low_items <= max_items`), and required environment variable references without making network calls or opening SQLite.

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--json` — Emit validation result as JSON to `stdout`.

#### 2. `source-canary check`

Executes probes against enabled sources (or a filtered subset), persists results to SQLite, and writes all output artifacts (`out/sources.json`, `out/changes.json`, `out/reports/YYYY-MM-DD.md`).

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to SQLite database (default: `canary.db`).
- `--out-dir PATH` — Output directory for JSON and Markdown artifacts (default: `out`).
- `--source SLUG` — Probe only the specified source slug (repeatable; exits `64` if the slug is unknown or disabled).
  - **Partial-Run Artifact Merge:** When `--source` filters the probe run to a subset of sources, `check` probes and updates only the selected source(s) in `canary.db`, then renders `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md` across **all** configured sources in `sources.toml`—preserving the previously recorded `last_state` of non-selected sources from `canary.db` (or `last_state: null` if never probed). The CLI exit code is computed solely from the source(s) probed in the current invocation.
- `--strict` — Promote `changed` state from exit code `0` to exit code `3`.
- `--json` — Emit machine-readable check summary JSON to `stdout` instead of the human-readable table.

#### 3. `source-canary report`

Offline re-render strictly from existing `canary.db` state and `sources.toml` without making any network requests.

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to existing SQLite database (default: `canary.db`).
- `--out-dir PATH` — Output directory for artifacts (default: `out`).
- `--date YYYY-MM-DD` — Target report date in UTC.
  - **Default Mode (no `--date` flag):** Uses the UTC date of the most recent probe run in `canary.db` (or current UTC date if no runs exist) and regenerates `out/reports/YYYY-MM-DD.md`, `out/sources.json`, and `out/changes.json`.
  - **Historical Mode (explicit `--date YYYY-MM-DD`):** Renders **only** the historical Markdown report `out/reports/YYYY-MM-DD.md` from `probe_runs` and `drift_events` recorded on that UTC date, leaving `out/sources.json` and `out/changes.json` untouched so live pre-flight state is never overwritten by a historical report render.
- `--json` — Emit report metadata and written file path(s) as JSON to `stdout`.

#### 4. `source-canary list`

Lists all configured sources from `sources.toml` along with their enabled flag, kind, URL, tier count, and latest known status from `canary.db` (if present; reports `unprobed` when `canary.db` does not yet exist).

- `--config PATH` — Path to configuration TOML (default: `sources.toml`).
- `--db PATH` — Path to SQLite database (default: `canary.db`).
- `--json` — Emit configured source list as JSON to `stdout`.

### 4.2 Exit Codes & Batch Precedence

All exit codes are defined in `src/source_canary/exit_codes.py`:

| Exit Code | Constant | State / Trigger | Batch Precedence |
| :--- | :--- | :--- | :--- |
| `64` | `EXIT_EX_USAGE` | Invalid CLI flags, unknown `--source` slug, missing/malformed `sources.toml`, forbidden headers, or invalid `--date`. | **1 (Highest)** |
| `1` | `EXIT_CONTRACT_ERROR` | Source state is `broken` (all selector tiers fail, required field/type validation fails, ragged columnar arrays, parse fails, or cardinality is out of bounds). | **2** |
| `69` | `EXIT_UNAVAILABLE` | Source state is `unavailable` (DNS/TLS/timeout failure, HTTP `429`/`5xx`/unexpected `4xx`, disallowed redirect, missing required header env var, boundary size/magic-byte rejection, or SQLite storage/version error). | **3** |
| `3` | `EXIT_DEGRADED` | Source state is `degraded` (fallback tier `>= 2` matched, cardinality in warning band, or optional field dropped to `0%`), **or** state is `changed` with `--strict`. | **4** |
| `0` | `EXIT_SUCCESS` | All evaluated sources are `healthy`, or `changed` without `--strict`. | **5 (Lowest)** |

**Batch Precedence Rule:** `64 > 1 > 69 > 3 > 0`.
When `check` evaluates multiple sources, a failure in one source never aborts the batch. Every target source is probed, evaluated, and recorded independently; the process exits with the highest-precedence code observed across the probed batch.

---

## 5. Five-State Observability Model

Both `200 OK` responses (using freshly extracted metrics) and `304 Not Modified` responses (using metrics carried forward from the latest `probe_runs` row) are classified by **one unified 5-state evaluator** against the active baseline run referenced by `sources.baseline_run_id`:

| Status | Default Exit | `--strict` Exit | Defining Conditions | Drift Event Logged? | Baseline (`sources.baseline_run_id`) Action |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `healthy` | `0` | `0` | HTTP `200` or `304`; Tier 1 matches (`matched_tier == 1`); `warn_low_items <= item_count <= max_items`; all required fields 100% valid; no optional field dropped from `> 0.0` in baseline to `0.0`; `skeleton_hash` matches `baseline_run_id` (or `baseline_run_id` was `NULL`). | Only if `config_hash` changed prior to run (`severity = 'info'`, `drift_type = 'config_changed'`). | Set `baseline_run_id = run_id` on initial baseline, `config_hash` reset, or `200` recovery from `degraded`/`broken`/`unavailable`. |
| `changed` | `0` | `3` | HTTP `200`; Tier 1 matches (`matched_tier == 1`); all required fields 100% valid; `warn_low_items <= item_count <= max_items`; no optional field dropped to `0.0`; **but** `skeleton_hash` differs from `baseline_run_id`. | Yes (`severity = 'info'`, `drift_type = 'skeleton_changed'`). | **Immediate rotation:** `baseline_run_id` is updated to this `run_id`. `changed` is a **one-run informational event**; subsequent `200` or `304` runs with this structure match the rotated baseline and evaluate to `healthy`. |
| `degraded` | `3` | `3` | HTTP `200` or `304`; hard bounds (`min_items <= item_count <= max_items`) and required fields pass; **and** at least one degradation condition holds against `baseline_run_id`: (a) fallback `matched_tier >= 2` (`tier_fallback`), (b) warning band `min_items <= item_count < warn_low_items` (`cardinality_warning`), or (c) any optional (`required = false`) field has coverage `0.0` when `baseline_run_id` had coverage `> 0.0` (`optional_field_drop`). | Yes (`severity = 'warning'`), deduplicated across consecutive identical runs. | **Preserved** (or initialized to `run_id` only if `baseline_run_id` was `NULL` so future drift comparisons have a reference). Preserving the prior Tier 1 baseline ensures subsequent `200`/`304` runs continue comparing `optional_field_drop` and skeleton against the healthy baseline. |
| `broken` | `1` | `1` | HTTP `200` received, **and** at least one contract invariant failed: (a) HTML/JSON parse failure or magic-byte mismatch (`parse_error`), (b) no tier matched any items (`no_tier_match`), (c) cardinality out of bounds (`item_count < min_items` or `item_count > max_items`, `cardinality_out_of_bounds`), or (d) ragged columnar lists or any `required = true` field had coverage `< 1.0` or failed type/pattern validation (`schema_validation_failed`). | Yes (`severity = 'critical'`), deduplicated across consecutive identical runs. | **Preserved** (`baseline_run_id` unchanged). |
| `unavailable` | `69` | `69` | Transport/infrastructure failure before contract evaluation: network timeout/connection error, HTTP `429` / `5xx` / non-200/304 status, disallowed redirect hop, unexpanded `${ENV_VAR}` header, response exceeding `max_response_bytes`, binary payload with non-text content-type, or SQLite error. | Yes (`severity = 'critical'`, `drift_type = 'transport_unavailable'`), deduplicated across consecutive identical runs. | **Preserved** (`baseline_run_id` unchanged). `field_coverage_json` is recorded as `'{}'`. |

---

## 6. Core Mechanics

### 6.1 Item-Invariant Contract Skeleton Hashing

A contract skeleton hash captures the structural topology of the matched container and its internal fields while remaining invariant to item count fluctuations, text/value turnover, and CSS-in-JS or analytics attribute noise.

#### HTML Skeleton Hash (`kind = "html"`)

1. Parse response text with `selectolax.lexbor.LexborHTMLParser`.
2. Using the matched container tier's CSS selector, select all container nodes $C_1, \dots, C_n$.
3. Define the **volatile class filter**: a CSS class token is stripped if it is purely numeric (`/^[0-9]+$/`) or starts with any volatile framework prefix: `css-`, `sc-`, `jsx-`, or `data-v-`. Remaining class tokens are lowercased, deduplicated, and sorted lexicographically.
4. Define the **allowed structural attribute set** for the source profile:
   - Base structural attributes: `{"href", "src", "datetime", "content", "itemprop", "role", "type"}`.
   - Plus any attribute name (including a specific `data-*` attribute) explicitly referenced by `field.attr` (where `field.attr != "text"`) in `sources.<slug>.fields`.
   - All unreferenced `data-*` attributes and non-structural attributes are stripped so analytics or framework instrumentation attributes never cause false skeleton drift.
5. For each container node $C_i$:
   - Record the normalized container root signature:
     `container:<tag><sorted_classes>` (where `<sorted_classes>` joins surviving class tokens with leading dots, e.g., `container:li.organization-datasets__item`).
   - Traverse descendant elements within $C_i$ up to `max_skeleton_depth = 6`. For each element, emit its relative tag path from $C_i$ without positional indices (e.g., `div.dataset-content > h2.usa-collection__heading > a[href]`), keeping only:
     - Lowercase tag name.
     - Surviving sorted CSS class tokens (`.class-a.class-b`).
     - Presence (attribute name only, never the attribute value) of attributes belonging to the allowed structural attribute set inside `[...]`, sorted alphabetically.
   - For each configured field $F$ in the source profile, if $F$'s selector matches within $C_i$, emit a field binding token:
     `field:<field_name>:<matched_tag><sorted_classes>@<attr>`.
6. Compute the **set union** of all structural path strings across $C_1, \dots, C_n$ and sort lexicographically to produce `skeleton_paths: list[str]`.
7. Compute `skeleton_hash = hashlib.sha256("\n".join(skeleton_paths).encode("utf-8")).hexdigest()`.

#### JSON Skeleton Hash (`kind = "json"`)

1. Parse response bytes with `json.loads`.
2. Resolve the matched tier's `selector` (dot-separated path, e.g., `results` or `filings.recent`) and normalize items into a sequence of item dictionaries according to `items_mode`:
   - `items_mode = "objects"` (default): The resolved value must be a `list` of `dict` objects. If it is not a list or contains non-dict elements, the tier fails (or marks `broken` with `schema_validation_failed`).
   - `items_mode = "columnar"`: The resolved value must be a non-empty `dict` mapping column names to `list` values (as in SEC EDGAR `filings.recent`).
     - **Ragged Columnar Array Check:** Every value in the columnar dictionary (and every configured field selector key) must be a `list`, and all lists must have the **exact same length** $L$. If any value is not a `list`, any required column is missing, or any two column lists have different lengths ($L_a \neq L_b$), extraction fails immediately as `broken` (`drift_type = 'schema_validation_failed'`, `EXIT_CONTRACT_ERROR = 1`).
     - When valid, project $L$ virtual row dicts `[{col: values[i] for col, values in table.items()}]` for $i \in [0, L)$.
3. Across all extracted item dicts:
   - Recursively walk keys and nested structures up to depth `6` to collect `(key_path, json_type)` pairs:
     - Nested objects use dot notation (`parent.child`).
     - Arrays collapse element indices to `[]` (`tickers[]` or `authors[].name`) so variable array lengths do not alter the skeleton.
     - Primitive types map to `"bool"`, `"int"`, `"float"`, `"str"`, `"null"`; empty containers map to `"list"` or `"object"` (`bool` is checked before `int`).
   - **Nullable Normalization:** If a `key_path` appears with a concrete non-null type $T \neq \text{"null"}$ in at least one item and `"null"` in another item within the same payload, drop `(key_path, "null")` so optional fields that are intermittently null across items do not cause false skeleton drift.
4. Format the **set union** of normalized pairs as `"<key_path>:<json_type>"`, sort lexicographically to produce `skeleton_paths: list[str]`, and compute:
   `skeleton_hash = hashlib.sha256("\n".join(skeleton_paths).encode("utf-8")).hexdigest()`.

### 6.2 Config Invalidation, Conditional HTTP (`304`) & Unified Evaluation

1. **Config Hash Check & Baseline Reset:**
   - Compute `config_hash` as the SHA-256 hex digest of the canonical JSON representation (`sort_keys=True`) of the source's contract parameters (`url`, `kind`, `items_mode`, `min_items`, `warn_low_items`, `max_items`, `tiers`, `fields`).
   - If the source row in `sources` exists and its stored `sources.config_hash` differs from the current `config_hash`:
     - Set `config_changed_flag = True`.
     - Clear `sources.baseline_run_id = NULL` and update `sources.config_hash` in SQLite.
     - Force an unconditional `GET` for this probe run.
2. **Conditional Request Eligibility Gate:**
   - Query `canary.db` for the source's **latest** `probe_runs` row (`ORDER BY run_id DESC LIMIT 1`).
   - Conditional request headers (`If-None-Match` from `latest_run.etag` and/or `If-Modified-Since` from `latest_run.last_modified`) are sent **if and only if**:
     1. `config_changed_flag` is `False`,
     2. `sources.baseline_run_id` is non-null,
     3. a latest `probe_runs` row exists with `latest_run.status IN ('healthy', 'changed', 'degraded')`, and
     4. at least one of `latest_run.etag` or `latest_run.last_modified` is non-null.
   - Whenever `latest_run` is missing, or `latest_run.status IN ('broken', 'unavailable')`, or `baseline_run_id IS NULL`, conditional headers are omitted and an **unconditional `GET`** is forced.
3. **Handling `304 Not Modified`:**
   - When upstream returns `304 Not Modified` to an eligible conditional request:
     - Carry forward the full metrics from `latest_run`: `matched_tier`, `item_count`, `field_coverage_json`, `skeleton_hash`, `skeleton_paths_json`, `etag` (preferring any new `ETag` header on the `304` response, else `latest_run.etag`), and `last_modified` (preferring any new `Last-Modified` header on the `304` response, else `latest_run.last_modified`).
     - Pass the carried-forward metrics into the **exact same 5-state evaluator** used for `200 OK` responses, comparing against the active baseline row referenced by `sources.baseline_run_id`.
     - Consequences:
       - **`304` after `changed`:** Because the prior `changed` run rotated `sources.baseline_run_id` to its own `run_id`, the carried-forward `skeleton_hash` now equals the baseline `skeleton_hash`. Assuming Tier 1, bounds, and field coverage pass, the `304` run evaluates to `healthy` (`not_modified = 1`).
       - **`304` after `degraded`:** Because the prior `degraded` run preserved the older Tier 1 `sources.baseline_run_id`, comparing the carried-forward metrics against `sources.baseline_run_id` still detects `matched_tier >= 2`, `cardinality_warning`, or `optional_field_drop`. The `304` run evaluates to `degraded` (`not_modified = 1`), and drift deduplication prevents logging a duplicate `drift_events` row.
     - Persist a new row in `probe_runs` with `http_status = 304`, `not_modified = 1`, and `response_bytes = 0`.

### 6.3 Boundary Validation, Redirects, `Retry-After`, Rate Limiting & Error Isolation

1. **URL, Forbidden Headers & Host Allowlist Validation:**
   - All source URLs must use `https://`, contain a valid ASCII/IDNA hostname, include no embedded credentials (`user:pass@`), and must not target loopback (`localhost`, `127.0.0.0/8`, `::1`), link-local (`169.254.0.0/16`), or RFC1918 private networks.
   - Configured `headers` in `sources.toml` must never include `Authorization`, `Cookie`, `Proxy-Authorization`, or `Set-Cookie` (case-insensitive); any profile declaring these headers is rejected during `validate` / config load with `EXIT_EX_USAGE = 64`.
   - The effective host allowlist is the union of `[settings].allowed_hosts` in `sources.toml` and the validated hostnames of enabled profiles.
2. **Per-Hop Validated Redirects:**
   - The `httpx.Client` is instantiated with `follow_redirects = False`.
   - When an upstream response returns `301`, `302`, `303`, `307`, or `308` with a `Location` header, the transport resolves the target URL relative to the current request URL and validates the hop before issuing the next request:
     - Maximum redirect hops: `max_redirects = 3`.
     - Every hop target URL must pass full boundary validation (`https://` scheme, no userinfo, no private/loopback IP) and its hostname must be present in the effective `allowed_hosts`.
     - If `Location` is missing, max hops are exceeded, or any hop targets a non-HTTPS or non-allowlisted host, the probe aborts immediately before opening a connection to the redirect target and classifies the run as `unavailable` (`EXIT_UNAVAILABLE = 69`).
3. **`Retry-After` & Bounded Retry Policy:**
   - On HTTP `429 Too Many Requests` or `503 Service Unavailable` (or a single transient network timeout/connect error), the transport performs at most `max_retries = 1` retry per source probe:
     - Inspect the `Retry-After` header (supporting integer/float delta-seconds).
     - If `Retry-After` is present and `> max_retry_after_seconds` (`10.0` seconds), do **not** sleep; abort immediately and classify as `unavailable` (`EXIT_UNAVAILABLE = 69`).
     - Otherwise, sleep for `max(retry_after_seconds, min_interval_seconds)` (bounded to `<= 10.0` seconds) and issue the single retry. If the retry also fails, classify as `unavailable`.
4. **Streamed Size Cap & Magic-Byte Sniffing:**
   - Responses are read via `httpx.Client.stream("GET", ...)`.
   - If the `Content-Length` header or cumulative streamed bytes exceed `max_response_bytes` (default `5_242_880` bytes / 5 MiB), the stream is closed immediately and the run is marked `unavailable`.
   - Before invoking `selectolax` or `json.loads`, inspect the first non-whitespace bytes:
     - Reject binary magic bytes (`%PDF-`, `PK\x03\x04`, `\x89PNG`, `\xff\xd8\xff`, `\x1f\x8b`, or embedded `\x00` bytes). If the response `Content-Type` is incompatible or binary bytes are returned at the transport layer, classify as `broken` (`parse_error`) when HTTP status is `200`.
     - For `kind = "json"`, first non-whitespace byte must be `{` or `[`.
     - For `kind = "html"`, payload must decode as UTF-8 and start with `<` markup.
5. **Polite Rate Limiting:**
   - Track last request monotonic timestamp per hostname. Before sending any request (including redirect hops) to `host`, sleep for any remaining duration needed to satisfy `max(settings.min_interval_seconds, source.min_interval_seconds)` (default `1.0` second).
6. **Per-Source Error Isolation & Resource Safety:**
   - The probe loop wraps each source's transport, extraction, evaluation, and SQLite transaction in a single boundary handler. One source failure never aborts remaining sources in the batch.
   - Validate inputs and paths before creating directories or opening `canary.db`.
   - Deterministically close `sqlite3.Connection` and `httpx.Client` on initialization or runtime failure.
   - Write `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md` atomically via temporary sibling files and `os.replace`, cleaning up partial temp files inside an `except BaseException:` block before re-raising.

---

## 7. Configuration Schema (`sources.toml` & `.env.example`)

### 7.1 Structure & Validation Rules

- `.env.example`:
  - Contains only `SEC_USER_AGENT="SampleCompanyName AdminContact@<sample company domain>.com"`.
  - Unused `HTTP_PROXY_URL` and `LLM_*` placeholders from the template scaffold are removed.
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
  - `headers: dict[str, str]` — Optional per-source headers (`Authorization`, `Cookie`, `Proxy-Authorization`, `Set-Cookie` are forbidden). Values matching `"${ENV_VAR}"` are expanded from process environment / `.env`. If a required `${ENV_VAR}` is unset, empty, or still contains the literal placeholder from `.env.example` at probe time, that source fails fast as `unavailable` (`EXIT_UNAVAILABLE = 69`).
  - `[[sources.<slug>.tiers]]`:
    - `tier: int` — 1-indexed contiguous priority (`1, 2, ...`). Tier 1 is the primary contract; Tier `>= 2` are fallback selectors.
    - `selector: str` — CSS container selector (for `kind = "html"`) or dot-separated `items_path` (for `kind = "json"`).
    - `description: str` — Short note describing the tier.
  - `[[sources.<slug>.fields]]`:
    - `name: str` — Field identifier (`[a-zA-Z_][a-zA-Z0-9_]*`).
    - `selector: str` — Relative CSS selector inside container (for `html`) or relative dot-key path inside item dict (for `json`).
    - `attr: str` — For `html` only: `"text"` (default, trimmed text content) or HTML attribute name (e.g., `"href"`, `"datetime"`, `"content"`, `"data-id"`). Omitted or `"value"` for `json`.
    - `field_type: Literal["string", "int", "float", "bool", "url", "iso_date", "regex"]` — Value type constraint (`"string"` requires non-empty trimmed string; `"url"` requires absolute `http://` or `https://` URL; relative HTML hrefs such as `/dataset/...` use `"string"`).
    - `pattern: str | None` — Required when `field_type = "regex"`, optional regex constraint for other string types.
    - `required: bool` — If `true`, 100% of extracted items must yield a non-empty valid value or the source is `broken`. If `false`, dropping from `> 0.0` baseline coverage to `0.0` marks the source `degraded`.

### 7.2 Initial 3 Locked Profiles (`sources.toml`)

Note: `fedreg_documents` and `sec_edgar_submissions` declare only their real upstream Tier 1 JSON paths (`results` and `filings.recent`) without fabricated fallback keys. `datagov_datasets` targets the current Data.gov homepage listing, declaring both its primary `li.organization-datasets__item` container and its populated inner `div.dataset-content` wrapper as a fallback, keeping `dataset_url` as `field_type = "string"` to support relative `/dataset/<slug>` `href` values.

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
warn_low_items = 50
max_items = 2000
headers = { User-Agent = "${SEC_USER_AGENT}" }

[[sources.sec_edgar_submissions.tiers]]
tier = 1
selector = "filings.recent"
description = "Primary columnar recent filings table"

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
url = "https://catalog.data.gov/"
kind = "html"
enabled = true
min_items = 5
warn_low_items = 15
max_items = 50

[[sources.datagov_datasets.tiers]]
tier = 1
selector = "li.organization-datasets__item"
description = "Primary Data.gov homepage dataset list item container"

[[sources.datagov_datasets.tiers]]
tier = 2
selector = "div.dataset-content"
description = "Fallback inner dataset content container"

[[sources.datagov_datasets.fields]]
name = "title"
selector = "h2.usa-collection__heading a, .usa-collection__heading a"
attr = "text"
field_type = "string"
required = true

[[sources.datagov_datasets.fields]]
name = "dataset_url"
selector = "h2.usa-collection__heading a, .usa-collection__heading a"
attr = "href"
field_type = "string"
required = true

[[sources.datagov_datasets.fields]]
name = "organization"
selector = "li.usa-collection__meta-item a[href^=\"/organization/\"], .usa-collection__meta-item a"
attr = "text"
field_type = "string"
required = false

[[sources.datagov_datasets.fields]]
name = "notes"
selector = "p.usa-collection__description"
attr = "text"
field_type = "string"
required = false
```

---

## 8. SQLite Storage Contract (`canary.db`)

### 8.1 Database Initialization & `PRAGMA user_version` Protocol

Upon opening `canary.db`, the storage layer (`src/source_canary/db.py`, backed by `db_store.py` and `db_schema.py`) executes the following initialization sequence:

1. Enable foreign keys and WAL mode:
   ```sql
   PRAGMA foreign_keys = ON;
   PRAGMA journal_mode = WAL;
   ```
2. Read `PRAGMA user_version;` **first**:
   - If `user_version == 0` (new/uninitialized database): execute the `CREATE TABLE IF NOT EXISTS` DDL statements inside a transaction and set `PRAGMA user_version = 1;`.
   - If `user_version == 1`: proceed without re-writing `user_version` (verifying required tables exist).
   - If `user_version > 1` or `< 0`: close the connection immediately and raise a storage version incompatibility error (mapped to `EXIT_UNAVAILABLE = 69`).

Every table, column order, type, nullability constraint, foreign key action, and check constraint below must be declared verbatim in `src/source_canary/db_schema.py` and asserted in tests.

### 8.2 Table: `sources`

Tracks registered source metadata, current configuration digest, latest status, and a nullable foreign key `baseline_run_id` pointing to `probe_runs(run_id)` with `ON DELETE SET NULL` to prevent circular foreign key locks during row deletion or reset.

During a probe transaction, `sources` is first inserted/updated with its existing `baseline_run_id` (or `NULL` on initial creation / `config_hash` change), then the new `probe_runs` row is inserted, and finally `sources.baseline_run_id` and `sources.last_status` are updated in place.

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
| 12 | `baseline_run_id` | `INTEGER` | `NULL` | `REFERENCES probe_runs(run_id) ON DELETE SET NULL` |
| 13 | `updated_at` | `TEXT` | `NOT NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |

### 8.3 Table: `probe_runs`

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
| 8 | `not_modified` | `INTEGER` | `NOT NULL` | `DEFAULT 0 CHECK (not_modified IN (0, 1))` (`1` when `HTTP 304` carried latest run forward) |
| 9 | `etag` | `TEXT` | `NULL` | Upstream `ETag` header (or carried-forward value) |
| 10 | `last_modified` | `TEXT` | `NULL` | Upstream `Last-Modified` header (or carried-forward value) |
| 11 | `matched_tier` | `INTEGER` | `NULL` | `CHECK (matched_tier IS NULL OR matched_tier >= 1)` |
| 12 | `item_count` | `INTEGER` | `NOT NULL` | `DEFAULT 0 CHECK (item_count >= 0)` |
| 13 | `field_coverage_json` | `TEXT` | `NOT NULL` | `DEFAULT '{}'` — JSON object mapping field name to coverage float (`0.0..1.0`); `'{}'` when `status = 'unavailable'` or unparsed |
| 14 | `skeleton_hash` | `TEXT` | `NULL` | SHA-256 hex digest of item-invariant skeleton |
| 15 | `skeleton_paths_json` | `TEXT` | `NOT NULL` | `DEFAULT '[]'` — JSON array of sorted structural path tokens |
| 16 | `error_message` | `TEXT` | `NULL` | Diagnostic reason when `status IN ('broken', 'unavailable')` |

### 8.4 Table: `drift_events` & Deduplication Rule

Records structural shifts, config resets, tier fallbacks, warning band entries, contract failures, and availability loss.

**Drift Deduplication Rule:**
Before inserting a `drift_events` row for `slug` with `drift_type NOT IN ('skeleton_changed', 'config_changed')`, query the most recent `probe_runs` row (prior to the current run) and the most recent `drift_events` row for `slug`. If the prior `probe_runs.status` equals the current `status` **and** the most recent `drift_events` row for `slug` has the exact same `(drift_type, current_status, current_tier, current_skeleton_hash, added_paths_json, removed_paths_json, details)` tuple, suppress the duplicate insert. `item_count` values inside `details` are canonicalized before that comparison, so ordinary item-count fluctuations in an otherwise unchanged `tier_fallback`, `optional_field_drop`, or `schema_validation_failed` state do not create duplicate events. One-shot transition events (`skeleton_changed` and `config_changed`) always insert a row because they immediately rotate or reset `baseline_run_id`.

| Column Order | Column Name | SQLite Type | Nullability | Constraints / Description |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `event_id` | `INTEGER` | `NOT NULL` | `PRIMARY KEY AUTOINCREMENT` |
| 2 | `run_id` | `INTEGER` | `NOT NULL` | `REFERENCES probe_runs(run_id) ON DELETE CASCADE` |
| 3 | `slug` | `TEXT` | `NOT NULL` | `REFERENCES sources(slug) ON DELETE CASCADE` |
| 4 | `detected_at` | `TEXT` | `NOT NULL` | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| 5 | `severity` | `TEXT` | `NOT NULL` | `CHECK (severity IN ('info', 'warning', 'critical'))` |
| 6 | `drift_type` | `TEXT` | `NOT NULL` | `CHECK (drift_type IN ('config_changed', 'skeleton_changed', 'tier_fallback', 'cardinality_warning', 'optional_field_drop', 'no_tier_match', 'cardinality_out_of_bounds', 'schema_validation_failed', 'parse_error', 'transport_unavailable'))` |
| 7 | `previous_status` | `TEXT` | `NULL` | Prior run status (`NULL` on first run) |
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

Exposes both the active extraction contract and the latest health state for all configured sources in `sources.toml` (including sources not probed in a filtered `check --source SLUG` invocation, whose prior state is merged from `canary.db`).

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
| `preflight_readiness` | `Literal["ok", "caution", "blocked"]` | No | `"ok"` when `last_state.status in ("healthy", "changed")`; `"caution"` when `"degraded"`; `"blocked"` when `"broken"`, `"unavailable"`, or `last_state is null` |
| `bounds` | `dict[str, int]` | No | `{"min_items": int, "warn_low_items": int, "max_items": int}` |
| `tiers` | `list[TierSpec]` | No | Ordered list of `{"tier": int, "selector": str, "description": str}` |
| `fields` | `list[FieldSpec]` | No | Configured fields (`name`, `selector`, `attr`, `field_type`, `pattern`, `required`) |
| `last_state` | `SourceLastState` | Yes | `null` only if never probed in `canary.db` |

#### `SourceLastState` Object

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `run_id` | `int` | No | Latest `probe_runs.run_id` for this source |
| `status` | `Literal["healthy", "changed", "degraded", "broken", "unavailable"]` | No | Latest 5-state classification |
| `preflight_readiness` | `Literal["ok", "caution", "blocked"]` | No | `"ok"` (`healthy`/`changed`), `"caution"` (`degraded`), `"blocked"` (`broken`/`unavailable`) |
| `active_tier` | `int` | Yes | Matched selector tier (`1..N`), or `null` on `broken`/`unavailable` |
| `active_selector` | `str` | Yes | CSS selector or JSON `items_path` of the matched tier |
| `checked_at` | `str` | No | ISO-8601 UTC timestamp |
| `http_status` | `int` | Yes | HTTP status code (`200`, `304`, etc.) |
| `not_modified` | `bool` | No | Whether `304 Not Modified` carry-forward was used |
| `latency_ms` | `int` | No | Request duration in milliseconds |
| `item_count` | `int` | No | Extracted item count |
| `field_coverage` | `dict[str, float]` | No | Coverage ratio (`0.0..1.0`) per configured field (`{}` when `unavailable`) |
| `skeleton_hash` | `str` | Yes | Active or observed SHA-256 skeleton hash |
| `baseline_skeleton_hash` | `str` | Yes | Current baseline SHA-256 skeleton hash from `sources.baseline_run_id` |
| `error_message` | `str` | Yes | Error message if `status in ("broken", "unavailable")` |

### 9.2 `out/changes.json` (Drift & State Change Feed)

Exposes deduplicated drift events ordered chronologically by `event_id ASC`. Updated on `check` and default `report` (never overwritten when `report --date YYYY-MM-DD` renders a historical Markdown snapshot).

| Field | Type | Nullable | Constraints / Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | `str` | No | Literal `"1.0"` |
| `generated_at` | `str` | No | ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`) |
| `report_date` | `str` | No | Latest report UTC date (`YYYY-MM-DD`) |
| `total_events` | `int` | No | Count of events in `events` (`>= 0`) |
| `events` | `list[DriftEventRecord]` | No | List of deduplicated drift event objects |

Each `DriftEventRecord` contains:
`event_id` (`int`), `run_id` (`int`), `slug` (`str`), `detected_at` (`str`), `severity` (`"info" | "warning" | "critical"`), `drift_type` (`str`), `previous_status` (`str | null`), `current_status` (`str`), `previous_skeleton_hash` (`str | null`), `current_skeleton_hash` (`str | null`), `previous_tier` (`int | null`), `current_tier` (`int | null`), `added_paths` (`list[str]`), `removed_paths` (`list[str]`), and `details` (`str`).

### 9.3 `out/reports/YYYY-MM-DD.md` (Daily Observability Report)

Deterministic Markdown report generated by `check` (for the current run date) and `report` (for the latest date or explicit `--date YYYY-MM-DD` historical date):

1. **Header & Batch Summary:** Report date, generation timestamp, overall status summary, and counts by state (`healthy`, `changed`, `degraded`, `broken`, `unavailable`, `unprobed`).
2. **Source Health Matrix Table:**
   `| Slug | Kind | Status | Readiness | Tier | Items | Bounds (min/warn/max) | HTTP | 304 | Skeleton Hash (short) | Checked At |`
3. **Field Coverage Breakdown Table:** Per-source field coverage percentages and required/optional flags.
4. **Drift & Incident Log:** Chronological breakdown of all `drift_events` recorded on `YYYY-MM-DD`, including old vs. new skeleton hashes, exact `added_paths` and `removed_paths` lists, fallback selector tiers triggered, config resets, and diagnostic error messages.

---

## 10. Fixture Capture Policy & Verification Matrix (Gate 2)

### 10.1 Approved One-Time Read-Only Live Check & Offline Fixture Hygiene

- **Amendment 1 (Approved) — Data.gov Homepage Contract:** The approved Step 1 capture confirmed that `https://catalog.data.gov/dataset` returns `301 Moved Permanently` to `https://catalog.data.gov/`. The homepage is the current search/listing surface (`form action="/"`), and the `datagov_datasets` profile now targets `https://catalog.data.gov/`. The captured homepage is the offline baseline for the fixtures below.
- **One-Time Bounded Live Probe (Approved):** During Gate 2 implementation, a single bounded, read-only check against the 3 declared endpoints (`www.federalregister.gov`, `data.sec.gov`, `catalog.data.gov`) is approved to verify `catalog.data.gov` live item counts, redirect behavior, and response headers, and to capture sanitized baseline payloads under `tests/fixtures/`.
- **Strict Offline Automated Tests:** All `pytest` runs (`just test` / `just check`) must execute 100% offline using `httpx.MockTransport` and sanitized fixtures stored strictly under `tests/fixtures/`:
  - `tests/fixtures/fedreg_documents_healthy.json`
  - `tests/fixtures/fedreg_documents_changed.json` (extra key added to item schema; Tier 1 & required fields pass)
  - `tests/fixtures/fedreg_documents_broken_schema.json` (missing required `publication_date` / invalid URL)
  - `tests/fixtures/sec_edgar_submissions_healthy.json` (columnar `filings.recent` payload)
  - `tests/fixtures/sec_edgar_submissions_broken_ragged.json` (columnar payload with mismatched list lengths)
  - `tests/fixtures/datagov_datasets_healthy.html` (Data.gov homepage `li.organization-datasets__item` listing with relative `/dataset/...` hrefs)
  - `tests/fixtures/datagov_datasets_changed.html` (new badge `span.dataset-badge` inside `li.organization-datasets__item` plus volatile `css-123abc` / `data-v-99` classes; volatile tokens are ignored while `span.dataset-badge` shifts skeleton hash)
  - `tests/fixtures/datagov_datasets_degraded_tier2.html` (`div.dataset-content` wrapper without `li.organization-datasets__item`)
  - `tests/fixtures/datagov_datasets_broken.html` (empty catalog markup matching 0 tiers)
- Production code under `src/` and root `sources.toml` must never embed synthetic HTML or point to local fixture paths.

### 10.2 Required Verification Scenarios

1. **Skeleton Hash Item-Invariance & Volatile Noise Stripping:**
   - HTML: Changing dataset titles, relative `href` values, descriptions, item counts (`15` vs `25` items), volatile CSS classes (`css-*`, `sc-*`, `jsx-*`, `data-v-*`, numeric tokens), or unreferenced `data-*` attributes produces the **exact same** `skeleton_hash`; adding or removing a structural element tag/class or referenced field attribute inside the `li.organization-datasets__item` container deterministically shifts `skeleton_hash` and reports the exact `added_paths` / `removed_paths`.
   - JSON: Changing field values, nested array lengths, intermittent `null` values on optional fields, and item counts produces the exact same `skeleton_hash`; adding or removing a JSON property or changing a primitive type shifts `skeleton_hash`.
2. **Ragged Columnar Array Rejection:**
   - Verify `items_mode = "columnar"` fails with `status = "broken"`, `drift_type = "schema_validation_failed"`, and `EXIT_CONTRACT_ERROR = 1` whenever parallel column arrays have unequal lengths or non-list values.
3. **5-State Classification, `--strict` Promotion & One-Run `changed` Rotation:**
   - Verify `healthy` (`0`), `changed` (`0` default, `3` with `--strict`), `degraded` (`3` on Tier 2 fallback, warning cardinality band, or optional field drop compared against `baseline_run_id`), `broken` (`1`), and `unavailable` (`69`).
   - Verify that `changed` rotates `sources.baseline_run_id` to the new run so the next poll with that same structure evaluates to `healthy`.
4. **`304 Not Modified` After `healthy`, `changed`, `degraded`, and `broken`/`unavailable`:**
   - First run without baseline omits conditional headers.
   - `304` after `healthy`: sends `If-None-Match` / `If-Modified-Since`, carries forward metrics, logs `not_modified = 1`, evaluates to `healthy` (`0`).
   - `304` after `changed`: sends conditional headers from the `changed` run; carried-forward `skeleton_hash` matches the rotated `baseline_run_id`, evaluating to `healthy` (`0`) with `not_modified = 1`.
   - `304` after `degraded`: sends conditional headers from the `degraded` run; carried-forward metrics are evaluated against the preserved prior `baseline_run_id` (including `optional_field_drop`, `tier_fallback`, `cardinality_warning`), evaluating to `degraded` (`3`) with `not_modified = 1` and zero duplicate `drift_events` rows.
   - Probe after `broken` or `unavailable`: conditional headers are stripped and an unconditional `GET` is forced even if an older run had an `ETag`.
5. **`config_hash` Change Invalidation:**
   - Modifying a source's contract in `sources.toml` updates `config_hash`, clears `sources.baseline_run_id = NULL`, strips conditional headers to force an unconditional `GET`, logs a `config_changed` drift event, and establishes a fresh baseline on the new run.
6. **Drift Event Deduplication:**
   - Consecutive runs that remain in the same `degraded`, `broken`, or `unavailable` state with the same drift signature (`drift_type`, tier, skeleton hash, added/removed paths, details) record new `probe_runs` rows but do **not** insert duplicate `drift_events` rows.
7. **Redirects, `Retry-After`, and Forbidden Header Boundaries:**
   - Per-hop redirect to an allowlisted `https://` host succeeds; redirect to a non-allowlisted host, `http://` scheme, or `> 3` hops fails before connecting as `unavailable` (`69`).
   - HTTP `429`/`503` with `Retry-After <= 10` retries once and succeeds if the retry returns `200`; `Retry-After > 10` fails fast without sleeping as `unavailable` (`69`).
   - Declaring `Authorization` or `Cookie` in `sources.toml` `headers` fails config validation with `EXIT_EX_USAGE = 64`.
8. **Partial `check --source` Merge & Historical `report --date` Isolation:**
   - Running `check --source fedreg_documents` updates `fedreg_documents` while preserving previously recorded `last_state` entries for `sec_edgar_submissions` and `datagov_datasets` in `out/sources.json`.
   - Running `report --date YYYY-MM-DD` writes only `out/reports/YYYY-MM-DD.md` and does not modify `out/sources.json` or `out/changes.json`.
9. **Batch Error Isolation & Precedence (`64 > 1 > 69 > 3 > 0`) & SQLite Contract Completeness:**
   - Verify mixed-state multi-source batches isolate errors and return the highest-precedence exit code.
   - Verify `PRAGMA user_version` reading (`0 -> 1`, `1 -> ok`, `> 1 -> exit 69`), `ON DELETE SET NULL` on `sources.baseline_run_id`, `field_coverage_json = '{}'` on `unavailable`, exact column order/types/constraints across `sources`, `probe_runs`, `drift_events`, and `preflight_readiness` (`"ok" | "caution" | "blocked"`) in `out/sources.json`.

---

## 11. Deliverables After Gate 1 Approval

1. Update `pyproject.toml` and `uv.lock` (add `httpx`, `selectolax`; remove `pytest-asyncio`).
2. Run the approved one-time bounded read-only verification of the 3 targets, store sanitized fixtures in `tests/fixtures/`, and write the offline test suite first (TDD).
3. Implement `src/source_canary/` modules (`EXIT_CONTRACT_ERROR = 1`, `EXIT_DEGRADED = 3`, etc.) and root `sources.toml` with the 3 initial profiles.
4. Update `.env.example` to contain only `SEC_USER_AGENT` (dropping `HTTP_PROXY_URL` and `LLM_*`).
5. Add `preview` and `run` recipes to `justfile`.
6. Update `README.md` (summary, compact Mermaid `flowchart TD`, Quickstart, concrete CLI commands/outputs, exit code table) and `data_dictionary.md` (documenting `canary.db` tables, `out/sources.json`, `out/changes.json`, and `out/reports/YYYY-MM-DD.md`).
7. Pass `just check`.
