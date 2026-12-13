from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from conftest import headers
from llm_spend_guard.app import ProxyState, create_app
from llm_spend_guard.engine import SpendGuard
from llm_spend_guard.mlflow_exporter import MlflowCostExporter
from llm_spend_guard.telemetry import CostRecord, Telemetry
from llm_spend_guard.upstream import MockUpstream

RECORD = CostRecord(
    request_id="req-1",
    endpoint="chat.completions",
    user_id="u1",
    team_id="research",
    org_id="org-test",
    project_id="p1",
    requested_model="big-model",
    model="big-model",
    input_tokens=120,
    output_tokens=40,
    estimated_usd=Decimal("0.01"),
    actual_usd=Decimal("0.0024"),
    catalog_version="test-1",
    started_at=datetime(2026, 12, 10, tzinfo=UTC),
    latency_ms=12.5,
    streamed=False,
    fallback_applied=False,
)


async def test_otel_spans_carry_cost_attributes(guard: SpendGuard) -> None:
    span_exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    state = ProxyState(
        guard=guard, upstream=MockUpstream(), telemetry=Telemetry(tracer_provider=provider)
    )
    transport = httpx.ASGITransport(app=create_app(state))
    async with httpx.AsyncClient(transport=transport, base_url="http://guard") as client:
        ok = await client.post(
            "/v1/chat/completions",
            json={"model": "big-model", "messages": [{"role": "user", "content": "hi"}]},
            headers=headers(project="p1"),
        )
        blocked = await client.post(
            "/v1/chat/completions",
            json={"model": "big-model", "messages": [{"role": "user", "content": "hi"}]},
            headers=headers(user="u5", team="ops"),
        )
    assert ok.status_code == 200 and blocked.status_code == 403
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 2
    attrs = dict(spans[0].attributes or {})
    assert attrs["gen_ai.response.model"] == "big-model"
    assert float(str(attrs["spend_guard.cost.actual_usd"])) > 0
    assert attrs["spend_guard.project_id"] == "p1"
    blocked_attrs = dict(spans[1].attributes or {})
    assert blocked_attrs["spend_guard.block_code"] == "model_not_allowed"


class _FakeSpan:
    def __init__(self) -> None:
        self.inputs: dict[str, Any] = {}
        self.outputs: dict[str, Any] = {}
        self.attributes: dict[str, Any] = {}

    def set_inputs(self, value: dict[str, Any]) -> None:
        self.inputs = value

    def set_outputs(self, value: dict[str, Any]) -> None:
        self.outputs = value

    def set_attributes(self, value: dict[str, Any]) -> None:
        self.attributes.update(value)


class _FakeMlflow:
    def __init__(self) -> None:
        self.tracking_uri = ""
        self.experiment = ""
        self.spans: list[tuple[str, str, _FakeSpan]] = []
        self.tags: list[dict[str, str]] = []

    def set_tracking_uri(self, uri: str) -> None:
        self.tracking_uri = uri

    def set_experiment(self, name: str) -> None:
        self.experiment = name

    @contextmanager
    def start_span(self, name: str, span_type: str) -> Iterator[_FakeSpan]:
        span = _FakeSpan()
        self.spans.append((name, span_type, span))
        yield span

    def update_current_trace(self, tags: dict[str, str]) -> None:
        self.tags.append(tags)

    def get_last_active_trace_id(self) -> str:
        return "trace-1"


def test_mlflow_exporter_with_mocked_module() -> None:
    fake = _FakeMlflow()
    exporter = MlflowCostExporter("http://mlflow.example.com", "spend", mlflow_module=fake)
    exporter.export(RECORD)
    assert fake.tracking_uri == "http://mlflow.example.com" and fake.experiment == "spend"
    name, span_type, span = fake.spans[0]
    assert (name, span_type) == ("spend_guard.chat.completions", "LLM")
    assert span.outputs["cost_usd"] == pytest.approx(0.0024)
    assert span.attributes["gen_ai.usage.input_tokens"] == 120
    assert fake.tags[0]["spend_guard.team_id"] == "research"
    assert exporter.last_trace_id == "trace-1"


def test_mlflow_exporter_against_local_tracking_store(tmp_path: Path) -> None:
    mlflow = pytest.importorskip("mlflow")
    uri = f"sqlite:///{(tmp_path / 'mlflow.db').as_posix()}"
    exporter = MlflowCostExporter(uri, "spend-guard-test")
    exporter.export(RECORD)
    exporter.flush()
    assert exporter.last_trace_id is not None
    trace = mlflow.get_trace(exporter.last_trace_id)
    assert trace is not None
    assert trace.info.tags["spend_guard.user_id"] == "u1"
    span = trace.data.spans[0]
    assert span.attributes["spend_guard.cost.actual_usd"] == pytest.approx(0.0024)
