# Changelog

## 2.1.1

### Security

- Require sqlparse 0.6.1 or newer to address CVE-2026-112307 in the v2.1.0 distribution. The lockfile fix from #38 now also applies to wheel installations.
- Include the updated uv 0.14.0 Docker build stage from #37.

### Upgrade and operations

- Pause ledger writers and apply migration 0012. It backfills [paired debit and credit entries](docs/double-entry.md) from historical movements and protects posted data in PostgreSQL. Run `manage.py trial_balance --account ACCOUNT` before resuming. Keep existing v1 clients and opt-in fill routing.
- Compare committed [v1 and shadow v2 decisions](docs/risk-v2.md) in Prometheus and with `manage.py compare_risk`. Risk v2 stays advisory.
- Support opt-in [independent Solana observations](docs/finality-controls.md) across distinct RPC hosts. Contradictory sources cannot establish a rollback.
- Reserve Uvicorn connection headroom in the optional capacity profile and count queue rejections. See [overload measurements and remaining limits](docs/ingest-overload.md) and the [24–72 hour test procedure](docs/ingest-soak.md).
- Exercise [automatic PostgreSQL failover](docs/automatic-failover.md) and [Redis recovery](docs/redis-recovery.md) in disposable local environments.
- Publish packages and checksums from CI-verified master tags using [GitHub Actions](docs/release.md).

## 2.1.0

### Execution controls and accounting

- Report a disappeared Solana instruction or a corroborated missing status consistently on recheck. Preserve the event fingerprint and distinguish RPC failures from rollback evidence.
- Support owner-specific short limits per instrument. Existing scalar budgets still work when a schedule is absent.
- Add opt-in [accounted ingestion](docs/fill-processing.md) with automatic long-only postings and shadow Risk Engine v2. Migration 0011 adds two tables without changing historical trades or the default v1 response.
- Test worker retries, error handling, cleanup and delivery. Add [sustained load measurements](docs/ingest-soak.md) and a separate HTTPS test for the complete accounting and notification path.

### Trade ingestion at 300 requests/s

- Add an opt-in worker pool for v1 POST, an atomic Redis rate counter and a [Compose overlay](docker-compose.capacity.yml). Standard quotas and settings stay in place. No schema change.
- Add an isolated [capacity lab and before/after report](docs/ingest-capacity.md) with status counts, client latency and PostgreSQL reconciliation. The initial two 300/s runs with the profile enabled completed 27,000 writes without an HTTP error.
- Update the demo metrics, chapter 25 of the bilingual guide and both caption tracks. Preserve the earlier benchmark as a historical comparison.

### Paper orders and venue controls

- Add an isolated [paper session](docs/paper-controls.md) with idempotent limit orders, partial fills, two-phase replacements and a versioned event log. [Migration 0010](docs/paper-migration.md) adds three tables. Existing trade ingestion, history and inventory paths are unchanged.
- Add market and FX checks, approved limit hierarchies, position and cash reservations, risk scenarios, a paper venue, signing interfaces and local rollout controls.
- Add reconciliation and trade review, quote archiving and [read-only Solana and Ethereum checks](docs/finality-controls.md) with per-event rechecks. No live order routing, transfers or regulatory filing.

### Walkthrough and upgrades

- Replace the old demo and three lessons with one [27-chapter video guide](docs/guide/README.md) with Russian and English narration, subtitles and a chapter index.
- Add a [seven-request exercise](docs/trade-walkthrough.md) and a read-only local dashboard. Both use temporary databases.
- Document [clean installation and migration from 0004 to 0009](docs/migration-check.md) on PostgreSQL 16, including row comparisons and runtime grants.

### Test environment

- Add an optional PostgreSQL insert path and document the failed 300 RPS gate. Include recorded accounting and risk comparisons, dashboard templates and public Solana examples in the package.
### Operations and repeatability

- Check generated inputs, rollback during lock contention and offline replay latency. Document proposed retention, access review, incident roles and evidence.
### API and clients

- Publish the OpenAPI contract and TypeScript sandbox. Add scoped, cursor-paginated v2 trade history.
### Risk evaluation

- Backtest versioned pre- and post-trade risk limits, FX, manual review and stop rules offline. Live v1 scoring is unchanged.
### Access controls

- Verify scoped API keys and RS256 access tokens, add optional TLS enforcement and file-backed credentials, and persist protected REST receipts with migration 0009. PyJWT with cryptography performs signature verification.

### Delivery

- Add opt-in transactional outbox and a Redis Streams worker in 0007. Track bounded retries of signed risk and conflict webhooks in 0008. Delivery is at least once.
### Capacity and recovery

- Add opt-in bounded psycopg pooling, a local HTTP workload, and separate recovery, canary and partition experiments. The 300/s target remains open.

### Monitoring and audit

- Add an aggregate dashboard, opt-in Solana rechecks, request correlation, trace spans, Prometheus rules, and a protected risk-decision journal in migration 0006.

### Accounting

- Add versioned long-only books, FIFO, LIFO, average cost, explicit FX and atomic balance reconciliation in migration 0005. The v1 trade endpoint has no automatic posting.

