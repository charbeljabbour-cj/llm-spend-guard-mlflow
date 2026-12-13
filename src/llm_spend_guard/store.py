"""Spend ledger persisted with SQLAlchemy Core (SQLite for local use, Postgres in prod).

Money is stored as integer nano-dollars (1e-9 USD) so that SQLite and Postgres both
round-trip exact values without floating point drift.

Concurrency model: every reservation runs inside :meth:`SpendStore.transaction`, which
holds a process-wide lock and, on Postgres, a transaction-scoped advisory lock per
budget key. The spend check and the reservation insert therefore happen atomically,
so parallel requests cannot jointly overspend a budget.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Column,
    Connection,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    case,
    create_engine,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from llm_spend_guard.budgets import Budget, BudgetOverride, RequestContext, ScopeType

NANOS = Decimal(1_000_000_000)

metadata = MetaData()

usage_records = Table(
    "usage_records",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("created_at", DateTime, nullable=False, index=True),
    Column("user_id", String(128), nullable=False, index=True),
    Column("team_id", String(128), nullable=False, index=True),
    Column("project_id", String(128), nullable=True, index=True),
    Column("org_id", String(128), nullable=False, index=True),
    Column("endpoint", String(64), nullable=False),
    Column("requested_model", String(128), nullable=False),
    Column("model", String(128), nullable=False),
    Column("status", String(16), nullable=False),
    Column("estimated_nanos", BigInteger, nullable=False),
    Column("actual_nanos", BigInteger, nullable=True),
    Column("input_tokens", Integer, nullable=True),
    Column("output_tokens", Integer, nullable=True),
    Column("catalog_version", String(64), nullable=True),
)

overrides_table = Table(
    "budget_overrides",
    metadata,
    Column("override_id", String(64), primary_key=True),
    Column("budget_key", String(300), nullable=False, index=True),
    Column("max_amount_nanos", BigInteger, nullable=False),
    Column("approved_by", String(128), nullable=False),
    Column("reason", Text, nullable=False),
    Column("created_at", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("at", DateTime, nullable=False, index=True),
    Column("event_type", String(64), nullable=False),
    Column("budget_key", String(300), nullable=True),
    Column("actor", String(128), nullable=True),
    Column("detail", Text, nullable=False),
)


class RecordStatus(StrEnum):
    RESERVED = "reserved"
    COMMITTED = "committed"
    RELEASED = "released"


def to_nanos(amount: Decimal) -> int:
    """Convert USD to nano-dollars, rounding up so estimates never under-reserve."""
    return int((amount * NANOS).to_integral_value(rounding=ROUND_CEILING))


def from_nanos(nanos: int) -> Decimal:
    return Decimal(nanos) / NANOS


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


_SCOPE_COLUMNS = {
    ScopeType.USER: usage_records.c.user_id,
    ScopeType.PROJECT: usage_records.c.project_id,
    ScopeType.TEAM: usage_records.c.team_id,
    ScopeType.ORG: usage_records.c.org_id,
}


@dataclass(frozen=True)
class UsageRow:
    """A committed or reserved ledger entry as seen by reports."""

    id: str
    created_at: datetime
    user_id: str
    team_id: str
    project_id: str | None
    org_id: str
    endpoint: str
    requested_model: str
    model: str
    status: RecordStatus
    estimated_usd: Decimal
    actual_usd: Decimal | None
    input_tokens: int | None
    output_tokens: int | None


@dataclass(frozen=True)
class AuditEvent:
    at: datetime
    event_type: str
    budget_key: str | None
    actor: str | None
    detail: dict[str, Any]


class LedgerTransaction:
    """Operations available while the reservation lock is held."""

    def __init__(self, conn: Connection, reservation_ttl: timedelta) -> None:
        self._conn = conn
        self._ttl = reservation_ttl

    def spent(self, budget: Budget, now: datetime) -> Decimal:
        """Committed actuals plus live reservations for ``budget`` in its current window."""
        start, end = budget.period.window(now)
        stale_before = _naive_utc(now - self._ttl)
        column = _SCOPE_COLUMNS[budget.scope]
        amount = case(
            (usage_records.c.status == RecordStatus.COMMITTED.value, usage_records.c.actual_nanos),
            else_=usage_records.c.estimated_nanos,
        )
        stmt = select(func.coalesce(func.sum(amount), 0)).where(
            column == budget.scope_id,
            usage_records.c.created_at >= _naive_utc(start),
            usage_records.c.created_at < _naive_utc(end),
            or_(
                usage_records.c.status == RecordStatus.COMMITTED.value,
                and_(
                    usage_records.c.status == RecordStatus.RESERVED.value,
                    usage_records.c.created_at >= stale_before,
                ),
            ),
        )
        total = self._conn.execute(stmt).scalar_one()
        return from_nanos(int(total))

    def active_overrides(self, budget_key: str, now: datetime) -> list[BudgetOverride]:
        stmt = select(overrides_table).where(
            overrides_table.c.budget_key == budget_key,
            overrides_table.c.created_at <= _naive_utc(now),
            overrides_table.c.expires_at > _naive_utc(now),
        )
        return [_override_from_row(row._mapping) for row in self._conn.execute(stmt)]

    def insert_reservation(
        self,
        ctx: RequestContext,
        endpoint: str,
        requested_model: str,
        model: str,
        estimated_usd: Decimal,
        now: datetime,
    ) -> str:
        record_id = str(uuid.uuid4())
        self._conn.execute(
            insert(usage_records).values(
                id=record_id,
                created_at=_naive_utc(now),
                user_id=ctx.user_id,
                team_id=ctx.team_id,
                project_id=ctx.project_id,
                org_id=ctx.org_id,
                endpoint=endpoint,
                requested_model=requested_model,
                model=model,
                status=RecordStatus.RESERVED.value,
                estimated_nanos=to_nanos(estimated_usd),
            )
        )
        return record_id

    def audit(
        self,
        event_type: str,
        now: datetime,
        detail: dict[str, Any],
        budget_key: str | None = None,
        actor: str | None = None,
    ) -> None:
        _insert_audit(self._conn, event_type, now, detail, budget_key, actor)


def _insert_audit(
    conn: Connection,
    event_type: str,
    now: datetime,
    detail: dict[str, Any],
    budget_key: str | None,
    actor: str | None,
) -> None:
    conn.execute(
        insert(audit_events).values(
            at=_naive_utc(now),
            event_type=event_type,
            budget_key=budget_key,
            actor=actor,
            detail=json.dumps(detail, sort_keys=True, default=str),
        )
    )


def _override_from_row(row: Any) -> BudgetOverride:
    return BudgetOverride(
        override_id=row["override_id"],
        budget_key=row["budget_key"],
        max_amount_usd=from_nanos(int(row["max_amount_nanos"])),
        approved_by=row["approved_by"],
        reason=row["reason"],
        created_at=_aware(row["created_at"]),
        expires_at=_aware(row["expires_at"]),
    )


def _advisory_key(budget_key: str) -> int:
    digest = hashlib.sha256(budget_key.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class SpendStore:
    """Persistence facade for the spend ledger, overrides, and audit log."""

    def __init__(self, url: str, reservation_ttl: timedelta = timedelta(minutes=10)) -> None:
        self._engine: Engine
        if url in ("sqlite://", "sqlite:///:memory:"):
            self._engine = create_engine(
                "sqlite://",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        elif url.startswith("sqlite"):
            self._engine = create_engine(
                url, connect_args={"check_same_thread": False, "timeout": 30}
            )
        else:
            self._engine = create_engine(url, pool_pre_ping=True)
        self._lock = threading.Lock()
        self._ttl = reservation_ttl
        metadata.create_all(self._engine)

    @property
    def dialect(self) -> str:
        return self._engine.dialect.name

    @contextmanager
    def transaction(self, budget_keys: Sequence[str]) -> Iterator[LedgerTransaction]:
        """Serialize reservations touching ``budget_keys`` and run them in one transaction."""
        with self._lock, self._engine.begin() as conn:
            if self.dialect == "postgresql":
                for key in sorted(set(budget_keys)):
                    conn.execute(
                        text("SELECT pg_advisory_xact_lock(:k)"), {"k": _advisory_key(key)}
                    )
            yield LedgerTransaction(conn, self._ttl)

    def commit(
        self,
        record_id: str,
        actual_usd: Decimal,
        input_tokens: int,
        output_tokens: int,
        catalog_version: str,
    ) -> bool:
        """Mark a reservation as committed with its actual cost. Returns False if unknown."""
        with self._engine.begin() as conn:
            result = conn.execute(
                update(usage_records)
                .where(
                    usage_records.c.id == record_id,
                    usage_records.c.status == RecordStatus.RESERVED.value,
                )
                .values(
                    status=RecordStatus.COMMITTED.value,
                    actual_nanos=to_nanos(actual_usd),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    catalog_version=catalog_version,
                )
            )
            return bool(result.rowcount)

    def release(self, record_id: str) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                update(usage_records)
                .where(
                    usage_records.c.id == record_id,
                    usage_records.c.status == RecordStatus.RESERVED.value,
                )
                .values(status=RecordStatus.RELEASED.value)
            )

    def get(self, record_id: str) -> UsageRow | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(usage_records).where(usage_records.c.id == record_id)).first()
        return _usage_from_row(row._mapping) if row is not None else None

    def add_override(self, override: BudgetOverride, now: datetime) -> None:
        with self._lock, self._engine.begin() as conn:
            existing = conn.execute(
                select(overrides_table.c.override_id).where(
                    overrides_table.c.override_id == override.override_id
                )
            ).first()
            if existing is not None:
                return
            conn.execute(
                insert(overrides_table).values(
                    override_id=override.override_id,
                    budget_key=override.budget_key,
                    max_amount_nanos=to_nanos(override.max_amount_usd),
                    approved_by=override.approved_by,
                    reason=override.reason,
                    created_at=_naive_utc(override.created_at),
                    expires_at=_naive_utc(override.expires_at),
                )
            )
            _insert_audit(
                conn,
                "override_created",
                now,
                {
                    "override_id": override.override_id,
                    "max_amount_usd": str(override.max_amount_usd),
                    "reason": override.reason,
                    "expires_at": override.expires_at.isoformat(),
                },
                override.budget_key,
                override.approved_by,
            )

    def usage(self, since: datetime | None = None, until: datetime | None = None) -> list[UsageRow]:
        stmt = select(usage_records).order_by(usage_records.c.created_at)
        if since is not None:
            stmt = stmt.where(usage_records.c.created_at >= _naive_utc(since))
        if until is not None:
            stmt = stmt.where(usage_records.c.created_at < _naive_utc(until))
        with self._engine.connect() as conn:
            return [_usage_from_row(row._mapping) for row in conn.execute(stmt)]

    def audit_log(self, event_type: str | None = None) -> list[AuditEvent]:
        stmt = select(audit_events).order_by(audit_events.c.id)
        if event_type is not None:
            stmt = stmt.where(audit_events.c.event_type == event_type)
        with self._engine.connect() as conn:
            return [
                AuditEvent(
                    at=_aware(row.at),
                    event_type=row.event_type,
                    budget_key=row.budget_key,
                    actor=row.actor,
                    detail=json.loads(row.detail),
                )
                for row in conn.execute(stmt)
            ]

    def spent(self, budget: Budget, now: datetime) -> Decimal:
        with self._engine.connect() as conn:
            return LedgerTransaction(conn, self._ttl).spent(budget, now)

    def active_overrides(self, budget_key: str, now: datetime) -> list[BudgetOverride]:
        with self._engine.connect() as conn:
            return LedgerTransaction(conn, self._ttl).active_overrides(budget_key, now)

    def dispose(self) -> None:
        self._engine.dispose()


def _usage_from_row(row: Any) -> UsageRow:
    actual = row["actual_nanos"]
    return UsageRow(
        id=row["id"],
        created_at=_aware(row["created_at"]),
        user_id=row["user_id"],
        team_id=row["team_id"],
        project_id=row["project_id"],
        org_id=row["org_id"],
        endpoint=row["endpoint"],
        requested_model=row["requested_model"],
        model=row["model"],
        status=RecordStatus(row["status"]),
        estimated_usd=from_nanos(int(row["estimated_nanos"])),
        actual_usd=from_nanos(int(actual)) if actual is not None else None,
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
    )
