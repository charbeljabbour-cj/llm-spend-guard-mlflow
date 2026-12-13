"""Runtime settings read from environment variables (see ``.env.example``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_DIR = PACKAGE_ROOT / "examples"


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./spend_guard.db"
    policy_path: Path = DEFAULT_CONFIG_DIR / "policy.yaml"
    catalog_path: Path = DEFAULT_CONFIG_DIR / "price_catalog.yaml"
    upstream: str = "mock"
    upstream_base_url: str = ""
    upstream_api_key: str = ""
    mlflow_tracking_uri: str = ""
    mlflow_experiment: str = "llm-spend-guard"
    admin_token: str = ""
    default_max_tokens: int = 1024

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env
        base = cls()

        def get(name: str, default: str) -> str:
            return source.get(f"SPEND_GUARD_{name}", default)

        upstream = get("UPSTREAM", base.upstream).lower()
        if upstream not in ("mock", "http"):
            raise ValueError("SPEND_GUARD_UPSTREAM must be 'mock' or 'http'")
        settings = cls(
            database_url=get("DATABASE_URL", base.database_url),
            policy_path=Path(get("POLICY_PATH", str(base.policy_path))),
            catalog_path=Path(get("CATALOG_PATH", str(base.catalog_path))),
            upstream=upstream,
            upstream_base_url=get("UPSTREAM_BASE_URL", ""),
            upstream_api_key=get("UPSTREAM_API_KEY", ""),
            mlflow_tracking_uri=get("MLFLOW_TRACKING_URI", ""),
            mlflow_experiment=get("MLFLOW_EXPERIMENT", base.mlflow_experiment),
            admin_token=get("ADMIN_TOKEN", ""),
            default_max_tokens=int(get("DEFAULT_MAX_TOKENS", str(base.default_max_tokens))),
        )
        if settings.upstream == "http" and not settings.upstream_base_url:
            raise ValueError("SPEND_GUARD_UPSTREAM_BASE_URL is required when UPSTREAM=http")
        return settings
