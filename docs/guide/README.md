# NovaTradeCore · Практический видеогайд / Video guide

[Скачать видео / Download MP4](novatradecore-guide.mp4?raw=true) · **07:14** · 1600 × 900 · [Русские субтитры](ru.vtt) · [English captions](en.vtt)

[![Учёт сделок и проверка обменов Solana / Trade records and Solana swaps](cover.png)](novatradecore-guide.mp4?raw=true)

Скачайте MP4 и откройте в VLC. В меню «Воспроизведение → Глава» выберите нужный шаг. Русская озвучка включена по умолчанию. Обе звуковые дорожки и оба набора субтитров уже в файле.

Download the MP4 and open it in VLC. Select **Audio → Audio Track → English**, then **Subtitle → Sub Track → English** if needed. Jump to a section via **Playback → Chapter**. The dashboard shown in the video is in Russian.

## Практика / Follow along

Выполняйте команды из папки с `manage.py`. Переход `cd novatradecore` в ролике нужен только из родительского каталога.

NovaTradeCore ведёт учёт исполнений. Сделка совершается на бирже. Из её отчёта возьмите пару, направление, количество, цену и уникальный идентификатор каждого исполнения. На панели нет кнопки отправки ордера. Учебные команды работают с временными данными и не требуют денег, кошелька или ключей биржи.

