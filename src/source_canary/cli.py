"""Command-line interface for extraction-contract observability."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NoReturn

from source_canary import package_version
from source_canary.artifacts import (
    build_changes_feed,
    build_sources_manifest,
    render_report,
    write_changes_json,
    write_report,
    write_sources_json,
)
from source_canary.config import ConfigError, load_config
from source_canary.db import CanaryStore, DriftEventRow, ProbeRunRow, StorageError
from source_canary.exit_codes import (
    EXIT_EX_USAGE,
    EXIT_SUCCESS,
    EXIT_UNAVAILABLE,
)
from source_canary.http import HttpTransport
from source_canary.models import CanaryConfig, Settings
from source_canary.pipeline import (
    CheckBatchResult,
    CheckSourceResult,
    UnknownSourceError,
    run_check,
)

type TransportFactory = Callable[[Settings], HttpTransport]

_DEFAULT_CONFIG = "sources.toml"
_DEFAULT_DB = "canary.db"
_DEFAULT_OUT_DIR = "out"


class _UsageError(ValueError):
    """A user or configuration error that maps to exit code 64."""


class _UsageArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"error: {message}\n")
        raise SystemExit(EXIT_EX_USAGE)


def _build_parser() -> _UsageArgumentParser:
    parser = _UsageArgumentParser(
        prog="source-canary",
        description="Extraction contract observability for declared data sources.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"source-canary {package_version()}",
    )
    subparsers = parser.add_subparsers(dest="command")

    validate = subparsers.add_parser(
        "validate",
        help="Validate the configuration without probing or opening the database.",
    )
    validate.add_argument("--config", default=_DEFAULT_CONFIG, metavar="PATH")
    validate.add_argument("--json", action="store_true")

    check = subparsers.add_parser(
        "check",
        help="Probe enabled sources, persist results, and write artifacts.",
    )
    check.add_argument("--config", default=_DEFAULT_CONFIG, metavar="PATH")
    check.add_argument("--db", default=_DEFAULT_DB, metavar="PATH")
    check.add_argument("--out-dir", default=_DEFAULT_OUT_DIR, metavar="PATH")
    check.add_argument("--source", action="append", metavar="SLUG")
    check.add_argument("--strict", action="store_true")
    check.add_argument("--json", action="store_true")

    report = subparsers.add_parser(
        "report",
        help="Re-render artifacts and reports from persisted state.",
    )
    report.add_argument("--config", default=_DEFAULT_CONFIG, metavar="PATH")
    report.add_argument("--db", default=_DEFAULT_DB, metavar="PATH")
    report.add_argument("--out-dir", default=_DEFAULT_OUT_DIR, metavar="PATH")
    report.add_argument("--date", metavar="YYYY-MM-DD")
    report.add_argument("--json", action="store_true")

    list_parser = subparsers.add_parser(
        "list",
        help="List configured sources and their latest known status.",
    )
    list_parser.add_argument("--config", default=_DEFAULT_CONFIG, metavar="PATH")
    list_parser.add_argument("--db", default=_DEFAULT_DB, metavar="PATH")
    list_parser.add_argument("--json", action="store_true")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
    transport_factory: TransportFactory | None = None,
) -> int:
    """Run the CLI and return a canonical exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_EX_USAGE

    command = getattr(args, "command", None)
    if command is None:
        parser.print_help()
        return EXIT_SUCCESS

    moment = datetime.now(UTC) if now is None else now
    factory = (
        transport_factory if transport_factory is not None else _default_transport_factory(environ)
    )
    json_mode = bool(args.json)

    try:
        return _dispatch(
            command,
            args,
            environment=environ,
            moment=moment,
            factory=factory,
        )
    except _UsageError as exc:
        return _emit_error(command, str(exc), json_mode=json_mode, code=EXIT_EX_USAGE)
    except UnknownSourceError as exc:
        return _emit_error(command, str(exc), json_mode=json_mode, code=EXIT_EX_USAGE)
    except (StorageError, sqlite3.Error, OSError) as exc:
        return _emit_error(command, str(exc), json_mode=json_mode, code=EXIT_UNAVAILABLE)


def _dispatch(
    command: str,
    args: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None,
    moment: datetime,
    factory: TransportFactory,
) -> int:
    if command == "validate":
        return _run_validate(args, environment=environment)
    if command == "check":
        return _run_check(args, environment=environment, moment=moment, factory=factory)
    if command == "report":
        return _run_report(args, environment=environment, moment=moment)
    if command == "list":
        return _run_list(args, environment=environment)
    raise _UsageError(f"unknown command: {command}")


def _default_transport_factory(environ: Mapping[str, str] | None) -> TransportFactory:
    def factory(settings: Settings) -> HttpTransport:
        return HttpTransport(settings, environ=environ)

    return factory


