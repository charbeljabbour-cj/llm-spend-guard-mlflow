"""Spend reports: aggregation by dimension, top spenders, and burn-rate forecasts."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from llm_spend_guard.budgets import PolicyDocument
from llm_spend_guard.store import RecordStatus, SpendStore, UsageRow

SECONDS_PER_DAY = Decimal(86_400)


class Dimension(StrEnum):
    USER = "user"
    TEAM = "team"
    PROJECT = "project"
    MODEL = "model"


@dataclass(frozen=True)
class SpendLine:
    key: str
    requests: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


def _key(row: UsageRow, dimension: Dimension) -> str:
    if dimension is Dimension.USER:
        return row.user_id
    if dimension is Dimension.TEAM:
        return row.team_id
    if dimension is Dimension.PROJECT:
        return row.project_id or "(none)"
    return row.model


def spend_by(rows: Iterable[UsageRow], dimension: Dimension) -> list[SpendLine]:
    """Aggregate committed spend by ``dimension``, most expensive first."""
    acc: dict[str, SpendLine] = {}
    for row in rows:
        if row.status is not RecordStatus.COMMITTED or row.actual_usd is None:
            continue
        key = _key(row, dimension)
        prev = acc.get(key, SpendLine(key, 0, 0, 0, Decimal(0)))
        acc[key] = SpendLine(
            key=key,
            requests=prev.requests + 1,
            input_tokens=prev.input_tokens + (row.input_tokens or 0),
            output_tokens=prev.output_tokens + (row.output_tokens or 0),
            cost_usd=prev.cost_usd + row.actual_usd,
        )
    return sorted(acc.values(), key=lambda line: (-line.cost_usd, line.key))


def top_spenders(
    rows: Iterable[UsageRow], dimension: Dimension = Dimension.USER, limit: int = 5
) -> list[SpendLine]:
    return spend_by(rows, dimension)[:limit]


class ForecastStatus(StrEnum):
    OK = "ok"
    AT_RISK = "at_risk"
    EXHAUSTED = "exhausted"
    IDLE = "idle"


@dataclass(frozen=True)
class BudgetForecast:
    budget_key: str
    limit_usd: Decimal
    effective_limit_usd: Decimal
    spent_usd: Decimal
    burn_rate_usd_per_day: Decimal
    projected_period_usd: Decimal
    period_end: datetime
    exhaustion_at: datetime | None
    status: ForecastStatus


def forecast(store: SpendStore, policy: PolicyDocument, now: datetime) -> list[BudgetForecast]:
    """Linear burn-rate forecast for every budget in its current period.

    The burn rate is spend so far divided by elapsed time in the window. If the
    projected exhaustion time falls before the window ends, the budget is at risk.
    """
    results: list[BudgetForecast] = []
    for budget in policy.budgets:
        start, end = budget.period.window(now)
        spent = store.spent(budget, now)
        extra = sum((o.max_amount_usd for o in store.active_overrides(budget.key, now)), Decimal(0))
        effective = budget.limit_usd + extra
        elapsed = Decimal(max((now - start).total_seconds(), 1.0))
        total = Decimal((end - start).total_seconds())
        rate_per_second = spent / elapsed
        projected = rate_per_second * total
        exhaustion: datetime | None = None
        if spent >= effective:
            status = ForecastStatus.EXHAUSTED
            exhaustion = now
        elif rate_per_second == 0:
            status = ForecastStatus.IDLE
        else:
            seconds_left = (effective - spent) / rate_per_second
            projected_exhaustion = now + timedelta(seconds=float(seconds_left))
            if projected_exhaustion < end:
                status = ForecastStatus.AT_RISK
                exhaustion = projected_exhaustion
            else:
                # The window resets before the budget runs out.
                status = ForecastStatus.OK
        results.append(
            BudgetForecast(
                budget_key=budget.key,
                limit_usd=budget.limit_usd,
                effective_limit_usd=effective,
                spent_usd=spent,
                burn_rate_usd_per_day=rate_per_second * SECONDS_PER_DAY,
                projected_period_usd=projected,
                period_end=end,
                exhaustion_at=exhaustion,
                status=status,
            )
        )
    return results


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a plain-text table with right-aligned numeric-looking columns."""
    widths = [len(h) for h in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def render(cells: list[str]) -> str:
        parts = []
        for index, cell in enumerate(cells):
            numeric = cell.replace(".", "", 1).replace(",", "").lstrip("-").isdigit()
            parts.append(cell.rjust(widths[index]) if numeric else cell.ljust(widths[index]))
        return "  ".join(parts).rstrip()

    lines = [render(headers), "  ".join("-" * w for w in widths)]
    lines.extend(render(row) for row in rows)
    return "\n".join(lines)