NovaTradeCore records completed fills. It cannot submit orders. Use each fill’s exchange ID, trade ID, pair, side, price and quantity. The exercise runs in memory without an exchange account or wallet. Start in the repository root with [uv](https://docs.astral.sh/uv/) and Python 3.12 or 3.13.

```bash
uv sync --frozen
uv run --frozen python -m scripts.trade_walkthrough
uv run --frozen python -m scripts.dashboard_walkthrough
```

Откройте <http://127.0.0.1:8042/dashboard/>. В панели должны быть две покупки, одна продажа и один флаг риска. Остановите панель сочетанием Ctrl+C. Каждый сценарий создаёт отдельную временную базу с одними и теми же примерами. UUID и время различаются.

Open <http://127.0.0.1:8042/dashboard/>. Expect two buys, one sell and one high-risk trade. Stop with Ctrl+C. Each command builds its own temporary database. UUIDs and timestamps vary.

| Куда смотреть / Where to look | Контрольный результат / Expected result |
|---|---|
| [Записать покупку и продажу / Record fills](../trade-walkthrough.md) | BUY 10 × 150.25 = 1,502.50 USDC. SELL 4 × 155 = 620 USDC. These are trade values, before costs. |
| [Запись / Ingestion](../api.md) | HTTP 201 on creation. Repeat the same request for 200 with the original UUID. A changed price under the same key returns 409. Zero quantity returns 422. |
| [История / History](../api-v2.md) | Three records in the exercise. The third is a high-risk BUY of 8,000 SOL at 150 USDC. |
| [Книга / Ledger](../ledger.md) | A separate five-event sample yields 65.04 USD under FIFO, 17.04 under LIFO and 49.04 under average cost. The trade API does not post to this book. |
| [Риск / Risk](../risk-v2.md) | The three scenarios compare backtest results. They do not control live trading. |
| [Очередь / Events](../events.md) · [Уведомления / Webhooks](../webhooks.md) | Optional workers deliver events. Consumers must handle repeated delivery. |
| [Метрики / Metrics](../ingest-capacity.md) | 300 requests/s for 30 s. HTTP 503 fell from 1,953 to zero. At 310 requests/s the lab completed 309.98 writes/s. |

**06:25 · Глава 25.** Сравните одинаковые серии по 9 000 запросов до и после настройки. Сверьте ответы 201 с количеством сделок и решений о риске. В первом прогоне после настройки последняя запись вышла за границу окна на 1,16 мс. Дополнительная серия на 310/с проверяет запас.

**06:25 · Chapter 25.** Compare two 9,000-request runs. Match the HTTP 201 count to both trade and risk-decision rows. The first optimized run took 1.16 ms beyond the 30-second window. The additional 310/s run tests headroom.

## Сверка Solana / Solana reconciliation

```bash
uv run --frozen python -m trades.solana_verify --file tests/fixtures/solana/meteora_swap2.json
```

В файле один маршрут Jupiter и один вложенный обмен Meteora. Не складывайте эти суммы. У локального примера статус `chain_verified=false`. В главе о Raydium использован отдельный стенд с включённым RPC. Для повтора по подписи следуйте [инструкции](../solana-verification.md).

The example has one Jupiter route and one nested Meteora swap. Adding them would double-count the swap. File replay cannot establish finality. The [local viewer](../dashboard.md) runs offline. The Raydium RPC demonstration uses a separate server with network checks enabled. See [supported instructions and recorded transactions](../solana-demo.md) and [offline Uniswap V2 replay](../dex-adapter.md).

## Главы / Chapters

| Старт / Start | Русский | English |
|---:|---|---|
| 00:00 | От исполнения до сверки | From fill to reconciliation |
| 00:14 | Первый запуск без сервера | Run without a server |
| 00:30 | Подключение к своему сервису | Connect to your own instance |
| 00:45 | Как записать покупку | Record a purchase |
| 01:02 | Проверка суммы и квитанции | Check the value and receipt |
| 01:20 | Как записать продажу | Record a sale |
| 01:35 | Повтор без дубликата | Retry without a duplicate |
| 01:50 | Конфликт и неверные данные | Handle a conflict and invalid input |
| 02:06 | Когда срабатывает флаг риска | Inspect a high risk flag |
| 02:23 | История исполнений | Read trade history |
| 02:39 | Локальная панель | Start the dashboard |
| 02:55 | Обзор и выбор периода | Explore activity over time |
| 03:10 | Как читать пример Solana | Inspect a Solana transaction |
| 03:27 | Jupiter · маршрут и отдельные пулы | Jupiter routes and pool swaps |
| 03:42 | Meteora · суммы и адреса токенов | Meteora amounts and token mints |
| 04:00 | Raydium · CPMM и CLMM | Raydium CPMM and CLMM |
| 04:14 | Проверка через RPC | Check a transaction through RPC |
| 04:32 | Что подтверждает финальность | Interpret a finality check |
| 04:46 | Декодирование из терминала | Decode in a terminal |
| 05:01 | FIFO · себестоимость первой партии | FIFO and the oldest lot |
| 05:17 | LIFO и средняя себестоимость | LIFO and average cost |
| 05:34 | Сверка своей книги | Reconcile a ledger |
| 05:52 | Риск v2 · три учебных сценария | Compare three risk scenarios |
| 06:09 | Очередь и уведомления | Inspect the queue and alerts |
| 06:25 | Метрики и перегрузка | Read metrics and handle overload |
| 06:44 | Uniswap V2 · повторы в журнале | Find duplicates in Uniswap V2 logs |
| 06:59 | Самостоятельная проверка | Try it yourself |

## Narration · Озвучка

Both tracks were synthesized locally with [Piper](https://github.com/OHF-Voice/piper1-gpl). The voice archives include the model cards. Обе дорожки синтезированы локально. Карточки моделей входят в архивы голосов.

| Language · Язык | Voice · Голос | Training dataset · Данные для обучения |
|---|---|---|
| English | [en_US-ljspeech-high](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-ljspeech-high.tar.bz2) | [The LJ Speech Dataset](https://keithito.com/LJ-Speech-Dataset/), Keith Ito and Linda Johnson, public domain |
| Русский | [ru_RU-dmitri-medium](https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-ru_RU-dmitri-medium.tar.bz2) | [Nabu Casa](https://github.com/NabuCasa/voice-datasets), [CC0](https://creativecommons.org/publicdomain/zero/1.0/) |
