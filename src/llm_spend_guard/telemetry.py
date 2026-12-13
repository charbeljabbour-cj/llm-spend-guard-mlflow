"""Cost records, OpenTelemetry span attributes, and pluggable cost exporters."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode, Tracer, TracerProvider

logger = logging.getLogger(__name__)

TRACER_NAME = "llm_spend_guard"


@dataclass(frozen=True)
class CostRecord:
    """Everything known about one reconciled request, ready for export."""

    request_id: str
    endpoint: str
    user_id: str
    team_id: str
    org_id: str
    project_id: str | None
    requested_model: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_usd: Decimal
    actual_usd: Decimal
    catalog_version: str
    started_at: datetime
    latency_ms: float
    streamed: bool
    fallback_applied: bool
    soft_alerts: Sequence[str] = field(default_factory=tuple)

    def span_attributes(self) -> dict[str, str | int | float | bool]:
        attrs: dict[str, str | int | float | bool] = {
            "gen_ai.request.model": self.requested_model,
            "gen_ai.response.model": self.model,
            "gen_ai.usage.input_tokens": self.input_tokens,
            "gen_ai.usage.output_tokens": self.output_tokens,
            "spend_guard.cost.estimated_usd": float(self.estimated_usd),
            "spend_guard.cost.actual_usd": float(self.actual_usd),
            "spend_guard.catalog_version": self.catalog_version,
            "spend_guard.user_id": self.user_id,
            "spend_guard.team_id": self.team_id,
            "spend_guard.org_id": self.org_id,
            "spend_guard.streamed": self.streamed,
            "spend_guard.fallback_applied": self.fallback_applied,
            "spend_guard.soft_alert_count": len(self.soft_alerts),
        }
        if self.project_id:
            attrs["spend_guard.project_id"] = self.project_id
        return attrs


class CostExporter(Protocol):
    """Sink for reconciled cost records (MLflow, a data lake, a message bus, ...)."""

    def export(self, record: CostRecord) -> None: ...


class InMemoryCostExporter:
    """Keeps records in a list; useful for tests and the offline demo."""

    def __init__(self) -> None:
        self.records: list[CostRecord] = []

    def export(self, record: CostRecord) -> None:
        self.records.append(record)


class Telemetry:
    """Thin wrapper that owns the tracer and fans records out to exporters."""

    def __init__(
        self,
        tracer_provider: TracerProvider | None = None,
        exporters: Sequence[CostExporter] = (),
    ) -> None:
        provider = tracer_provider or trace.get_tracer_provider()
        self.tracer: Tracer = provider.get_tracer(TRACER_NAME)
        self.exporters = list(exporters)

    @contextmanager
    def request_span(self, endpoint: str, model: str) -> Iterator[Span]:
        with self.tracer.start_as_current_span(
            f"spend_guard.{endpoint}",
            attributes={"gen_ai.operation.name": endpoint, "gen_ai.request.model": model},
        ) as span:
            yield span

    def start_span(self, endpoint: str, model: str) -> Span:
        return self.tracer.start_span(
            f"spend_guard.{endpoint}",
            attributes={"gen_ai.operation.name": endpoint, "gen_ai.request.model": model},
        )

    def record(self, span: Span, record: CostRecord) -> None:
        span.set_attributes(record.span_attributes())
        for alert in record.soft_alerts:
            span.add_event("spend_guard.soft_alert", {"budget_key": alert})
        for exporter in self.exporters:
            try:
                exporter.export(record)
            except Exception:  # exporters must never break the request path
                logger.exception("cost exporter %s failed", type(exporter).__name__)

    @staticmethod
    def mark_blocked(span: Span, code: str, message: str) -> None:
        span.set_attribute("spend_guard.blocked", True)
        span.set_attribute("spend_guard.block_code", code)
        span.set_status(Status(StatusCode.ERROR, message))
