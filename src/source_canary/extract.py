"""Tiered JSON extraction, field coverage, and item-invariant skeleton hashing."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal, cast
from urllib.parse import urlsplit

from source_canary.models import FieldSpec, SourceProfile

MAX_SKELETON_DEPTH = 6

_ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MISSING = object()


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Normalized extraction metrics for one JSON payload and source profile."""

    matched_tier: int | None
    item_count: int
    field_coverage: Mapping[str, float]
    skeleton_hash: str | None
    skeleton_paths: tuple[str, ...]
    failure: Literal["parse_error", "no_tier_match", "schema_validation_failed"] | None
    error_message: str | None


def extract_json(payload: bytes | str, profile: SourceProfile) -> ExtractionResult:
    """Select a JSON tier, project items, validate fields, and hash the skeleton."""
    if profile.kind != "json":
        raise ValueError("extract_json requires a source profile with kind='json'")

    try:
        parsed: object = json.loads(payload)
    except json.JSONDecodeError as exc:
        return _failure_result(
            failure="parse_error",
            error_message=f"invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}",
        )
    except UnicodeDecodeError:
        return _failure_result(
            failure="parse_error",
            error_message="invalid JSON: payload is not valid text",
        )

    matched_tier: int | None = None
    item_count = 0
    items: tuple[Mapping[str, object], ...] = ()

    for tier in profile.tiers:
        resolved = _resolve_path(parsed, tier.selector)

        if profile.items_mode == "objects":
            if not isinstance(resolved, list) or not resolved:
                continue

            matched_tier = tier.tier
            raw_items = cast("list[object]", resolved)
            item_count = len(raw_items)
            if any(not isinstance(item, Mapping) for item in raw_items):
                return _failure_result(
                    failure="schema_validation_failed",
                    error_message="JSON tier items must all be objects",
                    matched_tier=matched_tier,
                    item_count=item_count,
                )
            items = cast("tuple[Mapping[str, object], ...]", tuple(raw_items))
            break

        if not isinstance(resolved, Mapping) or not resolved:
            continue

        matched_tier = tier.tier
        table = cast("Mapping[str, object]", resolved)
        if any(not isinstance(values, list) for values in table.values()):
            return _failure_result(
                failure="schema_validation_failed",
                error_message="columnar tier values must all be lists",
                matched_tier=matched_tier,
            )

        column_lengths = {len(cast("list[object]", values)) for values in table.values()}
        if len(column_lengths) != 1:
            return _failure_result(
                failure="schema_validation_failed",
                error_message="columnar tier lists must all have the same length",
                matched_tier=matched_tier,
            )

        item_count = column_lengths.pop()
        columns = cast("Mapping[str, list[object]]", table)
        items = tuple(
            {column: values[index] for column, values in columns.items()}
            for index in range(item_count)
        )
        break
    else:
        return _failure_result(
            failure="no_tier_match",
            error_message="no tier selector matched a non-empty container",
        )

    field_coverage = _compute_field_coverage(items, profile.fields)
    failing_required = [
        f"{field.name}={field_coverage[field.name]:.2f}"
        for field in profile.fields
        if item_count > 0 and field.required and field_coverage[field.name] < 1.0
    ]

    paths = json_skeleton_paths(items)
    return ExtractionResult(
        matched_tier=matched_tier,
        item_count=item_count,
        field_coverage=field_coverage,
        skeleton_hash=hash_skeleton_paths(paths),
        skeleton_paths=paths,
        failure="schema_validation_failed" if failing_required else None,
        error_message=(
            f"required field coverage below 1.0: {', '.join(failing_required)}"
            if failing_required
            else None
        ),
    )


def _resolve_path(value: object, selector: str) -> object:
    current: object = value
    for part in selector.split("."):
        if not isinstance(current, Mapping):
            return _MISSING
        mapping = cast("Mapping[str, object]", current)
        if part not in mapping:
            return _MISSING
        current = mapping[part]
    return current


def _compute_field_coverage(
    items: Sequence[Mapping[str, object]],
    fields: Sequence[FieldSpec],
) -> dict[str, float]:
    if not items:
        return {field.name: 0.0 for field in fields}

    coverage: dict[str, float] = {}
    for field in fields:
        pattern = re.compile(field.pattern) if field.pattern is not None else None
        valid_count = sum(
            1
            for item in items
            if _field_value_is_valid(field, _resolve_path(item, field.selector), pattern)
        )
        coverage[field.name] = valid_count / len(items)
    return coverage


