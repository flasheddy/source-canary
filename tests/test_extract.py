"""Tests for item-invariant JSON skeleton path collection and hashing."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import cast

from source_canary.extract import (
    MAX_SKELETON_DEPTH,
    hash_skeleton_paths,
    json_skeleton_paths,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load_items(name: str) -> list[dict[str, object]]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    results = cast("list[object]", payload["results"])
    for item in results:
        assert isinstance(item, dict)
    return cast("list[dict[str, object]]", results)


def test_primitive_type_mapping_includes_bool_before_int() -> None:
    paths = json_skeleton_paths(
        [
            {
                "flag": True,
                "count": 7,
                "ratio": 1.25,
                "label": "text",
                "missing": None,
            }
        ]
    )

    assert paths == (
        "count:int",
        "flag:bool",
        "label:str",
        "missing:null",
        "ratio:float",
    )


def test_nested_objects_use_dot_paths() -> None:
    paths = json_skeleton_paths([{"owner": {"name": "Ada", "address": {"city": "London"}}}])

    assert paths == ("owner.address.city:str", "owner.name:str")


def test_arrays_collapse_indices_and_nest() -> None:
    paths = json_skeleton_paths(
        [
            {
                "tickers": ["AAA", "BBB"],
                "agencies": [
                    {"name": "One", "id": 1, "meta": {"code": "x"}},
                    {"name": "Two", "id": 2, "meta": {"code": "y"}},
                ],
                "matrix": [[1, 2], [3]],
            }
        ]
    )

    assert paths == (
        "agencies[].id:int",
        "agencies[].meta.code:str",
        "agencies[].name:str",
        "matrix[][]:int",
        "tickers[]:str",
    )


def test_empty_containers_emit_object_and_list_tokens() -> None:
    item: dict[str, object] = {
        "meta": {},
        "tags": [],
        "nested": {"meta": {}, "tags": []},
        "items": [{}],
        "matrix": [[]],
    }
    paths = json_skeleton_paths([item])

    assert paths == (
        "items[]:object",
        "matrix[]:list",
        "meta:object",
        "nested.meta:object",
        "nested.tags:list",
        "tags:list",
    )


def test_nullable_normalization_drops_null_when_non_null_exists() -> None:
    paths = json_skeleton_paths(
        [
            {
                "id": 1,
                "missing": None,
                "maybe": None,
                "only_null": {"value": None},
                "items": [{"parent_id": None, "score": 1}],
            },
            {
                "id": None,
                "missing": None,
                "maybe": {},
                "only_null": {"value": None},
                "items": [{"parent_id": 42, "score": None}],
            },
        ]
    )

    assert paths == (
        "id:int",
        "items[].parent_id:int",
        "items[].score:int",
        "maybe:object",
        "missing:null",
        "only_null.value:null",
    )


def test_set_union_and_lexicographic_sort() -> None:
    first = {"title": "A", "count": 1, "nested": {"b": True}}
    second = {"title": "B", "count": 2, "extra": None}

    paths = json_skeleton_paths([first, second])

    assert paths == ("count:int", "extra:null", "nested.b:bool", "title:str")
    assert list(paths) == sorted(paths)
    assert json_skeleton_paths([second, first]) == paths


def test_depth_cap_stops_at_six_levels() -> None:
    assert MAX_SKELETON_DEPTH == 6
    item: dict[str, object] = {
        "one": {
            "one_leaf": "a",
            "two": {
                "two_leaf": "b",
                "three": {
                    "three_leaf": "c",
                    "four": {
                        "four_leaf": "d",
                        "five": {
                            "five_leaf": "e",
                            "six": {"six_leaf": "f"},
                        },
                    },
                },
            },
        }
    }

    paths = json_skeleton_paths([item])

    assert paths == (
        "one.one_leaf:str",
        "one.two.three.four.five.five_leaf:str",
        "one.two.three.four.four_leaf:str",
        "one.two.three.three_leaf:str",
        "one.two.two_leaf:str",
    )
    assert all("six" not in path for path in paths)


def test_array_descent_counts_toward_depth_cap() -> None:
    at_cap = {"a": [{"b": [{"c": [1]}]}]}
    beyond = {"a": [{"b": [{"c": [{"d": 1}]}]}]}

    assert json_skeleton_paths([at_cap]) == ("a[].b[].c[]:int",)
    assert json_skeleton_paths([beyond]) == ()


def test_hash_matches_sha256_of_sorted_unique_paths() -> None:
    paths = ["b:int", "a:str", "b:int", "c:null"]
    expected_payload = "\n".join(["a:str", "b:int", "c:null"]).encode("utf-8")

    assert hash_skeleton_paths(paths) == hashlib.sha256(expected_payload).hexdigest()


def test_hash_is_invariant_to_order_and_duplicates() -> None:
    assert hash_skeleton_paths(["b:str", "a:int"]) == hash_skeleton_paths(
        ["a:int", "b:str", "a:int"]
    )
    assert hash_skeleton_paths(iter(["a:int", "a:int"])) == hash_skeleton_paths(["a:int"])


def test_empty_input_yields_empty_paths_and_sha256_of_empty_string() -> None:
    assert json_skeleton_paths([]) == ()
    assert hash_skeleton_paths([]) == hashlib.sha256(b"").hexdigest()


def test_primitive_type_change_shifts_skeleton_hash() -> None:
    baseline = json_skeleton_paths([{"value": "text"}])
    changed = json_skeleton_paths([{"value": 1}])

    assert baseline != changed
    assert hash_skeleton_paths(baseline) != hash_skeleton_paths(changed)


def test_fedreg_first_five_items_match_full_payload() -> None:
    items = _load_items("fedreg_documents_healthy.json")
    assert len(items) == 20

    first_five = json_skeleton_paths(items[:5])
    full = json_skeleton_paths(items)

    assert first_five == full
    assert hash_skeleton_paths(first_five) == hash_skeleton_paths(full)


def test_fedreg_value_turnover_does_not_change_skeleton() -> None:
    items = _load_items("fedreg_documents_healthy.json")
    baseline = json_skeleton_paths(items)
    mutated = copy.deepcopy(items)

    for index, item in enumerate(mutated):
        item["title"] = f"Turned Over {index}"
        item["abstract"] = f"Changed abstract {index}"
        item["document_number"] = f"2030-{index:05d}"
        item["html_url"] = f"https://example.org/changed/{index}"
        item["pdf_url"] = f"https://example.org/changed/{index}.pdf"
        item["publication_date"] = "2030-12-31"
        item["public_inspection_pdf_url"] = f"https://example.org/inspection/{index}.pdf"

        agencies = item["agencies"]
        assert isinstance(agencies, list)
        typed_agencies = cast("list[dict[str, object]]", agencies)
        agency_copy = copy.deepcopy(typed_agencies[0])
        agency_copy["id"] = 9000 + index
        agency_copy["parent_id"] = 8000 + index
        item["agencies"] = [copy.deepcopy(agency_copy) for _ in range(index % 5 + 1)]

    assert json_skeleton_paths(mutated) == baseline
    assert hash_skeleton_paths(json_skeleton_paths(mutated)) == hash_skeleton_paths(baseline)


def test_fedreg_changed_adds_only_fixture_extension() -> None:
    healthy = json_skeleton_paths(_load_items("fedreg_documents_healthy.json"))
    changed = json_skeleton_paths(_load_items("fedreg_documents_changed.json"))

    assert set(changed) == set(healthy) | {"fixture_extension:str"}
    assert changed == tuple(sorted(set(changed)))


def test_fedreg_nullable_normalization_removes_intermittent_nulls() -> None:
    paths = json_skeleton_paths(_load_items("fedreg_documents_healthy.json"))

    assert "public_inspection_pdf_url:null" not in paths
    assert "public_inspection_pdf_url:str" in paths
    assert "agencies[].parent_id:null" not in paths
    assert "agencies[].parent_id:int" in paths


def test_fedreg_broken_schema_drops_publication_date() -> None:
    healthy = json_skeleton_paths(_load_items("fedreg_documents_healthy.json"))
    broken = json_skeleton_paths(_load_items("fedreg_documents_broken_schema.json"))

    assert not any(path.startswith("publication_date:") for path in broken)
    assert set(broken) == set(healthy) - {"publication_date:str"}
