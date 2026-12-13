# llm-spend-guard-mlflow

[![CI](https://github.com/charbeljabbour-cj/llm-spend-guard-mlflow/actions/workflows/ci.yml/badge.svg)](https://github.com/charbeljabbour-cj/llm-spend-guard-mlflow/actions/workflows/ci.yml)

An OpenAI-compatible LLM proxy that enforces spend budgets before a request reaches the
provider, reconciles the real cost afterwards, and attributes every dollar to a user,
team, project, and model in OpenTelemetry and MLflow.

Built for platform teams that hand out LLM access across an organization and need
FinOps guardrails that hold under concurrency, not a dashboard that reports overspend
after the fact.

## Features

- **Drop-in proxy**: `POST /v1/chat/completions` (including SSE streaming) and
  `POST /v1/embeddings`, compatible with any OpenAI SDK by changing `base_url`.
- **Budget hierarchy**: user, project, team, and org budgets, each daily or monthly,
  all evaluated on every request. The tightest one wins.
- **Soft alerts and hard blocks**: configurable alert ratio (default 80%) surfaced as a
  response header, span event, and audit row; hard blocks return a structured `402`
  (or `429`) error that names the budget, limit, and current spend.
- **Audited temporary overrides**: extra headroom with approver, reason, expiry
  (max 31 days), and amount. Creation and every use are written to the audit log.
- **Reserve, then reconcile**: worst-case cost is reserved atomically before the call
  (prompt estimate plus `max_tokens`), then replaced by the provider's actual usage.
  Parallel requests cannot jointly overspend (tested with 40 threads and 25 concurrent
  HTTP calls).
- **Versioned price catalog**: YAML or JSON, per-model price history with effective
  dates, aliases, and an explicit unknown-model policy (`reject` or `default_price`).
- **Model governance**: per-team allow-lists and an optional cheaper-model fallback
  once a budget crosses a utilization threshold.
- **Observability**: OpenTelemetry spans with `gen_ai.*` and `spend_guard.cost.*`
  attributes; optional MLflow 3.x exporter that writes one trace per request.
- **Reports CLI**: spend by user, team, project, or model; top spenders; linear
  burn-rate forecast to budget exhaustion; audit log viewer.
- **Offline by default**: deterministic mock upstream, no tokenizer downloads, no
  network in tests.
- **Deployable**: Dockerfile, `docker-compose.yml` (proxy + Postgres + MLflow), and
  Terraform for AWS (ECS Fargate, RDS Postgres, Secrets Manager, KMS).

## Architecture

```mermaid
flowchart LR
    client["Client app<br/>(OpenAI SDK)"] -->|"X-Spend-User / Team / Project"| api["FastAPI proxy<br/>/v1/chat/completions<br/>/v1/embeddings"]
    api --> est["Token estimator<br/>(offline heuristic)"]
    est --> guard["SpendGuard engine"]
    guard --> catalog[("Price catalog<br/>versioned, effective-dated")]
    guard --> policy[("Budget policy<br/>user / project / team / org")]
    guard -->|"atomic reserve"| ledger[("Spend ledger<br/>SQLite or Postgres")]
    guard -->|"blocked: 402 / 403"| client
    api -->|"allowed"| upstream["Upstream LLM<br/>(mock or OpenAI-compatible)"]
    upstream -->|"usage"| api
    api -->|"commit actual cost"| ledger
    api --> otel["OpenTelemetry spans<br/>cost attributes"]
    api --> mlflow["MLflow traces<br/>(optional extra)"]
    ledger --> cli["spend-guard CLI<br/>reports and forecast"]
```

Request lifecycle:

1. Identity comes from `X-Spend-User`, `X-Spend-Team`, and optional `X-Spend-Project`
   headers set by your authenticating gateway; the org comes from the policy file.
2. The team allow-list is checked, the prompt is estimated, and `max_tokens` is
   injected if the client did not send one, so the reservation is a true upper bound.
3. Inside one ledger transaction, spend for every applicable budget is summed
   (committed actuals plus live reservations), overrides are added, the fallback rule
   may swap the model, and the reservation is inserted or the request is blocked.
4. After the upstream call, the reservation is committed with actual usage priced at
   the reservation timestamp. Upstream errors release it.

See [docs/adr](docs/adr) for the reasoning behind the main design choices.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
uv run pytest -v

# Offline simulation of 12 days of traffic through the real app, then reports
uv run spend-guard demo --db demo_spend.db
uv run spend-guard report top --by user --database-url sqlite:///demo_spend.db
uv run spend-guard report spend --by model --database-url sqlite:///demo_spend.db
uv run spend-guard report forecast --database-url sqlite:///demo_spend.db --at 2026-12-12T09:00:00Z
uv run spend-guard audit --database-url sqlite:///demo_spend.db --type model_fallback
uv run spend-guard prices --at 2026-12-01
```

Run the proxy with the mock upstream and call it with any OpenAI client:

```bash
cp .env.example .env            # then edit values
uv run spend-guard serve --port 8080
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="unused-by-proxy")
reply = client.chat.completions.with_raw_response.create(
    model="example-mini-v2",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={"X-Spend-User": "alice", "X-Spend-Team": "data-science"},
)
print(reply.headers["X-Spend-Guard-Cost-USD"], reply.headers.get("X-Spend-Guard-Alert"))
```

Full local stack (proxy + Postgres ledger + MLflow UI on port 5000):

```bash
docker compose up --build
```

Optional MLflow export from a local install:

```bash
uv sync --extra dev --extra mlflow
SPEND_GUARD_MLFLOW_TRACKING_URI=sqlite:///mlflow.db uv run spend-guard serve
```

### Response headers

| Header | Meaning |
| --- | --- |
| `X-Spend-Guard-Model` | Model actually called (differs after a fallback) |
| `X-Spend-Guard-Estimated-USD` | Reserved worst-case cost |
| `X-Spend-Guard-Cost-USD` | Reconciled actual cost (non-streaming responses) |
| `X-Spend-Guard-Budget-Remaining-USD` | Smallest remaining headroom across applicable budgets |
| `X-Spend-Guard-Alert` | Budget keys past their soft-alert ratio |
| `X-Spend-Guard-Fallback` | `requested->used` when the fallback rule fired |

### Blocked request body

```json
{
  "error": {
    "type": "spend_guard",
    "code": "budget_exceeded",
    "message": "request would exceed budget 'user:bob:daily': ...",
    "budget": {
      "key": "user:bob:daily",
      "limit_usd": "5",
      "effective_limit_usd": "5",
      "spent_usd": "4.91",
      "estimated_request_usd": "0.13"
    }
  }
}
```

## Budget policy examples

The bundled policy lives in
[`src/llm_spend_guard/examples/policy.yaml`](src/llm_spend_guard/examples/policy.yaml).
All identifiers are synthetic.

```yaml
org_id: acme-demo
block_status_code: 402          # or 429

budgets:
  - {scope: org,     scope_id: acme-demo,    period: monthly, limit_usd: 5000}
  - {scope: team,    scope_id: data-science, period: monthly, limit_usd: 1200, soft_alert_ratio: 0.8}
  - {scope: project, scope_id: churn-model,  period: monthly, limit_usd: 300}
  - {scope: user,    scope_id: bob,          period: daily,   limit_usd: 5}

teams:
  - team_id: data-science
    allowed_models: [example-large-v2, example-mini-v2, example-reasoning-v1, example-embed-v1]
    fallback:                                   # near budget, downgrade instead of blocking
      when_utilization_at_least: 0.9
      from_models: [example-large-v2, example-reasoning-v1]
      to_model: example-mini-v2
  - team_id: support-tools
    allowed_models: [example-mini-v2, example-embed-v1]

overrides:                                      # audited, time-boxed headroom
  - override_id: ovr-2026-12-quarter-close
    budget_key: "team:data-science:monthly"
    max_amount_usd: 250
    approved_by: finops-lead
    reason: Quarter close forecasting backfill approved in change ticket CHG-1001
    created_at: 2026-12-01T00:00:00Z
    expires_at: 2026-12-20T00:00:00Z
```

Overrides can also be created at runtime:

```bash
curl -X POST http://127.0.0.1:8080/admin/overrides \
  -H "X-Admin-Token: $SPEND_GUARD_ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"override_id":"ovr-incident-42","budget_key":"user:bob:daily","max_amount_usd":"10",
       "approved_by":"team-lead","reason":"Incident triage needs a larger context window",
       "expires_at":"2026-12-14T00:00:00Z"}'
