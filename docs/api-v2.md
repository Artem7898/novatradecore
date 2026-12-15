# История сделок и TypeScript SDK

[OpenAPI 3.1](openapi.json) · [Запись сделок v1](api.md) · [Версионирование и границы доступа](adr/0001-scoped-trade-history.md) · [SDK](../sdk/typescript/client.ts) · [Webhooks](webhooks.md)

## Изолированный запуск

Из корня проекта выполните тесты с синтетическими сделками. Тестовый клиент Django обращается к фактическим маршрутам внутри процесса. SQLite работает в памяти. Внешние ключи, публикация HTTP-сервера и доступ к рабочей БД не требуются.

```bash
uv sync --frozen
DJANGO_SETTINGS_MODULE=config.settings.test TEST_DATABASE_ENGINE=sqlite \
  uv run --frozen pytest -q tests/test_api_v2.py
```

`test_sandbox_contract` создаёт сделку через v1, повторяет запись и читает одну строку через v2. Остальные тесты проверяют границы арендаторов, права, квоту, фильтры, подпись курсора и сбои хранения. Для проверки точности предельных сумм используйте PostgreSQL по [инструкции для разработчиков](development.md).

Для автономной проверки SDK нужны TypeScript и Node.js 22 или новее. Пример использует подставной транспорт и не отправляет запросы в сеть.

```bash
out=$(mktemp -d)
tsc --strict --target ES2022 --module commonjs --lib ES2022,DOM \
  --outDir "$out" sdk/typescript/client.ts sdk/typescript/sandbox.ts
node "$out/sandbox.js"
```

## Подключение клиента

Оператор закрепляет идентификаторы источников за организацией. Проверьте принадлежность всех исторических записей до назначения прав. При общей бирже для нескольких организаций требуются различные `exchange_id`. Пример значения `NOVA_ACCESS_POLICY` для одного клиента с правом чтения приведён ниже.

```json
{
  "tenants": {"demo": {"exchanges": ["demo-exchange"], "limit": 100}},
  "clients": {"reader": {"tenant": "demo", "scopes": ["trades:read"]}}
}
```

Ключ клиента `reader` задаётся отдельно в `INGEST_API_TOKENS`. Держите его на сервере в хранилище секретов. Передача возможна по HTTPS через `Authorization: Bearer <credential>`. Можно использовать JWT согласно политике оператора. Сначала опишите **всех действующих клиентов** в политике. Для записи через v1 им потребуется `trades:write`. При отсутствии политики чтение v2 закрыто.

Квоты применяются по клиенту и суммарно по арендатору за окно `INGEST_RATE_WINDOW_SECONDS`. У клиента действует `INGEST_RATE_LIMIT`, у арендатора — `limit` в политике. Каждый запрос страницы расходует квоту.

## GET /api/v2/trades/

```http
GET /api/v2/trades/?exchange_id=demo-exchange&symbol=SOL%2FUSDC&side=BUY&limit=25 HTTP/1.1
Host: api.example.invalid
Authorization: Bearer <credential>
```

| Параметр | Правило |
|---|---|
| `exchange_id` | Точное совпадение, до 50 непробельных символов. Без фильтра доступны все разрешённые источники. |
| `symbol` | Точное совпадение, например `SOL/USDC`. Используйте верхний регистр и котировку USD, USDT или USDC. |
| `side` | `BUY` или `SELL` |
| `limit` | Целое от 1 до 100, по умолчанию 50 |
| `cursor` | Значение `next_cursor` предыдущего ответа, срок действия 900 секунд |

Параметры необязательны. Повторённые, неизвестные и пустые параметры отклоняются. Передавайте фильтры без изменений на следующих страницах. Разрешено менять размер страницы. Кодируйте курсор как значение параметра URL. Подпись защищает целостность, содержимое курсора не зашифровано.

```json
{
  "items": [
    {
      "id": "008f82d1-b6d6-47f8-9543-5d82b861ab12",
      "exchange_id": "demo-exchange",
      "trade_id": "event-1",
      "symbol": "SOL/USDC",
      "side": "BUY",
      "price": "150.250000000",
      "quantity": "10.500000000",
      "notional": "1577.625000000000000000",
      "quote_currency": "USDC",
      "risk": {"risk_score": "0.00", "is_high_risk": false, "reason": null},
      "created_at": "2026-01-01T00:00:00Z"
    }
  ],
  "next_cursor": null
}
```

Сортировка идёт от новых записей к старым по `created_at`, затем по убыванию UUID. При `next_cursor: null` обход закончен. Новые записи перед текущей страницей попадут в следующий обход с начала. После истечения курсора начните заново и устраняйте повторы по `(exchange_id, trade_id)`.

## TypeScript на сервере

Скопируйте [client.ts](../sdk/typescript/client.ts) в проект с поддержкой Fetch API. Пример рассчитан на выполнение внутри асинхронной функции. Передавайте только доверенный HTTPS-адрес без пути. Параметр `credential` содержит ключ или JWT без префикса `Bearer`.

```ts
import { tradeClient } from "./client.js";

async function syncTrades(origin: string, credential: string, save: (id: string, amount: string) => Promise<void>) {
  const api = tradeClient(origin, credential);
  const signal = AbortSignal.timeout(30_000);
  for await (const row of api.trades({ symbol: "SOL/USDC", limit: 25 }, signal)) {
    await save(row.id, row.notional);
  }
}
```

`listTrades(query, signal)` получает одну страницу. `ingestTrade(input, signal)` возвращает объект с полями `trade` и `created`. Все денежные значения передаются строками. Для вычислений используйте десятичную арифметику. SDK типизирует ответы и передаёт сетевые ошибки вызывающему коду. Автоматические повторы отключены.

## Ошибки

Пример JSON ошибки приложения — `{"error":"Invalid or expired cursor"}`. SDK возвращает HTTP-ошибки через `TradeApiError` с полями `status`, `message`, `retryAfterSeconds`. Приоритет имеет код ответа. Прокси и ограничение HTTP-методов могут вернуть пустое тело или HTML.

| Код | Действие |
|---|---|
| 400 | Исправьте параметры или начните обход заново с исходными фильтрами. |
| 401 | Проверьте учётные данные и наличие политики. |
| 403 | Проверьте HTTPS, права и назначение источника. |
| 405 | Используйте GET для списка и POST для записи. |
| 409 | В v1 уже есть другое событие с таким ключом. Сверьте данные без смены ключа. |
| 413, 422 | В v1 уменьшите тело или исправьте JSON по схеме. |
| 429 | Подождите число секунд из `Retry-After`. |
| 503 | Проверьте доступность хранилища, очереди событий и контроля квот. Если есть `Retry-After`, соблюдайте задержку. Повторяйте запись с тем же ключом и содержимым. |
