"""Pydantic v2 models for the configuration contract plane."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FIELD_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class _ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class Settings(_ContractModel):
    """Global probe settings shared by every source profile."""

    user_agent: str
    timeout_seconds: float = Field(default=15.0, gt=0)
    min_interval_seconds: float = Field(default=1.0, ge=0)
    max_response_bytes: int = Field(default=5_242_880, ge=1024, le=10_485_760)
    allowed_hosts: tuple[str, ...]


class TierSpec(_ContractModel):
    """A single ordered extraction tier for a source."""

    tier: int
    selector: str
    description: str


class FieldSpec(_ContractModel):
    """A single field extracted from every item in a source."""

    name: str
    selector: str
    attr: str | None = None
    field_type: Literal["string", "int", "float", "bool", "url", "iso_date", "regex"]
    pattern: str | None = None
    required: bool

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if _FIELD_NAME_PATTERN.fullmatch(value) is None:
            raise ValueError("field name must match ^[a-zA-Z_][a-zA-Z0-9_]*$")
        return value

    @model_validator(mode="after")
    def _validate_pattern(self) -> Self:
        if self.field_type == "regex" and not self.pattern:
            raise ValueError(f"field {self.name!r} requires a pattern when field_type is 'regex'")
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"field {self.name!r} has an invalid pattern: {exc}") from exc
        return self


class SourceProfile(_ContractModel):
    """A declared upstream source and its extraction contract."""

    name: str
    url: str
    kind: Literal["html", "json"]
    enabled: bool = True
    items_mode: Literal["objects", "columnar"] = "objects"
    min_items: int
    warn_low_items: int
    max_items: int
    headers: dict[str, str] = Field(default_factory=dict)
    tiers: tuple[TierSpec, ...]
    fields: tuple[FieldSpec, ...]

    @model_validator(mode="after")
    def _validate_contract(self) -> Self:
        tier_numbers = [tier.tier for tier in self.tiers]
        expected_tiers = list(range(1, len(tier_numbers) + 1))
        if tier_numbers != expected_tiers:
            raise ValueError(
                f"tiers must be contiguous from 1 with no duplicates or gaps; got {tier_numbers!r}"
            )
        if self.min_items < 1:
            raise ValueError("min_items must be >= 1")
        if self.warn_low_items < self.min_items:
            raise ValueError("warn_low_items must be >= min_items")
        if self.max_items < self.warn_low_items:
            raise ValueError("max_items must be >= warn_low_items")

        field_names = [field.name for field in self.fields]
        if len(set(field_names)) != len(field_names):
            raise ValueError("field names must be unique per source")

        if self.kind == "json":
            invalid_attrs = [
                field.name for field in self.fields if field.attr not in (None, "value")
            ]
            if invalid_attrs:
                raise ValueError(
                    "JSON fields may only use attr = None or 'value'; "
                    f"invalid field(s): {', '.join(invalid_attrs)}"
                )
        return self

    @property
    def config_hash(self) -> str:
        """SHA-256 digest of the canonical contract fields for this source."""
        payload: dict[str, object] = {
            "url": self.url,
            "kind": self.kind,
            "items_mode": self.items_mode,
            "min_items": self.min_items,
            "warn_low_items": self.warn_low_items,
            "max_items": self.max_items,
            "tiers": [tier.model_dump() for tier in self.tiers],
            "fields": [field.model_dump() for field in self.fields],
        }
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CanaryConfig(_ContractModel):
    """The fully validated contents of ``sources.toml``."""

    settings: Settings
    sources: dict[str, SourceProfile]


__all__ = [
    "CanaryConfig",
    "FieldSpec",
    "Settings",
    "SourceProfile",
    "TierSpec",
]