def _run_validate(
    args: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None,
) -> int:
    try:
        config = _load_config(Path(args.config), environment)
    except _UsageError as exc:
        return _emit_error("validate", str(exc), json_mode=bool(args.json), code=EXIT_EX_USAGE)

    source_count = len(config.sources)
    if args.json:
        print(json.dumps({"valid": True, "source_count": source_count}, ensure_ascii=False))
    else:
        print(f"configuration valid: {source_count} source(s)")
    return EXIT_SUCCESS


def _run_check(
    args: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None,
    moment: datetime,
    factory: TransportFactory,
) -> int:
    config = _load_config(Path(args.config), environment)
    selected: tuple[str, ...] | None = None if args.source is None else tuple(args.source)
    if selected is not None:
        unknown = sorted({slug for slug in selected if slug not in config.sources})
        if unknown:
            raise _UsageError("unknown source slug(s): " + ", ".join(unknown))
        disabled = sorted({slug for slug in selected if not config.sources[slug].enabled})
        if disabled:
            raise _UsageError("disabled source slug(s): " + ", ".join(disabled))

    _validate_out_dir(Path(args.out_dir))

    store: CanaryStore | None = None
    transport: HttpTransport | None = None
    output: str = ""
    try:
        store = CanaryStore.open(Path(args.db))
        transport = factory(config.settings)
        batch = run_check(
            config,
            store=store,
            transport=transport,
            selected_slugs=selected,
            strict=bool(args.strict),
            now=moment,
        )
        events = store.list_drift_events()
        manifest = build_sources_manifest(
            config,
            _latest_runs(store, config),
            _baseline_runs(store, config),
            generated_at=batch.checked_at,
        )
        feed = build_changes_feed(
            events,
            generated_at=batch.checked_at,
            report_date=batch.report_date,
        )
        markdown = render_report(
            manifest,
            events,
            report_date=batch.report_date,
            generated_at=batch.checked_at,
        )
        write_sources_json(manifest, args.out_dir)
        write_changes_json(feed, args.out_dir)
        write_report(markdown, args.out_dir, batch.report_date)

        if args.json:
            output = json.dumps(_check_payload(batch), ensure_ascii=False)
        else:
            output = "\n".join(_check_table(batch, store))
    finally:
        try:
            if transport is not None:
                transport.close()
        finally:
            if store is not None:
                store.close()

    print(output)
    return batch.exit_code


def _run_report(
    args: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None,
    moment: datetime,
) -> int:
    report_date = (
        _validate_report_date(str(args.date)) if args.date is not None else _format_utc(moment)[:10]
    )
    historical = args.date is not None
    config = _load_config(Path(args.config), environment)
    generated_at = _format_utc(moment)

    store: CanaryStore | None = None
    written: list[Path] = []
    try:
        db_path = Path(args.db)
        if db_path.exists():
            store = CanaryStore.open_readonly(db_path)

        if historical:
            latest_runs = {} if store is None else _runs_on_date(store, report_date)
            events: Sequence[DriftEventRow] = (
                () if store is None else store.list_drift_events_for_date(report_date)
            )
            manifest = build_sources_manifest(
                config,
                latest_runs,
                {},
                generated_at=generated_at,
            )
            markdown = render_report(
                manifest,
                events,
                report_date=report_date,
                generated_at=generated_at,
            )
            written.append(write_report(markdown, args.out_dir, report_date))
        else:
            latest_checked_at = None if store is None else store.latest_checked_at()
            if latest_checked_at is not None:
                report_date = latest_checked_at[:10]
            if store is None:
                latest_runs = {}
                baseline_runs = {}
                events = ()
            else:
                latest_runs = _latest_runs(store, config)
                baseline_runs = _baseline_runs(store, config)
                events = store.list_drift_events()
            manifest = build_sources_manifest(
                config,
                latest_runs,
                baseline_runs,
                generated_at=generated_at,
            )
            feed = build_changes_feed(
                events,
                generated_at=generated_at,
                report_date=report_date,
            )
            markdown = render_report(
                manifest,
                events,
                report_date=report_date,
                generated_at=generated_at,
            )
            written.append(write_sources_json(manifest, args.out_dir))
            written.append(write_changes_json(feed, args.out_dir))
            written.append(write_report(markdown, args.out_dir, report_date))
    finally:
        if store is not None:
            store.close()

    if args.json:
        print(
            json.dumps(
                {"report_date": report_date, "written": [str(path) for path in written]},
                ensure_ascii=False,
            )
        )
    else:
        print(f"report date: {report_date}")
        for path in written:
            print(f"wrote: {path}")
    return EXIT_SUCCESS


