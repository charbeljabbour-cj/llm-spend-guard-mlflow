"""Wire settings into a ready-to-serve proxy state."""

from __future__ import annotations

from fastapi import FastAPI

from llm_spend_guard.app import ProxyState, create_app
from llm_spend_guard.budgets import PolicyDocument
from llm_spend_guard.config import Settings
from llm_spend_guard.engine import Clock, SpendGuard, utc_now
from llm_spend_guard.pricing import PriceCatalog
from llm_spend_guard.store import SpendStore
from llm_spend_guard.telemetry import CostExporter, Telemetry
from llm_spend_guard.upstream import HttpUpstream, MockUpstream, Upstream


def build_state(settings: Settings, clock: Clock = utc_now) -> ProxyState:
    catalog = PriceCatalog.from_path(settings.catalog_path)
    policy = PolicyDocument.from_path(settings.policy_path)
    store = SpendStore(settings.database_url)
    guard = SpendGuard(catalog, policy, store, clock=clock)

    upstream: Upstream
    if settings.upstream == "http":
        upstream = HttpUpstream(settings.upstream_base_url, settings.upstream_api_key)
    else:
        upstream = MockUpstream()

    exporters: list[CostExporter] = []
    if settings.mlflow_tracking_uri:
        from llm_spend_guard.mlflow_exporter import MlflowCostExporter

        exporters.append(
            MlflowCostExporter(settings.mlflow_tracking_uri, settings.mlflow_experiment)
        )

    return ProxyState(
        guard=guard,
        upstream=upstream,
        telemetry=Telemetry(exporters=exporters),
        admin_token=settings.admin_token,
        default_max_tokens=settings.default_max_tokens,
    )


def app_from_env() -> FastAPI:
    """ASGI factory for ``uvicorn --factory llm_spend_guard.factory:app_from_env``."""
    return create_app(build_state(Settings.from_env()))
