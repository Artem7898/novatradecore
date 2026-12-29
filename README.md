# NovaTradeCore

## Solana Transaction Reconciliation

NovaTradeCore includes an MIT-licensed offline Solana
transaction processing prototype for WSOL/USDC.

### Features

- Saved Solana RPC getTransaction response processing
- WSOL/USDC token balance analysis
- Exact rational price calculations
- Duplicate and conflicting transaction detection
- Versioned transaction account resolution
- 38 automated test cases

### Quick Start

```bash
python -m trades.adapters.solana tests/fixtures/solana/transactions.json
```

### Expected Results

| Metric | Result |
|---|---:|
| Processed transactions | 4 |
| Duplicates | 0 |
| Rejected transactions | 0 |
| Chain verified | False |

This example uses synthetic reference data. A separate, read-only
[Solana verifier](docs/solana-verification.md) checks supported Jupiter v6 routes,
Raydium CPMM/CLMM, Meteora DLMM and one Orca Whirlpool. Replay the recorded
mainnet examples locally or use an explicit signature for a live RPC check.

```bash
python -m trades.solana_verify --file tests/fixtures/solana/jupiter_shared_accounts_route_v2.json
```

A saved response never establishes finality. Route totals and pool transfers
describe different levels of the same transaction and must not be added together.

[Solana Documentation](docs/solana-adapter.md) ·
[Source Code](trades/adapters/solana.py) ·
[Automated Tests](tests/test_solana_adapter.py)

A service for normalized trade ingestion and deterministic risk assessment using Django 5.2 LTS, Python 3.12/3.13 and PostgreSQL. English · [Русский](README_RU.md).

The API authenticates service Bearer tokens, limits requests and validates monetary input before persistence. Calculations use `Decimal`; decimal JSON values are strings. The application exposes ASGI, while Django ORM transactions run through a thread-sensitive `sync_to_async` boundary. Optional [Redis Streams delivery](docs/events.md) supports [HTTPS webhooks](docs/webhooks.md). See [API v2 and TypeScript SDK](docs/api-v2.md) for trade history and [access policies](docs/identity.md) for permissions.

## Paper trading and risk controls

Run the [paper session](docs/paper-controls.md) with a fresh in-memory database. It simulates SOL/USDC orders, lost acknowledgements, partial fills, cancellation and replacement. The report contains the journal, order states, inventory and execution benchmarks. It cannot move funds or place live orders. [Migration 0010](docs/paper-migration.md) adds three tables to installations using a persistent database.

```bash
uv sync --frozen
uv run --frozen python -m scripts.paper_session
```

## Record a trade and check a Solana swap

[Download the video guide](docs/guide/novatradecore-guide.mp4?raw=true) · **07:14** · [27 chapters and captions](docs/guide/README.md) · [Trade requests and responses](docs/trade-walkthrough.md)

[![Record a purchase, check a sale and reconcile Solana swaps](docs/guide/cover.png)](docs/guide/novatradecore-guide.mp4?raw=true)

NovaTradeCore records fills executed on an exchange. It cannot place orders or move funds. Follow a SOL/USDC purchase at **00:45** and a sale at **01:20**. Inspect retries, risk and history, then explore the dashboard at **02:39**, Solana at **03:10** and cost basis at **05:01**. In VLC, choose **Audio → Audio Track → English**. Russian is the default.

