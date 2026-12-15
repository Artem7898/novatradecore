/** Server-side SDK. Keep monetary values as strings or use a decimal library. */
export type TradeInput = {
  exchange_id: string;
  trade_id: string;
  symbol: string;
  side: "BUY" | "SELL";
  price: string;
  quantity: string;
};

export type Trade = Omit<TradeInput, "exchange_id" | "trade_id"> & {
  id: string;
  created_at: string;
  quote_currency: string;
  notional: string;
  risk: { risk_score: string; is_high_risk: boolean; reason: string | null };
};
export type HistoryItem = Trade & Pick<TradeInput, "exchange_id" | "trade_id">;
export type TradePage = { items: HistoryItem[]; next_cursor: string | null };
export type TradeQuery = Partial<Pick<TradeInput, "exchange_id" | "symbol" | "side">> & {
  limit?: number;
  cursor?: string;
};

export class TradeApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly retryAfterSeconds: number | null,
  ) {
    super(message);
    this.name = "TradeApiError";
  }
}

export function tradeClient(
  origin: string,
  bearer: string,
  transport: typeof fetch = fetch,
) {
  const base = new URL(origin);
  if (base.protocol !== "https:" || base.origin + "/" !== base.href || !bearer.trim()) {
    throw new Error("Provide an HTTPS origin and a non-empty bearer credential");
  }
  async function request<T>(url: URL, init: RequestInit): Promise<{ status: number; body: T }> {
    const headers = new Headers(init.headers);
    headers.set("Authorization", "Bearer " + bearer);
    const res = await transport(url, {
      ...init, headers, redirect: "error", cache: "no-store", credentials: "omit",
    });
    if (!res.ok) {
      const error = await res.json().catch(() => null);
      const retry = res.headers.get("Retry-After");
      throw new TradeApiError(
        res.status,
        typeof error?.error === "string" ? error.error : "Trade API request failed",
        retry && /^\d+$/.test(retry) ? Number(retry) : null,
      );
    }
    return { status: res.status, body: (await res.json()) as T };
  }
  async function ingestTrade(data: TradeInput, signal?: AbortSignal) {
    const result = await request<Trade>(new URL("/api/v1/trades/ingest/", base), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data), signal: signal ?? null,
    });
    return { trade: result.body, created: result.status === 201 };
  }
  async function listTrades(query: TradeQuery = {}, signal?: AbortSignal): Promise<TradePage> {
    const url = new URL("/api/v2/trades/", base);
    for (const [name, value] of Object.entries(query)) {
      if (value !== undefined) url.searchParams.set(name, String(value));
    }
    return (await request<TradePage>(url, { method: "GET", signal: signal ?? null })).body;
  }
  async function* trades(query: TradeQuery = {}, signal?: AbortSignal): AsyncGenerator<HistoryItem> {
    const params = { ...query };
    while (true) {
      const page = await listTrades(params, signal);
      yield* page.items;
      if (!page.next_cursor) return;
      params.cursor = page.next_cursor;
    }
  }
  return { ingestTrade, listTrades, trades };
}
