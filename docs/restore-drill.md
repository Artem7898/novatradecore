# PostgreSQL. Восстановление и проверка секционирования

[Эксплуатация](operations.md) · [Цели надёжности](slo.md)

**15 декабря 2026 года, 19:42:43 UTC.** На изолированном стенде PostgreSQL 16.15 из логической копии восстановлены все 9 003 строки. Повторный дамп подтвердил содержимое 16 таблиц и состояние 13 последовательностей. Для текущего контракта сделок безопаснее сохранить обычную таблицу. В эксперименте секционирование по месяцам нарушило уникальность события между разделами.

## Что измерили

Из работающей БД читали только через `pg_dump` в режиме `default_transaction_read_only=on`. PostgreSQL продолжал принимать записи. Восстановление выполнили в новую БД из `template0` на том же тестовом экземпляре с уже созданными ролями. Длительности включают запуск команд через Docker. Это один замер по монотонным часам.

| Этап | Секунды |
|---|---:|
| `pg_dump` в custom format | 0,562 |
| Создание БД и настройка доступа | 0,538 |
| `pg_restore --single-transaction --exit-on-error` | 0,597 |
| От начала создания БД до завершения восстановления | 1,134 |
| От начала создания БД до окончания повторного дампа и сверки данных | 2,032 |

Последние две строки показывают накопленное время. Проверки Django и эксперимент с индексами выполнены позже. Архив занимает **474 978 байт**, восстановленная БД до эксперимента — **12 950 551 байт**. SHA-256 исходного архива равен `c2946a4fb03d2fb1e1184b2a75a7378684ebcf9281e6a243db5656d093196900`.

### Целостность

Для каждой таблицы из обоих дампов извлекли строки `COPY` командой `pg_restore --data-only --file=-`, отсортировали как байты с сохранением повторов и завершающего LF, сравнили число строк и SHA-256 конкатенации. Отдельно сравнили отсортированные команды `setval` для последовательностей. Сравнение идёт с конкретным снимком исходной БД. Последующие записи живого стенда в него не входят.

| Таблица | Строк в обоих дампах | SHA-256 строк COPY |
|---|---:|---|
| `trades_trade` | 5 848 | `51cd96d584186a85e609a6ca93c7edc5203d3ad05d15b2f751621786bbca506b` |
| `trades_riskdecision` | 3 061 | `07ab17ab4bddd331b64b4f25a810970f9e664f0ab7b5c6d1bf6aa2a4bc0dfbff` |
| `trades_ledgerentry` | 5 | `9016d3a8d47d9cae6c558ed44035b1eb82873f602c807c3250deff59af1fcf6f` |
| `django_migrations` | 24 | `b8486a95a5d43b75eb9cb6dd5855f150483390e06658c56d158d3de209e5e514` |

- **Схема.** Все 16 таблиц в `public` принадлежат роли владельца. Применены миграции `trades` от `0001` до `0006_risk_decision`. Команды `migrate --check` и `validate_trade_data` завершились с кодом 0. Нет невалидных или неготовых индексов и непроверенных ограничений.
- **Сделки.** Нет повторов `(exchange_id, trade_id)` и отклонений `notional` от произведения `price * quantity`. Повтор одной сделки через `IngestTradeService.persist` вернул тот же UUID и `created=False`. Изменение стороны при том же ключе вызвало `TradeConflictError`.
- **Аудит.** Повторный расчёт всех 3 061 решений по сохранённым входам и сверенным порогам `nominal-v1` воспроизвёл балл, флаг и причину. Связи со сделками целы. У 2 787 сделок до миграции `0006` нет снимка решения. После миграции таких пропусков 0. Триггер `trades_guard_decision` включён. Роль приложения имеет `SELECT` и `INSERT` на таблице аудита, права `UPDATE`, `DELETE` и `TRUNCATE` отсутствуют.
- **Книга.** Одна книга FIFO, номера событий 1–5 без пробелов, две позиции и два лота. Количество и стоимость лотов сходятся по каждой позиции. Повтор пяти событий в транзакции с откатом вернул пять сохранённых отчётов с `replay=True`. Это проверка идемпотентности, отдельная от пересборки книги с нуля.

## Как повторить восстановление

Используйте только изолированный стенд, заранее созданные роли и доверенный архив. Не подключайте писателей к новой БД до завершения сверки. Для примера ниже задайте во внешней конфигурации libpq профиль подключения к стенду с доступом к резервному копированию и созданию БД. Укажите имя исходной базы в `SOURCE_DB`, роли владельца и приложения в `OWNER_ROLE` и `APP_ROLE`. Запускайте в защищённом каталоге вне репозитория. Пароли в командной строке не нужны.