def _run_list(
    args: argparse.Namespace,
    *,
    environment: Mapping[str, str] | None,
) -> int:
    config = _load_config(Path(args.config), environment)
    db_path = Path(args.db)

    store: CanaryStore | None = None
    rows: list[dict[str, object]] = []
    try:
        if db_path.exists():
            store = CanaryStore.open_readonly(db_path)
        for slug in sorted(config.sources):
            profile = config.sources[slug]
            latest = None if store is None else store.get_latest_probe_run(slug)
            rows.append(
                {
                    "slug": slug,
                    "name": profile.name,
                    "enabled": profile.enabled,
                    "kind": profile.kind,
                    "url": profile.url,
                    "tier_count": len(profile.tiers),
                    "latest_status": "unprobed" if latest is None else latest.status,
                }
            )
    finally:
        if store is not None:
            store.close()

    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    else:
        print("\n".join(_list_table(rows)))
    return EXIT_SUCCESS


def _validate_out_dir(path: Path) -> None:
    if path.exists() and not path.is_dir():
        raise OSError(f"output path is not a directory: {path}")


def _load_config(
    path: Path,
    environment: Mapping[str, str] | None,
) -> CanaryConfig:
    try:
        return load_config(path, environ=environment)
    except ConfigError as exc:
        raise _UsageError(str(exc)) from exc


def _latest_runs(
    store: CanaryStore,
    config: CanaryConfig,
) -> dict[str, ProbeRunRow | None]:
    return {slug: store.get_latest_probe_run(slug) for slug in config.sources}


def _baseline_runs(
    store: CanaryStore,
    config: CanaryConfig,
) -> dict[str, ProbeRunRow | None]:
    runs: dict[str, ProbeRunRow | None] = {}
    for slug in config.sources:
        source = store.get_source(slug)
        if source is None or source.baseline_run_id is None:
            runs[slug] = None
        else:
            runs[slug] = store.get_probe_run(source.baseline_run_id)
    return runs


def _runs_on_date(store: CanaryStore, report_date: str) -> dict[str, ProbeRunRow | None]:
    runs: dict[str, ProbeRunRow] = {}
    for run in store.list_probe_runs_for_date(report_date):
        runs[run.slug] = run
    return dict(runs)


def _check_payload(batch: CheckBatchResult) -> dict[str, object]:
    return {
        "checked_at": batch.checked_at,
        "report_date": batch.report_date,
        "exit_code": batch.exit_code,
        "results": [_check_result_payload(result) for result in batch.results],
    }


def _check_result_payload(result: CheckSourceResult) -> dict[str, object]:
    return {
        "slug": result.slug,
        "status": result.status,
        "exit_code": result.exit_code,
        "run_id": result.run_id,
        "config_changed": result.config_changed,
        "error_message": result.error_message,
    }


def _check_table(batch: CheckBatchResult, store: CanaryStore) -> list[str]:
    rows: list[tuple[str, ...]] = [("Slug", "Status", "Tier", "Items", "HTTP", "Exit")]
    for result in batch.results:
        run = None if result.run_id is None else store.get_probe_run(result.run_id)
        tier = "-" if run is None or run.matched_tier is None else str(run.matched_tier)
        items = "-" if run is None else str(run.item_count)
        http = "-" if run is None or run.http_status is None else str(run.http_status)
        rows.append((result.slug, result.status, tier, items, http, str(result.exit_code)))
    return _table(rows)


def _list_table(rows: Sequence[Mapping[str, object]]) -> list[str]:
    table: list[tuple[str, ...]] = [("Slug", "Name", "Enabled", "Kind", "URL", "Tiers", "Latest")]
    table.extend(
        (
            str(row["slug"]),
            str(row["name"]),
            "yes" if row["enabled"] else "no",
            str(row["kind"]),
            str(row["url"]),
            str(row["tier_count"]),
            str(row["latest_status"]),
        )
        for row in rows
    )
    return _table(table)


def _table(rows: Sequence[tuple[str, ...]]) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "  ".join(value.ljust(widths[column]) for column, value in enumerate(row)).rstrip()
        for row in rows
    ]


def _validate_report_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise _UsageError(f"invalid report date {value!r}; expected YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise _UsageError(f"invalid report date {value!r}; expected YYYY-MM-DD")
    return parsed.isoformat()


def _format_utc(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=UTC)
    else:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_error(
    command: str,
    message: str,
    *,
    json_mode: bool,
    code: int,
) -> int:
    if json_mode:
        payload: dict[str, object] = (
            {"valid": False, "error": message} if command == "validate" else {"error": message}
        )
        print(json.dumps(payload, ensure_ascii=False))
    else:
        sys.stderr.write(f"error: {message}\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
