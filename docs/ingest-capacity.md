# Trade ingestion at 300 requests/s · Приём 300 сделок/с

[HTTP 503 diagnosis and updated limits · Причины HTTP 503 и новые ограничения](ingest-overload.md)

[Five-minute endurance test and migration check · Пять минут под нагрузкой и проверка миграции](ingest-soak.md)

**15 December 2026 UTC · POST `/api/v1/trades/ingest/`** · [English](#english) · [По-русски](#русский) · [Video / Видео, 06:25](guide/README.md)

| Run / Серия | Sent/s | s | 201 / Total | 503 | 201/s | p50 / p95 / p99 (ms) | 201 in window |
|---|---:|---:|---:|---:|---:|---:|---:|
| A · normal | 100 | 12 | 1,200 / 1,200 | 0 | 99.9816 | 9 / 13 / 18 | 1,199 |
| A · peak | 300 | 30 | 7,047 / 9,000 | 1,953 | 231.8254 | 700 / 870 / 957 | 6,890 |
| A · recovery | 30 | 5 | 150 / 150 | 0 | 30.0000 | 11 / 19 / 98 | 150 |
| B · normal | 100 | 12 | 1,200 / 1,200 | 0 | 100.0000 | 5 / 7 / 12 | 1,200 |
| B · peak | 300 | 30 | 9,000 / 9,000 | 0 | 299.9884 | 4 / 7 / 9 | 8,999 |
| B · repeat | 300 | 60 | 18,000 / 18,000 | 0 | 299.9882 | 5 / 12 / 41 | 17,999 |
| B · headroom | 310 | 30 | 9,300 / 9,300 | 0 | 309.9834 | 4 / 7 / 14 | 9,299 |
| B · recovery | 30 | 5 | 150 / 150 | 0 | 30.0000 | 5 / 7 / 19 | 150 |
| C · normal | 100 | 12 | 1,200 / 1,200 | 0 | 100.0000 | 5 / 7 / 32 | 1,200 |
| C · peak | 300 | 30 | 9,000 / 9,000 | 0 | 299.9930 | 4 / 7 / 31 | 8,999 |
| C · repeat | 300 | 60 | 18,000 / 18,000 | 0 | 299.9864 | 4 / 8 / 23 | 17,999 |
| C · headroom | 310 | 30 | 9,300 / 9,300 | 0 | 309.9766 | 4 / 7 / 23 | 9,299 |
| C · recovery | 30 | 5 | 150 / 150 | 0 | 30.0000 | 6 / 35 / 54 | 150 |

- **A** · [Before / До](measurements/ingest-before.json) · [master at 88ac1ab](https://github.com/Artem7898/novatradecore/commit/88ac1ab45f0453834eb151f940f21d3557070d73), merged PR #34.
- **B** · [First optimized run / Первый замер после оптимизации](measurements/ingest-after.json) · Demo dashboard and video, 21:21–21:23 UTC.
- **C** · [Final repeat / Контрольный замер](measurements/ingest-final.json) · Same profile, including the pending request limit and cancellation while waiting.

## English

**Every request at 300/s succeeded in both optimized trials and their repeats.** Across four windows, 54,000 unique submissions produced 54,000 HTTP 201 responses, 54,000 trades and 54,000 risk decisions. In the comparable 30-second windows, 503s fell from 1,953 (21.7%) to zero. No retries or deferred acknowledgements were used. Under a separate 310/s load, both trials exceeded 300 committed trades/s and met all four [SLO thresholds](slo.md).

**Read the last two columns together with 201/s.** Latency starts at the scheduled send time and includes client delay and response validation. Percentiles cover successful requests. Throughput divides successes by the greater of scheduled duration and actual elapsed time, including drain. In B, the last response arrived 1.16 ms and 2.37 ms after the respective 30 s and 60 s windows. The client correctly reports under 300/s for both. The full-suite flag stays false when any peak misses the strict minimum. A successful headroom run does not change an earlier result. The 100/s and recovery stages are below 300 by design. Evaluate those by status, rows and latency.

**What changed.** Django's standard ASGI path crosses between the event loop and synchronous operations. In the new profile, one thread runs the middleware, authentication, validation and transactional write for each v1 POST. A semaphore keeps excess work outside the executor. At most 64 requests per process can upload or wait for a slot. Disconnected queued callers are dropped. An active transaction retains its slot until cleanup. Retry an ambiguous result with the same event key and payload. One atomic Redis call per counter preserves shared keys, TTL and quotas. Redis needs EVAL, SET and INCR. Storage, queue or quota-service failures can still return 503. A valid but over-quota request returns 429.

**Scope.** A and B compare a bundle of changes. Individual speedups cannot be inferred. All runs used one host limited to four CPUs, three Uvicorn processes on separate loopback ports (64 concurrent connections/tasks limit each), Python 3.12.14, Django 5.2.20, PostgreSQL 16.15 with migration 0010, Redis 7.4.11 and Node 24.22.3. PostgreSQL insert-on-conflict and pools of up to eight connections per process were active throughout. Pool waiting limit 16, timeout 2 s. Each lab started with a fresh database and cache, 2 s of warmup at 30/s, one bearer client with a test quota of 200,000/60 s, seven markets, both sides and a high-risk event every 23 requests. The unchanged [generator](../scripts/capacity.mjs) checks response fields. Each stage reconciles committed row counts by run ID. The test omits external TLS, tenant policy, optional access audit and outbox. It measures ingestion only. This is a short single-host test, with no live orders or funds.

## Русский

**При подаче 300/с все четыре серии после изменений прошли без ошибок.** На 54 000 уникальных запросов получено 54 000 ответов HTTP 201. В PostgreSQL записаны 54 000 сделок и столько же решений по риску. В сопоставимых сериях по 30 с число 503 снизилось с 1 953 (21,7%) до нуля. Автоматических повторов нет. При подаче 310/с оба прогона подтвердили более 300 успешных записей/с с одновременным выполнением [всех четырёх критериев](slo.md).

**Как читать таблицу.** Sent/s — заданный поток, s — длительность, 201/s — число успешных записей за фактическое время с ожиданием последнего ответа, 201 in window — сколько ответов проверено до конца окна. Задержка отсчитывается от планового момента отправки, перцентили рассчитаны по успешным ответам. В серии B последние ответы вышли за границу 30 и 60 с на 1,16 и 2,37 мс. Обе скорости ниже строгого порога 300/с. Общий `passed` остаётся ложным при провале хотя бы одного пикового окна. Успех при 310/с оценивается отдельно. На этапах 100/с и восстановления 30/с проверяйте ответы, записи и задержки.

**Изменения.** В профиле приёма один поток выполняет middleware Django, проверку прав, валидацию и запись в транзакции. Приём и выдача HTTP остаются в цикле ASGI. До 64 запросов на процесс могут одновременно загружать тело или ждать свободный поток. Отключение клиента в очереди отменяет ожидание. Начатая транзакция может завершиться после отключения. При неясном результате повторите исходный ключ и данные. Для каждого счётчика нужна одна атомарная операция Redis с правами EVAL, SET и INCR. Сохраняются ключи, срок действия и квоты. При исчерпании квоты действует 429. Отказ БД, Redis или переполнение очереди по-прежнему могут дать 503.

**Условия.** Измерен суммарный эффект изменений. Стенд общий для генератора, приложения и БД, квота 4 CPU. Три процесса Uvicorn на отдельных локальных портах с лимитом 64, Python 3.12.14, Django 5.2.20, PostgreSQL 16.15 на схеме 0010, Redis 7.4.11 и Node 24.22.3. Во всех сериях включены `NOVA_PG_INSERT` и пулы до восьми соединений на процесс, очередь пула до 16, ожидание до 2 с. У каждого прогона новая БД и кэш, прогрев 2 с по 30/с. Один клиент с Bearer-токеном и лабораторной квотой 200 000 за 60 с. Семь рынков, покупки и продажи, каждое 23-е событие с высоким риском. [Генератор](../scripts/capacity.mjs) сверяет поля ответов, стенд считает строки в БД по идентификатору серии. Внешний TLS, политика арендаторов, аудит доступа и outbox в замер не входят. Проверялся только учёт совершённых сделок на одном узле. Ордера на биржу не отправлялись.

## Reproduce · Повторить

Use an isolated Linux host with a local Docker daemon at `/var/run/docker.sock`, Node.js 20+, uv, Python 3.12 and free ports 9406–9408. The [lab](../scripts/capacity_lab.py) starts temporary loopback-only resources. Choose unused output names. The baseline switch disables both new options on the current branch. For an exact A replay, copy the lab script into a clean checkout of 88ac1ab.

Нужен изолированный Linux-стенд с локальным Docker, Node.js 20+, uv, Python 3.12 и свободными портами 9406–9408. Стенд создаёт временные локальные ресурсы. Укажите новые имена файлов. Флаг `--baseline` отключает две новые настройки в текущем коде. Для повтора исходной версии A скопируйте скрипт стенда в отдельную рабочую копию 88ac1ab.

```bash
uv sync --frozen --python 3.12
awk '$1 == "image:" {print $2}' docker-compose.yml | xargs -n1 docker pull
uv run --frozen python scripts/capacity_lab.py --baseline --output before.json
uv run --frozen python scripts/capacity_lab.py --workers 4 --redis-counter --extended --output after.json
```

Exit code 0 indicates that measurement completed. Inspect `complete`, `passed`, `failed_stages`, `runs.*.codes`, `rows` and `tail_ms`. Код 0 означает завершение измерения. Проверяйте критерии в JSON. У первого отчёта B поле `failed_stages` ещё отсутствует.

## Enable and roll back · Включение и откат

The [optional overlay](../docker-compose.capacity.yml) applies to an existing, migrated production stack with its own secrets and trusted ingress. It uses three processes sharing a single port. The Uvicorn limit is now 96 per process. The measurements above used 64. Recheck load balancing on your host. Allow up to 24 database connections per web replica plus a separate budget for operations. The default **300 per minute** permits only 5/s on average. A client sending 300/s needs at least 18,000 per 60 s and sufficient tenant quota. Adjust approved quotas before rollout. Do not copy the lab quota to production.

[Дополнительный файл Compose](../docker-compose.capacity.yml) применяется поверх настроенного стека после миграций, с собственными секретами и доверенным входным прокси. Три процесса используют общий порт. Проверьте распределение нагрузки и выделите до 24 соединений БД на реплику web плюс резерв для обслуживания. Стандартные **300 в минуту** дают в среднем 5/с. Для клиента с 300/с согласуйте минимум 18 000 запросов за 60 с и достаточный лимит арендатора. Лабораторная квота для рабочего контура не предназначена.

```bash
docker compose -f docker-compose.production.yml -f docker-compose.capacity.yml config --quiet
docker compose -f docker-compose.production.yml -f docker-compose.capacity.yml up -d --build --no-deps web
curl -fsS http://127.0.0.1:8000/health/ready/
```

Canary first. Check TLS, audit, outbox, p95/p99, 429s, 503s and database rows under your actual traffic mix. To roll back, restore previous quotas and recreate web with the base file. No migration is required for this change.

Начните с одной реплики. Проверьте TLS, аудит, outbox, p95/p99, ответы 429 и 503 и количество записей при рабочей нагрузке. Для отката верните прежние квоты и пересоздайте web с базовым файлом. Миграции для этого изменения не требуются.

```bash
NOVA_INGEST_WORKERS=0 NOVA_REDIS_COUNTER=false docker compose -f docker-compose.production.yml up -d --no-deps --force-recreate web
```