```bash
set -euo pipefail
umask 077
: "${PGSERVICE:?}" "${SOURCE_DB:?}" "${OWNER_ROLE:?}" "${APP_ROLE:?}"
work=$(mktemp -d ./drill.XXXXXXXX)
cd "$work"
target="ntc_restore_$(date -u +%Y%m%d_%H%M%S)_$$"
PGOPTIONS='-c default_transaction_read_only=on' pg_dump -Fc --lock-wait-timeout=3000 \
  --dbname="$SOURCE_DB" --file=source.dump
sha256sum source.dump > source.sha256
sha256sum --check source.sha256
createdb --maintenance-db=postgres -T template0 -O "$OWNER_ROLE" "$target"
psql -Xq -v ON_ERROR_STOP=1 -d "$target" -v db="$target" \
  -v owner="$OWNER_ROLE" -v app="$APP_ROLE" <<'SQL'
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"owner", :"app";
SQL
pg_restore --single-transaction --exit-on-error -d "$target" source.dump
PGOPTIONS='-c default_transaction_read_only=on' pg_dump -Fc -d "$target" -f restored.dump
printf 'Restored database %s\n' "$target"
```

Для небольшого стенда выполните сверку в том же каталоге. Скрипт держит содержимое одной таблицы в памяти. Для большого архива используйте внешнюю сортировку на защищённом диске.

```python
import hashlib
import subprocess


def digest(lines):
    return len(lines), hashlib.sha256(b"".join(sorted(lines))).hexdigest()


def manifest(path):
    tables, sequences = {}, []
    with subprocess.Popen(["pg_restore", "--data-only", "--file=-", path], stdout=subprocess.PIPE) as proc:
        for line in proc.stdout:
            if line.startswith(b"COPY "):
                key = line.split()[1]
                rows = []
                for row in proc.stdout:
                    if row == b"\\.\n":
                        break
                    rows.append(row)
                else:
                    raise ValueError("Incomplete COPY")
                if key in tables:
                    raise ValueError("Repeated COPY")
                tables[key] = digest(rows)
            elif line.startswith(b"SELECT pg_catalog.setval("):
                sequences.append(line)
        if proc.wait() or b"public.trades_trade" not in tables:
            raise ValueError("Invalid archive")
    return tables, digest(sequences)


source = manifest("source.dump")
if source != manifest("restored.dump"):
    raise SystemExit("Restore comparison failed")
print(len(source[0]), "tables matched,", source[1][0], "sequences matched")
```

Из корня приложения с настройками **восстановленной** БД выполните `python manage.py migrate --check` и `python manage.py validate_trade_data`. Повторите проверки сделок, аудита и книги выше. Любое расхождение, лишние права или ошибка восстановления блокируют переключение. Сохраните архив, журнал, контрольные суммы и проблемную копию для разбора.

## Индексы и секционирование

На восстановленных 5 848 строках после `ANALYZE` поиск события через `trade_exchange_event_unique` вернул одну строку за три обращения к буферам. Для самого редкого символа (430 строк из семи символов) запрос последних 50 записей выбрал обратное чтение индекса `created_at` с фильтрацией 292 строк. При лимите 500 PostgreSQL использовал bitmap по символу и сортировку. Эти два плана не дают оснований удалять составной индекс `idx_trades_symbol_created`. Сначала проверьте статистику использования за полный рабочий цикл.

### Контролируемый эксперимент

В отдельной схеме новой БД сравнили две таблицы с одинаковыми 24 000 синтетических сделок в каждой. Обычная таблица копирует `trades_trade` через `LIKE INCLUDING ALL`. У второй 12 месячных разделов `RANGE (created_at)` за 2025 год с такими же шестью вторичными индексами и двумя изменёнными ключами. На месяц приходится 2 000 строк в хронологическом порядке с шагом 20 минут, три символа и четыре биржи чередуются. Разность `EXCEPT ALL` в обе стороны пуста. Результаты трёх запросов совпали.

Планы получены через `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)` после `ANALYZE`. Часовой пояс UTC, JIT и параллелизм запросов отключены. После одного прогрева для каждого запроса и варианта выполнено 11 повторов с чередованием порядка. Ни один измеренный план не читал блоки с диска в shared buffers. Показаны отдельные медианы планирования, выполнения и попаданий в буферный кэш.

| Запрос | Таблица | План, мс | Выполнение, мс | Попаданий | Фактически прочитанные таблицы |
|---|---|---:|---:|---:|---:|
| Одно событие по ключу без даты | Обычная | 0,042 | 0,032 | 3 | 1 |
| То же | RANGE | 0,551 | 0,142 | 25 | 12 |
| Сумма за июнь | Обычная | 0,048 | 0,350 | 39 | 1 |
| То же | RANGE | 0,162 | 0,293 | 31 | 1 |
| Последние 50 по символу | Обычная | 0,048 | 0,058 | 6 | 1 |
| То же | RANGE | 0,611 | 0,061 | 5 | 1 |

