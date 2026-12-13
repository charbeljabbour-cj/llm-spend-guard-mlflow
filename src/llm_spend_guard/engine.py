"""Budget enforcement engine: pre-flight reservation and post-call reconciliation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from llm_spend_guard.budgets import Budget, PolicyDocument, RequestContext
from llm_spend_guard.pricing import CostBreakdown, PriceCatalog, UnknownModelError
from llm_spend_guard.store import LedgerTransaction, SpendStore

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class BudgetStatus:
    """Snapshot of one budget evaluated against a pending request."""

    budget_key: str
    limit_usd: Decimal
    effective_limit_usd: Decimal
    spent_usd: Decimal
    request_usd: Decimal
    soft_alert_ratio: Decimal
    override_ids: tuple[str, ...] = ()

    @property
    def projected_usd(self) -> Decimal:
        return self.spent_usd + self.request_usd

    @property
    def utilization(self) -> Decimal:
        return self.spent_usd / self.limit_usd

    @property
    def projected_utilization(self) -> Decimal:
        return self.projected_usd / self.limit_usd

    @property
    def remaining_usd(self) -> Decimal:
        return max(Decimal(0), self.effective_limit_usd - self.projected_usd)

    @property
    def exceeds(self) -> bool:
        return self.projected_usd > self.effective_limit_usd

    @property
    def uses_override(self) -> bool:
        return self.projected_usd > self.limit_usd and not self.exceeds

    @property
    def soft_alert(self) -> bool:
        return self.projected_utilization >= self.soft_alert_ratio

    @property
    def crosses_soft_alert(self) -> bool:
        return self.utilization < self.soft_alert_ratio <= self.projected_utilization


class GuardError(Exception):
    """Base class for structured, client-visible enforcement errors."""

    status_code = 400
    code = "spend_guard_error"

    def to_body(self) -> dict[str, object]:
        return {"error": {"type": "spend_guard", "code": self.code, "message": str(self)}}


class ModelNotAllowedError(GuardError):
    status_code = 403
    code = "model_not_allowed"

    def __init__(self, model: str, team_id: str) -> None:
        super().__init__(f"model '{model}' is not allowed for team '{team_id}'")
        self.model = model
        self.team_id = team_id


class UnknownModelRejectedError(GuardError):
    status_code = 400
    code = "unknown_model"

    def __init__(self, model: str) -> None:
        super().__init__(f"model '{model}' has no price in the catalog and is rejected")


class BudgetExceededError(GuardError):
    status_code = 402
    code = "budget_exceeded"

    def __init__(self, status: BudgetStatus, status_code: int = 402) -> None:
        super().__init__(
            f"request would exceed budget '{status.budget_key}': "
            f"spent {status.spent_usd:.6f} + estimated {status.request_usd:.6f} "
            f"> limit {status.effective_limit_usd:.6f} USD"
        )
        self.status = status
        self.status_code = status_code

    def to_body(self) -> dict[str, object]:
        body = super().to_body()
        error = body["error"]
        assert isinstance(error, dict)
        error["budget"] = {
            "key": self.status.budget_key,
            "limit_usd": str(self.status.limit_usd),
            "effective_limit_usd": str(self.status.effective_limit_usd),
            "spent_usd": str(self.status.spent_usd),
            "estimated_request_usd": str(self.status.request_usd),
        }
        return body


@dataclass(frozen=True)
class Reservation:
    """Outcome of a successful pre-flight check."""

    record_id: str
    requested_model: str
    model: str
    estimated: CostBreakdown
    created_at: datetime
    statuses: tuple[BudgetStatus, ...] = field(default_factory=tuple)
    fallback_applied: bool = False

    @property
    def soft_alerts(self) -> list[str]:
        return [s.budget_key for s in self.statuses if s.soft_alert]

    @property
    def min_remaining_usd(self) -> Decimal | None:
        if not self.statuses:
            return None
        return min(s.remaining_usd for s in self.statuses)


class SpendGuard:
    """Coordinates pricing, policy, and the ledger for each proxied request."""

    def __init__(
        self,
        catalog: PriceCatalog,
        policy: PolicyDocument,
        store: SpendStore,
        clock: Clock = utc_now,
    ) -> None:
        self.catalog = catalog
        self.policy = policy
        self.store = store
        self.clock = clock
        now = clock()
        for override in policy.overrides:
            store.add_override(override, now)

    def _price(
        self, model: str, input_tokens: int, output_tokens: int, at: datetime
    ) -> CostBreakdown:
        try:
            return self.catalog.cost(model, input_tokens, output_tokens, at)
        except UnknownModelError as exc:
            raise UnknownModelRejectedError(model) from exc

    def _statuses(
        self,
        tx: LedgerTransaction,
        budgets: list[Budget],
        request_usd: Decimal,
        now: datetime,
    ) -> list[BudgetStatus]:
        statuses: list[BudgetStatus] = []
        for budget in budgets:
            overrides = tx.active_overrides(budget.key, now)
            extra = sum((o.max_amount_usd for o in overrides), Decimal(0))
            statuses.append(
                BudgetStatus(
                    budget_key=budget.key,
                    limit_usd=budget.limit_usd,
                    effective_limit_usd=budget.limit_usd + extra,
                    spent_usd=tx.spent(budget, now),
                    request_usd=request_usd,
                    soft_alert_ratio=budget.soft_alert_ratio,
                    override_ids=tuple(o.override_id for o in overrides),
                )
            )
        return statuses

    def reserve(
        self,
        ctx: RequestContext,
        model: str,
        input_tokens: int,
        max_output_tokens: int,
        endpoint: str = "chat.completions",
    ) -> Reservation:
        """Check policy and budgets, then atomically reserve the worst-case cost."""
        team = self.policy.team(ctx.team_id)
        if team is not None and not team.allows(model):
            raise ModelNotAllowedError(model, ctx.team_id)

        now = self.clock()
        budgets = self.policy.budgets_for(ctx)
        chosen = model
        estimate = self._price(chosen, input_tokens, max_output_tokens, now)

        with self.store.transaction([b.key for b in budgets]) as tx:
            statuses = self._statuses(tx, budgets, estimate.total_usd, now)
            fallback_applied = False
            rule = team.fallback if team is not None else None
            if (
                rule is not None
                and statuses
                and self.catalog.canonical_name(model) in rule.from_models
                and max(s.utilization for s in statuses) >= rule.when_utilization_at_least
                and team is not None
                and team.allows(rule.to_model)
            ):
                chosen = rule.to_model
                estimate = self._price(chosen, input_tokens, max_output_tokens, now)
                statuses = self._statuses(tx, budgets, estimate.total_usd, now)
                fallback_applied = True
                tx.audit(
                    "model_fallback",
                    now,
                    {"user_id": ctx.user_id, "from": model, "to": chosen},
                    actor=ctx.user_id,
                )

            blocked: BudgetExceededError | None = None
            record_id = ""
            for status in statuses:
                if status.exceeds:
                    tx.audit(
                        "budget_blocked",
                        now,
                        {
                            "user_id": ctx.user_id,
                            "model": chosen,
                            "spent_usd": str(status.spent_usd),
                            "estimated_usd": str(status.request_usd),
                            "effective_limit_usd": str(status.effective_limit_usd),
                        },
                        budget_key=status.budget_key,
                        actor=ctx.user_id,
                    )
                    blocked = BudgetExceededError(status, self.policy.block_status_code)
                    break

            if blocked is None:
                for status in statuses:
                    if status.uses_override:
                        tx.audit(
                            "override_consumed",
                            now,
                            {
                                "user_id": ctx.user_id,
                                "override_ids": list(status.override_ids),
                                "projected_usd": str(status.projected_usd),
                                "base_limit_usd": str(status.limit_usd),
                            },
                            budget_key=status.budget_key,
                            actor=ctx.user_id,
                        )
                    if status.crosses_soft_alert:
                        tx.audit(
                            "soft_alert",
                            now,
                            {
                                "user_id": ctx.user_id,
                                "projected_utilization": f"{status.projected_utilization:.4f}",
                            },
                            budget_key=status.budget_key,
                            actor=ctx.user_id,
                        )
                record_id = tx.insert_reservation(
                    ctx,
                    endpoint,
                    model,
                    self.catalog.canonical_name(chosen),
                    estimate.total_usd,
                    now,
                )

        if blocked is not None:
            # Raised outside the context manager so the audit row is committed.
            raise blocked

        return Reservation(
            record_id=record_id,
            requested_model=model,
            model=chosen,
            estimated=estimate,
            created_at=now,
            statuses=tuple(statuses),
            fallback_applied=fallback_applied,
        )

    def commit(
        self, reservation: Reservation, input_tokens: int, output_tokens: int
    ) -> CostBreakdown:
        """Reconcile a reservation with actual usage reported by the provider."""
        actual = self._price(reservation.model, input_tokens, output_tokens, reservation.created_at)
        self.store.commit(
            reservation.record_id,
            actual.total_usd,
            input_tokens,
            output_tokens,
            actual.catalog_version,
        )
        return actual

    def release(self, reservation: Reservation) -> None:
        """Drop a reservation when the upstream call failed and nothing was billed."""
        self.store.release(reservation.record_id)