def _field_value_is_valid(
    field: FieldSpec,
    value: object,
    pattern: re.Pattern[str] | None,
) -> bool:
    if value is _MISSING:
        return False

    if field.field_type == "string":
        if not isinstance(value, str):
            return False
        text = value.strip()
        return bool(text) and _pattern_matches(pattern, text)

    if field.field_type == "regex":
        if not isinstance(value, str) or not value:
            return False
        return pattern is not None and pattern.search(value) is not None

    if field.field_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)

    if field.field_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    if field.field_type == "bool":
        return isinstance(value, bool)

    if field.field_type == "url":
        if not isinstance(value, str):
            return False
        try:
            parts = urlsplit(value)
        except ValueError:
            return False
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            return False
        return _pattern_matches(pattern, value)

    if field.field_type == "iso_date":
        if not isinstance(value, str) or _ISO_DATE_PATTERN.fullmatch(value) is None:
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return _pattern_matches(pattern, value)

    return False


def _pattern_matches(pattern: re.Pattern[str] | None, value: str) -> bool:
    return pattern is None or pattern.search(value) is not None


def _failure_result(
    *,
    failure: Literal["parse_error", "no_tier_match", "schema_validation_failed"],
    error_message: str,
    matched_tier: int | None = None,
    item_count: int = 0,
) -> ExtractionResult:
    return ExtractionResult(
        matched_tier=matched_tier,
        item_count=item_count,
        field_coverage={},
        skeleton_hash=None,
        skeleton_paths=(),
        failure=failure,
        error_message=error_message,
    )


def json_skeleton_paths(items: Sequence[Mapping[str, object]]) -> tuple[str, ...]:
    """Collect the normalized structural tokens shared by parsed JSON items.

    Each item is treated as a depth-0 mapping, so its top-level keys are depth 1.
    Tokens are emitted only at depths up to :data:`MAX_SKELETON_DEPTH`; deeper
    values are not walked. The union of all item tokens is normalized for
    intermittent nulls, rendered as ``"<key_path>:<json_type>"``, and sorted.
    """
    tokens: set[tuple[str, str]] = set()
    for item in items:
        for key, value in item.items():
            _walk(key, value, depth=1, tokens=tokens)
    return _render_tokens(tokens)


def hash_skeleton_paths(paths: Iterable[str]) -> str:
    """Return the SHA-256 digest of sorted, deduplicated skeleton paths."""
    ordered = sorted(set(paths))
    return hashlib.sha256("\n".join(ordered).encode("utf-8")).hexdigest()


def _walk(path: str, value: object, *, depth: int, tokens: set[tuple[str, str]]) -> None:
    if depth > MAX_SKELETON_DEPTH:
        return

    if isinstance(value, bool):
        tokens.add((path, "bool"))
    elif isinstance(value, int):
        tokens.add((path, "int"))
    elif isinstance(value, float):
        tokens.add((path, "float"))
    elif isinstance(value, str):
        tokens.add((path, "str"))
    elif value is None:
        tokens.add((path, "null"))
    elif isinstance(value, Mapping):
        mapping = cast("Mapping[str, object]", value)
        if not mapping:
            tokens.add((path, "object"))
            return
        for key, nested in mapping.items():
            _walk(f"{path}.{key}", nested, depth=depth + 1, tokens=tokens)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        sequence = cast("Sequence[object]", value)
        if not sequence:
            tokens.add((path, "list"))
            return
        for element in sequence:
            _walk(f"{path}[]", element, depth=depth + 1, tokens=tokens)
    else:
        raise TypeError(f"unsupported JSON value at {path!r}: {type(value).__name__}")


def _render_tokens(tokens: set[tuple[str, str]]) -> tuple[str, ...]:
    non_null_paths = {path for path, json_type in tokens if json_type != "null"}
    rendered = {
        f"{path}:{json_type}"
        for path, json_type in tokens
        if json_type != "null" or path not in non_null_paths
    }
    return tuple(sorted(rendered))


__all__ = [
    "MAX_SKELETON_DEPTH",
    "ExtractionResult",
    "extract_json",
    "hash_skeleton_paths",
    "json_skeleton_paths",
]