<details>
<summary>SQL для подготовки синтетических таблиц в новой изолированной БД</summary>

Запускайте с остановкой при первой ошибке в сессии psql с правами на создание отдельной схемы. На копии исходного стенда схема `drill` уже создана.

```sql
SET TIME ZONE 'UTC';
SET max_parallel_workers_per_gather = 0;
SET jit = off;
BEGIN;
CREATE SCHEMA drill;
CREATE TABLE drill.flat (LIKE public.trades_trade INCLUDING ALL);
CREATE TABLE drill.ranged (LIKE public.trades_trade INCLUDING CONSTRAINTS)
  PARTITION BY RANGE (created_at);
ALTER TABLE drill.ranged ADD PRIMARY KEY (id, created_at);
ALTER TABLE drill.ranged ADD UNIQUE (exchange_id, trade_id, created_at);
CREATE INDEX ON drill.ranged (created_at);
CREATE INDEX ON drill.ranged (exchange_id);
CREATE INDEX ON drill.ranged (exchange_id varchar_pattern_ops);
CREATE INDEX ON drill.ranged (symbol);
CREATE INDEX ON drill.ranged (symbol varchar_pattern_ops);
CREATE INDEX ON drill.ranged (symbol, created_at DESC);
DO $$
DECLARE d date;
BEGIN
  FOR m IN 1..12 LOOP
    d := make_date(2025, m, 1);
    EXECUTE format(
      'CREATE TABLE drill.%I PARTITION OF drill.ranged FOR VALUES FROM (%L) TO (%L)',
      'r' || to_char(d, 'MM'), d, d + interval '1 month'
    );
  END LOOP;
END $$;
INSERT INTO drill.flat
  (id, symbol, side, price, quantity, exchange_id, trade_id, notional,
   quote_currency, risk_score, is_high_risk, created_at)
SELECT md5(g::text)::uuid, (ARRAY['SOL/USDC','BTC/USDC','ETH/USDC'])[1+g%3],
       'BUY', 100, 1, 'ex-' || (g%4), 'event-' || g, 100, 'USDC', 0, false,
       timestamptz '2025-01-01 UTC' + ((g-1)/2000) * interval '1 month'
         + ((g-1)%2000) * interval '20 minutes'
FROM generate_series(1, 24000) AS g;
INSERT INTO drill.ranged SELECT * FROM drill.flat;
ANALYZE drill.flat;
ANALYZE drill.ranged;
COMMIT;
```

</details>

Для повтора в том же сеансе замените `drill.flat` на `drill.ranged` во втором прогоне каждого запроса.

```sql
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)
SELECT id FROM drill.flat WHERE exchange_id = 'ex-1' AND trade_id = 'event-10001';
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)
SELECT sum(notional) FROM drill.flat
WHERE created_at >= '2025-06-01' AND created_at < '2025-07-01';
EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON)
SELECT id FROM drill.flat WHERE symbol = 'SOL/USDC' ORDER BY created_at DESC LIMIT 50;
```

За июнь PostgreSQL исключил 11 разделов и последовательно прочитал один. Время выполнения снизилось на 0,057 мс, время планирования выросло на 0,114 мс. Поиск без даты проверил все 12 индексов. Таблица с индексами заняла 8 667 136 байт, сумма размеров разделов с индексами — 11 304 960 байт. Вторая конфигурация включает более широкие ключи. Эти числа относятся только к прогретому микротесту чтения.

### Почему сохраняем текущую схему

1. На родительской таблице `RANGE` PostgreSQL отклонил и `PRIMARY KEY (id)`, и `UNIQUE (exchange_id, trade_id)` с SQLSTATE `0A000`. В обоих ключах отсутствует `created_at`.
2. После добавления даты в оба ключа внешний ключ аудита `REFERENCES ... (id)` получил `42830`. Глобальная уникальность одного UUID больше не обеспечена.
3. Повтор январской сделки с теми же UUID, биржей и идентификатором события в феврале прошёл. В тестовой транзакции появились две строки с одним UUID. Транзакцию откатили.

До внедрения секционирования понадобится отдельный глобальный реестр ключей с атомарной записью события и связью с аудитом либо другая схема с доказанной идемпотентностью. Повторите сравнение на целевом объёме, включая конкурентную запись, повторы на границах месяцев, холодный кэш и стоимость хранения.

## Границы учения

Локальный логический дамп не проверяет потерю хоста, доставку архива извне, восстановление ролей с нуля, переключение клиентов или восстановление до точки во времени по WAL. **Производственные RPO и RTO остаются неизмеренными.** Для приёмки нужен независимый узел, зашифрованная внешняя копия и контроль последнего подтверждённого события до отказа и первой успешной записи после переключения. Отдельно проверьте доступность Redis и поведение квот.
