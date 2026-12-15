# Проверка миграций PostgreSQL до 0009

Исторический протокол для версии до `0010`. Чтобы воспроизвести именно эти результаты, используйте коммит `bca183a`. Для текущей версии см. [проверку 0009 → 0010](paper-migration.md).

На отдельном PostgreSQL 16.15 с Django 5.2.20 проверены две новые БД из `template0`. Каждая получила собственные роли из [init_database.sql](../scripts/init_database.sql). Приложение работало с настройками `config.settings.test`. Существующие базы не использовались.

| Сценарий | Результат |
|---|---|
| Пустая БД → `0009` | Применены все 9 миграций приложения `trades` |
| `0004` → `0009` | Сохранились 128 из 128 сделок, совпали все 14 полей, включая UUID, время, исторический P&L и оценку риска. Для старых сделок решения задним числом не создавались |
| Обе БД | `migrate --check` и `makemigrations --check --dry-run` завершились с кодом 0. Включены оба триггера защиты журналов |

## Как повторить

Для каждого сценария подготовьте **отдельную пустую тестовую БД** и выполните bootstrap через `psql` от администратора. Задайте окружение по [инструкции](configuration.md) с уникальными именами БД и ролей. Для команд Django укажите в `DATABASE_USER` и `DATABASE_PASSWORD` реквизиты роли миграций. Не запускайте переход к `0004` на существующей схеме.

```bash
set -euo pipefail
export DJANGO_SETTINGS_MODULE=config.settings.test TEST_DATABASE_ENGINE=postgresql
python manage.py shell -c 'from django.db import connection
if connection.vendor != "postgresql" or connection.introspection.table_names():
    raise SystemExit("Expected a new empty PostgreSQL database")'
```

Только для второго сценария подготовьте исходное состояние. Сохраните контрольную сумму строк перед обновлением.

```bash
python manage.py migrate trades 0004 --noinput
python manage.py shell <<'PY'
from decimal import Decimal
from trades.models import Trade
assert not Trade.objects.exists()
Trade.objects.bulk_create([
    Trade(symbol="SOL/USDT", side=("BUY", "SELL")[i % 2], price=Decimal("150.25"),
          quantity=Decimal("10.5"), exchange_id=f"venue-{i % 2}", trade_id=f"id-{i // 2}",
          pnl=(None, Decimal("-7.25"), Decimal("7.25"))[i % 3], notional=Decimal("1577.625"),
          quote_currency="USDT", risk_score=0 if i % 2 else 60,
          risk_reason=None if i % 2 else "legacy-rule", is_high_risk=i % 2 == 0)
    for i in range(128)
])
PY
python manage.py validate_trade_data
snapshot() {
    python manage.py shell -c 'from trades.models import Trade
from hashlib import sha256
rows = list(Trade.objects.order_by("exchange_id", "trade_id").values_list())
assert len(rows) == 128
print(sha256(repr(rows).encode()).hexdigest())' | tail -n 1
}
before=$(snapshot)
```

В обеих БД выполните обновление и проверьте, что все девять строк `trades` отмечены `[X]`.

```bash
python manage.py migrate --noinput
python manage.py migrate --check
python manage.py makemigrations --check --dry-run
python manage.py showmigrations trades
```

Для второго сценария в том же сеансе выполните `test -n "$before" && test "$before" = "$(snapshot)"`. При исходной проверке сравнивали непосредственно значения всех строк в порядке `exchange_id, trade_id`.

## Проверка роли приложения

Подключитесь через `psql` к каждой тестовой БД с реквизитами runtime. Сверьте права с результатами ниже.

```sql
SELECT relname, pg_get_userbyid(relowner) AS owner,
       ARRAY(SELECT p FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) AS p
             WHERE has_table_privilege(c.oid,p)) AS grants
FROM pg_class c WHERE relnamespace='public'::regnamespace AND relkind='r'
AND starts_with(relname,'trades_') ORDER BY relname;
SELECT has_schema_privilege('public','CREATE'), has_database_privilege(current_database(),'CREATE');
SELECT tgname,tgenabled FROM pg_trigger WHERE tgname IN ('trades_guard_access','trades_guard_decision');
```

Роль миграций владеет всеми 10 таблицами. Для `trades_accessrecord` и `trades_riskdecision` из проверенных прав доступны только SELECT и INSERT. На остальных восьми добавлены UPDATE и DELETE. TRUNCATE и оба права CREATE отсутствуют. У последовательностей приложения доступны USAGE и SELECT. У обоих триггеров `tgenabled = O`.

С `NOVA_ACCESS_AUDIT=true` и `NOVA_OUTBOX_ENABLED=true` от runtime дважды отправили [одну новую сделку](api.md) через тестовый клиент Django. В каждой БД получили HTTP 201 и 200, одну новую сделку, одно решение, одно событие outbox и две записи доступа. Доставка в Redis и откат миграций в эту проверку не входили.
