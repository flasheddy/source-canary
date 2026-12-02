# Data Dictionary

This document defines the persistence schema and generated artifact contracts for `source-canary` 0.1.0. SQLite type names are storage classes, timestamps are UTC ISO-8601 strings in `YYYY-MM-DDTHH:MM:SSZ` form, and dates are `YYYY-MM-DD`. All examples are synthetic.

## 1. `canary.db`

`canary.db` is the default SQLite database for `check`, `report`, and `list`. `check` opens it read-write; `report` and `list` open an existing file read-only. The preview recipe uses the separate `canary-preview.db`.

### 1.1 `PRAGMA user_version` protocol

Writable connections (`check`) open with `PRAGMA foreign_keys = ON` and `PRAGMA journal_mode = WAL`; read-only connections (`report`, `list`) use SQLite URI mode `mode=ro`, set foreign keys, and do not change the journal mode. Both read `PRAGMA user_version` before doing anything else:

| `user_version` | Action |
| :--- | :--- |
| `0` | A writable connection creates the three tables with `CREATE TABLE IF NOT EXISTS` inside a transaction, then sets `PRAGMA user_version = 1`. A read-only connection fails without modifying the file. |
| `1` | Verify that `sources`, `probe_runs`, and `drift_events` exist. Do not rewrite the version. |
| Any other value | Close the connection and fail with a version error. The CLI maps this storage failure to exit code `69`. |

Version 1 has no migration path. A database created by a newer or unknown schema version is never modified.

### 1.2 Table: `sources`

One row per configured source, tracking its contract digest, latest state, and nullable baseline pointer.

