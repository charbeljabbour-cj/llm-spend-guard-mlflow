"""Command-line entry point: serve, demo, reports, prices, and audit log."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from llm_spend_guard.budgets import PolicyDocument
from llm_spend_guard.config import Settings
from llm_spend_guard.pricing import PriceCatalog
from llm_spend_guard.reports import Dimension, forecast, format_table, spend_by, top_spenders
from llm_spend_guard.store import SpendStore


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _money(value: object) -> str:
    return f"{value:.4f}"


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "llm_spend_guard.factory:app_from_env", host=args.host, port=args.port, factory=True
    )
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    from llm_spend_guard.demo import run_demo

    result = run_demo(Path(args.db), days=args.days)
    print(f"Simulated traffic until {result.simulated_until.isoformat()}")
    print(f"Ledger: {result.db_url}")
    print("HTTP status counts: " + ", ".join(f"{k}={v}" for k, v in result.status_counts.items()))
    print(f"Cost records exported: {result.exported_records}")
    print()
    store = SpendStore(result.db_url)
    policy = PolicyDocument.from_path(Settings().policy_path)
    _print_spend(store, Dimension.TEAM, None, None)
    print()
    _print_forecast(store, policy, result.simulated_until)
    store.dispose()
    return 0


def _print_spend(
    store: SpendStore, dimension: Dimension, since: datetime | None, until: datetime | None
) -> None:
    lines = spend_by(store.usage(since, until), dimension)
    print(f"Spend by {dimension.value}")
    print(
        format_table(
            [dimension.value, "requests", "input_tokens", "output_tokens", "cost_usd"],
            [
                [
                    line.key,
                    str(line.requests),
                    str(line.input_tokens),
                    str(line.output_tokens),
                    _money(line.cost_usd),
                ]
                for line in lines
            ],
        )
    )


def _print_forecast(store: SpendStore, policy: PolicyDocument, now: datetime) -> None:
    print(f"Burn-rate forecast at {now.isoformat()}")
    rows = []
    for item in forecast(store, policy, now):
        rows.append(
            [
                item.budget_key,
                _money(item.spent_usd),
                _money(item.effective_limit_usd),
                _money(item.burn_rate_usd_per_day),
                _money(item.projected_period_usd),
                item.exhaustion_at.strftime("%Y-%m-%d %H:%M") if item.exhaustion_at else "-",
                item.status.value,
            ]
        )
    print(
        format_table(
            ["budget", "spent", "limit", "usd_per_day", "projected", "exhausts_at", "status"],
            rows,
        )
    )


def _store(args: argparse.Namespace) -> SpendStore:
    return SpendStore(args.database_url or Settings.from_env().database_url)


def _cmd_report(args: argparse.Namespace) -> int:
    store = _store(args)
    since, until = _parse_time(args.since), _parse_time(args.until)
    if args.report == "spend":
        _print_spend(store, Dimension(args.by), since, until)
    elif args.report == "top":
        lines = top_spenders(store.usage(since, until), Dimension(args.by), args.limit)
        print(f"Top {args.limit} by {args.by}")
        print(
            format_table(
                ["rank", args.by, "requests", "cost_usd"],
                [
                    [str(i), line.key, str(line.requests), _money(line.cost_usd)]
                    for i, line in enumerate(lines, start=1)
                ],
            )
        )
    else:
        policy = PolicyDocument.from_path(
            Path(args.policy) if args.policy else Settings.from_env().policy_path
        )
        _print_forecast(store, policy, _parse_time(args.at) or datetime.now(UTC))
    store.dispose()
    return 0


def _cmd_prices(args: argparse.Namespace) -> int:
    catalog = PriceCatalog.from_path(
        Path(args.catalog) if args.catalog else Settings.from_env().catalog_path
    )
    at = _parse_time(args.at) or datetime.now(UTC)
    print(f"Catalog {catalog.version} at {at.date().isoformat()}: {catalog.disclaimer}")
    rows = []
    for model in catalog.models:
        price = model.price_on(at.date())
        if price is None:
            rows.append([model.model, model.kind, "-", "-", "not yet effective"])
            continue
        rows.append(
            [
                model.model,
                model.kind,
                f"{price.input_per_1m:.2f}",
                f"{price.output_per_1m:.2f}",
                price.effective_from.isoformat(),
            ]
        )
    print(format_table(["model", "kind", "input_per_1m", "output_per_1m", "effective"], rows))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    store = _store(args)
    events = store.audit_log(args.type)[-args.limit :]
    print(
        format_table(
            ["at", "event", "budget", "actor"],
            [
                [
                    e.at.strftime("%Y-%m-%d %H:%M:%S"),
                    e.event_type,
                    e.budget_key or "-",
                    e.actor or "-",
                ]
                for e in events
            ],
        )
    )
    store.dispose()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spend-guard", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the proxy (configured via SPEND_GUARD_* env vars)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.set_defaults(func=_cmd_serve)

    demo = sub.add_parser("demo", help="simulate offline traffic and print reports")
    demo.add_argument("--db", default="demo_spend.db")
    demo.add_argument("--days", type=int, default=12)
    demo.set_defaults(func=_cmd_demo)

    report = sub.add_parser("report", help="spend reports from the ledger")
    report.add_argument("report", choices=["spend", "top", "forecast"])
    report.add_argument("--database-url", default=None)
    report.add_argument("--by", choices=[d.value for d in Dimension], default="user")
    report.add_argument("--limit", type=int, default=5)
    report.add_argument("--since", default=None, help="ISO timestamp, inclusive")
    report.add_argument("--until", default=None, help="ISO timestamp, exclusive")
    report.add_argument("--at", default=None, help="forecast reference time (ISO)")
    report.add_argument("--policy", default=None)
    report.set_defaults(func=_cmd_report)

    prices = sub.add_parser("prices", help="show the price catalog in force at a date")
    prices.add_argument("--catalog", default=None)
    prices.add_argument("--at", default=None)
    prices.set_defaults(func=_cmd_prices)

    audit = sub.add_parser("audit", help="show recent audit events")
    audit.add_argument("--database-url", default=None)
    audit.add_argument("--type", default=None)
    audit.add_argument("--limit", type=int, default=20)
    audit.set_defaults(func=_cmd_audit)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
