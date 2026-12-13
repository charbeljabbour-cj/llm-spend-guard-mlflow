from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from conftest import NOW, FixedClock, policy_dict
from llm_spend_guard.budgets import BudgetOverride, Period, PolicyDocument, RequestContext
from llm_spend_guard.engine import (
    BudgetExceededError,
    ModelNotAllowedError,
    SpendGuard,
    UnknownModelRejectedError,
)
from llm_spend_guard.store import RecordStatus

U1 = RequestContext(user_id="u1", team_id="research", org_id="org-test")
# Same user budget, but a team without allow-list or fallback rule.
LABS = RequestContext(user_id="u1", team_id="labs", org_id="org-test")


def test_period_windows_handle_month_and_year_rollover() -> None:
    start, end = Period.MONTHLY.window(datetime(2026, 12, 31, 23, 59, tzinfo=UTC))
    assert (start, end) == (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    start, end = Period.DAILY.window(datetime(2026, 3, 5, 7, 30, tzinfo=UTC))
    assert end - start == timedelta(days=1)


def test_reserve_then_commit_reconciles_to_actual_usage(guard: SpendGuard) -> None:
    reservation = guard.reserve(U1, "big-model", input_tokens=1000, max_output_tokens=10_000)
    assert reservation.estimated.total_usd == Decimal("0.31")
    budget = guard.policy.budgets[2]
    assert guard.store.spent(budget, NOW) == Decimal("0.31")

    actual = guard.commit(reservation, input_tokens=1000, output_tokens=1000)
    assert actual.total_usd == Decimal("0.04")
    assert guard.store.spent(budget, NOW) == Decimal("0.04")
    row = guard.store.get(reservation.record_id)
    assert row is not None and row.status is RecordStatus.COMMITTED


def test_hard_block_raises_structured_error_and_is_audited(guard: SpendGuard) -> None:
    for _ in range(3):
        guard.reserve(LABS, "big-model", 1000, 10_000)
    with pytest.raises(BudgetExceededError) as info:
        guard.reserve(LABS, "big-model", 1000, 10_000)
    err = info.value
    assert err.status_code == 402
    body = err.to_body()["error"]
    assert isinstance(body, dict)
    assert body["code"] == "budget_exceeded"
    assert body["budget"]["key"] == "user:u1:daily"
    events = guard.store.audit_log("budget_blocked")
    assert len(events) == 1 and events[0].budget_key == "user:u1:daily"


def test_soft_alert_is_reported_and_audited_once_on_crossing(guard: SpendGuard) -> None:
    first = guard.reserve(U1, "big-model", 1000, 10_000)
    assert first.soft_alerts == []
    second = guard.reserve(U1, "big-model", 1000, 10_000)
    assert "user:u1:daily" in second.soft_alerts
    third = guard.reserve(U1, "small-model", 10, 10)
    assert "user:u1:daily" in third.soft_alerts
    assert len(guard.store.audit_log("soft_alert")) == 1


def test_active_override_adds_headroom_and_is_audited(guard: SpendGuard, clock: FixedClock) -> None:
    override = BudgetOverride(
        override_id="ovr-1",
        budget_key="user:u1:daily",
        max_amount_usd=Decimal("0.5"),
        approved_by="finance-approver",
        reason="Launch day load test approved",
        created_at=NOW - timedelta(hours=1),
        expires_at=NOW + timedelta(hours=1),
    )
    guard.store.add_override(override, NOW)
    for _ in range(4):
        reservation = guard.reserve(LABS, "big-model", 1000, 10_000)
        guard.commit(reservation, 1000, 10_000)
    consumed = guard.store.audit_log("override_consumed")
    assert consumed and consumed[0].detail["override_ids"] == ["ovr-1"]
    created = guard.store.audit_log("override_created")
    assert created[0].actor == "finance-approver"

    clock.advance(timedelta(hours=2))  # override expired, same day
    with pytest.raises(BudgetExceededError):
        guard.reserve(LABS, "small-model", 10, 10)


def test_override_validation_rules() -> None:
    base = {
        "override_id": "x",
        "budget_key": "user:u1:daily",
        "max_amount_usd": "10",
        "approved_by": "lead",
        "reason": "valid reason text",
        "created_at": NOW,
    }
    with pytest.raises(ValidationError):
        BudgetOverride.model_validate({**base, "expires_at": NOW + timedelta(days=40)})
    with pytest.raises(ValidationError):
        BudgetOverride.model_validate({**base, "expires_at": NOW - timedelta(days=1)})
    with pytest.raises(ValidationError):
        BudgetOverride.model_validate(
            {**base, "created_at": datetime(2026, 1, 1), "expires_at": datetime(2026, 1, 2)}
        )
    raw = policy_dict()
    raw["overrides"] = [{**base, "budget_key": "user:nobody:daily", "expires_at": NOW}]
    with pytest.raises(ValidationError):
        PolicyDocument.model_validate(raw)


def test_fallback_to_cheaper_model_near_budget(guard: SpendGuard) -> None:
    r1 = guard.reserve(U1, "big-model", 1000, 10_000)
    guard.commit(r1, 1000, 19_667)  # actual 0.60001, utilization ~0.6
    normal = guard.reserve(U1, "big-model", 1000, 10_000)
    assert normal.model == "big-model" and not normal.fallback_applied
    guard.commit(normal, 1000, 10_000)  # spent now ~0.91
    swapped = guard.reserve(U1, "big-model", 1000, 1000)
    assert swapped.fallback_applied and swapped.model == "small-model"
    assert swapped.requested_model == "big-model"
    assert guard.store.audit_log("model_fallback")[0].detail["to"] == "small-model"


def test_team_allow_list_and_unknown_model(guard: SpendGuard) -> None:
    ops = RequestContext(user_id="u9", team_id="ops", org_id="org-test")
    with pytest.raises(ModelNotAllowedError):
        guard.reserve(ops, "big-model", 10, 10)
    with pytest.raises(UnknownModelRejectedError):
        guard.reserve(LABS, "mystery-model", 10, 10)


def test_release_frees_reserved_budget(guard: SpendGuard) -> None:
    reservation = guard.reserve(U1, "big-model", 1000, 10_000)
    guard.release(reservation)
    assert guard.store.spent(guard.policy.budgets[2], NOW) == Decimal(0)


def test_stale_reservations_expire_after_ttl(guard: SpendGuard, clock: FixedClock) -> None:
    guard.reserve(U1, "big-model", 1000, 10_000)
    clock.advance(timedelta(minutes=11))
    assert guard.store.spent(guard.policy.budgets[2], clock.now) == Decimal(0)


def test_block_status_code_is_configurable(guard: SpendGuard) -> None:
    raw = policy_dict()
    raw["block_status_code"] = 429
    guard.policy = PolicyDocument.model_validate(raw)
    for _ in range(3):
        guard.reserve(LABS, "big-model", 1000, 10_000)
    with pytest.raises(BudgetExceededError) as info:
        guard.reserve(LABS, "big-model", 1000, 10_000)
    assert info.value.status_code == 429
