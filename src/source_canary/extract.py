"""Tiered JSON and HTML extraction, field coverage, and skeleton hashing."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal, cast
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from source_canary.models import FieldSpec, SourceProfile

MAX_SKELETON_DEPTH = 6

_ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VOLATILE_CLASS_PATTERN = re.compile(r"^[0-9]+$")
_VOLATILE_CLASS_PREFIXES = ("css-", "sc-", "jsx-", "data-v-")
_HTML_BASE_STRUCTURAL_ATTRIBUTES = frozenset(
    {"href", "src", "datetime", "content", "itemprop", "role", "type"}
)
_MISSING = object()


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    """Normalized extraction metrics for one payload and source profile."""

    matched_tier: int | None
    item_count: int
    field_coverage: Mapping[str, float]
    skeleton_hash: str | None
    skeleton_paths: tuple[str, ...]
    failure: Literal["parse_error", "no_tier_match", "schema_validation_failed"] | None
    error_message: str | None


@dataclass(frozen=True, slots=True)
class _JsonMatch:
    """A non-empty JSON tier selected for field projection."""

    matched_tier: int
    item_count: int
    items: tuple[Mapping[str, object], ...]


def extract_json(payload: bytes | str, profile: SourceProfile) -> ExtractionResult:
    """Select a JSON tier, project items, validate fields, and hash the skeleton."""
    if profile.kind != "json":
        raise ValueError("extract_json requires a source profile with kind='json'")

    parsed = _parse_json(payload)
    if isinstance(parsed, ExtractionResult):
        return parsed

    match = _select_json_tier(parsed, profile)
    if isinstance(match, ExtractionResult):
        return match

    field_coverage = _compute_field_coverage(match.items, profile.fields)
    failing_required = _failing_required_fields(profile, field_coverage, match.item_count)
    paths = json_skeleton_paths(match.items)
    return ExtractionResult(
        matched_tier=match.matched_tier,
        item_count=match.item_count,
        field_coverage=field_coverage,
        skeleton_hash=hash_skeleton_paths(paths),
        skeleton_paths=paths,
        failure="schema_validation_failed" if failing_required else None,
        error_message=_required_field_error(failing_required),
    )


def _parse_json(payload: bytes | str) -> object | ExtractionResult:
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
    except RecursionError:
        return _failure_result(
            failure="parse_error",
            error_message="invalid JSON: nesting depth exceeds the parser limit",
        )
    return parsed


def _select_json_tier(parsed: object, profile: SourceProfile) -> _JsonMatch | ExtractionResult:
    for tier in profile.tiers:
        resolved = _resolve_path(parsed, tier.selector)
        outcome = _match_json_tier(resolved, tier.tier, profile.items_mode)
        if outcome is not None:
            return outcome
    return _failure_result(
        failure="no_tier_match",
        error_message="no tier selector matched a non-empty container",
    )


def _match_json_tier(
    resolved: object,
    tier: int,
    items_mode: Literal["objects", "columnar"],
) -> _JsonMatch | ExtractionResult | None:
    if items_mode == "objects":
        return _match_object_tier(resolved, tier)
    return _match_columnar_tier(resolved, tier)


def _match_object_tier(resolved: object, tier: int) -> _JsonMatch | ExtractionResult | None:
    if not isinstance(resolved, list):
        if _is_absent_container(resolved):
            return None
        return _failure_result(
            failure="schema_validation_failed",
            error_message="JSON tier value must be an array of objects",
            matched_tier=tier,
        )
    if not resolved:
        return None

    raw_items = cast("list[object]", resolved)
    item_count = len(raw_items)
    if any(not isinstance(item, Mapping) for item in raw_items):
        return _failure_result(
            failure="schema_validation_failed",
            error_message="JSON tier items must all be objects",
            matched_tier=tier,
            item_count=item_count,
        )
    return _JsonMatch(
        matched_tier=tier,
        item_count=item_count,
        items=cast("tuple[Mapping[str, object], ...]", tuple(raw_items)),
    )


def _match_columnar_tier(resolved: object, tier: int) -> _JsonMatch | ExtractionResult | None:
    if not isinstance(resolved, Mapping):
        if _is_absent_container(resolved):
            return None
        return _failure_result(
            failure="schema_validation_failed",
            error_message="columnar tier value must be an object of column arrays",
            matched_tier=tier,
        )
    if not resolved:
        return None

    table = cast("Mapping[str, object]", resolved)
    if any(not isinstance(values, list) for values in table.values()):
        return _failure_result(
            failure="schema_validation_failed",
            error_message="columnar tier values must all be lists",
            matched_tier=tier,
        )

    column_lengths = {len(cast("list[object]", values)) for values in table.values()}
    if len(column_lengths) != 1:
        return _failure_result(
            failure="schema_validation_failed",
            error_message="columnar tier lists must all have the same length",
            matched_tier=tier,
        )

    item_count = column_lengths.pop()
    columns = cast("Mapping[str, list[object]]", table)
    items = tuple(
        {column: values[index] for column, values in columns.items()} for index in range(item_count)
    )
    return _JsonMatch(matched_tier=tier, item_count=item_count, items=items)


def extract_html(payload: bytes | str, profile: SourceProfile) -> ExtractionResult:
    """Select an HTML tier, extract field values, and hash the skeleton."""
    if profile.kind != "html":
        raise ValueError("extract_html requires a source profile with kind='html'")

    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return _failure_result(
                failure="parse_error",
                error_message="invalid HTML: payload is not valid UTF-8",
            )
    else:
        text = payload

    parser = LexborHTMLParser(text)
    containers: list[LexborNode] = []
    matched_tier: int | None = None
    for tier in profile.tiers:
        selected = parser.css(tier.selector)
        if selected:
            containers = selected
            matched_tier = tier.tier
            break

    if matched_tier is None:
        return _failure_result(
            failure="no_tier_match",
            error_message="no tier selector matched a non-empty container",
        )

    item_count = len(containers)
    allowed_attributes = _allowed_structural_attributes(profile.fields)
    rows: list[dict[str, object]] = []
    tokens: set[str] = set()

    for container in containers:
        row: dict[str, object] = {}
        tokens.add(f"container:{_html_tag_and_classes(container)}")
        tokens.update(_html_descendant_paths(container, allowed_attributes))
        for field in profile.fields:
            matches = container.css(field.selector)
            if matches:
                matched = matches[0]
                row[field.name] = _html_field_value(matched, field)
                tokens.add(_html_field_token(field, matched))
            else:
                row[field.name] = _MISSING
        rows.append(row)

    field_coverage = _compute_coverage_from_rows(rows, profile.fields, item_count)
    failing_required = _failing_required_fields(profile, field_coverage, item_count)
    paths = tuple(sorted(tokens))
    return ExtractionResult(
        matched_tier=matched_tier,
        item_count=item_count,
        field_coverage=field_coverage,
        skeleton_hash=hash_skeleton_paths(paths),
        skeleton_paths=paths,
        failure="schema_validation_failed" if failing_required else None,
        error_message=_required_field_error(failing_required),
    )


def _failing_required_fields(
    profile: SourceProfile,
    coverage: Mapping[str, float],
    item_count: int,
) -> list[str]:
    return [
        f"{field.name}={coverage[field.name]:.2f}"
        for field in profile.fields
        if item_count > 0 and field.required and coverage[field.name] < 1.0
    ]


def _required_field_error(failing_required: Sequence[str]) -> str | None:
    if not failing_required:
        return None
    return f"required field coverage below 1.0: {', '.join(failing_required)}"


def _allowed_structural_attributes(fields: Sequence[FieldSpec]) -> frozenset[str]:
    allowed = set(_HTML_BASE_STRUCTURAL_ATTRIBUTES)
    for field in fields:
        if field.attr is not None and field.attr.lower() != "text":
            allowed.add(field.attr.lower())
    return frozenset(allowed)


def _html_field_attribute(field: FieldSpec) -> str:
    if field.attr is None or field.attr.lower() == "text":
        return "text"
    return field.attr.lower()


def _html_field_value(matched: LexborNode, field: FieldSpec) -> object:
    attribute = _html_field_attribute(field)
    if attribute == "text":
        text = matched.text(deep=True, separator=" ", strip=True).strip()
        return text if text else _MISSING

    value = matched.attributes.get(attribute)
    if value is None or not value.strip():
        return _MISSING
    return value


def _html_field_token(field: FieldSpec, matched: LexborNode) -> str:
    attribute = _html_field_attribute(field)
    return f"field:{field.name}:{_html_tag_and_classes(matched)}@{attribute}"


def _html_descendant_paths(
    container: LexborNode,
    allowed_attributes: frozenset[str],
) -> set[str]:
    paths: set[str] = set()

    def walk(node: LexborNode, depth: int, segments: tuple[str, ...]) -> None:
        if depth > MAX_SKELETON_DEPTH:
            return
        for child in node.iter():
            if not child.is_element_node:
                continue
            child_segments = (*segments, _html_segment(child, allowed_attributes))
            paths.add(" > ".join(child_segments))
            walk(child, depth + 1, child_segments)

    walk(container, 1, ())
    return paths


def _html_segment(node: LexborNode, allowed_attributes: frozenset[str]) -> str:
    carried_attributes = {attribute.lower() for attribute in node.attributes} & allowed_attributes
    rendered_attributes = "".join(f"[{attribute}]" for attribute in sorted(carried_attributes))
    return f"{_html_tag_and_classes(node)}{rendered_attributes}"


def _html_tag_and_classes(node: LexborNode) -> str:
    tag = (node.tag or "").lower()
    classes = "".join(f".{class_name}" for class_name in _surviving_classes(node))
    return f"{tag}{classes}"


def _surviving_classes(node: LexborNode) -> tuple[str, ...]:
    class_attribute = node.attributes.get("class")
    if not class_attribute:
        return ()
    classes: set[str] = set()
    for token in class_attribute.split():
        class_name = token.lower()
        if not _is_volatile_class(class_name):
            classes.add(class_name)
    return tuple(sorted(classes))


def _is_volatile_class(class_name: str) -> bool:
    return _VOLATILE_CLASS_PATTERN.fullmatch(class_name) is not None or class_name.startswith(
        _VOLATILE_CLASS_PREFIXES
    )


def _is_absent_container(value: object) -> bool:
    """Treat a missing key or an empty list/object as an absent tier candidate."""
    if value is _MISSING:
        return True
    if isinstance(value, (list, dict)):
        return len(cast("list[object] | dict[str, object]", value)) == 0
    return False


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
    rows = [{field.name: _resolve_path(item, field.selector) for field in fields} for item in items]
    return _compute_coverage_from_rows(rows, fields, len(items))


def _compute_coverage_from_rows(
    rows: Sequence[Mapping[str, object]],
    fields: Sequence[FieldSpec],
    item_count: int,
) -> dict[str, float]:
    if item_count == 0:
        return {field.name: 0.0 for field in fields}

    coverage: dict[str, float] = {}
    for field in fields:
        pattern = re.compile(field.pattern) if field.pattern is not None else None
        valid_count = sum(
            1 for row in rows if _field_value_is_valid(field, row[field.name], pattern)
        )
        coverage[field.name] = valid_count / item_count
    return coverage


def _field_value_is_valid(
    field: FieldSpec,
    value: object,
    pattern: re.Pattern[str] | None,
) -> bool:
    if value is _MISSING:
        return False
    validator = _FIELD_TYPE_VALIDATORS.get(field.field_type)
    return validator is not None and validator(value, pattern)


def _string_value_is_valid(value: object, pattern: re.Pattern[str] | None) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and _pattern_matches(pattern, text)


def _regex_value_is_valid(value: object, pattern: re.Pattern[str] | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return pattern is not None and pattern.search(value) is not None


def _int_value_is_valid(value: object, _pattern: re.Pattern[str] | None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _float_value_is_valid(value: object, _pattern: re.Pattern[str] | None) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _bool_value_is_valid(value: object, _pattern: re.Pattern[str] | None) -> bool:
    return isinstance(value, bool)


def _url_value_is_valid(value: object, pattern: re.Pattern[str] | None) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return False
    return _pattern_matches(pattern, value)


def _iso_date_value_is_valid(value: object, pattern: re.Pattern[str] | None) -> bool:
    if not isinstance(value, str) or _ISO_DATE_PATTERN.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return _pattern_matches(pattern, value)


type _ValueValidator = Callable[[object, re.Pattern[str] | None], bool]

_FIELD_TYPE_VALIDATORS: Mapping[str, _ValueValidator] = {
    "string": _string_value_is_valid,
    "regex": _regex_value_is_valid,
    "int": _int_value_is_valid,
    "float": _float_value_is_valid,
    "bool": _bool_value_is_valid,
    "url": _url_value_is_valid,
    "iso_date": _iso_date_value_is_valid,
}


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

    if value is None:
        tokens.add((path, "null"))
        return

    scalar_type = _json_scalar_type(value)
    if scalar_type is not None:
        tokens.add((path, scalar_type))
        return

    if isinstance(value, Mapping):
        _walk_mapping(path, cast("Mapping[str, object]", value), depth=depth, tokens=tokens)
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        _walk_sequence(path, cast("Sequence[object]", value), depth=depth, tokens=tokens)
        return
    raise TypeError(f"unsupported JSON value at {path!r}: {type(value).__name__}")


def _json_scalar_type(value: object) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return None


def _walk_mapping(
    path: str,
    mapping: Mapping[str, object],
    *,
    depth: int,
    tokens: set[tuple[str, str]],
) -> None:
    if not mapping:
        tokens.add((path, "object"))
        return
    for key, nested in mapping.items():
        _walk(f"{path}.{key}", nested, depth=depth + 1, tokens=tokens)


def _walk_sequence(
    path: str,
    sequence: Sequence[object],
    *,
    depth: int,
    tokens: set[tuple[str, str]],
) -> None:
    if not sequence:
        tokens.add((path, "list"))
        return
    for element in sequence:
        _walk(f"{path}[]", element, depth=depth + 1, tokens=tokens)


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
    "extract_html",
    "extract_json",
    "hash_skeleton_paths",
    "json_skeleton_paths",
]
