# Разработка и проверки

[Оглавление документации](README.md) · [Архитектура](architecture.md) · [Эксплуатация](operations.md)

## Требования и воспроизводимость

Поддерживаются Python 3.12 и 3.13 (`requires-python = ">=3.12,<3.14"`); `.python-version` выбирает 3.12 по умолчанию. Нужны Git и `uv`; для контейнерного запуска — Docker с Compose v2, для команд `make` — GNU Make. В CI закреплён `uv 0.12.23`; Docker builder использует образ `uv 0.13.14`. Это отдельные версии инструмента, а не версии приложения.

`pyproject.toml` описывает допустимые зависимости, `uv.lock` — разрешённые версии, источники и хеши. Рабочая установка и CI используют `--frozen`, чтобы установка не обновляла lock-файл. Для изменения зависимостей отдельно выполните `uv lock`, изучите diff и повторите проверки. Не редактируйте хеши вручную и не заменяйте lock-файл списком пакетов из случайного окружения.

| Набор | Состав и установка |
|---|---|
| Runtime | Django, ASGI server, Pydantic, PostgreSQL/Redis clients, dotenv, structlog, PyJWT с поддержкой криптографии; `uv sync --frozen --no-dev` |
| `dev` | pytest, Hypothesis, coverage, Ruff, Pyright, Bandit, pip-audit, pre-commit и сборка; устанавливается по умолчанию через `uv sync --frozen` |
| `load` | Locust; подключается явно через `uv sync --frozen --group load` |

`uv` создаёт `.venv` внутри репозитория. Команды `uv run --frozen ...` используют это окружение; ручная активация не требуется. `.venv`, `.env` и результаты обычных проверок исключены из Git. `package-lock.json` не является файлом зависимостей Python.

## Быстрый старт без Docker

Для проверки сохранённых DEX-примеров достаточно исходников из корня проекта и Python 3.12 или 3.13. Эти команды читают локальные файлы и не требуют `.env`.

```bash
python -B -S -m trades.solana_verify --file tests/fixtures/solana/meteora_swap2.json
python -B -S -m trades.reconcile_dex tests/fixtures/uniswap_v2/clean.json --manifest tests/fixtures/uniswap_v2/manifest.json
```

