# ADR 0002: Versioned, effective-dated price catalog in a file

- Status: Accepted
- Date: 2026-12-13

## Context

Provider prices change, contracted rates differ from list prices, and finance teams
need historical chargeback reports that do not shift when a new price is published.
Hard-coding prices in code couples releases to commercial changes.

## Decision

Prices live in a YAML or JSON catalog validated with Pydantic:

- Every model has a list of entries with `effective_from` dates; the active entry is the
  latest one not after the request date. Price changes can be merged ahead of time.
- Aliases map friendly names to a canonical model so reports group correctly.
- `unknown_model_policy` is explicit: `reject` (default, safest) or `default_price`
  with a deliberately conservative fallback entry.
- Money uses `Decimal`, is stored as integer nano-dollars, and each ledger row records
  the `catalog_version` that priced it.
- Commits are priced at the reservation timestamp, so a request that straddles an
  effective date is billed consistently with its admission check.

The bundled catalog is clearly labeled as illustrative example data.

## Consequences

- Price updates are a reviewed config change, not a code release.
- Reports are reproducible from the ledger alone.
- Operators must keep the catalog current; a missing model is rejected rather than
  silently billed at zero.