```

## Price catalog

[`src/llm_spend_guard/examples/price_catalog.yaml`](src/llm_spend_guard/examples/price_catalog.yaml)
contains **illustrative example prices only**. They are synthetic and do not reflect any
provider's real price list. Replace them with your contracted rates.

```yaml
catalog_version: "2026-12-01"
unknown_model_policy: reject     # or default_price with a conservative default_price entry
models:
  - model: example-large-v2
    aliases: [example-large]
    prices:
      - {effective_from: 2026-01-01, input_per_1m: 5.00, output_per_1m: 15.00}
      - {effective_from: 2026-10-01, input_per_1m: 4.00, output_per_1m: 12.00}
```

Costs are computed with `Decimal` and stored as integer nano-dollars, and each ledger row
records the catalog version used, so historical reports stay reproducible after a price
change.

## Configuration

All runtime settings are `SPEND_GUARD_*` environment variables; see
[`.env.example`](.env.example). Set `SPEND_GUARD_UPSTREAM=http` with
`SPEND_GUARD_UPSTREAM_BASE_URL` and `SPEND_GUARD_UPSTREAM_API_KEY` to forward to a real
OpenAI-compatible provider.

## Deploying to AWS

[`infra/aws`](infra/aws) provisions a VPC with private subnets, an internal ALB,
an ECS Fargate service, RDS Postgres with an RDS-managed master secret, a KMS key, and
Secrets Manager entries for the upstream key, admin token, and database URL (values are
set out of band, never in Terraform state).

```bash
cd infra/aws
cp terraform.tfvars.example terraform.tfvars
terraform init && terraform plan
```

## Development

```bash
uv sync --extra dev
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest -v
```

## Limitations

- Identity headers must be set by a trusted upstream gateway; the proxy does not
  authenticate end users itself.
- The in-process lock plus Postgres advisory locks serialize reservations. With SQLite,
  run a single proxy process.
- Token estimates are heuristic upper bounds; actual billing always comes from provider
  usage. If a provider omits usage in a stream, the delivered text is estimated.

## License

MIT
