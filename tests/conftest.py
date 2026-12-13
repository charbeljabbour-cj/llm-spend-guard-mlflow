from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from llm_spend_guard.app import ProxyState, create_app
from llm_spend_guard.budgets import PolicyDocument
from llm_spend_guard.engine import SpendGuard
from llm_spend_guard.pricing import PriceCatalog
from llm_spend_guard.store import SpendStore
from llm_spend_guard.telemetry import InMemoryCostExporter, Telemetry
from llm_spend_guard.upstream import MockUpstream

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def catalog_dict() -> dict[str, Any]:
    return {
        "catalog_version": "test-1",
        "disclaimer": "Illustrative test prices.",
        "models": [
            {
                "model": "big-model",
                "aliases": ["big"],
                "prices": [
                    {"effective_from": "2026-01-01", "input_per_1m": 10, "output_per_1m": 30},
                    {"effective_from": "2026-12-15", "input_per_1m": 5, "output_per_1m": 15},
                ],
            },
            {
                "model": "small-model",
                "prices": [{"effective_from": "2026-01-01", "input_per_1m": 1, "output_per_1m": 2}],
            },
            {
                "model": "embed-model",
                "kind": "embedding",
                "prices": [{"effective_from": "2026-01-01", "input_per_1m": 0.1}],
            },
        ],
    }


def policy_dict() -> dict[str, Any]:
    return {
        "org_id": "org-test",
        "budgets": [
            {"scope": "org", "scope_id": "org-test", "period": "monthly", "limit_usd": 1000},
            {"scope": "team", "scope_id": "research", "period": "monthly", "limit_usd": 100},
            {
                "scope": "user",
                "scope_id": "u1",
                "period": "daily",
                "limit_usd": 1,
                "soft_alert_ratio": 0.5,
            },
            {"scope": "project", "scope_id": "p1", "period": "daily", "limit_usd": 2},
        ],
        "teams": [
            {
                "team_id": "research",
                "allowed_models": ["big-model", "small-model", "embed-model"],
                "fallback": {
                    "when_utilization_at_least": 0.9,
                    "from_models": ["big-model"],
                    "to_model": "small-model",
                },
            },
            {"team_id": "ops", "allowed_models": ["small-model"]},
        ],
    }


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def catalog() -> PriceCatalog:
    return PriceCatalog.from_dict(catalog_dict())


@pytest.fixture
def policy() -> PolicyDocument:
    return PolicyDocument.model_validate(policy_dict())


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SpendStore]:
    s = SpendStore(f"sqlite:///{(tmp_path / 'ledger.db').as_posix()}")
    yield s
    s.dispose()


@pytest.fixture
def guard(
    catalog: PriceCatalog, policy: PolicyDocument, store: SpendStore, clock: FixedClock
) -> SpendGuard:
    return SpendGuard(catalog, policy, store, clock=clock)


@pytest.fixture
def exporter() -> InMemoryCostExporter:
    return InMemoryCostExporter()


@pytest.fixture
def upstream() -> MockUpstream:
    return MockUpstream()


@pytest.fixture
def state(guard: SpendGuard, upstream: MockUpstream, exporter: InMemoryCostExporter) -> ProxyState:
    return ProxyState(
        guard=guard,
        upstream=upstream,
        telemetry=Telemetry(exporters=[exporter]),
        admin_token="test-admin-token",
        default_max_tokens=256,
    )


@pytest.fixture
async def client(state: ProxyState) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(state))
    async with httpx.AsyncClient(transport=transport, base_url="http://guard") as c:
        yield c


def headers(user: str = "u1", team: str = "research", project: str | None = None) -> dict[str, str]:
    out = {"X-Spend-User": user, "X-Spend-Team": team}
    if project:
        out["X-Spend-Project"] = project
    return out
