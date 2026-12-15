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

## Capacity results in demo mode

Open `/dashboard/#service` in the isolated demo. The table compares the
[baseline](measurements/ingest-before.json) with the [three validation runs](measurements/ingest-after.json)
on 15 December 2026 UTC. The client counted successful HTTP 201 responses
through the final reply. Both 300 requests/s runs accepted every submission.
The final replies arrived 1.16 and 2.37 ms beyond their windows, leaving
throughput slightly below 300/s. Only the 310 requests/s run passed all
thresholds. The combined check requires every peak run to pass.

The [measurement report](ingest-capacity.md) describes the setup. Expand the
archive to see the [earlier lab results](capacity.md). These fixed results
stay separate from the current worker counters and the selected trade window.

## Response codes and tests

Authorized requests return 200. Unknown parameters, repeated `days` or
unsupported values return 400. Missing access returns 403. Other HTTP
methods return 405.

Run the view tests with `python -m pytest tests/test_dashboard.py --no-cov`.
They check access for different roles, UTC boundaries, missing intervals,
currency separation, symbol ranking, telemetry, the one-query aggregation
and consistency between the demo capacity table and saved client reports.

## Последний час

Параметр `?minutes=60` группирует сделки по 30 двухминутным интервалам UTC, включая незавершённый. Значения очереди и задержки без наблюдений обозначены прочерком.

## Контроль пропускной способности

В демонстрационном режиме на вкладке «Метрики» показаны [замеры приёма сделок](ingest-capacity.md) за 15 декабря 2026 года. При подаче 300 запросов/с в течение 30 секунд число ответов HTTP 201 выросло с 7 047 до 9 000, а число ответов HTTP 503 снизилось с 1 953 до нуля. Повтор за 60 секунд дал 18 000 ответов HTTP 201. В обеих сериях последний ответ пришёл после окончания окна, поэтому скорость с учётом ожидания составила 299,9884 и 299,9882 записи/с.

При подаче 310 запросов/с скорость успешной записи составила 309,9834/с. Только в этой серии выполнены все критерии. Для общей приёмки требуется прохождение каждой пиковой серии. [Ранний замер](capacity.md) сохранён в раскрывающемся архиве. Обновление страницы меняет текущие счётчики процесса, результаты нагрузочных тестов остаются прежними.

## Расчёты в режиме демонстрации

Вкладка показывается при NOVA_DEMO_DASHBOARD=true. Переключатели показывают встроенные результаты на учебных данных. Для воспроизведения используйте `uv run --frozen pytest tests/test_dashboard.py -k lab_snapshot` с тестовой PostgreSQL. Для пересборки на отдельной лабораторной PostgreSQL после миграций выполните `DJANGO_SETTINGS_MODULE=config.settings.production uv run --frozen python -m scripts.demo_report` с настройками стенда. Команда использует dry-run учётного слоя и теневой анализ риска. Страница не принимает произвольные данные и не изменяет позиции или правила.