### Solana

- Add read-only mainnet finality checks and separate Jupiter v6 routes from Raydium, Meteora and Orca swap legs. Keep the offline WSOL/USDC interface and include a reason with every verification status.

### Security

- Add a [security policy](SECURITY.md), a private reporting contact and a [dependency update procedure](docs/dependency-management.md).
- Raise the minimum and locked Django version to 5.2.20 on the 5.2 LTS branch. Keep hash checks and all dependency groups in the audit.
- Add regression tests for production HTTPS, proxy trust, browser headers and HSTS settings.

### Maintenance

- Update Psycopg and its binary distribution to 3.3.10, Pydantic to 2.14.4, pydantic-core to 2.50.5 and urllib3 to 2.8.1. Align Ruff and its pre-commit hooks on 0.17.7.
- Use Python 3.12.15 for both Docker stages. Pin checkout to v7.0.1 without persisting credentials, check the lockfile before installation and run a Django smoke check inside the built image.

### Added

- Add a standalone, offline Uniswap V2 USDC/WETH decoder and deterministic replay CLI with synthetic fixtures. Preserve raw amounts, verify exact values and flag conflicts, possible reorganizations and API precision limits.

### Documentation

- Add a bilingual training course in three sequential MP4 files with 29 chapters and a local VLC playlist.
- Add a 92-second walkthrough with English and Russian narration, captions and commands for local ingestion and offline Uniswap V2 replay.
- Make `README.md` the complete English overview and retain the Russian overview as `README_RU.md`. Keep `README_EN.md` as a compatibility link.
- Add a documentation index and guides for architecture, the data model, API contracts, configuration, local development, testing, deployment and dependency updates.
- Expand the operations runbook and document the purpose and review requirements of existing dependency pull requests.
- Start this changelog from the recorded project history.

## 2026-12-08 — Maintenance

### Security

- Update the locked transitive dependency `filelock` from `4.2.6` to `4.3.3` to address the advisories reported by the dependency audit. Keep the all-groups, hash-checked audit enabled without advisory exclusions. ([#23](https://github.com/Artem7898/novatradecore/pull/23))

### Build

- Update the Docker builder's uv image from `0.12.23` to `0.13.12`. The uv version selected by the GitHub workflows remains `0.12.23`. ([#21](https://github.com/Artem7898/novatradecore/pull/21))

## 2026-11-04 — Maintenance

### Dependencies

- Restrict automatic Dependabot updates of the Docker Python image to the selected patch series. Minor and major Python transitions require coordinated review of the project constraints, image and CI matrix. ([#10](https://github.com/Artem7898/novatradecore/pull/10))

## 2.0.0 — 2026-11-01

The modernization was merged in [#1](https://github.com/Artem7898/novatradecore/pull/1).

### Breaking API and data changes

- Require configured service Bearer tokens and apply admission limits per configured client.
- Accept positive, finite price and quantity values as plain decimal JSON strings with at most 11 integer and 9 fractional digits; reject unsupported symbols, unknown fields and malformed identifiers.
- Return exact `notional = price × quantity` and `quote_currency`. Retain historical `pnl` in storage only; the service does not calculate or return profit, position cost basis or fees.
- Restrict quote markets to USD, USDT and USDC with nominal 1:1 treatment for the simple risk thresholds.
- Use `(exchange_id, trade_id)` as the event key. Return `201` for a new trade, `200` for an identical replay and `409` for a conflicting replay.
- Introduce financial data validation/backfill, database constraints and the symbol/time index migration. Existing installations require a backup, data preflight and a maintenance window before migration `0003`.

### Application and security

- Share transactional ingestion between the HTTP adapter and bounded internal batches; keep Django ORM transactions on a thread-sensitive synchronous boundary.
- Add deterministic Decimal risk calculations and preserve reasons with persisted trade assessments.
- Make trade administration read-only; add liveness and database/cache readiness endpoints.
- Validate production credentials and configuration, fail closed on admission-cache failures and redact dependency errors in HTTP responses and logs.

### Development and delivery

- Adopt Django 5.2 LTS, supported Python 3.12/3.13 environments, `pyproject.toml` dependency groups and `uv.lock`.
- Add regression, property-based and PostgreSQL/Redis integration tests; configure Ruff, strict Pyright, Bandit, dependency auditing and pre-commit hooks.
- Add CI for both supported Python versions, migration-state checks, coverage, wheel inspection, dependency auditing and Docker builds.
- Separate development and production Compose setups, migration and runtime database roles, and the explicit release step; run the application image without root privileges.
- Add an authenticated benchmark that records successful throughput, failures and latency without asserting a production capacity target.

## 1.0.0 — 2026-05-01

- Initial repository implementation of trade ingestion, risk services, Django models, Docker configuration and a Locust workload. Version `1.0.0` is present in the initial project metadata.
- The retained Locust CSV describes this historical implementation, including failed requests; it is not a benchmark of version `2.0.0`.

Future changes should be added under **Unreleased**, grouped by their effect. On release, record the actual version/date and explain API or migration incompatibilities. Open pull requests are proposals and are not completed changes.
