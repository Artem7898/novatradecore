# Read-only trade dashboard

Open `/dashboard/` after signing in with an active Django staff account
that has the `trades.view_trade` permission. The page and its JSON data
endpoint accept GET requests. Responses carry `Cache-Control: no-store`.

## Access and demo mode

The dashboard aggregates all exchanges. API scopes do not narrow this view.
Use the [scoped history endpoint](api-v2.md) for tenant-specific access.
The [Solana examples endpoint](solana-demo.md) supports a separate, opt-in
POST for RPC verification. The chart endpoint accepts GET only.

The default setting is `NOVA_DEMO_DASHBOARD=false`. In an isolated environment
with synthetic data, setting it to `true` also grants anonymous readers access
to the page and aggregate API. A signed-in account still needs the staff flag
and permission. The HTML template receives a boolean `demo` flag.

Leave demo mode disabled on deployments with real trades. Counts, symbols,
turnover and service metrics can reveal business activity. The endpoint
does not include trade IDs, exchange IDs, individual risk reasons, ledger
accounts, customer names or credentials.

## Select a window

Call `/dashboard/data/?days=7` to retrieve JSON. Choose either `days` or
`minutes=60`. Omit both for the default seven days. Combining them or repeating
a parameter returns 400. The database filter
uses the recorded trade creation time and includes both the start of the
first bucket and the instant in `as_of`. Timestamps after that instant are
excluded.

| Value | UTC buckets in chronological order | Labels |
|---|---|---|
| `minutes=60` | Previous 29 two-minute intervals and the current partial interval | `HH:MM` |
| `days=1` | Previous 23 hours and the current partial hour | `HH:00` |
| `days=7` | Previous six dates and today through the current instant | `DD.MM` |
| `days=30` | Previous 29 dates and today through the current instant | `DD.MM` |

Every window includes zero-filled gaps. At 02:37 UTC, the one-day
series begins at 03:00 UTC on the previous date and ends with the partial
02:00 bucket. Browser time zones do not affect these labels.

## Response fields

| Field | Meaning |
|---|---|
| `days` or `minutes`, plus `as_of` | Selected window and ISO 8601 cutoff in UTC ending in `Z`. The one-hour view returns `minutes: 60` and omits `days`. |
| `total`, `buys`, `sells`, `high_risk` | Counts across all symbols. High risk uses the stored flag. |
| `turnover` | One row per quote currency, ordered by currency. Each row contains `currency` and the sum of stored notionals as a fixed-point `amount` string. |
| `series` | Each row contains `label`, `total` and `high_risk`. The totals sum to the full window count. |
| `symbols` | Up to eight rows with `symbol`, `total` and `high_risk`, ordered by count descending and then by symbol ascending. |
| `metrics` | Process-local numeric readings from [telemetry](../trades/telemetry.py). These are independent of the trade window. |

All trade charts share one grouped database query. Keep USD, USDT and USDC
amounts separate. No exchange rate is assumed. PostgreSQL aggregates its
stored numeric values directly. SQLite tests rely on its more limited
decimal precision.

Process counters reset when the serving worker restarts, and different
workers can report different counts. The p95 latency statistic covers the
latest 1,024 HTTP requests in that worker.

## Response codes and tests

Authorized requests return 200. Unknown parameters, repeated `days` or
unsupported values return 400. Missing access returns 403. Other HTTP
methods return 405.

Run the view tests with `python -m pytest tests/test_dashboard.py --no-cov`.
They check access for different roles, UTC boundaries, missing intervals,
currency separation, symbol ranking, telemetry and the one-query aggregation.

## Последний час

Параметр `?minutes=60` группирует сделки по 30 двухминутным интервалам UTC, включая незавершённый. Значения очереди и задержки без наблюдений обозначены прочерком. В демонстрационном режиме вкладка метрик отдельно показывает [исторический нагрузочный тест](capacity.md).

## Расчёты в режиме демонстрации

Вкладка показывается при NOVA_DEMO_DASHBOARD=true. Переключатели показывают встроенные результаты на учебных данных. Для воспроизведения используйте `uv run --frozen pytest tests/test_dashboard.py -k lab_snapshot` с тестовой PostgreSQL. Для пересборки на отдельной лабораторной PostgreSQL после миграций выполните `DJANGO_SETTINGS_MODULE=config.settings.production uv run --frozen python -m scripts.demo_report` с настройками стенда. Команда использует dry-run учётного слоя и теневой анализ риска. Страница не принимает произвольные данные и не изменяет позиции или правила.
