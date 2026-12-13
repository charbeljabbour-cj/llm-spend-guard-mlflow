from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import FixedClock
from llm_spend_guard.budgets import RequestContext
from llm_spend_guard.cli import main
from llm_spend_guard.engine import SpendGuard
from llm_spend_guard.reports import Dimension, ForecastStatus, forecast, spend_by, top_spenders


def _spend(
    guard: SpendGuard,
    user: str,
    team: str,
    model: str,
    out_tokens: int,
    actual_out: int | None = None,
) -> None:
    ctx = RequestContext(user_id=user, team_id=team, org_id="org-test")
    reservation = guard.reserve(ctx, model, 1000, out_tokens)
    guard.commit(reservation, 1000, out_tokens if actual_out is None else actual_out)


def test_spend_by_dimension_and_top_spenders(guard: SpendGuard) -> None:
    _spend(guard, "u1", "research", "big-model", 1000)  # 0.04
    _spend(guard, "u2", "research", "small-model", 1000)  # 0.003
    _spend(guard, "u3", "ops", "small-model", 1000)  # 0.003
    rows = guard.store.usage()
    by_team = spend_by(rows, Dimension.TEAM)
    assert [line.key for line in by_team] == ["research", "ops"]
    assert by_team[0].cost_usd == Decimal("0.043")
    by_model = spend_by(rows, Dimension.MODEL)
    assert by_model[0].key == "big-model" and by_model[1].requests == 2
    top = top_spenders(rows, Dimension.USER, limit=1)
    assert len(top) == 1 and top[0].key == "u1"


def test_forecast_flags_budgets_that_will_exhaust_before_period_end(
    guard: SpendGuard, clock: FixedClock
) -> None:
    # 12:00 UTC: 0.6 USD spent on a 1 USD daily user budget -> 1.2 USD/day burn.
    _spend(guard, "u1", "labs", "big-model", 19_667)
    results = {f.budget_key: f for f in forecast(guard.store, guard.policy, clock.now)}
    user = results["user:u1:daily"]
    assert user.status is ForecastStatus.AT_RISK
    assert user.exhaustion_at is not None and user.exhaustion_at < user.period_end
    assert user.burn_rate_usd_per_day == pytest.approx(Decimal("1.20002"), rel=Decimal("1e-4"))
    assert results["project:p1:daily"].status is ForecastStatus.IDLE
    assert results["org:org-test:monthly"].status is ForecastStatus.OK

    clock.advance(timedelta(hours=1))
    # Provider reported more output than reserved (e.g. no max_tokens cap upstream).
    _spend(guard, "u1", "labs", "big-model", 12_000, actual_out=13_400)
    later = {f.budget_key: f for f in forecast(guard.store, guard.policy, clock.now)}
    assert later["user:u1:daily"].status is ForecastStatus.EXHAUSTED


def test_cli_prices_shows_effective_catalog(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["prices", "--at", "2026-11-15"]) == 0
    out = capsys.readouterr().out
    assert "Illustrative" in out
    assert "example-large-v2" in out and "4.00" in out
    assert main(["prices", "--at", "2026-02-01"]) == 0
    assert "not yet effective" in capsys.readouterr().out


def test_cli_demo_and_reports_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "demo.db"
    assert main(["demo", "--db", str(db), "--days", "2"]) == 0
    out = capsys.readouterr().out
    assert "Spend by team" in out and "Burn-rate forecast" in out
    url = f"sqlite:///{db.as_posix()}"
    assert main(["report", "top", "--by", "user", "--database-url", url]) == 0
    assert "alice" in capsys.readouterr().out
    assert main(["report", "spend", "--by", "model", "--database-url", url]) == 0
    assert "example-reasoning-v1" in capsys.readouterr().out
    assert main(["report", "forecast", "--database-url", url, "--at", "2026-12-02T12:00:00Z"]) == 0
    assert "team:data-science:monthly" in capsys.readouterr().out
    assert main(["audit", "--database-url", url]) == 0
