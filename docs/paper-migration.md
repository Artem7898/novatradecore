# Проверка миграции 0010 на PostgreSQL

[0010_paper_orders](../trades/migrations/0010_paper_orders.py) добавляет книгу симуляции, текущее состояние заявок и журнал событий. Проверка выполнялась на отдельном экземпляре PostgreSQL 16.15 с Django 5.2.20, в двух новых БД из `template0`. В каждой БД роли приложения и миграций созданы отдельно через [init_database.sql](../scripts/init_database.sql).

| Сценарий | Результат |
|---|---|
| С нуля | Применены все 10 миграций `trades`. Новые таблицы пусты |
| Обновление с `0009` | Совпали 139 из 139 строк по всем полям 10 существующих таблиц. Новые таблицы пусты |
| Обе БД | `migrate --check` и `makemigrations --check --dry-run` завершились с кодом 0. На повтор одного запроса ingestion получены HTTP 201 и 200 с одной новой сделкой, одним решением, одним событием outbox и двумя записями доступа |

В контрольном наборе 129 сделок, два обращения к API и по одной записи в журнале риска, outbox, уведомлениях, доставке webhook, книге учёта, позиции, лоте и журнале проводок. Перед обновлением выполнена проверка `validate_trade_data`. Для каждой старой таблицы сравнили значения всех столбцов до и после перехода с сортировкой по первому столбцу.

## Права и целостность

- Все 13 таблиц приложения принадлежат роли миграций. У runtime нет CREATE на БД и схему public, нет TRUNCATE на проверенных таблицах. На последовательностях доступны USAGE и SELECT.
- Для `trades_paperevent`, `trades_accessrecord` и `trades_riskdecision` доступны SELECT и INSERT. UPDATE и DELETE запрещены. На остальных 10 таблицах доступны все четыре операции. Включены все три триггера защиты журналов.
- В каждой БД роль приложения записала четыре синтетических события одной заявки. После создания, отправки, подтверждения и исполнения [journal.verify](../trades/controls/journal.py) воспроизвёл состояние `filled` и подтвердил совпадение с сохранённой проекцией.
- Контрольный запрос `UPDATE trades_paperevent SET digest=digest WHERE sequence=1` внутри откатываемой транзакции получил SQLSTATE `42501` от runtime и `23514` от владельца таблицы. В журнале остались все четыре записи.

## Как проверить свою копию

Используйте две новые изолированные БД и отдельные роли. Задайте параметры подключения по [инструкции](configuration.md). Команды Django выполняйте от роли миграций. Только во второй, изначально пустой БД сначала выполните `python manage.py migrate trades 0009 --noinput`, внесите тестовые записи и сохраните снимки данных. Не применяйте эту команду к уже обновлённой БД.

```bash
export DJANGO_SETTINGS_MODULE=config.settings.test TEST_DATABASE_ENGINE=postgresql
python manage.py validate_trade_data
python manage.py migrate --noinput
python manage.py migrate --check
python manage.py makemigrations --check --dry-run
python manage.py showmigrations trades
```

Проверьте наличие `[X] 0010_paper_orders` и сравните данные со снимками. Под ролью приложения выполните запрос в каждой тестовой БД. Ожидается одна строка со значениями `true, true, false, false, false, O`.

```sql
SELECT has_table_privilege(tgrelid,'SELECT'), has_table_privilege(tgrelid,'INSERT'),
       has_table_privilege(tgrelid,'UPDATE'), has_table_privilege(tgrelid,'DELETE'),
       has_table_privilege(tgrelid,'TRUNCATE'), tgenabled
FROM pg_trigger WHERE tgname='trades_guard_paper_event'
  AND tgrelid='public.trades_paperevent'::regclass;
```

Измерение охватывает прямой переход на тестовых данных. Время блокировок под рабочей нагрузкой и обратная миграция не проверялись. Обратная миграция удаляет три таблицы симуляции. До обновления сохраните резервную копию и проверьте [восстановление](restore-drill.md).
