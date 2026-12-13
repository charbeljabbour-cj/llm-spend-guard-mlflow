"""Budget policy model: scopes, periods, thresholds, overrides, and team rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

MAX_OVERRIDE_DURATION = timedelta(days=31)


class ScopeType(StrEnum):
    """Levels of the budget hierarchy, from narrowest to broadest."""

    USER = "user"
    PROJECT = "project"
    TEAM = "team"
    ORG = "org"


class Period(StrEnum):
    """Budget reset cadence. All windows are computed in UTC."""

    DAILY = "daily"
    MONTHLY = "monthly"

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        """Return the ``[start, end)`` window that contains ``now``."""
        current = now.astimezone(UTC)
        if self is Period.DAILY:
            start = current.replace(hour=0, minute=0, second=0, microsecond=0)
            return start, start + timedelta(days=1)
        start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
        return start, end


class RequestContext(BaseModel):
    """Identity attributes used to attribute cost and select budgets."""

    user_id: str = Field(min_length=1)
    team_id: str = Field(min_length=1)
    org_id: str = Field(min_length=1)
    project_id: str | None = None

    def scope_id(self, scope: ScopeType) -> str | None:
        return {
            ScopeType.USER: self.user_id,
            ScopeType.PROJECT: self.project_id,
            ScopeType.TEAM: self.team_id,
            ScopeType.ORG: self.org_id,
        }[scope]


class Budget(BaseModel):
    """A spend limit for one scope over one period."""

    scope: ScopeType
    scope_id: str = Field(min_length=1)
    period: Period
    limit_usd: Decimal = Field(gt=0)
    soft_alert_ratio: Decimal = Field(default=Decimal("0.8"), gt=0, le=1)

    @property
    def key(self) -> str:
        return f"{self.scope.value}:{self.scope_id}:{self.period.value}"

    def applies_to(self, ctx: RequestContext) -> bool:
        return ctx.scope_id(self.scope) == self.scope_id


class BudgetOverride(BaseModel):
    """A temporary, audited increase to one budget.

    Overrides never edit the base limit. They add ``max_amount_usd`` of headroom while
    ``now < expires_at`` and carry the approver and reason for the audit trail.
    """

    override_id: str = Field(min_length=1)
    budget_key: str = Field(min_length=1)
    max_amount_usd: Decimal = Field(gt=0)
    approved_by: str = Field(min_length=1)
    reason: str = Field(min_length=10)
    created_at: datetime
    expires_at: datetime

    @field_validator("created_at", "expires_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("override timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _bounded(self) -> BudgetOverride:
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if self.expires_at - self.created_at > MAX_OVERRIDE_DURATION:
            raise ValueError("overrides may last at most 31 days")
        return self

    def active(self, now: datetime) -> bool:
        return self.created_at <= now < self.expires_at


class FallbackRule(BaseModel):
    """Swap an expensive model for a cheaper one once utilization crosses a ratio."""

    when_utilization_at_least: Decimal = Field(gt=0, le=1)
    from_models: list[str] = Field(min_length=1)
    to_model: str


class TeamPolicy(BaseModel):
    """Per-team model governance."""

    team_id: str
    allowed_models: list[str] | None = None
    fallback: FallbackRule | None = None

    def allows(self, model: str) -> bool:
        return self.allowed_models is None or model in self.allowed_models


class PolicyDocument(BaseModel):
    """Full budget policy file."""

    org_id: str
    budgets: list[Budget] = Field(default_factory=list)
    teams: list[TeamPolicy] = Field(default_factory=list)
    overrides: list[BudgetOverride] = Field(default_factory=list)
    block_status_code: int = Field(default=402)

    @field_validator("block_status_code")
    @classmethod
    def _status(cls, value: int) -> int:
        if value not in (402, 429):
            raise ValueError("block_status_code must be 402 or 429")
        return value

    @model_validator(mode="after")
    def _unique(self) -> PolicyDocument:
        keys = [budget.key for budget in self.budgets]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate budget definitions")
        known = set(keys)
        for override in self.overrides:
            if override.budget_key not in known:
                raise ValueError(f"override targets unknown budget '{override.budget_key}'")
        return self

    @classmethod
    def from_path(cls, path: str | Path) -> PolicyDocument:
        raw: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)

    def team(self, team_id: str) -> TeamPolicy | None:
        for team in self.teams:
            if team.team_id == team_id:
                return team
        return None

    def budgets_for(self, ctx: RequestContext) -> list[Budget]:
        return [budget for budget in self.budgets if budget.applies_to(ctx)]
