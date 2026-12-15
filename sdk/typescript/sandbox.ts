/** Offline SDK smoke test. All requests terminate in the injected transport. */
import { tradeClient, TradeApiError, type TradeInput } from "./client.js";

const input: TradeInput = {
  exchange_id: "demo", trade_id: "event-1", symbol: "SOL/USDC",
  side: "BUY", price: "150.250000000", quantity: "10.500000000",
};
const stored = {
  ...input, id: "008f82d1-b6d6-47f8-9543-5d82b861ab12",
  created_at: "2026-01-01T00:00:00Z", quote_currency: "USDC",
  notional: "1577.625000000000000000",
  risk: { risk_score: "0.00", is_high_risk: false, reason: null },
};

async function run() {
  let calls = 0;
  const api = tradeClient("https://sandbox.invalid", "offline", async (target, init) => {
    const url = new URL(String(target));
    if (new Headers(init?.headers).get("Authorization") !== "Bearer offline") throw Error("auth");
    calls++;
    if (calls === 1 && url.pathname === "/api/v1/trades/ingest/" && init?.method === "POST") {
      const { exchange_id, trade_id, ...trade } = stored;
      return Response.json(trade, { status: 201 });
    }
    if (url.pathname !== "/api/v2/trades/" || init?.method !== "GET") throw Error("route");
    if (calls === 2 && url.searchParams.get("symbol") === input.symbol) {
      return Response.json({ items: [stored], next_cursor: "next:page" });
    }
    if (calls === 3 && url.searchParams.get("cursor") === "next:page") {
      return Response.json({ items: [], next_cursor: null });
    }
    return Response.json({ error: "Rate limit exceeded" }, { status: 429, headers: { "Retry-After": "3" } });
  });
  if (!(await api.ingestTrade(input)).created) throw Error("ingestion");
  const seen = [];
  for await (const item of api.trades({ symbol: input.symbol })) seen.push(item.notional);
  if (seen.length !== 1 || seen[0] !== stored.notional || calls !== 3) throw Error("pagination");
  try {
    await api.listTrades();
  } catch (e) {
    if (e instanceof TradeApiError && e.status === 429 && e.retryAfterSeconds === 3) {
      console.log("Offline ingestion, pagination, precision and 429 checks passed.");
      return;
    }
    throw e;
  }
  throw Error("missing quota error");
}
void run();