| Order | Column | Type | Nullable | Default | Key / constraint |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `slug` | `TEXT` | No | None | `PRIMARY KEY` |
| 2 | `name` | `TEXT` | No | None | Display name |
| 3 | `url` | `TEXT` | No | None | Validated `https://` endpoint |
| 4 | `kind` | `TEXT` | No | None | `CHECK (kind IN ('html', 'json'))` |
| 5 | `enabled` | `INTEGER` | No | None | `CHECK (enabled IN (0, 1))`; `0` is disabled, `1` is enabled |
| 6 | `min_items` | `INTEGER` | No | None | `CHECK (min_items >= 1)` |
| 7 | `warn_low_items` | `INTEGER` | No | None | `CHECK (warn_low_items >= min_items)` |
| 8 | `max_items` | `INTEGER` | No | None | `CHECK (max_items >= warn_low_items)` |
| 9 | `config_hash` | `TEXT` | No | None | SHA-256 hex digest of the canonical contract payload |
| 10 | `last_status` | `TEXT` | Yes | None | `CHECK (last_status IS NULL OR last_status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 11 | `last_checked_at` | `TEXT` | Yes | None | UTC timestamp of the latest probe |
| 12 | `baseline_run_id` | `INTEGER` | Yes | None | `REFERENCES probe_runs(run_id) ON DELETE SET NULL` |
| 13 | `updated_at` | `TEXT` | No | None | UTC timestamp of the last registration update |

`config_hash` covers `url`, `kind`, `items_mode`, `min_items`, `warn_low_items`, `max_items`, `tiers`, and `fields`. Changing the display name, `enabled` flag, or headers does not change the hash. A changed hash clears `baseline_run_id`, forces an unconditional request, and records a `config_changed` event.

### 1.3 Table: `probe_runs`

An append-only log of every probe attempt for every source.

| Order | Column | Type | Nullable | Default | Key / constraint |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `run_id` | `INTEGER` | No | Auto-assigned | `PRIMARY KEY AUTOINCREMENT` |
| 2 | `slug` | `TEXT` | No | None | `REFERENCES sources(slug) ON DELETE CASCADE` |
| 3 | `checked_at` | `TEXT` | No | None | UTC probe timestamp |
| 4 | `status` | `TEXT` | No | None | `CHECK (status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 5 | `http_status` | `INTEGER` | Yes | None | HTTP status (`200`, `304`, etc.); `NULL` when no response was received |
| 6 | `latency_ms` | `INTEGER` | No | None | `CHECK (latency_ms >= 0)` |
| 7 | `response_bytes` | `INTEGER` | No | None | `CHECK (response_bytes >= 0)`; `0` for `304` carry-forward or transport failure |
| 8 | `not_modified` | `INTEGER` | No | `0` | `CHECK (not_modified IN (0, 1))`; `1` when metrics were carried forward from a `304` |
| 9 | `etag` | `TEXT` | Yes | None | Upstream `ETag`, or the carried-forward value |
| 10 | `last_modified` | `TEXT` | Yes | None | Upstream `Last-Modified`, or the carried-forward value |
| 11 | `matched_tier` | `INTEGER` | Yes | None | `CHECK (matched_tier IS NULL OR matched_tier >= 1)` |
| 12 | `item_count` | `INTEGER` | No | `0` | `CHECK (item_count >= 0)` |
| 13 | `field_coverage_json` | `TEXT` | No | `'{}'` | JSON object mapping field names to numeric coverage in `0.0..1.0`; the storage layer rejects non-numeric or out-of-range values |
| 14 | `skeleton_hash` | `TEXT` | Yes | None | SHA-256 hex digest of the item-invariant skeleton |
| 15 | `skeleton_paths_json` | `TEXT` | No | `'[]'` | JSON array of structural path tokens |
| 16 | `error_message` | `TEXT` | Yes | None | Diagnostic text for `broken` or `unavailable` runs |

### 1.4 Table: `drift_events`

Deduplicated structural changes, contract failures, configuration resets, and availability incidents.

| Order | Column | Type | Nullable | Default | Key / constraint |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `event_id` | `INTEGER` | No | Auto-assigned | `PRIMARY KEY AUTOINCREMENT` |
| 2 | `run_id` | `INTEGER` | No | None | `REFERENCES probe_runs(run_id) ON DELETE CASCADE` |
| 3 | `slug` | `TEXT` | No | None | `REFERENCES sources(slug) ON DELETE CASCADE` |
| 4 | `detected_at` | `TEXT` | No | None | UTC timestamp of the causing probe |
| 5 | `severity` | `TEXT` | No | None | `CHECK (severity IN ('info', 'warning', 'critical'))` |
| 6 | `drift_type` | `TEXT` | No | None | `CHECK (drift_type IN ('config_changed', 'skeleton_changed', 'tier_fallback', 'cardinality_warning', 'optional_field_drop', 'no_tier_match', 'cardinality_out_of_bounds', 'schema_validation_failed', 'parse_error', 'transport_unavailable'))` |
| 7 | `previous_status` | `TEXT` | Yes | None | Prior run status; no `CHECK` constraint |
| 8 | `current_status` | `TEXT` | No | None | `CHECK (current_status IN ('healthy', 'changed', 'degraded', 'broken', 'unavailable'))` |
| 9 | `previous_skeleton_hash` | `TEXT` | Yes | None | Baseline skeleton before the event |
| 10 | `current_skeleton_hash` | `TEXT` | Yes | None | Observed skeleton for the event |
| 11 | `previous_tier` | `INTEGER` | Yes | None | Baseline matched tier; no `CHECK` constraint |
| 12 | `current_tier` | `INTEGER` | Yes | None | Observed matched tier; no `CHECK` constraint |
| 13 | `added_paths_json` | `TEXT` | No | `'[]'` | Sorted, unique JSON array of paths added relative to the baseline |
| 14 | `removed_paths_json` | `TEXT` | No | `'[]'` | Sorted, unique JSON array of paths removed relative to the baseline |
| 15 | `details` | `TEXT` | No | None | Human-readable event summary |

For `drift_type NOT IN ('skeleton_changed', 'config_changed')`, an event is suppressed when the immediately prior run for the same source has the same status and the latest stored event has the same `(drift_type, current_status, current_tier, current_skeleton_hash, added_paths, removed_paths, details)` signature. `item_count` values inside `details` are canonicalized before comparison for `tier_fallback`, `optional_field_drop`, and `schema_validation_failed`, so item-count fluctuations do not duplicate an otherwise unchanged event. `cardinality_warning` and `cardinality_out_of_bounds` keep exact details because their count is the drift signal. The two one-shot types always insert.

### 1.5 Foreign-key actions

Foreign keys are enabled on every connection. No explicit indexes are declared beyond SQLite's primary-key and foreign-key support.

| Child column | Parent | `ON DELETE` | `ON UPDATE` |
| :--- | :--- | :--- | :--- |
| `sources.baseline_run_id` | `probe_runs.run_id` | `SET NULL` | `NO ACTION` |
| `probe_runs.slug` | `sources.slug` | `CASCADE` | `NO ACTION` |
| `drift_events.run_id` | `probe_runs.run_id` | `CASCADE` | `NO ACTION` |
| `drift_events.slug` | `sources.slug` | `CASCADE` | `NO ACTION` |

### 1.6 Status and drift enumerations

| Source status | Default exit | `--strict` exit | Meaning |
| :--- | :--- | :--- | :--- |
| `healthy` | `0` | `0` | Contract passes, tier 1 matched, bounds pass, and skeleton matches the baseline. |
| `changed` | `0` | `3` | Contract passes but the skeleton differs from the baseline. |
| `degraded` | `3` | `3` | Fallback tier, warning-band cardinality, or optional-field drop. |
| `broken` | `1` | `1` | Parse failure, no tier match, hard cardinality violation, ragged columns, or required-field failure. |
| `unavailable` | `69` | `69` | Transport, boundary, environment, runtime, or storage failure before evaluation. |

| `drift_type` | Typical severity | Trigger |
| :--- | :--- | :--- |
| `config_changed` | `info` | The source contract hash changed; the baseline was invalidated. |
| `skeleton_changed` | `info` | The structural skeleton shifted and the baseline rotated. |
| `tier_fallback` | `warning` | A tier at index 2 or higher matched. |
| `cardinality_warning` | `warning` | Item count is in `[min_items, warn_low_items)`. |
| `optional_field_drop` | `warning` | An optional field with baseline coverage above zero dropped to zero. |
| `no_tier_match` | `critical` | No tier selector matched a non-empty container. |
| `cardinality_out_of_bounds` | `critical` | Item count is below `min_items` or above `max_items`. |
| `schema_validation_failed` | `critical` | Required coverage, type validation, or columnar shape failed. |
| `parse_error` | `critical` | The payload could not be parsed. |
| `transport_unavailable` | `critical` | The request failed before contract evaluation. |

Severity values are `info`, `warning`, and `critical`.

## 2. `out/sources.json`

The pre-flight contract manifest. It contains every source declared in `sources.toml`, ordered lexicographically by `slug`, including sources that were not part of a filtered `check --source` run. The manifest merges prior state from `canary.db` when available.

### 2.1 Top-level fields

| Field | Type | Nullable | Constraint / meaning |
| :--- | :--- | :--- | :--- |
| `schema_version` | `string` | No | Literal `"1.0"` |
| `generated_at` | `string` | No | UTC timestamp of artifact generation |
| `summary` | `object` | No | Integer counts described below |
| `sources` | `array<object>` | No | `SourceManifestEntry` records ordered by `slug` |

### 2.2 Summary keys

| Key | Type | Meaning |
| :--- | :--- | :--- |
| `total` | `integer` | Number of configured sources |
| `healthy` | `integer` | Sources whose latest state is `healthy` |
| `changed` | `integer` | Sources whose latest state is `changed` |
| `degraded` | `integer` | Sources whose latest state is `degraded` |
| `broken` | `integer` | Sources whose latest state is `broken` |
| `unavailable` | `integer` | Sources whose latest state is `unavailable` |
| `unprobed` | `integer` | Sources with no persisted probe run |

The state counts plus `unprobed` always equal `total`.

### 2.3 Per-source entry fields

| Field | Type | Nullable | Constraint / meaning |
| :--- | :--- | :--- | :--- |
| `slug` | `string` | No | Source identifier from `sources.toml` |
| `name` | `string` | No | Display name |
| `url` | `string` | No | Target endpoint |
| `kind` | `string` | No | `"html"` or `"json"` |
| `enabled` | `boolean` | No | Configured enabled flag |
| `items_mode` | `string` | No | `"objects"` or `"columnar"` |
| `preflight_readiness` | `string` | No | `"ok"`, `"caution"`, or `"blocked"` |
| `bounds` | `object` | No | `{"min_items": int, "warn_low_items": int, "max_items": int}` |
| `tiers` | `array<object>` | No | Ordered `{"tier": int, "selector": str, "description": str}` records |
| `fields` | `array<object>` | No | Ordered `{"name": str, "selector": str, "attr": str|null, "field_type": str, "pattern": str|null, "required": bool}` records |
| `last_state` | `object` | Yes | Latest state, or `null` when the source was never probed |

`field_type` is one of `string`, `int`, `float`, `bool`, `url`, `iso_date`, or `regex`.

### 2.4 `last_state` object fields

| Field | Type | Nullable | Constraint / meaning |
| :--- | :--- | :--- | :--- |
| `run_id` | `integer` | No | Latest `probe_runs.run_id` |
| `status` | `string` | No | One of the five source states |
| `preflight_readiness` | `string` | No | `"ok"`, `"caution"`, or `"blocked"` |
| `active_tier` | `integer` | Yes | Matched tier, or `null` for `broken` and `unavailable` |
| `active_selector` | `string` | Yes | Selector of the active tier, or `null` |
| `checked_at` | `string` | No | UTC timestamp of the run |
| `http_status` | `integer` | Yes | HTTP response status, or `null` |
| `not_modified` | `boolean` | No | Whether metrics were carried forward from a `304` |
| `latency_ms` | `integer` | No | Request duration in milliseconds |
| `item_count` | `integer` | No | Extracted item count |
| `field_coverage` | `object` | No | Field name to coverage ratio in `0.0..1.0`; configured fields first |
| `skeleton_hash` | `string` | Yes | Observed SHA-256 skeleton hash |
| `baseline_skeleton_hash` | `string` | Yes | Hash of the active baseline run |
| `error_message` | `string` | Yes | Diagnostic for `broken` or `unavailable`, else `null` |

### 2.5 Readiness mapping

| Latest status | Manifest / state readiness |
| :--- | :--- |
| `healthy` | `ok` |
| `changed` | `ok` |
| `degraded` | `caution` |
| `broken` | `blocked` |
| `unavailable` | `blocked` |
| No state (`last_state = null`) | `blocked` |

### 2.6 Synthetic example

```json
{
  "schema_version": "1.0",
  "generated_at": "2026-11-29T09:30:00Z",
  "summary": {
    "total": 1,
    "healthy": 1,
    "changed": 0,
    "degraded": 0,
    "broken": 0,
    "unavailable": 0,
    "unprobed": 0
  },
  "sources": [
    {
      "slug": "demo_json",
      "name": "Demo JSON Feed",
      "url": "https://example.com/api/items",
      "kind": "json",
      "enabled": true,
      "items_mode": "objects",
      "preflight_readiness": "ok",
      "bounds": {
        "min_items": 5,
        "warn_low_items": 15,
        "max_items": 50
      },
      "tiers": [
        {
          "tier": 1,
          "selector": "results",
          "description": "Primary results array"
        }
      ],
      "fields": [
        {
          "name": "title",
          "selector": "title",
          "attr": null,
          "field_type": "string",
          "pattern": null,
          "required": true
        },
        {
          "name": "notes",
          "selector": "notes",
          "attr": null,
          "field_type": "string",
          "pattern": null,
          "required": false
        }
      ],
      "last_state": {
        "run_id": 42,
        "status": "healthy",
        "preflight_readiness": "ok",
        "active_tier": 1,
        "active_selector": "results",
        "checked_at": "2026-11-29T09:29:58Z",
        "http_status": 200,
        "not_modified": false,
        "latency_ms": 184,
        "item_count": 20,
        "field_coverage": {
          "title": 1.0,
          "notes": 0.75
        },
        "skeleton_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "baseline_skeleton_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "error_message": null
      }
    }
  ]
}
```

## 3. `out/changes.json`

The cumulative, deduplicated drift and incident log. `check` and default `report` rewrite it; historical `report --date` does not. Events may be older than `report_date`, and healthy recoveries are not appended as events.

### 3.1 Top-level fields

| Field | Type | Nullable | Constraint / meaning |
| :--- | :--- | :--- | :--- |
| `schema_version` | `string` | No | Literal `"1.0"` |
| `generated_at` | `string` | No | UTC timestamp of artifact generation |
| `report_date` | `string` | No | Latest report date in `YYYY-MM-DD` form |
| `total_events` | `integer` | No | Count of records in `events`; `>= 0` |
| `events` | `array<object>` | No | Drift event records in ascending `event_id` order |

### 3.2 Event record fields

| Field | Type | Nullable | Constraint / meaning |
| :--- | :--- | :--- | :--- |
| `event_id` | `integer` | No | `drift_events.event_id`; unique in the feed |
| `run_id` | `integer` | No | Probe run that caused the event |
| `slug` | `string` | No | Source identifier |
| `detected_at` | `string` | No | UTC timestamp of the causing probe |
| `severity` | `string` | No | `"info"`, `"warning"`, or `"critical"` |
| `drift_type` | `string` | No | One of the ten drift types |
| `previous_status` | `string` | Yes | Prior source status, or `null` on the first run |
| `current_status` | `string` | No | Source status after the event |
| `previous_skeleton_hash` | `string` | Yes | Baseline skeleton hash, or `null` |
| `current_skeleton_hash` | `string` | Yes | Observed skeleton hash, or `null` |
| `previous_tier` | `integer` | Yes | Baseline matched tier, or `null` |
| `current_tier` | `integer` | Yes | Observed matched tier, or `null` |
| `added_paths` | `array<string>` | No | Skeleton paths added relative to the baseline |
| `removed_paths` | `array<string>` | No | Skeleton paths removed relative to the baseline |
| `details` | `string` | No | Human-readable event summary |

Events are ordered by `event_id` ascending. The artifact builder removes duplicate `event_id` values, and the database applies the signature-based deduplication described in section 1.4.

### 3.3 Synthetic example

```json
{
  "schema_version": "1.0",
  "generated_at": "2026-11-29T09:30:00Z",
  "report_date": "2026-11-29",
  "total_events": 1,
  "events": [
    {
      "event_id": 7,
      "run_id": 42,
      "slug": "demo_json",
      "detected_at": "2026-11-29T09:29:58Z",
      "severity": "info",
      "drift_type": "skeleton_changed",
      "previous_status": "healthy",
      "current_status": "changed",
      "previous_skeleton_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "current_skeleton_hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "previous_tier": 1,
      "current_tier": 1,
      "added_paths": [
        "badge:str"
      ],
      "removed_paths": [],
      "details": "skeleton_changed: added_paths=1 removed_paths=0"
    }
  ]
}
```

## 4. `out/reports/YYYY-MM-DD.md`

The daily Markdown report is named after the UTC report date. It has one top-level heading followed by four `##` sections.

### 4.1 The four report sections

| Section | Contents |
| :--- | :--- |
| `## Batch Summary` | Report date, generation timestamp, overall status, total source count, and counts for `healthy`, `changed`, `degraded`, `broken`, `unavailable`, and `unprobed`. |
| `## Source Health Matrix` | One row per configured source with the columns described below. Unprobed sources show dashes for run-specific values. |
| `## Field Coverage` | One row per configured field per source, with coverage and requirement. |
| `## Drift & Incident Log` | Chronological event sections for the report date, or a sentence stating that no events were recorded. |

`Overall Status` is `blocked` when any enabled source is `broken`, `unavailable`, or `unprobed`; `caution` when any enabled source is `degraded`; otherwise `ok`. Disabled sources remain listed in the report but do not affect overall status.

### 4.2 Health matrix columns

| Column | Meaning |
| :--- | :--- |
| `Slug` | Source identifier |
| `Kind` | `html` or `json` |
| `Status` | Latest state, or `unprobed` |
| `Readiness` | `ok`, `caution`, or `blocked` |
| `Tier` | Active matched tier, or `-` |
| `Items` | Extracted item count, or `-` |
| `Bounds (min/warn/max)` | Cardinality bounds rendered as `min/warn/max` |
| `HTTP` | HTTP status, or `-` |
| `304` | `yes` when the run carried forward `304` metrics, otherwise `no`; `-` when unprobed |
| `Skeleton Hash (short)` | First 12 hexadecimal characters of the skeleton hash, or `-` |
| `Checked At` | UTC probe timestamp, or `-` |

### 4.3 Field coverage table

The table header is `| Slug | Field | Coverage | Requirement |`.

| Column | Meaning |
| :--- | :--- |
| `Slug` | Source identifier |
| `Field` | Configured field name, emitted in `sources.toml` order |
| `Coverage` | Percentage with one decimal place, or `-` when the source is unprobed |
| `Requirement` | `required` or `optional` |

### 4.4 Drift log contents

Only events whose `detected_at` date equals the report date are rendered, in ascending `event_id` order. Each event section contains:

- Heading: `### Event <event_id>: <slug> - <drift_type>`.
- `run_id`, `detected_at`, and `severity`.
- Status transition as `<previous_status> -> <current_status>`.
- `previous_tier` and `current_tier`.
- The active selector for the current tier, or `null`.
- `previous_skeleton_hash` and `current_skeleton_hash`.
- `added_paths` and `removed_paths` as JSON arrays.
- `details`.

### 4.5 Historical isolation

`report --date YYYY-MM-DD` isolates the historical view:

- It builds the health matrix from runs recorded on that date, using the last run per source.
- It renders only `drift_events` whose `detected_at` date matches the requested date.
- Baseline hashes are not loaded in historical mode, so `baseline_skeleton_hash` is `null`.
- It writes only `out/reports/YYYY-MM-DD.md`.
- It leaves `out/sources.json` and `out/changes.json` byte-for-byte untouched, so a historical render never replaces current pre-flight state.

Default `report` without `--date` uses the UTC date of the latest probe run, writes all three artifacts, and leaves historical report files unchanged.
