# Конфигурация и секреты

В версии 2.1.0 для отдельных бирж доступен [режим автоматических проводок с теневой оценкой риска v2](fill-processing.md). По умолчанию режим отключён.

[Документация](README.md) · [API](api.md) · [Эксплуатация](operations.md)

## Выбор окружения

| Режим | `DJANGO_SETTINGS_MODULE` | БД | Кэш |
|---|---|---|---|
| Локальная разработка | `config.settings.development` | PostgreSQL из `DATABASE_*` | `LocMemCache` одного процесса |
| Тесты по умолчанию | `config.settings.test` | SQLite in-memory | Изолированный `LocMemCache` |
| Интеграционные тесты | `config.settings.test` и `TEST_DATABASE_ENGINE=postgresql` | PostgreSQL из `DATABASE_*` | По умолчанию `LocMemCache`; отдельный Redis-тест переключает backend сам |
| Production | `config.settings.production` | PostgreSQL из `DATABASE_*` | Общий Redis из `REDIS_URL` |

`manage.py` выбирает development, если переменная не установлена. ASGI и WSGI entrypoints по умолчанию выбирают production. Docker image также задаёт production, а development Compose явно переопределяет режим на development. Для административной команды можно указать `--settings=config.settings.test` или другой модуль явно. Pytest использует test-настройки из `pyproject.toml`.

Общие настройки загружают `.env` из корня проекта через `python-dotenv` с `override=False`: существующие переменные процесса имеют преимущество. Docker Compose отдельно использует `.env` для подстановки `${...}` в YAML; production передаёт web-контейнеру только перечисленные в Compose переменные. Произвольное добавление строки в `.env` не гарантирует её попадание в production web.

`make init` создаёт новый `.env` на основе [.env.example](../.env.example), генерирует случайные секреты, выставляет права `0600` и не перезаписывает существующий файл. Секреты не печатаются. Шаблон с пустыми паролями нельзя использовать как готовую production-конфигурацию. `.env` исключён из Git и Docker build context; храните production-секреты отдельно с контролем доступа, например в secret manager.

## Переменные приложения

| Переменная | Значение по умолчанию / development | Требования production |
|---|---|---|
| `DJANGO_SETTINGS_MODULE` | Зависит от entrypoint, см. выше | `config.settings.production` |
| `SECRET_KEY` | Development fallback применяется только при отсутствии переменной | Обязателен; ≥50 символов и ≥10 разных символов; случайный уникальный секрет |
| `ALLOWED_HOSTS` | При отсутствии переменной: `localhost,127.0.0.1,[::1]` | Обязательный непустой список host через запятую; без `*`, схемы URL и `/` |
| `INGEST_API_TOKENS` | `{}` — ingestion закрыт | Непустой JSON-объект имён клиентов и сгенерированных токенов; каждый токен ≥32 символов |
| `NOVA_FILL_POLICY_FILE` | отсутствует | Файл JSON до 4 МиБ с привязками бирж, лимитами и историей версий. Для [проводок из API](fill-processing.md) нужны HTTPS и NOVA_ACCESS_POLICY |
| `NOVA_INGEST_WORKERS` | `0` | 0 сохраняет стандартный режим. 1–16 синхронных потоков на процесс для POST v1. После изменения перезапустите web |
| `NOVA_REDIS_COUNTER` | `false` | Для Django RedisCache включает одну атомарную команду на счётчик. Нужны EVAL, SET, INCR. Сбой даёт 503 |
| `INGEST_RATE_LIMIT` | `300` | Целое от 1 до 1 000 000; запросов на имя клиента за окно |
| `INGEST_RATE_WINDOW_SECONDS` | `60` | Целое от 1 до 86 400; длительность фиксированного окна |
| `DATABASE_NAME` | `novatrade` | Имя БД; production Compose требует явного значения |
| `DATABASE_USER` | `nova` | Runtime-роль с DML; production Compose требует явного значения |
| `DATABASE_PASSWORD` | Пустое значение | Обязателен; ≥32 символов, сгенерированный секрет |
| `DATABASE_HOST` | `postgres` | Адрес PostgreSQL; в Compose явно задан `postgres` |
| `DATABASE_PORT` | `5432` | Порт PostgreSQL; в Compose явно задан `5432` |
| `REDIS_URL` | Development не переключает кэш по этой переменной | Обязательный URL со схемой `redis://` или `rediss://` и host |
| `SECURE_SSL_REDIRECT` | Development не использует эту настройку из env | По умолчанию `true`; допускаются только `true` / `false` без учёта регистра |
| `TRUST_PROXY_HEADERS` | Development не использует эту настройку из env | По умолчанию `false`; только `true` / `false` |
| `SECURE_HSTS_SECONDS` | Development не использует эту настройку из env | По умолчанию `3600`, целое от 1 до 31 536 000 |
| `CSRF_TRUSTED_ORIGINS` | Не задаётся через env в development | Необязательный список origins со схемой через запятую для Django admin |

