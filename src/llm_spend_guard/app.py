"""FastAPI application exposing an OpenAI-compatible, budget-enforcing proxy."""

from __future__ import annotations

import hmac
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from opentelemetry.trace import Span
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from llm_spend_guard.budgets import BudgetOverride, RequestContext
from llm_spend_guard.engine import GuardError, Reservation, SpendGuard
from llm_spend_guard.telemetry import CostRecord, Telemetry
from llm_spend_guard.tokens import (
    estimate_embedding_tokens,
    estimate_messages_tokens,
    estimate_text_tokens,
)
from llm_spend_guard.upstream import JsonDict, Upstream, UpstreamError


@dataclass
class ProxyState:
    guard: SpendGuard
    upstream: Upstream
    telemetry: Telemetry
    admin_token: str = ""
    default_max_tokens: int = 1024


class OverrideRequest(BaseModel):
    override_id: str = Field(min_length=1)
    budget_key: str = Field(min_length=1)
    max_amount_usd: Decimal = Field(gt=0)
    approved_by: str = Field(min_length=1)
    reason: str = Field(min_length=10)
    expires_at: datetime


def _context(
    state: ProxyState, user: str | None, team: str | None, project: str | None
) -> RequestContext:
    if not user or not team:
        raise HTTPException(
            status_code=401,
            detail="X-Spend-User and X-Spend-Team headers are required",
        )
    return RequestContext(
        user_id=user, team_id=team, project_id=project, org_id=state.guard.policy.org_id
    )


def _guard_headers(reservation: Reservation, actual_usd: Decimal | None) -> dict[str, str]:
    headers = {
        "X-Spend-Guard-Model": reservation.model,
        "X-Spend-Guard-Estimated-USD": f"{reservation.estimated.total_usd:.8f}",
    }
    remaining = reservation.min_remaining_usd
    if remaining is not None:
        headers["X-Spend-Guard-Budget-Remaining-USD"] = f"{remaining:.8f}"
    if actual_usd is not None:
        headers["X-Spend-Guard-Cost-USD"] = f"{actual_usd:.8f}"
    if reservation.soft_alerts:
        headers["X-Spend-Guard-Alert"] = ",".join(reservation.soft_alerts)
    if reservation.fallback_applied:
        headers["X-Spend-Guard-Fallback"] = f"{reservation.requested_model}->{reservation.model}"
    return headers


def _max_output_tokens(payload: JsonDict, default: int) -> int:
    for name in ("max_completion_tokens", "max_tokens"):
        value = payload.get(name)
        if isinstance(value, int) and value > 0:
            return value
    # Enforce the cap upstream so the reservation is a true upper bound.
    payload["max_tokens"] = default
    return default


