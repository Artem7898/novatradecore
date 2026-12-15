"""Scoped trade history. A cursor identifies a position, never grants access."""

import hashlib
import json
import re
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from django.core import signing
from django.core.exceptions import TooManyFieldsSent
from django.db import DatabaseError
from django.db.models import Q
from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from django.views.decorators.vary import vary_on_headers

from trades.api.security import authorize_scoped, get_access
from trades.models import Trade
from trades.schemas.responses import RiskAssessmentOut, TradeSchemaOut

CURSOR_SECONDS = 900
_FILTERS = {
    "symbol": re.compile(r"[A-Z0-9]{1,14}/(?:USD|USDT|USDC)"),
    "side": re.compile(r"BUY|SELL"),
    "exchange_id": re.compile(r"\S{1,50}"),
}


class HistoryItem(TradeSchemaOut):
    exchange_id: str
    trade_id: str


def _serialize(row: Trade) -> HistoryItem:
    return HistoryItem(
        id=str(row.pk),
        symbol=row.symbol,
        side=cast(Literal["BUY", "SELL"], row.side),
        price=row.price,
        quantity=row.quantity,
        notional=row.notional,
        quote_currency=row.quote_currency,
        risk=RiskAssessmentOut(risk_score=row.risk_score, is_high_risk=row.is_high_risk, reason=row.risk_reason),
        created_at=row.created_at,
        exchange_id=row.exchange_id,
        trade_id=row.trade_id,
    )


def _query(request: HttpRequest) -> tuple[dict[str, str], int, str | None]:
    filters: dict[str, str] = {}
    limit = 50
    cursor = None
    for key, values in request.GET.lists():
        if len(values) != 1 or not values[0] or "\x00" in values[0]:
            raise ValueError
        value = values[0]
        if key == "limit" and re.fullmatch(r"[1-9][0-9]?|100", value):
            limit = int(value)
        elif key == "cursor" and value.isascii() and len(value) <= 512:
            cursor = value
        elif key in _FILTERS and _FILTERS[key].fullmatch(value):
            filters[key] = value
        else:
            raise ValueError
    return filters, limit, cursor


@never_cache
@vary_on_headers("Authorization")
@require_GET
async def list_trades(request: HttpRequest) -> JsonResponse:
    denied = await authorize_scoped(request, "trades:read")
    if denied is not None:
        return denied
    access = get_access(request)
    try:
        filters, limit, cursor = _query(request)
    except (ValueError, TooManyFieldsSent):
        return JsonResponse({"error": "Invalid query"}, status=400)
    if "exchange_id" in filters and filters["exchange_id"] not in access.exchanges:
        return JsonResponse({"error": "Forbidden"}, status=403)

    # Bind the signature to this principal and effective visibility without embedding the policy in the URL.
    context = json.dumps([access.tenant, access.subject, sorted(access.exchanges), filters], sort_keys=True)
    salt = "trades.v2." + hashlib.sha256(context.encode()).hexdigest()
    query = Trade.objects.filter(exchange_id__in=access.exchanges, **filters).order_by("-created_at", "-id")
    if cursor is not None:
        try:
            position = cast(tuple[str, str], signing.loads(cursor, salt=salt, max_age=CURSOR_SECONDS))
            created, pk = datetime.fromisoformat(position[0]), UUID(position[1])
        except (signing.BadSignature, ValueError):
            return JsonResponse({"error": "Invalid or expired cursor"}, status=400)
        query = query.filter(Q(created_at__lt=created) | Q(created_at=created, id__lt=pk))
    try:
        rows = [row async for row in query[: limit + 1]]
    except DatabaseError:
        return JsonResponse({"error": "Trade storage unavailable"}, status=503)
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = signing.dumps([last.created_at.isoformat(), str(last.pk)], salt=salt)
    items = [_serialize(row).model_dump(mode="json") for row in rows[:limit]]
    return JsonResponse({"items": items, "next_cursor": next_cursor})
