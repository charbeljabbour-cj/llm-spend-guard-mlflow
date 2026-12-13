"""Deterministic offline traffic simulation through the real proxy application."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI

from llm_spend_guard.app import ProxyState, create_app
from llm_spend_guard.budgets import PolicyDocument
from llm_spend_guard.config import DEFAULT_CONFIG_DIR
from llm_spend_guard.engine import SpendGuard
from llm_spend_guard.pricing import PriceCatalog
from llm_spend_guard.store import SpendStore
from llm_spend_guard.telemetry import InMemoryCostExporter, Telemetry
from llm_spend_guard.upstream import MockUpstream

DEMO_START = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
CONTEXT_WORDS = (
    "quarterly",
    "churn",
    "signal",
    "cohort",
    "retention",
    "feature",
    "window",
    "label",
)


class SimClock:
    """Manually advanced clock so the demo is reproducible."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@dataclass(frozen=True)
class Persona:
    user: str
    team: str
    project: str | None
    model: str
    requests_per_day: int
    context_words: int
    max_tokens: int
    stream_every: int = 0


PERSONAS = (
    Persona("alice", "data-science", "churn-model", "example-reasoning-v1", 18, 4000, 2000, 4),
    Persona("bob", "data-science", None, "example-reasoning-v1", 40, 3000, 2000),
    Persona("carol", "support-tools", None, "example-mini-v2", 60, 1500, 600, 5),
    Persona("dave", "support-tools", None, "example-large-v2", 2, 200, 200),
)


@dataclass(frozen=True)
class DemoResult:
    db_url: str
    simulated_until: datetime
    status_counts: dict[int, int]
    exported_records: int


def run_demo(db_path: Path, days: int = 12) -> DemoResult:
    """Simulate ``days`` days of traffic and return summary statistics."""
    if db_path.exists():
        db_path.unlink()
    db_url = f"sqlite:///{db_path.as_posix()}"
    clock = SimClock(DEMO_START)
    catalog = PriceCatalog.from_path(DEFAULT_CONFIG_DIR / "price_catalog.yaml")
    policy = PolicyDocument.from_path(DEFAULT_CONFIG_DIR / "policy.yaml")
    store = SpendStore(db_url)
    guard = SpendGuard(catalog, policy, store, clock=clock)
    exporter = InMemoryCostExporter()
    state = ProxyState(
        guard=guard,
        upstream=MockUpstream(reply_words=900),
        telemetry=Telemetry(exporters=[exporter]),
    )
    statuses: Counter[int] = asyncio.run(_drive(create_app(state), clock, days))
    store.dispose()
    return DemoResult(
        db_url=db_url,
        simulated_until=clock.now,
        status_counts=dict(sorted(statuses.items())),
        exported_records=len(exporter.records),
    )


async def _drive(app: FastAPI, clock: SimClock, days: int) -> Counter[int]:
    statuses: Counter[int] = Counter()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://guard") as client:
        for day in range(days):
            clock.now = DEMO_START + timedelta(days=day)
            for persona in PERSONAS:
                for index in range(persona.requests_per_day):
                    clock.advance(timedelta(seconds=37))
                    words = [
                        CONTEXT_WORDS[(day + index + n) % len(CONTEXT_WORDS)]
                        for n in range(persona.context_words)
                    ]
                    headers = {"X-Spend-User": persona.user, "X-Spend-Team": persona.team}
                    if persona.project:
                        headers["X-Spend-Project"] = persona.project
                    stream = bool(persona.stream_every) and index % persona.stream_every == 0
                    response = await client.post(
                        "/v1/chat/completions",
                        headers=headers,
                        json={
                            "model": persona.model,
                            "max_tokens": persona.max_tokens,
                            "stream": stream,
                            "messages": [
                                {"role": "system", "content": "Summarize the evidence."},
                                {"role": "user", "content": " ".join(words)},
                            ],
                        },
                    )
                    statuses[response.status_code] += 1
            embed = await client.post(
                "/v1/embeddings",
                headers={"X-Spend-User": "carol", "X-Spend-Team": "support-tools"},
                json={"model": "example-embed-v1", "input": ["ticket one", "ticket two"]},
            )
            statuses[embed.status_code] += 1
    return statuses