def create_app(state: ProxyState) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await state.upstream.aclose()

    app = FastAPI(title="LLM Spend Guard", version="0.1.0", lifespan=lifespan)
    app.state.proxy = state

    @app.exception_handler(GuardError)
    async def _guard_error(_: Request, exc: GuardError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body())

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "catalog_version": state.guard.catalog.version}

    def _finish(
        span: Span,
        reservation: Reservation,
        ctx: RequestContext,
        endpoint: str,
        usage: JsonDict,
        started: float,
        streamed: bool,
    ) -> CostRecord:
        input_tokens = int(usage.get("prompt_tokens", 0))
        output_tokens = int(usage.get("completion_tokens", 0))
        actual = state.guard.commit(reservation, input_tokens, output_tokens)
        record = CostRecord(
            request_id=reservation.record_id,
            endpoint=endpoint,
            user_id=ctx.user_id,
            team_id=ctx.team_id,
            org_id=ctx.org_id,
            project_id=ctx.project_id,
            requested_model=reservation.requested_model,
            model=reservation.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_usd=reservation.estimated.total_usd,
            actual_usd=actual.total_usd,
            catalog_version=actual.catalog_version,
            started_at=reservation.created_at,
            latency_ms=(time.perf_counter() - started) * 1000,
            streamed=streamed,
            fallback_applied=reservation.fallback_applied,
            soft_alerts=tuple(reservation.soft_alerts),
        )
        state.telemetry.record(span, record)
        return record

    async def _reserve(
        span: Span, ctx: RequestContext, model: str, input_tokens: int, max_out: int, ep: str
    ) -> Reservation:
        try:
            return await run_in_threadpool(
                state.guard.reserve, ctx, model, input_tokens, max_out, ep
            )
        except GuardError as exc:
            Telemetry.mark_blocked(span, exc.code, str(exc))
            raise

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        request: Request,
        x_spend_user: str | None = Header(default=None),
        x_spend_team: str | None = Header(default=None),
        x_spend_project: str | None = Header(default=None),
    ) -> Response:
        ctx = _context(state, x_spend_user, x_spend_team, x_spend_project)
        payload: JsonDict = await request.json()
        model = str(payload.get("model", ""))
        if not model or not isinstance(payload.get("messages"), list):
            raise HTTPException(status_code=422, detail="'model' and 'messages' are required")
        max_out = _max_output_tokens(payload, state.default_max_tokens)
        prompt_tokens = estimate_messages_tokens(payload["messages"])
        started = time.perf_counter()

        if payload.get("stream"):
            return await _stream_chat(ctx, payload, model, prompt_tokens, max_out, started)

        with state.telemetry.request_span("chat.completions", model) as span:
            reservation = await _reserve(
                span, ctx, model, prompt_tokens, max_out, "chat.completions"
            )
            payload["model"] = reservation.model
            try:
                body = await state.upstream.chat(payload)
            except UpstreamError as exc:
                await run_in_threadpool(state.guard.release, reservation)
                return JSONResponse(
                    status_code=502,
                    content={"error": {"type": "upstream", "message": str(exc)}},
                )
            usage = body.get("usage") or {}
            record = await run_in_threadpool(
                _finish, span, reservation, ctx, "chat.completions", usage, started, False
            )
            return JSONResponse(
                content=body, headers=_guard_headers(reservation, record.actual_usd)
            )

    async def _stream_chat(
        ctx: RequestContext,
        payload: JsonDict,
        model: str,
        prompt_tokens: int,
        max_out: int,
        started: float,
    ) -> Response:
        # The response body is produced in a different task than this handler, so the
        # span is started detached (not "current") and ended explicitly.
        span = state.telemetry.start_span("chat.completions.stream", model)
        try:
            reservation = await _reserve(
                span, ctx, model, prompt_tokens, max_out, "chat.completions"
            )
        except GuardError:
            span.end()
            raise
        payload["model"] = reservation.model
        payload["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
        iterator = state.upstream.stream_chat(payload).__aiter__()
        try:
            first = await iterator.__anext__()
        except (UpstreamError, StopAsyncIteration) as exc:
            await run_in_threadpool(state.guard.release, reservation)
            span.end()
            return JSONResponse(
                status_code=502, content={"error": {"type": "upstream", "message": str(exc)}}
            )

        async def body() -> AsyncIterator[bytes]:
            usage: JsonDict | None = None
            completion_text: list[str] = []
            committed = False
            try:
                chunk: JsonDict | None = first
                while chunk is not None:
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices") or []:
                        content = (choice.get("delta") or {}).get("content")
                        if isinstance(content, str):
                            completion_text.append(content)
                    yield f"data: {json.dumps(chunk)}\n\n".encode()
                    try:
                        chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        chunk = None
                if usage is None:
                    # Provider did not report usage: fall back to local estimates.
                    usage = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": estimate_text_tokens("".join(completion_text)),
                    }
                await run_in_threadpool(
                    _finish, span, reservation, ctx, "chat.completions", usage, started, True
                )
                committed = True
                yield b"data: [DONE]\n\n"
            finally:
                if not committed:
                    # Client disconnected or upstream broke mid-stream: bill what was
                    # delivered. Synchronous on purpose, the task may be cancelled.
                    partial = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": estimate_text_tokens("".join(completion_text)),
                    }
                    _finish(span, reservation, ctx, "chat.completions", partial, started, True)
                span.end()

        return StreamingResponse(
            body(), media_type="text/event-stream", headers=_guard_headers(reservation, None)
        )

    @app.post("/v1/embeddings", response_model=None)
    async def embeddings(
        request: Request,
        x_spend_user: str | None = Header(default=None),
        x_spend_team: str | None = Header(default=None),
        x_spend_project: str | None = Header(default=None),
    ) -> Response:
        ctx = _context(state, x_spend_user, x_spend_team, x_spend_project)
        payload: JsonDict = await request.json()
        model = str(payload.get("model", ""))
        inputs: Any = payload.get("input")
        if not model or not isinstance(inputs, str | list):
            raise HTTPException(status_code=422, detail="'model' and 'input' are required")
        tokens = estimate_embedding_tokens(inputs if isinstance(inputs, str) else list(inputs))
        started = time.perf_counter()
        with state.telemetry.request_span("embeddings", model) as span:
            reservation = await _reserve(span, ctx, model, tokens, 0, "embeddings")
            payload["model"] = reservation.model
            try:
                body = await state.upstream.embeddings(payload)
            except UpstreamError as exc:
                await run_in_threadpool(state.guard.release, reservation)
                return JSONResponse(
                    status_code=502,
                    content={"error": {"type": "upstream", "message": str(exc)}},
                )
            usage = dict(body.get("usage") or {})
            usage.setdefault("completion_tokens", 0)
            record = await run_in_threadpool(
                _finish, span, reservation, ctx, "embeddings", usage, started, False
            )
            return JSONResponse(
                content=body, headers=_guard_headers(reservation, record.actual_usd)
            )

    def _require_admin(token: str | None) -> None:
        if (
            not state.admin_token
            or not token
            or not hmac.compare_digest(token.encode(), state.admin_token.encode())
        ):
            raise HTTPException(status_code=401, detail="admin token required")

    @app.post("/admin/overrides", status_code=201)
    async def create_override(
        body: OverrideRequest, x_admin_token: str | None = Header(default=None)
    ) -> dict[str, str]:
        _require_admin(x_admin_token)
        known = {b.key for b in state.guard.policy.budgets}
        if body.budget_key not in known:
            raise HTTPException(status_code=404, detail="unknown budget key")
        now = state.guard.clock()
        try:
            override = BudgetOverride(**body.model_dump(), created_at=now)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        await run_in_threadpool(state.guard.store.add_override, override, now)
        return {"override_id": override.override_id, "expires_at": override.expires_at.isoformat()}

    @app.get("/admin/budgets")
    async def budgets(x_admin_token: str | None = Header(default=None)) -> list[dict[str, str]]:
        _require_admin(x_admin_token)
        now = state.guard.clock()
        out: list[dict[str, str]] = []
        for budget in state.guard.policy.budgets:
            spent = await run_in_threadpool(state.guard.store.spent, budget, now)
            overrides = await run_in_threadpool(state.guard.store.active_overrides, budget.key, now)
            extra = sum((o.max_amount_usd for o in overrides), Decimal(0))
            out.append(
                {
                    "budget_key": budget.key,
                    "limit_usd": str(budget.limit_usd),
                    "override_usd": str(extra),
                    "spent_usd": f"{spent:.6f}",
                    "utilization": f"{spent / budget.limit_usd:.4f}",
                }
            )
        return out

    return app
