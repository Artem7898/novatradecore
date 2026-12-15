# Your first trade · Первая сделка

[Download MP4 · Скачать MP4](novatradecore.mp4?raw=true) · [English captions](en.vtt) · [Русские субтитры](ru.vtt) · [API](../api.md) · [Uniswap V2](../dex-adapter.md)

Open the downloaded file in VLC. Select **Audio → Audio Track** for narration and **Subtitle → Sub Track** for captions. English is the default. Some browsers play only the default track.

Откройте скачанный файл в VLC. Выберите **Аудио → Аудиодорожка → Русский**. Субтитры переключаются отдельно в меню **Субтитры → Дорожка субтитров**. Если браузер воспроизводит только английский звук, скачайте файл целиком.

## Follow along · Повторить шаги

The animation uses synthetic examples. The HTTP request stores a local record. The offline command reads independent fixtures, never posts trades and needs no wallet or network.

В ролике использованы учебные данные. Запрос к API сохраняет запись в локальной БД. Офлайн-команда работает с отдельными файлами примеров, не отправляет сделки и не требует кошелька или сети.

### 00:05 – 00:18 · Startup · Запуск

Use Python 3.12 or 3.13, Make and Docker Compose v2. Start in the repository root. Skip `make init` if you already have a local `.env`. Wait for two HTTP 200 responses.

Понадобятся Python 3.12 или 3.13, Make и Docker Compose v2. Выполните команды в корне проекта. Если локальный `.env` уже есть, пропустите `make init`. Дождитесь двух ответов HTTP 200.

```bash
make init
make up
curl -i http://127.0.0.1:8000/health/live/
curl -i http://127.0.0.1:8000/health/ready/
```

### 00:18 – 00:55 · Record and replay · Запись и повтор

In an HTTP client, send a `POST` to `http://127.0.0.1:8000/api/v1/trades/ingest/` with `Content-Type: application/json`. Set `Authorization` to `Bearer <token>` using the value for `local-ingestor` in the generated `INGEST_API_TOKENS` map. Keep it in a private client variable and out of shared request files.

В HTTP-клиенте отправьте `POST` по указанному адресу с типом содержимого `application/json`. Для заголовка `Authorization: Bearer <token>` возьмите значение ключа `local-ingestor` из `INGEST_API_TOKENS` в созданном файле `.env`. Сохраните его в приватной переменной клиента. Не публикуйте токен вместе с запросом.

```json
{
  "symbol": "WETH/USDC",
  "side": "BUY",
  "price": "2500",
  "quantity": "1",
  "exchange_id": "demo",
  "trade_id": "swap-001"
}
```

| Request · Запрос | HTTP | What to check · Что проверить |
|---|---|---|
| New key · Новый ключ | 201 | `notional` = 2500 USDC, `risk.is_high_risk` = `false` |
| Same data · Те же данные | 200 | Same `id` · Прежний `id` |
| Change only `price` to `"2501"` · Поменять только цену на `"2501"` | 409 | Original record unchanged · Исходная запись не изменилась |

The notional is the trade value. Profit and loss are outside this calculation. To inspect the record, create a local administrator once, sign in at [Django admin](http://127.0.0.1:8000/admin/) and search **Trades** for `swap-001`.

Номинал показывает сумму сделки. Прибыль и убыток здесь не вычисляются. Для просмотра записи один раз создайте администратора, войдите в [панель Django](http://127.0.0.1:8000/admin/) и найдите `swap-001` в разделе **Trades**.

```bash
docker compose run --rm web python manage.py createsuperuser
```

### 00:55 – 01:26 · Offline reconciliation · Офлайн-сверка

Run each example from the repository root. The second command intentionally returns exit code 1. The report identifies competing block hashes, a conflict, a removal and a rejected log.

Выполните команды в корне проекта. Для второго примера ожидается код возврата 1. В отчёте есть разные хеши блока на одной высоте, конфликт, удаление и отклонённая запись.

```bash
f=tests/fixtures/uniswap_v2
python -m trades.reconcile_dex "$f/clean.json" --manifest "$f/manifest.json"
python -m trades.reconcile_dex "$f/anomalies.json" --manifest "$f/manifest.json"
```

The clean file has five logs, four unique swaps and one duplicate. Only two fit the API exactly. Keep the price of 1/3 USDC per WETH and quantity of 1.000000000000000001 WETH in their original precision.

В первом файле пять записей, четыре уникальных обмена и один повтор. Два обмена совместимы с API без округления. Для остальных сохраните точную цену 1/3 USDC за WETH и количество 1,000000000000000001 WETH.

### 01:26 – 01:32 · Shutdown · Остановка

`make down` stops the containers and keeps the database volume. Repeating the example later can therefore return HTTP 200 on the first request.

Команда `make down` останавливает контейнеры и сохраняет том БД. При следующем запуске первый запрос с теми же данными может сразу вернуть HTTP 200.

## Narration · Озвучка

Both tracks were synthesized locally with [Piper](https://github.com/OHF-Voice/piper1-gpl). The voice archives include the model cards. Обе дорожки синтезированы локально. Карточки моделей входят в архивы голосов.

| Language · Язык | Voice · Голос | Training dataset · Данные для обучения |
|---|---|---|
| English | [en_US-ljspeech-high](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-ljspeech-high.tar.bz2) | [The LJ Speech Dataset](https://keithito.com/LJ-Speech-Dataset/), Keith Ito and Linda Johnson, public domain |
| Русский | [ru_RU-dmitri-medium](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-ru_RU-dmitri-medium.tar.bz2) | [Nabu Casa](https://github.com/NabuCasa/voice-datasets), [CC0](https://creativecommons.org/publicdomain/zero/1.0/) |
