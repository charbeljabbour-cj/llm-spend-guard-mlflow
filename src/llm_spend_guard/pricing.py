"""Versioned model price catalog with effective dates.

Prices are expressed in USD per one million tokens. Each model may carry several
price entries; the entry whose ``effective_from`` date is the latest one that is not
after the request date wins. This lets operators publish a price change ahead of time
and keeps historical cost reports reproducible.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

ONE_MILLION = Decimal(1_000_000)


class UnknownModelError(LookupError):
    """Raised when a model is not present in the catalog and the policy rejects it."""

    def __init__(self, model: str) -> None:
        super().__init__(f"model '{model}' is not in the price catalog")
        self.model = model


class UnknownModelPolicy(StrEnum):
    """How the catalog treats models it has never heard of."""

    REJECT = "reject"
    DEFAULT_PRICE = "default_price"


class PriceEntry(BaseModel):
    """A single price point that becomes active on ``effective_from`` (UTC date)."""

    effective_from: date
    input_per_1m: Decimal = Field(ge=0)
    output_per_1m: Decimal = Field(default=Decimal(0), ge=0)


class ModelPrice(BaseModel):
    """Price history and metadata for one model."""

    model: str
    kind: str = "chat"
    aliases: list[str] = Field(default_factory=list)
    prices: list[PriceEntry]

    @field_validator("prices")
    @classmethod
    def _sorted_non_empty(cls, value: list[PriceEntry]) -> list[PriceEntry]:
        if not value:
            raise ValueError("a model needs at least one price entry")
        dates = [entry.effective_from for entry in value]
        if len(set(dates)) != len(dates):
            raise ValueError("duplicate effective_from dates")
        return sorted(value, key=lambda entry: entry.effective_from)

    def price_on(self, on: date) -> PriceEntry | None:
        """Return the entry in force on ``on`` or ``None`` if no entry is active yet."""
        active: PriceEntry | None = None
        for entry in self.prices:
            if entry.effective_from <= on:
                active = entry
        return active


class CatalogDocument(BaseModel):
    """Schema of the on-disk catalog file (YAML or JSON)."""

    catalog_version: str
    currency: str = "USD"
    disclaimer: str = ""
    unknown_model_policy: UnknownModelPolicy = UnknownModelPolicy.REJECT
    default_price: PriceEntry | None = None
    models: list[ModelPrice]

    @model_validator(mode="after")
    def _check_default(self) -> CatalogDocument:
        if self.unknown_model_policy is UnknownModelPolicy.DEFAULT_PRICE and (
            self.default_price is None
        ):
            raise ValueError("default_price is required when unknown_model_policy=default_price")
        names: set[str] = set()
        for model in self.models:
            for name in (model.model, *model.aliases):
                if name in names:
                    raise ValueError(f"model name or alias '{name}' is defined twice")
                names.add(name)
        return self


class CostBreakdown(BaseModel):
    """Result of pricing a token count against a resolved catalog entry."""

    model: str
    input_tokens: int
    output_tokens: int
    input_cost_usd: Decimal
    output_cost_usd: Decimal
    catalog_version: str
    price_effective_from: date
    priced_as_unknown: bool = False

    @property
    def total_usd(self) -> Decimal:
        return self.input_cost_usd + self.output_cost_usd


class PriceCatalog:
    """Lookup and costing facade over a validated :class:`CatalogDocument`."""

    def __init__(self, document: CatalogDocument) -> None:
        self._doc = document
        self._index: dict[str, ModelPrice] = {}
        for model in document.models:
            self._index[model.model] = model
            for alias in model.aliases:
                self._index[alias] = model

    @classmethod
    def from_path(cls, path: str | Path) -> PriceCatalog:
        file_path = Path(path)
        text = file_path.read_text(encoding="utf-8")
        is_json = file_path.suffix.lower() == ".json"
        raw: Any = json.loads(text) if is_json else yaml.safe_load(text)
        return cls(CatalogDocument.model_validate(raw))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PriceCatalog:
        return cls(CatalogDocument.model_validate(raw))

    @property
    def version(self) -> str:
        return self._doc.catalog_version

    @property
    def disclaimer(self) -> str:
        return self._doc.disclaimer

    @property
    def models(self) -> list[ModelPrice]:
        return list(self._doc.models)

    def knows(self, model: str) -> bool:
        return model in self._index

    def canonical_name(self, model: str) -> str:
        entry = self._index.get(model)
        return entry.model if entry else model

    def resolve(self, model: str, at: datetime) -> tuple[PriceEntry, bool]:
        """Return the price entry for ``model`` at ``at`` and whether it is a fallback."""
        entry = self._index.get(model)
        if entry is not None:
            price = entry.price_on(at.date())
            if price is not None:
                return price, False
        if (
            self._doc.unknown_model_policy is UnknownModelPolicy.DEFAULT_PRICE
            and self._doc.default_price is not None
        ):
            return self._doc.default_price, True
        raise UnknownModelError(model)

    def cost(
        self, model: str, input_tokens: int, output_tokens: int, at: datetime
    ) -> CostBreakdown:
        price, fallback = self.resolve(model, at)
        input_cost = (Decimal(input_tokens) * price.input_per_1m) / ONE_MILLION
        output_cost = (Decimal(output_tokens) * price.output_per_1m) / ONE_MILLION
        return CostBreakdown(
            model=self.canonical_name(model),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            input_cost_usd=input_cost,
            output_cost_usd=output_cost,
            catalog_version=self.version,
            price_effective_from=price.effective_from,
            priced_as_unknown=fallback,
        )
