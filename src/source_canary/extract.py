"""Item-invariant JSON skeleton path collection and hashing."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from typing import cast

MAX_SKELETON_DEPTH = 6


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
    "hash_skeleton_paths",
    "json_skeleton_paths",
]
