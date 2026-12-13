from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import httpx

from conftest import NOW, headers
from llm_spend_guard.engine import SpendGuard
from llm_spend_guard.store import RecordStatus
from llm_spend_guard.telemetry import InMemoryCostExporter
from llm_spend_guard.upstream import MockUpstream

CHAT = {"model": "big-model", "messages": [{"role": "user", "content": "Summarize the ledger."}]}


async def test_chat_completion_returns_cost_headers_and_exports(
    client: httpx.AsyncClient, exporter: InMemoryCostExporter, guard: SpendGuard
) -> None:
    response = await client.post("/v1/chat/completions", json=CHAT, headers=headers())
    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"]["content"]
    assert response.headers["X-Spend-Guard-Model"] == "big-model"
    actual = Decimal(response.headers["X-Spend-Guard-Cost-USD"])
    estimated = Decimal(response.headers["X-Spend-Guard-Estimated-USD"])
    assert Decimal(0) < actual < estimated  # default max_tokens cap makes estimate an upper bound
    record = exporter.records[0]
    assert record.input_tokens == body["usage"]["prompt_tokens"]
    assert record.team_id == "research" and not record.streamed
    rows = guard.store.usage()
    assert rows[0].status is RecordStatus.COMMITTED


async def test_streaming_reconciles_from_final_usage_chunk(
    client: httpx.AsyncClient, exporter: InMemoryCostExporter, guard: SpendGuard
) -> None:
    payload = {**CHAT, "stream": True}
    chunks: list[dict[str, object]] = []
    async with client.stream(
        "POST", "/v1/chat/completions", json=payload, headers=headers()
    ) as response:
        assert response.status_code == 200
        assert "X-Spend-Guard-Estimated-USD" in response.headers
        done = False
        async for line in response.aiter_lines():
            if line == "data: [DONE]":
                done = True
            elif line.startswith("data: "):
                chunks.append(json.loads(line[6:]))
    assert done
    usage_chunks = [c for c in chunks if c.get("usage")]
    assert len(usage_chunks) == 1  # proxy forced include_usage upstream
    record = exporter.records[0]
    assert record.streamed
    usage = usage_chunks[0]["usage"]
    assert isinstance(usage, dict)
    assert record.output_tokens == usage["completion_tokens"]
    assert guard.store.usage()[0].status is RecordStatus.COMMITTED


async def test_embeddings_are_priced_on_input_tokens(
    client: httpx.AsyncClient, exporter: InMemoryCostExporter
) -> None:
    response = await client.post(
        "/v1/embeddings",
        json={"model": "embed-model", "input": ["alpha beta", "gamma"]},
        headers=headers(),
    )
    assert response.status_code == 200
    assert len(response.json()["data"]) == 2
    assert exporter.records[0].output_tokens == 0
    assert exporter.records[0].endpoint == "embeddings"


async def test_budget_block_returns_structured_402(client: httpx.AsyncClient) -> None:
    payload = {**CHAT, "model": "small-model", "max_tokens": 600_000}  # 1.2 USD worst case
    response = await client.post("/v1/chat/completions", json=payload, headers=headers())
    assert response.status_code == 402
    error = response.json()["error"]
    assert error["code"] == "budget_exceeded"
    assert error["budget"]["key"] == "user:u1:daily"


async def test_model_allow_list_returns_403(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/v1/chat/completions", json=CHAT, headers=headers(user="u5", team="ops")
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


async def test_missing_identity_headers_rejected(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 401


async def test_upstream_failure_releases_reservation(
    client: httpx.AsyncClient, upstream: MockUpstream, guard: SpendGuard
) -> None:
    upstream.fail_with = 503
    response = await client.post("/v1/chat/completions", json=CHAT, headers=headers())
    assert response.status_code == 502
    assert guard.store.usage()[0].status is RecordStatus.RELEASED
    assert guard.store.spent(guard.policy.budgets[2], NOW) == Decimal(0)


async def test_admin_override_endpoint_requires_token_and_is_audited(
    client: httpx.AsyncClient, guard: SpendGuard
) -> None:
    body = {
        "override_id": "ovr-api",
        "budget_key": "user:u1:daily",
        "max_amount_usd": "3",
        "approved_by": "budget-owner",
        "reason": "Incident response analysis",
        "expires_at": (NOW + timedelta(hours=4)).isoformat(),
    }
    denied = await client.post("/admin/overrides", json=body)
    assert denied.status_code == 401
    created = await client.post(
        "/admin/overrides", json=body, headers={"X-Admin-Token": "test-admin-token"}
    )
    assert created.status_code == 201
    too_long = {
        **body,
        "override_id": "ovr-2",
        "expires_at": (NOW + timedelta(days=60)).isoformat(),
    }
    rejected = await client.post(
        "/admin/overrides", json=too_long, headers={"X-Admin-Token": "test-admin-token"}
    )
    assert rejected.status_code == 422

    payload = {**CHAT, "model": "small-model", "max_tokens": 600_000}
    response = await client.post("/v1/chat/completions", json=payload, headers=headers())
    assert response.status_code == 200
    assert [e.event_type for e in guard.store.audit_log()][-1] in {
        "override_consumed",
        "soft_alert",
    }
    assert guard.store.audit_log("override_consumed")[0].detail["override_ids"] == ["ovr-api"]

    status = await client.get("/admin/budgets", headers={"X-Admin-Token": "test-admin-token"})
    user_budget = next(b for b in status.json() if b["budget_key"] == "user:u1:daily")
    assert user_budget["override_usd"] == "3"
