from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import catalog_dict
from llm_spend_guard.config import DEFAULT_CONFIG_DIR
from llm_spend_guard.pricing import PriceCatalog, UnknownModelError
from llm_spend_guard.tokens import (
    estimate_embedding_tokens,
    estimate_messages_tokens,
    estimate_text_tokens,
)


def test_effective_dated_prices_switch_on_the_effective_day(catalog: PriceCatalog) -> None:
    before = catalog.cost("big-model", 1_000_000, 1_000_000, datetime(2026, 12, 14, tzinfo=UTC))
    after = catalog.cost("big-model", 1_000_000, 1_000_000, datetime(2026, 12, 15, tzinfo=UTC))
    assert before.total_usd == Decimal(40)
    assert after.total_usd == Decimal(20)
    assert after.price_effective_from.isoformat() == "2026-12-15"
    assert after.catalog_version == "test-1"


def test_alias_resolves_to_canonical_model(catalog: PriceCatalog) -> None:
    cost = catalog.cost("big", 1000, 0, datetime(2026, 6, 1, tzinfo=UTC))
    assert cost.model == "big-model"
    assert cost.input_cost_usd == Decimal("0.01")


def test_unknown_model_rejected_by_default(catalog: PriceCatalog) -> None:
    with pytest.raises(UnknownModelError):
        catalog.cost("mystery-model", 10, 10, datetime(2026, 6, 1, tzinfo=UTC))


def test_model_before_first_effective_date_is_unknown(catalog: PriceCatalog) -> None:
    with pytest.raises(UnknownModelError):
        catalog.cost("big-model", 10, 10, datetime(2025, 12, 31, tzinfo=UTC))


def test_default_price_policy_prices_unknown_models() -> None:
    raw = catalog_dict()
    raw["unknown_model_policy"] = "default_price"
    raw["default_price"] = {"effective_from": "2026-01-01", "input_per_1m": 50, "output_per_1m": 50}
    catalog = PriceCatalog.from_dict(raw)
    cost = catalog.cost("mystery-model", 1000, 1000, datetime(2026, 6, 1, tzinfo=UTC))
    assert cost.priced_as_unknown is True
    assert cost.total_usd == Decimal("0.1")


def test_catalog_validation_rejects_duplicate_alias_and_missing_default() -> None:
    raw = catalog_dict()
    raw["models"][1]["aliases"] = ["big"]
    with pytest.raises(ValidationError):
        PriceCatalog.from_dict(raw)
    raw = catalog_dict()
    raw["unknown_model_policy"] = "default_price"
    with pytest.raises(ValidationError):
        PriceCatalog.from_dict(raw)


def test_bundled_example_catalog_loads_and_is_labeled_illustrative() -> None:
    catalog = PriceCatalog.from_path(DEFAULT_CONFIG_DIR / "price_catalog.yaml")
    assert "illustrative" in catalog.disclaimer.lower()
    assert catalog.knows("example-mini")


def test_json_catalog_is_supported(tmp_path: Path) -> None:
    import json

    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog_dict()), encoding="utf-8")
    assert PriceCatalog.from_path(path).version == "test-1"


def test_token_estimates_are_monotonic_and_include_overhead() -> None:
    assert estimate_text_tokens("") == 0
    short = estimate_text_tokens("hello world")
    long = estimate_text_tokens("hello world " * 50)
    assert 0 < short < long
    one = estimate_messages_tokens([{"role": "user", "content": "hi"}])
    two = estimate_messages_tokens(
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hi"}]
    )
    assert two > one > estimate_text_tokens("hi")
    parts = estimate_messages_tokens(
        [{"role": "user", "content": [{"type": "text", "text": "hello world"}]}]
    )
    assert parts == estimate_messages_tokens([{"role": "user", "content": "hello world"}])
    assert estimate_embedding_tokens(["a b", "c d"]) == 2 * estimate_embedding_tokens("a b")
