# Зависимости и pull requests

[Оглавление документации](README.md) · [Разработка и CI](development.md) · [Эксплуатация](operations.md)

## Что закреплено в репозитории

`pyproject.toml` задаёт допустимые диапазоны, `uv.lock` фиксирует конкретные версии, источники и хеши. Установка выполняется через `uv sync --frozen`; изменение зависимостей требует отдельного обновления lock-файла и review его diff. Runtime, `dev` и `load` разделены на группы, но аудит проверяет их все вместе, включая транзитивные зависимости.

Поддерживаются Python 3.12 и 3.13, Django 5.2 LTS. Ограничения `requires-python = ">=3.12,<3.14"` и `Django>=5.2.17,<5.3` являются частью текущего контракта. Переход на следующую minor-версию Python или Django требует согласованных изменений кода, Docker, CI и документации.

Dependabot настроен в [.github/dependabot.yml](../.github/dependabot.yml) для `uv`, GitHub Actions и Docker с еженедельной проверкой. Для Python Docker image автоматические minor/major-обновления исключены; patch-обновления разрешены. Лимит открытых `uv` PR — пять. Само создание PR не устанавливает пакет и не обновляет `master`: изменение попадёт в основную ветку после принятия PR.

## Проверенный снимок открытых PR

Дата проверки: **2026-12-08**. Основная ветка на момент проверки: [`master@dbcf94f`](https://github.com/Artem7898/novatradecore/commit/dbcf94ffcf1b7fe24f2df983154514f571ba06e9). Это датированный снимок GitHub API, а не автоматически обновляемый статус. Новые PR для перечисленных обновлений создавать не нужно: они уже существуют.

P1 — ближайшее действие по сопровождению; P2 — плановое обновление после актуализации и свежего CI; P3 — отдельное решение о совместимости major-версии. Приоритет не является оценкой CVSS.

| PR | Фактическое изменение | Решение перед принятием | Приоритет |
|---|---|---|---|
| [#22](https://github.com/Artem7898/novatradecore/pull/22) | `master` → `dependabot/docker/astral-sh/uv-0.13.12`; текущий diff содержит только `filelock 4.2.6 → 4.3.3` | Рекомендовано закрыть без merge: направление обратное, основную ветку этот PR не обновляет. Никаких действий с PR в рамках проверки не выполнялось | P1 |
| [#14](https://github.com/Artem7898/novatradecore/pull/14) | `python:3.12.14-slim-bookworm → 3.12.15-slim-bookworm` в обеих стадиях Dockerfile: builder и runtime | Актуализировать от `master`, сохранить текущий uv image и проверить сборку. Это patch в поддерживаемой серии Python | P1 |
| [#17](https://github.com/Artem7898/novatradecore/pull/17) | Ruff `0.17.3 → 0.17.4`; меняется только `uv.lock` | Свежие lint/format-проверки; согласовать версию Ruff в pre-commit с lock-файлом | P2 |
| [#16](https://github.com/Artem7898/novatradecore/pull/16) | Hypothesis `6.170.14 → 6.170.15`; меняется только `uv.lock` | Свежий полный pytest, включая property-based тесты | P2 |
| [#13](https://github.com/Artem7898/novatradecore/pull/13) | pytest-asyncio `1.4.1 → 1.4.1.post1`; меняется только `uv.lock` | Проверить async-тесты и fixtures на Python 3.12/3.13 | P2 |
| [#19](https://github.com/Artem7898/novatradecore/pull/19) | `astral-sh/setup-uv 7.6.0 → 10.4.0` в CI и security workflow; полный SHA сохранён | Это major action-обёртки. После актуализации проверить установку, cache и аудит; input `version: "0.12.23"` сам этим PR не обновляется | P2 |
| [#3](https://github.com/Artem7898/novatradecore/pull/3) | `actions/checkout 4.4.0 → 7.0.1` в CI и security workflow; полный SHA сохранён | Проверить новый runtime action и checkout на всех событиях workflow; учитывать изменение безопасных defaults для fork PR | P2 |
| [#4](https://github.com/Artem7898/novatradecore/pull/4) | `actions/setup-python 5.6.0 → 7.1.0` в CI; полный SHA сохранён | Проверить runtime action и фактически установленный Python в обеих строках матрицы | P2 |
| [#2](https://github.com/Artem7898/novatradecore/pull/2) | `actions/upload-artifact 4.6.2 → 7.0.2` в CI; полный SHA сохранён | Проверить runtime action, успешную загрузку и доступность coverage artifact для обоих Python | P2 |
| [#9](https://github.com/Artem7898/novatradecore/pull/9) | Python-клиент redis-py `7.4.1 → 8.1.0`; диапазон `redis>=6.4,<8 → >=6.4,<9` в manifest и lock | Отдельно проверить major: Django RedisCache, общую атомарную квоту, readiness и поведение при отказе кеша. Изменение не обновляет Redis server image | P3 |
| [#6](https://github.com/Artem7898/novatradecore/pull/6) | django-stubs `5.2.9 → 6.1.2`; диапазон `>=5.2,<6 → >=5.2,<7` в manifest и lock | Пока сохранить согласованную серию 5.2: новая серия заявляет только частичную поддержку Django 5.2. Принимать major после отдельного решения и проверки типов | P3 |

### Почему #22 не нужен для обновления master

[#21](https://github.com/Artem7898/novatradecore/pull/21) уже слит в `master`: merge commit [`df29c67`](https://github.com/Artem7898/novatradecore/commit/df29c676211cf3f54db54113de6359e6916e527b) обновил Docker uv image до `0.13.12`. Head той Dependabot-ветки `1b6157a` является предком проверенного `master`: [сравнение](https://github.com/Artem7898/novatradecore/compare/1b6157a25903e5f7503d361a4375365ecdae3984...dbcf94ffcf1b7fe24f2df983154514f571ba06e9) показывает три коммита впереди и ни одного позади. PR #22 переносит изменения основной ветки обратно в уже использованную ветку Dependabot. Его закрытие — рекомендация владельцу, а не выполненное действие.

### Почему старых зелёных checks недостаточно

У всех десяти перечисленных Dependabot-веток проверенный head содержит `filelock==4.2.6`. Успешные проверки на этих head прошли **1–27 ноября 2026 года**, до исправления найденных уязвимостей. В [#23](https://github.com/Artem7898/novatradecore/pull/23) обновлён `filelock` до `4.3.3`; исправление уже входит в проверенный `master`.

Это не означает, что обычный трёхсторонний merge любого такого PR обязательно откатит `filelock`: исходные diffs этих PR его не меняют, и непересекающиеся изменения могут объединиться корректно. Но старый зелёный результат не проверяет сегодняшние зависимости, advisory database и результат интеграции с `master`. Поэтому принимаемую ветку следует актуализировать и проверить заново. Поле GitHub `mergeable` отражает возможность объединения, а не безопасность зависимостей или полноценную проверку совместимости.

На проверенном `master` CI и отдельно запущенный security audit успешно завершились 8 декабря: [CI](https://github.com/Artem7898/novatradecore/actions/runs/47967855280), [security audit](https://github.com/Artem7898/novatradecore/actions/runs/47967869560). Это результат указанной ревизии на момент запуска; последующие обновления требуют новых проверок.

## Различия, которые важны при review

### Версия action, установленного uv и Docker image

Это три независимых настройки:

| Настройка на проверенном master | Назначение |
|---|---|
| `astral-sh/setup-uv` закреплён полным SHA, комментарий `v7` | GitHub Action, который устанавливает и кеширует uv |
| `with.version: "0.12.23"` в CI/security | Версия самого uv, устанавливаемого этим action |
| `FROM ghcr.io/astral-sh/uv:0.13.12 AS uv` | Источник бинарных файлов uv/uvx для Docker builder |

PR #19 обновляет только action. Согласование версии самого uv между CI и Docker требует отдельного изменения и проверки `uv sync --frozen`, экспорта requirements, сборки wheel и контейнера. Различие версий само по себе не доказывает несовместимость.

### Ruff в CI и pre-commit

CI выполняет `uv run --frozen ruff`, используя версию из `uv.lock`. Hooks в [.pre-commit-config.yaml](../.pre-commit-config.yaml) устанавливают отдельный Ruff из `ruff-pre-commit`, закреплённый на `rev: v0.17.3`. Поэтому #17 сам по себе оставляет локальные hooks на прежней версии. При принятии обновления следует согласовать `rev` с проверенной версией lock-файла и повторить hooks, `ruff check` и `ruff format --check`. Наличие hooks не заменяет CI.

### Major-обновления GitHub Actions

Обновления checkout/setup-python/upload-artifact переходят на Node 24; требуется Actions Runner не ниже `2.327.1`. В текущих workflow используются GitHub-hosted `ubuntu-24.04`; при переносе на self-hosted runner его версию нужно проверить отдельно. Для аутентифицированных Git-команд из Docker container action новый checkout дополнительно указывает runner `2.329.0+`; нынешняя сборка через обычный `docker build` такой сценарий не реализует.

Checkout v7 меняет безопасные defaults при работе с fork-кодом в `pull_request_target` и `workflow_run`. Текущий CI использует `pull_request`, `push` и `workflow_dispatch`, но изменение событий требует повторного рассмотрения этого поведения. Не меняйте событие на более привилегированное, чтобы обойти отказ checkout. Все рассматриваемые Actions PR сохраняют закрепление на полном SHA; при review следует проверять SHA и соответствующий upstream release.

Подробности upstream: [checkout v7](https://github.com/actions/checkout/tree/3d3c42e5aac5ba805825da76410c181273ba90b1), [setup-python v7.1.0](https://github.com/actions/setup-python/tree/6d4fd22b20465ccc0f7354476588e8df7c9ca0e0), [upload-artifact v7.0.2](https://github.com/actions/upload-artifact/releases/tag/v7.0.2), [setup-uv v10.4.0](https://github.com/astral-sh/setup-uv/releases/tag/v10.4.0).

### Major-обновления Python-пакетов

Redis в `pyproject.toml` — **Python-клиент redis-py**. Сервер Redis в Compose/CI закреплён отдельно на серии 7.4. Production использует клиент через Django RedisCache для общей квоты запросов; при недоступности кеша ingestion отвечает `503`, readiness также сообщает об отказе. Для #9 нужно получить успешный `test_redis_shares_atomic_quota_across_concurrent_clients` с настоящим Redis, а также проверить отказ кеша и `/health/ready/`. Не ограничивайтесь import smoke test.

Для django-stubs [матрица версии 6.1.2](https://github.com/typeddjango/django-stubs/blob/6.1.2/README.md#L56-L71) указывает Django 6.1 как основную цель, Django 6.0/5.2 — как partial support; версия 5.2.9 ориентирована на Django 5.2. Это не полная несовместимость, но сознательное изменение уровня поддержки. Проект использует Pyright, поэтому положительный результат mypy в чужом проекте не заменяет его собственную strict-проверку.

## Порядок безопасного обновления

1. Убедитесь, что PR направлен **из ветки изменения в `master`**, изучите manifest, lock diff, release notes и диапазоны совместимости. Patch или post-release не гарантируют отсутствие изменений поведения; major с расширением верхнего ограничения требует отдельного решения.
2. Актуализируйте принимаемую ветку от текущего `master` через GitHub Update branch либо предусмотренный проектом rebase. При конфликтах в `uv.lock` сохраните изменения основной ветки и заново разрешите зависимости средствами uv; не копируйте старый lock целиком. Проверьте, что `filelock` остался **не ниже 4.3.3**, и что аудит не обнаруживает новых advisory для выбранной версии.
3. Для целевого обновления используйте `uv lock --upgrade-package ИМЯ_ПАКЕТА`, изучите весь diff, затем установите окружение через `uv sync --frozen`. При изменении допустимой major-серии сначала согласуйте диапазон в `pyproject.toml`. Хеши пакетов не редактируйте вручную.
4. Получите свежий CI на актуализированной ветке: **Python 3.12 / PostgreSQL**, **Python 3.13 / PostgreSQL**, **Locked dependency audit**, **Container build**. Убедитесь, что Redis integration test действительно выполнялся и не был skipped. Дополнительно проверьте затронутые свойства: Ruff hooks, artifacts, установку uv или поведение RedisCache.
5. Принимайте обновления по одному, начиная с #14, затем небольших обновлений инструментов и Actions. После каждого слияния проверяйте CI `master`; оставшиеся ветки актуализируйте повторно, если изменился результат их интеграции. Major Redis и django-stubs рассматривайте отдельно. Следование этому порядку не является командой на автоматический merge.
6. После изменения security workflow запустите **Scheduled dependency audit → Run workflow** для нужной ветки; после принятия проверьте запуск на `master`. Зафиксируйте пользовательски значимые изменения и совместимость в [CHANGELOG](../CHANGELOG.md).

## Воспроизведение аудита и разбор ошибок

Из корня репозитория с поддерживаемым Python:

```bash
uv sync --frozen
uv export --frozen --all-groups --no-emit-project --format requirements-txt --output-file /tmp/novatrade-audit-requirements.txt
uv run --frozen pip-audit --disable-pip --no-deps --require-hashes -r /tmp/novatrade-audit-requirements.txt
```

Экспорт содержит runtime, dev, load и их транзитивные зависимости с хешами. Здесь `--no-deps` не исключает транзитивные пакеты из проверки: они уже перечислены в полном экспорте; опция отключает повторное разрешение зависимостей самим pip-audit. Не заменяйте полный экспорт списком только прямых runtime-зависимостей.

`pip-audit` с сообщением о найденных CVE и exit code `1` означает, что проверка сработала и нашла проблему. Нужно найти путь зависимости, выбрать исправленную совместимую версию, обновить lock и повторить все затронутые проверки. **Не добавляйте игнорирование CVE, `continue-on-error`, `|| true` и не исключайте группы пакетов ради зелёного статуса.** Нижняя граница `filelock>=4.3.3` сохраняет уже выполненное исправление; отсутствие новых известных уязвимостей подтверждает повторный аудит, а не само сравнение номера версии.

`Startup failure` без выполненных шагов — другая категория: откройте annotations, проверьте статус GitHub Actions и повторите запуск. Общее сообщение `An unexpected error has occurred` само по себе не доказывает ошибку YAML или приложения. Если повторный запуск начал steps, разберите их реальные логи. Если повторяется именно отказ запуска, используйте полный текст annotation и текущую конфигурацию workflow; обновление Python-пакетов не исправляет отказ GitHub выделить job.

Дополнительные команды локальных проверок, настройки тестовых PostgreSQL/Redis и требования к coverage описаны в [руководстве разработчика](development.md).