Try the same examples from the repository root with [uv](https://docs.astral.sh/uv/) and Python 3.12 or 3.13.

```bash
uv sync --frozen
uv run --frozen python -m scripts.trade_walkthrough
uv run --frozen python -m scripts.dashboard_walkthrough
```

Open <http://127.0.0.1:8042/dashboard/> and look for two buys, one sell and one high-risk record. Ctrl+C stops the viewer. Each script uses its own temporary database. The RPC demo at **04:14** runs on a separate server. See the [PostgreSQL migration check](docs/paper-migration.md) before upgrading your own instance.

## Accounted fills in 2.1.1

Apply migrations through 0012 with ledger writers paused. Check the [double-entry journal and trial balance](docs/double-entry.md) before resuming writes. See the [release notes](CHANGELOG.md) for the sqlparse security fix, [overload measurements](docs/ingest-overload.md) and [multi-provider Solana verification](docs/finality-controls.md).

[Opt in per exchange](docs/fill-processing.md) to post a fill to a dedicated ledger and record a shadow Risk Engine v2 decision in the same transaction. Standard v1 requests and responses remain unchanged when the feature is off.

## Development setup

Install Docker with Compose v2, `make` and Python 3.12+. Local checks also require [uv](https://docs.astral.sh/uv/); CI uses version 0.12.23.

```bash
git clone https://github.com/Artem7898/novatradecore.git
cd novatradecore
make init       # generates .env secrets without overwriting an existing file
make up         # services, build, explicit release (migrate + collectstatic), then app
```

The API listens at `http://127.0.0.1:8000`. `/health/live/` checks the process; `/health/ready/` checks database and cache access. Development Compose uses source bind mounts and reload. PostgreSQL and Redis are not published externally. Admin users are created explicitly:

```bash
docker compose run --rm web python manage.py createsuperuser
```

`.env` contains secrets and is excluded from Git and the Docker build context. `.env.example` documents configuration without shared default passwords. Do not include `.env` in logs or reports.

## Offline Uniswap V2 reconciliation

Replay saved Ethereum USDC/WETH Swap logs with Python 3.12 or 3.13 from the repository root. This separate [offline tool](docs/dex-adapter.md) preserves the four raw amounts and flags duplicates, conflicting payloads and possible reorganizations. It does not send trades, connect to an RPC provider or compute P&L.

```bash
fixtures=tests/fixtures/uniswap_v2
python -m trades.reconcile_dex "$fixtures/clean.json" --manifest "$fixtures/manifest.json"
```

The synthetic sample contains five records, four unique events and one replay. All four amounts reconcile exactly. Only two trades fit the current API without rounding.

## API

`POST /api/v1/trades/ingest/`

Send `Authorization: Bearer <service-token>` and `Content-Type: application/json`. Use a token configured in `INGEST_API_TOKENS`; do not put credentials in source files or shell history.

```json
{
  "symbol": "SOL/USDT",
  "side": "BUY",
  "price": "150.250000000",
  "quantity": "10.500000000",
  "exchange_id": "binance",
  "trade_id": "example-trade-001"
}
```

Input contract:

- `price` and `quantity` are positive finite decimal **strings** with at most 11 integer and 9 fractional digits (20 total). Exponent notation and a leading sign are rejected. JSON numbers, `NaN`, infinity and out-of-range values are rejected.
- Symbols use `BASE/QUOTE`; supported quotes are `USD`, `USDT` and `USDC`. Identifiers must be nonblank and contain no whitespace; `exchange_id` is limited to 50 and `trade_id` to 100 characters.
- `side` is `BUY` or `SELL`. Unknown fields are rejected.
- `(exchange_id, trade_id)` is the idempotency key. A replay must contain the same trade data.

Responses contain `id`, `symbol`, `side`, `price`, `quantity`, `notional`, `quote_currency`, `risk` and `created_at`. Decimal values are JSON strings. `notional = price × quantity` is the trade value in its quote currency, **not P&L**. The separate [ledger](docs/ledger.md) calculates position cost, realized P&L and fees from explicit accounting inputs. The risk threshold treats USD/USDT/USDC at nominal 1:1 parity; no FX conversion or stablecoin depeg assessment is performed.

Current risk rules add 60 points for notional strictly above 1,000,000 quote units and 40 points for quantity strictly above 10,000. A score of at least 50 is high risk. These simple thresholds need business approval before use in trading decisions.

| HTTP | Meaning |
|---|---|
| 201 | New trade persisted |
| 200 | Identical event already exists |
| 401 | Missing or invalid Bearer token |
| 403 | Access policy denies the request |
| 409 | Existing event key has different trade data |
| 413 | Request body exceeds 64 KiB |
| 422 | Invalid JSON or input contract violation |
| 429 | Client rate limit exceeded; see `Retry-After` |
| 503 | A service dependency is unavailable |

## Environment and checks

`uv.lock` fixes Python dependencies; `package-lock.json` is not used for Python. `dev` is the default dependency group; install the `load` group separately.

```bash
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pyright
uv run --frozen pytest --cov --cov-report=term-missing
uv run --frozen python manage.py makemigrations --check --dry-run --settings=config.settings.test
uv run --frozen pre-commit install
```

Test settings default to isolated SQLite and local cache for fast checks. PostgreSQL-specific behavior requires PostgreSQL tests. Set `TEST_DATABASE_ENGINE=postgresql` and `DATABASE_HOST`, `DATABASE_PORT`, `DATABASE_NAME`, `DATABASE_USER`, `DATABASE_PASSWORD` for a local PostgreSQL instance; the test user needs permission to create a test database. CI runs Python 3.12/3.13 with PostgreSQL 16 and Redis 7 and checks types, formatting, migrations, wheel/Docker builds, dependencies and coverage.

Update dependencies with `uv lock`, then rerun checks. Audit all locked dependencies, including test/load tools, with:

```bash
uv export --frozen --all-groups --no-emit-project --format requirements-txt --output-file /tmp/novatrade-requirements.txt
uv run --frozen pip-audit --disable-pip --no-deps --require-hashes -r /tmp/novatrade-requirements.txt
```

## Production and measurements

Use the separate `docker-compose.production.yml`, a trusted TLS reverse proxy and deployment-specific secrets. Production requires explicit `SECRET_KEY`, `ALLOWED_HOSTS`, `INGEST_API_TOKENS`, database password and `REDIS_URL`. Run migrations through the separate Compose `release` service with a table-owner role before starting the application; the runtime database role is restricted to DML. Production additionally requires `MIGRATION_DATABASE_USER`, `MIGRATION_DATABASE_PASSWORD` and `POSTGRES_ADMIN_PASSWORD`. An existing PostgreSQL volume requires reviewed role provisioning first. Use a maintenance window: pause ingestion and stop all old replicas before migration `0003`; the helper stops only its local Compose web service. Trade records are read-only in admin. The [operations runbook](docs/operations.md) covers deployment, token rotation, backups and rollback limitations.

For load measurements, run `uv sync --frozen --group load`, then `make benchmark`. Set `BENCHMARK_TOKEN` for a remote target; the script can also read `local-ingestor` from the local `.env`. Parameters and output are documented in the [runbook](docs/operations.md#нагрузочные-измерения). Throughput must be measured for the actual deployment, including failures and latency.

The historical `Locust_2026-05-01-14h15_…csv` is retained as audit evidence: 33,711 requests, 15,837 failures (46.98%), p95 270 ms. It describes the old implementation and does not establish current performance. HFT throughput, zero downtime and 15K writes/s are not promised.

[Architecture](architecture.mmd) · [Modernization status and external actions](docs/modernization.md)

## Documentation

The detailed documentation is in Russian and describes the implemented behavior:

| Guide | Contents |
|---|---|
| [Documentation index](docs/README.md) | Reading paths, repository map and scope |
| [Architecture](docs/architecture.md) | Modules, request flow, transactions, data model and limitations |
| [API reference](docs/api.md) | Authentication, payloads, responses, errors and retries |
| [Configuration](docs/configuration.md) | Environment variables, settings, credentials and security controls |
| [Development and testing](docs/development.md) | Frozen environments, checks, integration tests and CI |
| [Operations](docs/operations.md) | Deployment, migrations, backups, health and load measurements |
| [Security policy](SECURITY.md) | Supported versions and private reporting |
| [Dependencies and pull requests](docs/dependency-management.md) | Update policy and review of the open dependency PRs |
| [Modernization](docs/modernization.md) | Completed changes, infrastructure actions and decisions after measurements |
| [Changelog](CHANGELOG.md) | Recorded changes and client-facing compatibility notes |

Supported Python versions are **3.12 and 3.13** (`>=3.12,<3.14`). Runtime dependencies, development tools and optional load tools are declared in `pyproject.toml`. Keep the lockfile when installing or building; do not replace security checks with ignored advisories.

## License

NovaTradeCore is licensed under the [MIT License](LICENSE).

Copyright © 2026 Artem Alimpiev ([ORCID](https://orcid.org/0009-0007-6740-7242)).

[Position accounting, cost basis and explicit FX](docs/ledger.md) are available through the separate reconcile_book management command.

[Dashboard](docs/dashboard.md) · [Telemetry](docs/telemetry.md) · [Audit](docs/risk-audit.md) · [Service objectives](docs/slo.md)

## Capacity and recovery

See [measured capacity and drill results](docs/capacity.md) before sizing production.

For the authenticated v1 trade endpoint, the [300 requests/s profile](docs/ingest-capacity.md) recorded **27,000 HTTP 201 responses and zero 503s** in the 30 s and 60 s trials. At 310 requests/s it completed 309.98 writes/s including the final response. The report explains the strict throughput check, database reconciliation, settings and rollback. The standard client quota stays at 300 per **minute**.

Reproduce on an isolated Linux host with Docker, the pinned PostgreSQL and Redis images and Node.js 20+.

```bash
uv sync --frozen
uv run --frozen python scripts/capacity_lab.py --extended --output capacity-run.json
```
