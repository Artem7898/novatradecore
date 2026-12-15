# NovaTradeCore · Hands-on course / Практический курс

**11:10 · 720p · EN / RU** · [Playlist / Плейлист](course.m3u?raw=true) · [API](../api.md) · [Uniswap V2](../dex-adapter.md) · [Commands / Команды](../demo/README.md)

Open any lesson on its own. To watch all three in order, save the playlist and the three MP4s in the same folder, keeping their filenames, then open `course.m3u` in VLC. Each table starts at the beginning of its own video. Select **Audio → Audio Track** and **Subtitle → Sub Track** to change languages.

Каждый урок можно посмотреть отдельно. Чтобы посмотреть весь курс по порядку, сохраните плейлист и три MP4 в одну папку под исходными именами, затем откройте `course.m3u` в VLC. Время в каждой таблице отсчитывается от начала соответствующей части. Для русской озвучки выберите **Аудио → Аудиодорожка → Русский**, для субтитров — **Субтитры → Дорожка субтитров**.

## 1. Your first trade / Первая сделка

[Download / Скачать MP4](01-first-trade.mp4?raw=true) · 03:42 · 7.0 MB

| Time | English | Русский |
|---|---|---|
| 00:00 | One trade, two messages | Одна сделка и два сообщения |
| 00:18 | What the service does | Зачем нужен сервис |
| 00:42 | Two ways to work with trades | Два сценария работы |
| 01:02 | Start a local instance | Локальный запуск |
| 01:28 | Can the application accept work? | Готов ли сервис к работе? |
| 01:50 | Prepare the HTTP request | Подготовка запроса |
| 02:12 | Build the six-field message | Шесть полей сделки |
| 02:39 | Read the receipt | Разбор ответа |
| 02:59 | Measure trade value | Расчёт суммы сделки |
| 03:21 | Protect decimal precision | Точность десятичных чисел |

## 2. Risk and retries / Риск и повторные запросы

[Download / Скачать MP4](02-risk-and-retries.mp4?raw=true) · 03:40 · 7.2 MB

| Time | English | Русский |
|---|---|---|
| 00:00 | Two rules set the risk flag | Два правила оценки риска |
| 00:21 | Which trade gets flagged? | Какая сделка получит отметку? |
| 00:42 | Retry after a lost response | Повтор после потери ответа |
| 01:02 | When a retry changes the facts | Конфликт при повторе |
| 01:22 | Correct the request or wait? | Исправить запрос или подождать? |
| 01:52 | Open the administration panel | Вход в панель управления |
| 02:11 | Find the right record | Поиск сделки |
| 02:32 | Inspect the saved values | Проверка сохранённых данных |
| 02:53 | Follow a request through Django | Путь запроса внутри Django |
| 03:20 | Where batching fits | Пакетная обработка |

## 3. Uniswap V2 and practice / Uniswap V2 и практика

[Download / Скачать MP4](03-uniswap-v2.mp4?raw=true) · 03:48 · 7.4 MB

| Time | English | Русский |
|---|---|---|
| 00:00 | Replay a file without a server | Сверка файла без сервера |
| 00:23 | Read the swap from the pool’s side | Обмен со стороны пула |
| 00:51 | Check the report totals | Проверка итогов отчёта |
| 01:12 | Can every swap enter the API? | Можно ли передать все обмены в API? |
| 01:40 | Investigate a disputed event | Проверка спорного события |
| 02:10 | Use the exit code | Коды завершения |
| 02:33 | Verify the installation | Проверка установки |
| 02:56 | What to measure before deployment | Что измерить до запуска |
| 03:19 | Try it yourself | Самостоятельная работа |

## Examples / Примеры

The HTTP examples and Django admin screens use synthetic trades in a temporary SQLite database. The development Compose stack uses PostgreSQL. The offline tool reads [sample swap logs](../../tests/fixtures/uniswap_v2/) independently of the API. Both narrations use [Piper voices](../demo/README.md#narration--озвучка).

В примерах HTTP и на экранах админки Django показаны учебные сделки из временной базы SQLite. При запуске через Docker Compose используется PostgreSQL. Утилита сверки читает [учебные события обмена](../../tests/fixtures/uniswap_v2/) независимо от API. Обе звуковые дорожки синтезированы с помощью Piper.
