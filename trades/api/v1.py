"""Authenticated HTTP adapter for transactional trade ingestion."""

import json
from typing import Literal, cast

import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import DatabaseError
from django.http import HttpRequest, JsonResponse
from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from pydantic import ValidationError

from trades.adapters.solana import unique_fields
from trades.api.dependencies import get_ingest_service
from trades.api.security import authorize_exchange, authorize_ingest, authorize_ingest_sync, current_access
from trades.models import Trade
from trades.schemas.fills import AccountedTrade, FillPolicy
from trades.schemas.requests import TradeSchemaIn
from trades.schemas.responses import RiskAssessmentOut, TradeSchemaOut
from trades.services.events import OutboxFull, record_conflict
from trades.services.fills import InvalidFill
from trades.services.ingest_trade import TradeConflictError

logger = structlog.get_logger(__name__)


def _parse(request: HttpRequest) -> TradeSchemaIn | JsonResponse:
    try:
        policy: FillPolicy | None = settings.NOVA_FILL_POLICY
        if policy is None:
            data = TradeSchemaIn.model_validate(json.loads(request.body))
        else:
            raw = json.loads(request.body, object_pairs_hook=unique_fields)
            schema = AccountedTrade if isinstance(raw, dict) and "fill" in raw else TradeSchemaIn
            data = schema.model_validate(raw)
    except RequestDataTooBig:
        return JsonResponse({"error": "Request body too large"}, status=413)
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError, ValueError, RecursionError):
        return JsonResponse({"error": "Invalid trade payload"}, status=422)

    denied = authorize_exchange(request, data.exchange_id)
    if denied is not None:
        return denied

    if policy is not None and (route := policy.exchanges.get(data.exchange_id)):
        access = current_access(request)
        if access is None or access.tenant != route.tenant:
            return JsonResponse({"error": "Forbidden"}, status=403)
    return data


@csrf_exempt
@require_POST
async def ingest_trade(request: HttpRequest) -> JsonResponse:
    denied = await authorize_ingest(request)
    if denied is not None:
        return denied
    data = _parse(request)
    if isinstance(data, JsonResponse):
        return data
    try:
        trade, created = await get_ingest_service().ingest(data)
    except InvalidFill:
        return JsonResponse({"error": "Invalid trade payload"}, status=422)
    except TradeConflictError as exc:
        if settings.NOVA_OUTBOX_ENABLED:
            return await sync_to_async(_conflict, thread_sensitive=True)(exc.trade, data)
        return _conflict(exc.trade, data)
    except DatabaseError as exc:
        return _unavailable(exc)
    return _response(trade, created)


@csrf_exempt
@require_POST
def ingest_sync(request: HttpRequest) -> JsonResponse:
    """For synchronous Django workers. Each request owns its ORM connection until close."""
    denied = authorize_ingest_sync(request)
    if denied is not None:
        return denied
    data = _parse(request)
    if isinstance(data, JsonResponse):
        return data
    try:
        trade, created = get_ingest_service().persist(data)
    except InvalidFill:
        return JsonResponse({"error": "Invalid trade payload"}, status=422)
    except TradeConflictError as exc:
        return _conflict(exc.trade, data)
    except DatabaseError as exc:
        return _unavailable(exc)
    return _response(trade, created)


def _conflict(trade: Trade, data: TradeSchemaIn) -> JsonResponse:
    if settings.NOVA_OUTBOX_ENABLED:
        try:
            record_conflict(trade, data)
        except DatabaseError:
            return _queue_unavailable()
    return JsonResponse({"error": "Event key conflicts with an existing trade"}, status=409)


def _queue_unavailable() -> JsonResponse:
    return JsonResponse({"error": "Event queue unavailable"}, status=503, headers={"Retry-After": "1"})


def _unavailable(exc: DatabaseError) -> JsonResponse:
    if isinstance(exc, OutboxFull):
        return _queue_unavailable()
    logger.error("trade_storage_unavailable")
    return JsonResponse({"error": "Trade storage unavailable"}, status=503)


def _response(trade: Trade, created: bool) -> JsonResponse:
    result = TradeSchemaOut(
        id=str(trade.id),
        symbol=trade.symbol,
        side=cast(Literal["BUY", "SELL"], trade.side),
        price=trade.price,
        quantity=trade.quantity,
        notional=trade.notional,
        quote_currency=trade.quote_currency,
        risk=RiskAssessmentOut(risk_score=trade.risk_score, is_high_risk=trade.is_high_risk, reason=trade.risk_reason),
        created_at=trade.created_at,
    )
    logger.info("trade_ingested", created=created, exchange=trade.exchange_id)
    return JsonResponse(result.model_dump(mode="json"), status=201 if created else 200)


urlpatterns = [path("ingest/", ingest_sync if settings.NOVA_INGEST_WORKERS else ingest_trade, name="ingest_trade")]
