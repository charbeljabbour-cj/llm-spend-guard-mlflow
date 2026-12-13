# ADR 0003: OpenTelemetry in core, MLflow as an optional exporter

- Status: Accepted
- Date: 2026-12-13

## Context

Cost attribution has to reach two audiences: platform engineers who already run an
OpenTelemetry pipeline, and ML teams who review LLM traces in MLflow. MLflow is a large
dependency (pandas, SQLAlchemy migrations, a server client) that most proxy deployments
and the core test suite do not need.

## Decision

- The core package depends only on `opentelemetry-api` and `-sdk`. Every request creates
  a span with `gen_ai.*` semantic attributes plus `spend_guard.cost.estimated_usd`,
  `spend_guard.cost.actual_usd`, identity, catalog version, and soft-alert events.
  Blocked requests mark the span as an error with the block code.
- Reconciled requests are also emitted as a `CostRecord` to a list of `CostExporter`
  implementations. Exporter failures are logged and never fail the request.
- `MlflowCostExporter` ships in the package but imports `mlflow` lazily and is enabled
  only when `SPEND_GUARD_MLFLOW_TRACKING_URI` is set and the `mlflow` extra is installed.
  It writes one `LLM` span per request with cost outputs and trace tags for user, team,
  and model.
- Tests cover the exporter twice: against a fake module (always runs) and against a
  real local SQLite tracking store (runs when the extra is installed; CI installs it in
  a separate step).

## Consequences

- `uv sync --extra dev` stays light and fast; the core suite needs no MLflow.
- MLflow logging is asynchronous inside MLflow, so the exporter exposes `flush()` for
  tests and graceful shutdown.
- Other sinks (a warehouse table, a message bus) can be added by implementing a
  one-method protocol.