[Solana](solana-verification.md) разбирает сохранённый маршрут и вложенный обмен. [Uniswap V2](dex-adapter.md) сверяет синтетические логи Ethereum. Для [расчёта результата по пяти проводкам](ledger.md#пример-без-внешних-сервисов) требуется также установить зависимости через `uv`. Локальный пример учёта работает с SQLite в памяти.

## Локальный запуск в Docker

```bash
git clone https://github.com/Artem7898/novatradecore.git
cd novatradecore
make init
make up
```

`make init` создаёт `.env` с независимыми случайными секретами, правами `0600` и клиентом `local-ingestor`. Существующий файл сохраняется: повторный вызов завершается с ненулевым кодом и сообщением о сохранении настроек. `.env.example` содержит только шаблон; его пустые пароли не подходят для запуска. Не коммитьте заполненный `.env`.

`make up` последовательно поднимает PostgreSQL и Redis, собирает web, выполняет миграции и `collectstatic`, затем запускает API на `http://127.0.0.1:8000`. В development Compose код `config/` и `trades/` подключён read-only bind mounts, Uvicorn работает с reload. PostgreSQL и Redis не публикуют порты на хост.

```bash
curl --fail http://127.0.0.1:8000/health/live/
curl --fail http://127.0.0.1:8000/health/ready/
docker compose logs --tail=100 web
docker compose run --rm web python manage.py createsuperuser
```

Войдите с созданной учётной записью через [Django admin](http://127.0.0.1:8000/admin/) и откройте [панель](http://127.0.0.1:8000/dashboard/). До входа при переходе на `/` ожидается перенаправление и ответ 403. Для обычного просмотра достаточно активной учётной записи сотрудника с `trades.view_trade`. Создавать и изменять сделки в admin нельзя.

Для первой записи используйте [пример API](api.md). Клиент `local-ingestor` из `make init` может отправлять сделки через v1. Для чтения через v2 отдельно нужны HTTPS и [политика доступа](identity.md). В локальном Compose PostgreSQL и Redis доступны внутри сети контейнеров. Для проверки применённых миграций в этой БД выполните `docker compose run --rm web python manage.py showmigrations trades`.

`make down` останавливает проект, сохраняя volumes. Для production применяется отдельный [runbook](operations.md): development Compose, reload и `runserver` не служат способом production-развёртывания.

## Быстрые проверки без внешних сервисов

```bash
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pyright
uv run --frozen pytest --cov --cov-report=term-missing
uv run --frozen python manage.py makemigrations --check --dry-run --settings=config.settings.test
uv run --frozen bandit -c pyproject.toml -r trades config
```

По умолчанию pytest выбирает `config.settings.test`: SQLite в памяти, локальный cache, фиксированные тестовые токены и быстрый password hasher. Эти значения ограничены тестовыми settings и не подходят для публичного сервиса. Значения из окружения имеют приоритет над `.env`; для предсказуемого локального прогона не оставляйте `TEST_DATABASE_ENGINE=postgresql`, если ожидаете SQLite.

Тесты реальной семантики PostgreSQL и Redis будут пропущены, если соответствующие сервисы не настроены. Успех быстрого прогона не заменяет integration job CI.

| Проверка | Что она подтверждает |
|---|---|
| Schemas и Hypothesis | Границы Decimal, недопустимые представления, round-trip без float, соответствие умножения целочисленной арифметике |
| Services и bulk ingestion | Границы risk score, точный notional, идемпотентность и откат пакета при конфликте |
| HTTP, security, health/admin | Авторизация до разбора данных, статусы, лимит тела/квоты, отказ зависимостей, read-only admin |
| Миграции и preflight | Ограничения БД, сохранность legacy `pnl`, проверка данных и downgrade-конфликтов |
| PostgreSQL/Redis integration | `numeric(40,18)`, NaN constraints, конкурентная запись и общая атомарная квота |

Используются pytest fixtures, `parametrize`, `monkeypatch` и Hypothesis. Coverage измеряет ветви в пакете `trades`, исключая migrations, admin и apps; минимальный порог — 80%. Это область измерения, а не доказательство покрытия всего приложения. Логику миграций и admin проверяют отдельные тесты.

Выборочные запуски:

```bash
uv run --frozen pytest tests/test_schemas.py tests/test_services.py
uv run --frozen pytest tests/test_security.py -v
uv run --frozen pytest -m postgresql -v
```

Последняя команда требует выбранного PostgreSQL backend; сам marker backend не переключает.

## Проверки с PostgreSQL и Redis

Используйте выделенные тестовые сервисы PostgreSQL 16 и Redis 7.4. Не направляйте тесты в production и не используйте production-учётные данные. `pytest-django` создаёт и удаляет отдельную тестовую БД; PostgreSQL-роль должна иметь `CREATEDB` и необходимые права. Существующий development Compose не публикует порты БД и Redis для native pytest: адреса `postgres` и `redis` предназначены для сети контейнеров.

Для native-прогона настройте доступные с хоста сервисы и передайте параметры через окружение. Пароль уже должен быть установлен в `DATABASE_PASSWORD` безопасным способом:

```bash
export TEST_DATABASE_ENGINE=postgresql
export DATABASE_HOST=127.0.0.1
export DATABASE_PORT=5432
export DATABASE_NAME=novatrade_test
export DATABASE_USER=nova_test
export TEST_REDIS_URL=redis://127.0.0.1:6379/15
uv run --frozen pytest --cov --cov-report=term-missing
```

Сверьте порт, имя пользователя и Redis authentication с собственными тестовыми сервисами. `TEST_REDIS_URL` выбирает Redis для integration-теста квоты; при PostgreSQL также допускается fallback на `REDIS_URL`. Остальные тесты сохраняют локальный cache. Redis-тест использует изолированный префикс и expiring keys, не выполняя flush внешней БД. Для CI используются служебные тестовые значения, PostgreSQL на `127.0.0.1:5432` и Redis на `127.0.0.1:6379`.

Чтобы воспроизвести оба интерпретатора CI, выполните последовательные установки и прогоны с `UV_PYTHON=3.12` и `UV_PYTHON=3.13`, например `UV_PYTHON=3.13 uv sync --frozen --python 3.13`, затем `UV_PYTHON=3.13 uv run --frozen pytest`. Не используйте одну `.venv` одновременно из конкурирующих процессов, меняющих её Python.

## Статический анализ и pre-commit

Настройки находятся в [pyproject.toml](../pyproject.toml): Ruff проверяет ошибки, импорты, современные конструкции Python, распространённые дефекты и async-антипаттерны; форматирует `ruff format`. Pyright работает в strict mode по `trades` и `config`, исключая миграции. Bandit сканирует исходники приложения. Отдельных Black, isort и mypy конфигураций нет: форматирование и импорты покрывает Ruff, типы — Pyright.

```bash
uv run --frozen pre-commit install
uv run --frozen pre-commit run --all-files
```

Hooks запускают Ruff с автоматическими исправлениями, formatter, Pyright и проверку отсутствующих миграций на test settings. Просмотрите изменённые файлы после запуска и добавьте исправления в commit. Hooks не выполняют полный pytest, аудит зависимостей или сборку Docker; их проверяет CI.

## Сборка и аудит зависимостей

```bash
uv build --wheel --out-dir dist
uv run --frozen python .github/scripts/verify_wheel.py
uv export --frozen --all-groups --no-emit-project --format requirements-txt --output-file /tmp/novatrade-requirements.txt
uv run --frozen pip-audit --disable-pip --no-deps --require-hashes -r /tmp/novatrade-requirements.txt
docker build --tag novatradecore:local .
```

`verify_wheel.py` ожидает ровно один wheel проекта в `dist/` и проверяет наличие Django settings, ASGI entry point и модели. При повторных локальных сборках используйте чистую папку `dist/` или уберите из неё старые wheel вручную после проверки их назначения. Приложение упаковывается setuptools с пакетами `config*` и `trades*`; тесты не входят в wheel.

Аудит экспортирует все группы, включая `load`, и проверяет зафиксированные версии с хешами. Код возврата 1 с CVE — результат проверки, требующий разбора зависимости; это отличается от невозможности запуска GitHub job. Не добавляйте исключения CVE только для получения зелёной проверки. Порядок обновлений и review описан в [управлении зависимостями](dependency-management.md).

## CI и действия при сбое

Workflow [ci.yml](../.github/workflows/ci.yml) запускается на pull requests, push в `master` и вручную. Текущие обязательные для review результаты:

| Job | Содержание |
|---|---|
| Python 3.12 / PostgreSQL | Проверка lock-файла, frozen install, проверка интерпретатора, Ruff, Pyright, миграции, pytest/coverage, wheel, Bandit |
| Python 3.13 / PostgreSQL | Тот же набор на втором поддерживаемом Python |
| Locked dependency audit | Экспорт всех групп и pip-audit |
| Container build | Сборка образа и запуск `manage.py check` без сети на тестовых настройках |

Обе Python jobs используют настоящие PostgreSQL и Redis. Coverage XML сохраняется как artifact отдельно для каждого Python, если создан. CI собирает контейнер, но не выполняет автоматический production deploy. Правила обязательных checks и review настраиваются в GitHub отдельно от YAML.

[security.yml](../.github/workflows/security.yml) проверяет все группы зависимостей по понедельникам в `06:17 UTC` (`09:17` по Москве) и через `workflow_dispatch`. Если job получил `Startup failure` без выполненных шагов, откройте annotations и статус GitHub Actions, затем повторите запуск. Если steps выполнены, изучайте конкретный exit code и лог: `pip-audit` с найденными уязвимостями требует обновления lock-файла и повторных проверок. Устаревшая зелёная проверка PR не подтверждает его совместимость с сегодняшним `master`.

| Симптом | Действие |
|---|---|
| `uv sync --frozen` не устанавливает окружение | Проверьте поддерживаемый Python, доступ к package index и согласованность `pyproject.toml`/`uv.lock`; изменять lock следует отдельным review |
| `makemigrations --check` обнаружил изменения | Создайте миграцию вместе с моделью, изучите SQL/совместимость и протестируйте её; не обходите check |
| PostgreSQL tests не создают БД | Проверьте адрес сервиса, пароль и `CREATEDB` у выделенной тестовой роли |
| Redis integration test skipped | Укажите `TEST_REDIS_URL` или PostgreSQL-режим с `REDIS_URL` |
| pre-commit изменил файлы | Просмотрите diff и повторите hooks после исправлений |
| Wheel check видит несколько архивов | Оставьте в `dist/` только проверяемый wheel проекта |

## Карта команд Make

| Команда | Назначение |
|---|---|
| `make init` / `make sync` | Локальные секреты / frozen Python environment |
| `make services` / `make build` | Development PostgreSQL и Redis / image web |
| `make migrate` / `make static` / `make release` | Отдельные release-команды; `release` выполняет первые две последовательно |
| `make up` / `make down` | Полный development start / stop без удаления volumes |
| `make production-up` | Production services, build, stop web, preflight, release, start web; остальные писатели останавливает оператор |
| `make test` / `make lint` / `make check` | pytest / Ruff + формат + Pyright / оба набора |
| `make benchmark` | Аутентифицированный Locust; требуется группа `load`, см. [измерения](operations.md#нагрузочные-измерения) |

Make допускает `COMPOSE`, `PRODUCTION_COMPOSE`, `RELEASE_SERVICE`, `BENCHMARK_HOST`, `BENCHMARK_USERS` и `BENCHMARK_DURATION`. Значения по умолчанию и последовательности операций определены в [Makefile](../Makefile).