Production отклоняет секреты с очевидными префиксами-заглушками `django-insecure-`, `replace-`, `change-me`, `test-token`, `development-`. Проверки длины и формата не заменяют генерацию случайного значения и безопасное хранение. Смена окружения требует отдельных credentials. Пустой `SECRET_KEY=` в `.env` не равен отсутствующей переменной и не включает development fallback.

`INGEST_API_TOKENS` имеет форму JSON-объекта `имя клиента → секретная строка`. Имя — непустая строка до 100 символов; токен — непустая ASCII-строка до 1024 символов без пробельных символов. Значения токенов должны быть уникальны для разных клиентов. В `.env` JSON можно заключить в одинарные кавычки, как делает `make init`. Токены не выдаются HTTP API и не имеют встроенного срока действия: их жизненным циклом управляет оператор. Порядок ротации описан в [runbook](operations.md#ротация-сервисных-токенов).

При production Redis используются префикс ключей `novatradecore`, socket connect/read timeouts по 2 секунды. Общая квота требует одной согласованной конфигурации клиентов, окон, лимитов и общего Redis у всех реплик. Используйте отдельную БД/namespace Redis для независимых окружений. При отказе admission control запрос отклоняется с `503`. Development `LocMemCache` не становится Redis-кэшем от наличия `REDIS_URL` в `.env`.

## PostgreSQL, Compose и запуск контейнера

| Переменная | Где используется | Назначение |
|---|---|---|
| `POSTGRES_ADMIN_PASSWORD` | Production PostgreSQL bootstrap | Пароль роли `postgres`; не передаётся runtime web |
| `MIGRATION_DATABASE_USER` | Production PostgreSQL bootstrap и release | В шаблоне `nova_migrator`; отдельная роль владельца схемы и миграций |
| `MIGRATION_DATABASE_PASSWORD` | Production PostgreSQL bootstrap и release | Пароль migration-роли; release передаёт его приложению как `DATABASE_PASSWORD` |
| `REDIS_PASSWORD` | Compose Redis | Пароль `requirepass`; должен соответствовать credentials в `REDIS_URL` |
| `DATABASE_WAIT_TIMEOUT` | Скрипт ожидания PostgreSQL в entrypoint | По умолчанию 60 секунд; допускается 1–300 |
| `WAIT_FOR_DATABASE` | Entrypoint контейнера | По умолчанию `1`; ожидание выполняется только при строке `1` |
| `APP_IMAGE_TAG` | Production Compose | По умолчанию `local`; задайте уникальный тег конкретного release |
| `ENV_FILE` | Только `env_file` web в development Compose | По умолчанию `.env`; не меняет автоматически файл подстановок самого Compose |

Для другого файла подстановок Compose используйте его параметр `--env-file`; проверьте также выбранный `env_file` development web. Не публикуйте `docker compose config`, если он раскрыл подставленные секреты. `WAIT_FOR_DATABASE` не перечислен в production Compose: для его изменения потребуется явный environment override, а не только запись в `.env`.

На новом PostgreSQL volume bootstrap создаёт отдельные runtime- и migration-роли без SUPERUSER. Их имена должны отличаться друг от друга и от `postgres`. Runtime получает DML, release владеет объектами и выполняет DDL. В production web не передаются bootstrap- и migration-секреты; release подменяет только свою DB-пару. Поскольку production-настройки проверяют и release-пароль как `DATABASE_PASSWORD`, он тоже должен удовлетворять требованию ≥32 символов.

На существующем volume init SQL повторно не запускается. Смена строки в `.env` не меняет пароль роли в уже работающей БД. Переход на разделённые роли требует проверки владельцев и privileges на копии; порядок обновления, миграций и backup см. в [эксплуатации](operations.md). Development Compose использует одну DB-роль и не является образцом разделения полномочий production.

Entrypoint ожидает доступность БД ограниченное время, затем запускает переданную команду. Он не выполняет миграции или `collectstatic` автоматически. Для ASGI выключены постоянные Django-соединения (`CONN_MAX_AGE=0`), включены проверки состояния, connect timeout PostgreSQL — 10 секунд. Это фиксированные настройки кода, а не переменные `.env`.

## HTTPS, proxy и ограничения

Production включает secure session/CSRF cookies, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `X-Frame-Options: DENY`, HTTPS redirect и HSTS. Для HSTS намеренно не включены subdomains и preload: их можно принимать только с учётом всех доменов инфраструктуры. `SECURE_HSTS_SECONDS=0` текущей проверкой конфигурации не разрешён.

TLS завершается на доверенном reverse proxy. Включайте `TRUST_PROXY_HEADERS=true` только если доступ к HTTP backend ограничен этим proxy, а proxy удаляет присланный клиентом `X-Forwarded-Proto` и устанавливает проверенное значение. Иначе не следует доверять forwarded-заголовку. `CSRF_TRUSTED_ORIGINS` при необходимости задаёт origins, например `https://trades.example.org`, и относится к CSRF-защищённому admin, не к Bearer-ingestion.

Health paths освобождены от HTTPS redirect для внутренних probes. Container healthcheck обращается к loopback с допустимым `Host` из `ALLOWED_HOSTS`. Не добавляйте wildcard ради healthcheck. Production Compose публикует API только на `127.0.0.1:8000`; PostgreSQL и Redis наружу не публикуются.

Лимит тела ingestion 64 KiB задан в `DATA_UPLOAD_MAX_MEMORY_SIZE`, не через `.env`. Ограничение очередей и соединений ingress, TLS-сертификаты и раздача `/static/` настраиваются вне приложения. Присутствие HTTP-кода `200` от liveness не подтверждает успешность миграций и записи данных.

## Тесты и нагрузка

| Переменная | Поведение |
|---|---|
| `TEST_DATABASE_ENGINE` | `sqlite` по умолчанию либо `postgresql`; иные значения отклоняются |
| `TEST_REDIS_URL` | URL выделенного Redis для интеграционного теста admission control |
| `REDIS_URL` при PostgreSQL-тестах | Fallback для Redis-теста, если нет `TEST_REDIS_URL`; не переключает глобальный test cache |
| `BENCHMARK_TOKEN` | Сервисный токен для Locust/benchmark; при отсутствии wrapper может взять ключ из `INGEST_API_TOKENS` |
| `BENCHMARK_SUMMARY_PATH` | Путь JSON-сводки Locust; wrapper задаёт его сам |

Тестовые настройки фиксируют отдельные `SECRET_KEY`, сервисный токен и квоту, отключают HTTPS redirect и secure cookies и используют быстрый тестовый password hasher. Их нельзя применять к доступному пользователям deployment. Общий модуль настроек загружается раньше тестовых overrides: испорченный JSON в `INGEST_API_TOKENS` или неверные числовые limits в окружении могут прервать загрузку и в тестах.

PostgreSQL-тестам нужна отдельная БД и роль с правом создания тестовой БД; Redis-тестам — выделенный тестовый Redis, не production namespace. Полные команды приведены в [разработке и проверках](development.md). Параметры benchmark (`--token-client`, нагрузка, SLO и выходные файлы) доступны через `uv run --frozen --group load python scripts/benchmark.py --help` и описаны в [runbook](operations.md#нагрузочные-измерения).

Источники: [общие настройки](../config/settings/base.py), [development](../config/settings/development.py), [production](../config/settings/production.py), [test](../config/settings/test.py), [production Compose](../docker-compose.production.yml), [генератор `.env`](../scripts/init_env.py), [entrypoint](../entrypoint.sh).

## Параметры новых компонентов

Включайте дополнительные функции по отдельности после миграций 0005–0009. Базовый Compose явно передаёт только перечисленные в нём значения. Для остальных добавьте отдельные параметры окружения и read-only mounts в конфигурацию соответствующего процесса. Не передавайте секрет доставки всему веб-приложению.

| Компонент | Настройка и безопасное исходное состояние |
|---|---|
| [Solana](solana-rpc.md) | SOLANA_RPC_URLS, SOLANA_RPC_TIMEOUT_SECONDS, SOLANA_RPC_ATTEMPTS. При воспроизведении файла сеть не нужна |
| [Панель](dashboard.md) | NOVA_DEMO_DASHBOARD и NOVA_DEMO_RPC выключены. Первая снимает требование входа с анонимных читателей панели, вторая разрешает ограниченную проверку через RPC |
| [Метрики](slo.md) | Отдельный NOVA_METRICS_TOKEN для внутреннего сборщика |
| [Профиль 300/с](ingest-capacity.md) | DATABASE_POOL_ENABLED и NOVA_PG_INSERT выключены. Бюджет соединений рассчитывается на каждый процесс |
| [Очередь](events.md) | NOVA_OUTBOX_ENABLED выключен. Включайте вместе с worker и мониторингом backlog |
| [Push](webhooks.md) | Отдельная периодическая команда по умолчанию показывает количество кандидатов. Только процесс доставки получает URL и секрет |
| [Доступ](identity.md) | NOVA_ACCESS_POLICY в legacy полностью отсутствует. NOVA_ACCESS_AUDIT и NOVA_REQUIRE_TLS выключены. Внешний IdP, монтирование сертификатов и защищённые подключения настраиваются отдельно |
| [Анализ риска](risk-v2.md) | Путь к версии правил передаётся явно через CLI. В торговой логике v2 отключён |
