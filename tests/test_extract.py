"""Tests for item-invariant JSON and HTML skeleton path collection and hashing."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Literal, cast

import pytest

from source_canary.config import load_config
from source_canary.extract import (
    MAX_SKELETON_DEPTH,
    ExtractionResult,
    extract_html,
    extract_json,
    hash_skeleton_paths,
    json_skeleton_paths,
)
from source_canary.models import FieldSpec, SourceProfile, TierSpec

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SOURCES = REPO_ROOT / "sources.toml"
FieldType = Literal["string", "int", "float", "bool", "url", "iso_date", "regex"]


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


def _payload(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _encode(value: object) -> bytes:
    return json.dumps(value).encode("utf-8")


def _tier(number: int, selector: str) -> TierSpec:
    return TierSpec(tier=number, selector=selector, description=f"Tier {number}")


def _field(
    name: str,
    field_type: FieldType,
    *,
    selector: str | None = None,
    pattern: str | None = None,
    required: bool = False,
) -> FieldSpec:
    return FieldSpec(
        name=name,
        selector=selector if selector is not None else name,
        field_type=field_type,
        pattern=pattern,
        required=required,
    )


def _profile(
    *,
    items_mode: Literal["objects", "columnar"] = "objects",
    tiers: tuple[TierSpec, ...],
    fields: tuple[FieldSpec, ...],
    min_items: int = 1,
    warn_low_items: int = 1,
    max_items: int = 100,
) -> SourceProfile:
    return SourceProfile(
        name="Synthetic Source",
        url="https://example.com/items.json",
        kind="json",
        enabled=True,
        items_mode=items_mode,
        min_items=min_items,
        warn_low_items=warn_low_items,
        max_items=max_items,
        tiers=tiers,
        fields=fields,
    )


def _with(profile: SourceProfile, **updates: object) -> SourceProfile:
    return SourceProfile.model_validate({**profile.model_dump(), **updates})


def _html_field(
    name: str,
    selector: str,
    *,
    attr: str | None = None,
    field_type: FieldType = "string",
    pattern: str | None = None,
    required: bool = False,
) -> FieldSpec:
    return FieldSpec(
        name=name,
        selector=selector,
        attr=attr,
        field_type=field_type,
        pattern=pattern,
        required=required,
    )


def _html_profile(
    *,
    tiers: tuple[TierSpec, ...],
    fields: tuple[FieldSpec, ...],
    min_items: int = 1,
    warn_low_items: int = 1,
    max_items: int = 100,
) -> SourceProfile:
    return SourceProfile(
        name="Synthetic HTML Source",
        url="https://example.com/",
        kind="html",
        enabled=True,
        min_items=min_items,
        warn_low_items=warn_low_items,
        max_items=max_items,
        tiers=tiers,
        fields=fields,
    )


def _card(
    *,
    title: str = "Synthetic Dataset",
    href: str | None = "/dataset/synthetic-dataset",
    organization: str = "Synthetic Organization",
    notes: str | None = "Synthetic description.",
    resources: int = 2,
    badge: bool = False,
) -> str:
    href_attr = f' href="{href}"' if href is not None else ""
    badge_html = '<span class="dataset-badge">New</span>' if badge else ""
    notes_html = f'<p class="notes">{notes}</p>' if notes is not None else ""
    resource_items = "".join(
        f'<li><a class="resource" href="{href or "/dataset/synthetic-dataset"}">R{i}</a></li>'
        for i in range(resources)
    )
    return (
        '<li class="card item">'
        '<div class="content">'
        '<h2 class="heading">'
        f'<a class="link"{href_attr}>{title}</a>'
        "</h2>"
        f'<span class="org">{organization}</span>'
        f"{badge_html}"
        f"{notes_html}"
        '<ul class="resources">'
        f"{resource_items}"
        "</ul>"
        "</div>"
        "</li>"
    )


def _html_page(*cards: str) -> str:
    return f'<ul class="card-list">{"".join(cards)}</ul>'


@pytest.fixture(scope="module")
def repo_profiles() -> dict[str, SourceProfile]:
    config = load_config(
        REPO_SOURCES,
        environ={},
        dotenv_path=FIXTURES / ".env-absent",
    )
    return config.sources


def test_fedreg_healthy_extracts_tier_one_with_full_required_coverage(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    result = extract_json(_payload("fedreg_documents_healthy.json"), profile)

    assert isinstance(result, ExtractionResult)
    assert result.matched_tier == 1
    assert result.item_count == 20
    assert result.failure is None
    assert result.error_message is None
    for field_name in ("document_number", "title", "type", "publication_date", "html_url"):
        assert result.field_coverage[field_name] == pytest.approx(1.0)
    assert result.field_coverage["abstract"] == pytest.approx(1.0)

    expected_paths = json_skeleton_paths(_load_items("fedreg_documents_healthy.json"))
    assert result.skeleton_paths == expected_paths
    assert result.skeleton_hash == hash_skeleton_paths(expected_paths)


def test_fedreg_changed_adds_extension_path_and_changes_hash(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    healthy = extract_json(_payload("fedreg_documents_healthy.json"), profile)
    changed = extract_json(_payload("fedreg_documents_changed.json"), profile)

    assert changed.matched_tier == 1
    assert changed.item_count == 20
    assert changed.failure is None
    assert "fixture_extension:str" in changed.skeleton_paths
    assert changed.skeleton_hash is not None
    assert healthy.skeleton_hash is not None
    assert changed.skeleton_hash != healthy.skeleton_hash


def test_fedreg_broken_schema_reports_required_field_failures_with_skeleton(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    result = extract_json(_payload("fedreg_documents_broken_schema.json"), profile)

    assert result.matched_tier == 1
    assert result.item_count == 20
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage["publication_date"] == pytest.approx(0.0)
    assert result.field_coverage["html_url"] == pytest.approx(0.95)
    assert result.skeleton_hash is not None
    assert result.skeleton_paths
    assert result.error_message is not None
    assert "publication_date" in result.error_message
    assert "html_url" in result.error_message


def test_sec_healthy_extracts_columnar_rows_and_optional_coverage(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    result = extract_json(_payload("sec_edgar_submissions_healthy.json"), profile)

    assert result.matched_tier == 1
    assert result.item_count == 60
    assert result.failure is None
    assert result.error_message is None
    for field_name in ("accessionNumber", "filingDate", "form", "primaryDocument"):
        assert result.field_coverage[field_name] == pytest.approx(1.0)
    assert result.field_coverage["reportDate"] == pytest.approx(43 / 60)
    assert result.skeleton_hash is not None


def test_sec_broken_ragged_columns_fail_without_projection(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    result = extract_json(_payload("sec_edgar_submissions_broken_ragged.json"), profile)

    assert result.matched_tier == 1
    assert result.item_count == 0
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.error_message is not None


@pytest.mark.parametrize("payload", [b"{not-json", b"\xff\xfe\xfa"])
def test_invalid_json_returns_parse_error(
    repo_profiles: dict[str, SourceProfile],
    payload: bytes,
) -> None:
    result = extract_json(payload, repo_profiles["fedreg_documents"])

    assert result.matched_tier is None
    assert result.item_count == 0
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.failure == "parse_error"
    assert result.error_message is not None


def test_no_matching_tier_returns_no_tier_match(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = _with(
        repo_profiles["fedreg_documents"],
        tiers=(_tier(1, "missing.path"), _tier(2, "also_missing")),
    )

    result = extract_json(_payload("fedreg_documents_healthy.json"), profile)

    assert result.matched_tier is None
    assert result.item_count == 0
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.failure == "no_tier_match"
    assert result.error_message is not None


@pytest.mark.parametrize("tier_one_selector", ["absent", "empty_results", "empty_table"])
def test_empty_or_missing_tier_one_falls_back_to_tier_two(
    repo_profiles: dict[str, SourceProfile],
    tier_one_selector: str,
) -> None:
    parsed = json.loads(_payload("fedreg_documents_healthy.json"))
    parsed["empty_results"] = []
    parsed["empty_table"] = {}
    profile = _with(
        repo_profiles["fedreg_documents"],
        tiers=(_tier(1, tier_one_selector), _tier(2, "results")),
    )

    result = extract_json(_encode(parsed), profile)

    assert result.matched_tier == 2
    assert result.item_count == 20
    assert result.failure is None


def test_bad_item_shape_in_matching_tier_one_does_not_fall_back(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    parsed = json.loads(_payload("fedreg_documents_healthy.json"))
    profile = _with(
        repo_profiles["fedreg_documents"],
        tiers=(_tier(1, "primary"), _tier(2, "results")),
    )
    payload = _encode({"primary": [1, 2], "results": parsed["results"]})

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 2
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()


def test_object_mode_rejects_non_object_elements_without_leaking_values(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["fedreg_documents"]
    payload = _encode({"results": [{"title": "ok"}, "TOP-SECRET-VALUE"]})

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 2
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.error_message is not None
    assert "TOP-SECRET-VALUE" not in result.error_message


def test_columnar_mode_rejects_non_list_column_value(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    payload = _encode(
        {
            "filings": {
                "recent": {
                    "accessionNumber": ["0001", "0002"],
                    "form": "TOP-SECRET-VALUE",
                }
            }
        }
    )

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 0
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.error_message is not None
    assert "TOP-SECRET-VALUE" not in result.error_message


def test_missing_required_column_yields_zero_coverage_and_failure(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    payload = _encode(
        {
            "filings": {
                "recent": {
                    "filingDate": ["2026-01-15", "2026-01-16"],
                    "form": ["10-K", "8-K"],
                    "primaryDocument": ["one.htm", "two.htm"],
                }
            }
        }
    )

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 2
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage["accessionNumber"] == pytest.approx(0.0)
    assert result.field_coverage["filingDate"] == pytest.approx(1.0)
    assert result.field_coverage["form"] == pytest.approx(1.0)
    assert result.field_coverage["primaryDocument"] == pytest.approx(1.0)
    assert result.field_coverage["reportDate"] == pytest.approx(0.0)
    assert result.skeleton_hash is not None
    assert result.error_message is not None
    assert "accessionNumber" in result.error_message


def test_missing_optional_column_yields_zero_coverage_without_failure(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    payload = _encode(
        {
            "filings": {
                "recent": {
                    "accessionNumber": ["0001", "0002"],
                    "filingDate": ["2026-01-15", "2026-01-16"],
                    "form": ["10-K", "8-K"],
                    "primaryDocument": ["one.htm", "two.htm"],
                }
            }
        }
    )

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 2
    assert result.failure is None
    assert result.error_message is None
    assert result.field_coverage["reportDate"] == pytest.approx(0.0)
    for field_name in ("accessionNumber", "filingDate", "form", "primaryDocument"):
        assert result.field_coverage[field_name] == pytest.approx(1.0)
    assert result.skeleton_hash is not None


def test_ragged_columns_fail_without_projection() -> None:
    profile = _profile(
        items_mode="columnar",
        tiers=(_tier(1, "rows"),),
        fields=(),
    )
    payload = _encode({"rows": {"first": [1, 2], "second": [1]}})

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 0
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()


def test_columnar_zero_rows_is_not_an_extraction_failure(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["sec_edgar_submissions"]
    columns = ("accessionNumber", "filingDate", "form", "primaryDocument", "reportDate")
    empty_columns: dict[str, list[object]] = {name: [] for name in columns}
    payload = _encode({"filings": {"recent": empty_columns}})

    result = extract_json(payload, profile)

    assert result.matched_tier == 1
    assert result.item_count == 0
    assert result.failure is None
    assert result.error_message is None
    for field_name in columns:
        assert result.field_coverage[field_name] == pytest.approx(0.0)
    assert result.skeleton_paths == ()
    assert result.skeleton_hash == hash_skeleton_paths([])


def test_field_type_validation_covers_all_supported_types() -> None:
    profile = _profile(
        tiers=(_tier(1, "rows"),),
        fields=(
            _field("string_value", "string"),
            _field("int_value", "int"),
            _field("float_value", "float"),
            _field("bool_value", "bool"),
            _field("url_value", "url"),
            _field("date_value", "iso_date"),
            _field("regex_value", "regex", pattern=r"^[A-Z]{3}-\d{3}$"),
        ),
    )
    rows = [
        {
            "string_value": " hello ",
            "int_value": 1,
            "float_value": 1.25,
            "bool_value": True,
            "url_value": "https://example.com/item",
            "date_value": "2026-01-15",
            "regex_value": "ABC-123",
        },
        {
            "string_value": "   ",
            "int_value": True,
            "float_value": False,
            "bool_value": 1,
            "url_value": "ftp://example.com/item",
            "date_value": "2026-13-40",
            "regex_value": "xyz",
        },
        {
            "string_value": 123,
            "int_value": 1.5,
            "float_value": "1.25",
            "bool_value": "true",
            "url_value": "https:///item",
            "date_value": "20260115",
            "regex_value": "",
        },
        {
            "string_value": "world",
            "int_value": 7,
            "float_value": 2,
            "bool_value": False,
            "url_value": "http://example.org/item",
            "date_value": "2024-02-29",
            "regex_value": "DEF-456",
        },
    ]

    result = extract_json(_encode({"rows": rows}), profile)

    assert result.item_count == 4
    assert result.failure is None
    for field_name in (
        "string_value",
        "int_value",
        "float_value",
        "bool_value",
        "url_value",
        "date_value",
        "regex_value",
    ):
        assert result.field_coverage[field_name] == pytest.approx(0.5)


def test_pattern_validation_uses_regex_search() -> None:
    profile = _profile(
        tiers=(_tier(1, "rows"),),
        fields=(
            _field("message", "string", pattern=r"foo\d+"),
            _field("code", "regex", pattern=r"code-\d{3}"),
        ),
    )
    rows = [
        {"message": "prefix foo123 suffix", "code": "prefix code-456 suffix"},
        {"message": "FOO123", "code": "code-x"},
        {"message": "foo", "code": "code-1"},
    ]

    result = extract_json(_encode({"rows": rows}), profile)

    assert result.item_count == 3
    assert result.failure is None
    assert result.field_coverage["message"] == pytest.approx(1 / 3)
    assert result.field_coverage["code"] == pytest.approx(1 / 3)


@pytest.mark.parametrize(
    "bounds",
    [
        {"min_items": 100, "warn_low_items": 100, "max_items": 300},
        {"min_items": 5, "warn_low_items": 100, "max_items": 300},
        {"min_items": 1, "warn_low_items": 1, "max_items": 5},
    ],
)
def test_extraction_does_not_enforce_cardinality_bounds(
    repo_profiles: dict[str, SourceProfile],
    bounds: dict[str, int],
) -> None:
    profile = _with(repo_profiles["fedreg_documents"], **bounds)

    result = extract_json(_payload("fedreg_documents_healthy.json"), profile)

    assert result.matched_tier == 1
    assert result.item_count == 20
    assert result.failure is None
    assert result.field_coverage["document_number"] == pytest.approx(1.0)


def test_extract_json_rejects_non_json_profiles(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    with pytest.raises(ValueError, match="kind='json'"):
        extract_json(b"{}", repo_profiles["datagov_datasets"])


DATAGOV_FIELDS = ("title", "dataset_url", "organization", "notes")


def _card_fields() -> tuple[FieldSpec, ...]:
    return (
        _html_field("title", "h2.heading a", required=True),
        _html_field("dataset_url", "h2.heading a", attr="href", required=True),
        _html_field("organization", "span.org"),
        _html_field("notes", "p.notes"),
    )


def test_datagov_healthy_extracts_tier_one_with_full_coverage(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    result = extract_html(_payload("datagov_datasets_healthy.html"), profile)

    assert isinstance(result, ExtractionResult)
    assert result.matched_tier == 1
    assert result.item_count == 20
    assert result.failure is None
    assert result.error_message is None
    for field_name in DATAGOV_FIELDS:
        assert result.field_coverage[field_name] == pytest.approx(1.0)
    assert result.skeleton_hash is not None
    assert result.skeleton_paths


def test_datagov_healthy_container_token_is_normalized(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(
        _payload("datagov_datasets_healthy.html"),
        repo_profiles["datagov_datasets"],
    )

    assert (
        "container:li.margin-0.organization-datasets__item.usa-collection__item"
        in result.skeleton_paths
    )


def test_datagov_healthy_emits_all_field_binding_tokens(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(
        _payload("datagov_datasets_healthy.html"),
        repo_profiles["datagov_datasets"],
    )

    assert {
        "field:title:a.usa-link@text",
        "field:dataset_url:a.usa-link@href",
        "field:organization:a.usa-link@text",
        "field:notes:p.usa-collection__description@text",
    } <= set(result.skeleton_paths)


def test_datagov_changed_adds_badge_and_changes_hash(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    healthy = extract_html(_payload("datagov_datasets_healthy.html"), profile)
    changed = extract_html(_payload("datagov_datasets_changed.html"), profile)

    assert changed.matched_tier == 1
    assert changed.item_count == 20
    assert changed.failure is None
    for field_name in DATAGOV_FIELDS:
        assert changed.field_coverage[field_name] == pytest.approx(1.0)
    assert changed.skeleton_hash is not None
    assert healthy.skeleton_hash is not None
    assert changed.skeleton_hash != healthy.skeleton_hash
    assert any("span.dataset-badge" in path for path in changed.skeleton_paths)
    assert (
        "container:li.margin-0.organization-datasets__item.usa-collection__item"
        in changed.skeleton_paths
    )


def test_volatile_classes_are_ignored_and_do_not_change_skeleton(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    profile = repo_profiles["datagov_datasets"]
    baseline_payload = (FIXTURES / "datagov_datasets_healthy.html").read_text(encoding="utf-8")
    noisy_payload = baseline_payload.replace(
        'class="usa-collection__item organization-datasets__item margin-0"',
        'class="123 usa-collection__item organization-datasets__item margin-0 '
        'css-123abc data-v-99"',
    ).replace(
        'class="usa-link"',
        'class="usa-link sc-volatile jsx-abc css-123abc data-v-99 456"',
    )

    baseline = extract_html(baseline_payload, profile)
    noisy = extract_html(noisy_payload, profile)

    assert noisy.skeleton_paths == baseline.skeleton_paths
    assert noisy.skeleton_hash == baseline.skeleton_hash
    assert all(
        "css-123abc" not in path and "data-v-99" not in path for path in noisy.skeleton_paths
    )


def test_datagov_degraded_tier2_matches_fallback_containers(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(
        _payload("datagov_datasets_degraded_tier2.html"),
        repo_profiles["datagov_datasets"],
    )

    assert result.matched_tier == 2
    assert result.item_count == 20
    assert result.failure is None
    for field_name in DATAGOV_FIELDS:
        assert result.field_coverage[field_name] == pytest.approx(1.0)
    assert result.skeleton_hash is not None
    assert result.skeleton_paths


def test_datagov_broken_returns_no_tier_match(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(
        _payload("datagov_datasets_broken.html"),
        repo_profiles["datagov_datasets"],
    )

    assert result.matched_tier is None
    assert result.item_count == 0
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.failure == "no_tier_match"
    assert result.error_message is not None


def test_html_skeleton_is_invariant_to_item_count() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=_card_fields(),
    )

    single = extract_html(_html_page(_card()), profile)
    multiple = extract_html(_html_page(*(_card() for _ in range(5))), profile)

    assert single.item_count == 1
    assert multiple.item_count == 5
    assert single.skeleton_paths == multiple.skeleton_paths
    assert single.skeleton_hash == multiple.skeleton_hash


def test_html_skeleton_is_invariant_to_value_turnover() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=_card_fields(),
    )
    baseline = extract_html(
        _html_page(
            _card(
                title="Alpha Dataset",
                href="/dataset/alpha",
                organization="Alpha Organization",
                notes="Alpha description.",
                resources=1,
            )
        ),
        profile,
    )
    turned_over = extract_html(
        _html_page(
            _card(
                title="Omega Dataset",
                href="/dataset/omega",
                organization="Omega Organization",
                notes="Omega description.",
                resources=4,
            )
        ),
        profile,
    )

    assert turned_over.skeleton_paths == baseline.skeleton_paths
    assert turned_over.skeleton_hash == baseline.skeleton_hash


def test_html_structural_change_adds_badge_path_and_changes_hash() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=_card_fields(),
    )
    baseline = extract_html(_html_page(_card()), profile)
    changed = extract_html(_html_page(_card(badge=True)), profile)

    assert changed.skeleton_hash != baseline.skeleton_hash
    assert any("span.dataset-badge" in path for path in changed.skeleton_paths)
    assert not any("span.dataset-badge" in path for path in baseline.skeleton_paths)


def test_unreferenced_data_and_analytics_attributes_do_not_affect_skeleton() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=(_html_field("title", "h2.heading a", required=True),),
    )
    plain = (
        '<ul><li class="card"><div class="content"><h2 class="heading">'
        '<a class="link" href="/dataset/one">Title</a></h2></div></li></ul>'
    )
    noisy = (
        '<ul><li class="card" data-analytics="card" data-track="abc" '
        'style="color:red" id="card-one"><div class="content">'
        '<h2 class="heading" data-section="title"><a class="link" href="/dataset/one" '
        'data-analytics="click" data-track="xyz">Title</a></h2></div></li></ul>'
    )

    baseline = extract_html(plain, profile)
    noisy_result = extract_html(noisy, profile)

    assert noisy_result.skeleton_paths == baseline.skeleton_paths
    assert noisy_result.skeleton_hash == baseline.skeleton_hash
    assert all("data-" not in path for path in noisy_result.skeleton_paths)
    assert all("[style]" not in path and "[id]" not in path for path in noisy_result.skeleton_paths)


def test_referenced_data_attribute_is_allowed_in_paths_and_field_token() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=(_html_field("dataset_id", "a.link", attr="data-id", required=True),),
    )
    payload = (
        '<ul><li class="card"><div class="content"><h2 class="heading">'
        '<a class="link" href="/dataset/one" data-id="ds-001">Title</a>'
        "</h2></div></li></ul>"
    )

    result = extract_html(payload, profile)

    assert "div.content > h2.heading > a.link[data-id][href]" in result.skeleton_paths
    assert "field:dataset_id:a.link@data-id" in result.skeleton_paths
    assert result.field_coverage["dataset_id"] == pytest.approx(1.0)
    assert result.failure is None


def test_missing_required_html_field_fails_but_still_hashes_skeleton() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=(
            _html_field("title", "h2.heading a", required=True),
            _html_field("notes", "p.notes"),
        ),
    )
    payload = (
        '<ul><li class="card"><div class="content">'
        '<p class="notes">Still present.</p></div></li></ul>'
    )

    result = extract_html(payload, profile)

    assert result.item_count == 1
    assert result.failure == "schema_validation_failed"
    assert result.field_coverage["title"] == pytest.approx(0.0)
    assert result.field_coverage["notes"] == pytest.approx(1.0)
    assert result.skeleton_hash is not None
    assert result.skeleton_paths
    assert result.error_message is not None
    assert "title" in result.error_message


def test_missing_optional_html_field_yields_zero_coverage_without_failure() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=(
            _html_field("title", "h2.heading a", required=True),
            _html_field("notes", "p.notes"),
        ),
    )

    result = extract_html(_html_page(_card(notes=None)), profile)

    assert result.item_count == 1
    assert result.failure is None
    assert result.error_message is None
    assert result.field_coverage["title"] == pytest.approx(1.0)
    assert result.field_coverage["notes"] == pytest.approx(0.0)
    assert result.skeleton_hash is not None


def test_html_attribute_extraction_handles_missing_and_relative_hrefs() -> None:
    profile = _html_profile(
        tiers=(_tier(1, "li.card"),),
        fields=(_html_field("dataset_url", "h2.heading a", attr="href", required=True),),
    )

    relative = extract_html(_html_page(_card(href="/dataset/relative-one")), profile)
    missing = extract_html(_html_page(_card(href=None)), profile)

    assert relative.field_coverage["dataset_url"] == pytest.approx(1.0)
    assert relative.failure is None
    assert missing.field_coverage["dataset_url"] == pytest.approx(0.0)
    assert missing.failure == "schema_validation_failed"


def test_invalid_utf8_html_returns_parse_error(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(b"\xff\xfe\xfa", repo_profiles["datagov_datasets"])

    assert result.matched_tier is None
    assert result.item_count == 0
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.failure == "parse_error"
    assert result.error_message is not None


def test_empty_html_returns_no_tier_match(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    result = extract_html(b"", repo_profiles["datagov_datasets"])

    assert result.matched_tier is None
    assert result.item_count == 0
    assert result.field_coverage == {}
    assert result.skeleton_hash is None
    assert result.skeleton_paths == ()
    assert result.failure == "no_tier_match"


def test_html_skeleton_depth_cap_includes_six_and_excludes_seven() -> None:
    profile = _html_profile(tiers=(_tier(1, "div.root"),), fields=())
    payload = (
        '<div class="root">'
        + "".join(f'<div class="level{level}">' for level in range(1, 8))
        + "</div>" * 8
    )

    result = extract_html(payload, profile)

    depth_six_path = " > ".join(f"div.level{level}" for level in range(1, 7))
    assert depth_six_path in result.skeleton_paths
    assert not any("level7" in path for path in result.skeleton_paths)


@pytest.mark.parametrize(
    "bounds",
    [
        {"min_items": 100, "warn_low_items": 100, "max_items": 300},
        {"min_items": 5, "warn_low_items": 100, "max_items": 300},
        {"min_items": 1, "warn_low_items": 1, "max_items": 5},
    ],
)
def test_html_extraction_does_not_enforce_cardinality_bounds(
    repo_profiles: dict[str, SourceProfile],
    bounds: dict[str, int],
) -> None:
    profile = _with(repo_profiles["datagov_datasets"], **bounds)

    result = extract_html(_payload("datagov_datasets_healthy.html"), profile)

    assert result.matched_tier == 1
    assert result.item_count == 20
    assert result.failure is None
    assert result.field_coverage["title"] == pytest.approx(1.0)


def test_extract_html_rejects_non_html_profiles(
    repo_profiles: dict[str, SourceProfile],
) -> None:
    with pytest.raises(ValueError, match="kind='html'"):
        extract_html(b"<html></html>", repo_profiles["fedreg_documents"])
