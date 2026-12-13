"""Optional MLflow 3.x exporter.

Install with ``uv sync --extra mlflow``. Each reconciled request becomes an MLflow
trace with an ``LLM`` span whose attributes carry token counts and cost, plus trace
tags for user, team, and model so the MLflow UI can filter and aggregate spend.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any

from llm_spend_guard.telemetry import CostRecord


class MlflowUnavailableError(RuntimeError):
    """Raised when the exporter is configured but the mlflow extra is not installed."""


def _load_mlflow() -> ModuleType:
    try:
        return importlib.import_module("mlflow")
    except ImportError as exc:  # pragma: no cover - depends on installed extras
        raise MlflowUnavailableError(
            "mlflow is not installed; run `uv sync --extra mlflow`"
        ) from exc


class MlflowCostExporter:
    """Writes one MLflow trace per reconciled request."""

    def __init__(
        self,
        tracking_uri: str,
        experiment_name: str = "llm-spend-guard",
        mlflow_module: Any | None = None,
    ) -> None:
        self._mlflow: Any = mlflow_module if mlflow_module is not None else _load_mlflow()
        self._mlflow.set_tracking_uri(tracking_uri)
        self._mlflow.set_experiment(experiment_name)
        self.last_trace_id: str | None = None

    def export(self, record: CostRecord) -> None:
        mlflow = self._mlflow
        with mlflow.start_span(name=f"spend_guard.{record.endpoint}", span_type="LLM") as span:
            span.set_inputs(
                {
                    "requested_model": record.requested_model,
                    "input_tokens": record.input_tokens,
                }
            )
            span.set_outputs(
                {
                    "model": record.model,
                    "output_tokens": record.output_tokens,
                    "cost_usd": float(record.actual_usd),
                }
            )
            span.set_attributes(dict(record.span_attributes()))
            mlflow.update_current_trace(
                tags={
                    "spend_guard.user_id": record.user_id,
                    "spend_guard.team_id": record.team_id,
                    "spend_guard.model": record.model,
                    "spend_guard.cost_usd": f"{record.actual_usd:.8f}",
                    "spend_guard.request_id": record.request_id,
                }
            )
        self.last_trace_id = mlflow.get_last_active_trace_id()

    def flush(self) -> None:
        """Block until asynchronously logged traces are persisted (tests, shutdown)."""
        flush = getattr(self._mlflow, "flush_trace_async_logging", None)
        if callable(flush):
            flush()
