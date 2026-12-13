# ADR 0001: Reserve worst-case cost before the call, reconcile after

- Status: Accepted
- Date: 2026-12-13

## Context

A budget check that compares "spent so far" against a limit and then calls the provider
has a race: N parallel requests each see the same remaining headroom and together
overspend by up to N times the request cost. The true cost of a chat completion is only
known after the provider reports usage, which for streams arrives at the very end.

## Decision

Each request goes through two ledger operations:

1. **Reserve** inside a single transaction that serializes on the affected budgets:
   sum committed actuals plus live reservations for every applicable budget, add active
   overrides, and insert a `reserved` row for the worst-case cost
   (`estimated prompt tokens * input price + max_tokens * output price`). If any budget
   would be exceeded, nothing is inserted and the request is rejected.
2. **Commit** the reservation with the provider's actual usage, priced at the
   reservation timestamp. Upstream failures **release** the reservation.

To make the worst case a real bound, the proxy injects `max_tokens` when the client
omits it. Reservations older than a TTL (10 minutes) stop counting so crashed workers
cannot leak budget permanently.

Serialization uses a process-wide lock plus, on Postgres, `pg_advisory_xact_lock` keyed
by each budget key, so multiple proxy replicas against one database are also safe.

## Consequences

- Parallel requests can never jointly exceed a budget; this is covered by a threaded
  test and a concurrent HTTP test that holds upstream calls until every admission
  decision is made.
- Near the limit, requests can be blocked even though their actual cost would have
  fit, because the reservation is conservative. Clients can lower `max_tokens` to fit.
- Reservation inserts are serialized; at very high request rates per budget key this
  becomes the throughput bottleneck. Sharded counters would be the next step.
