"""Parallel requests must never jointly exceed a budget."""

from __future__ import annotations

import asyncio
import threading
from decimal import Decimal

import httpx

from conftest import NOW, headers
from llm_spend_guard.app import ProxyState, create_app
from llm_spend_guard.budgets import RequestContext
from llm_spend_guard.engine import BudgetExceededError, SpendGuard
from llm_spend_guard.telemetry import Telemetry
from llm_spend_guard.upstream import JsonDict, MockUpstream


def test_parallel_threads_cannot_overspend(guard: SpendGuard) -> None:
    ctx = RequestContext(user_id="u1", team_id="research", org_id="org-test")
    barrier = threading.Barrier(40)
    granted: list[str] = []
    blocked: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            # 0.1 USD worst case each against a 1 USD daily user budget.
            reservation = guard.reserve(ctx, "small-model", 0, 50_000)
        except BudgetExceededError:
            with lock:
                blocked.append("x")
            return
        with lock:
            granted.append(reservation.record_id)

    threads = [threading.Thread(target=worker) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(granted) == 10
    assert len(blocked) == 30
    assert guard.store.spent(guard.policy.budgets[2], NOW) == Decimal("1.0")


class GatedUpstream(MockUpstream):
    """Holds every upstream call until the test releases the gate."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.waiting = 0

    async def chat(self, payload: JsonDict) -> JsonDict:
        self.waiting += 1
        await self.gate.wait()
        return await super().chat(payload)


async def test_parallel_http_requests_respect_budget(guard: SpendGuard) -> None:
    upstream = GatedUpstream()
    app = create_app(ProxyState(guard=guard, upstream=upstream, telemetry=Telemetry()))
    payload = {
        "model": "small-model",
        "max_tokens": 49_000,
        "messages": [{"role": "user", "content": "parallel"}],
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://guard") as client:

        async def open_gate_when_all_decided() -> None:
            # No request commits until every reservation decision has been made, so
            # the only thing limiting admissions is the atomic reserve step.
            while upstream.waiting + len(guard.store.audit_log("budget_blocked")) < 25:
                await asyncio.sleep(0.01)
            upstream.gate.set()

        results = await asyncio.gather(
            open_gate_when_all_decided(),
            *[
                client.post("/v1/chat/completions", json=payload, headers=headers())
                for _ in range(25)
            ],
        )
    codes = [r.status_code for r in results[1:]]
    assert codes.count(200) == 10
    assert codes.count(402) == 15
    assert guard.store.spent(guard.policy.budgets[2], NOW) <= Decimal(1)
