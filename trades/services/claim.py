"""PostgreSQL-only claim inside the ingestion service's READ COMMITTED transaction."""

from decimal import Decimal
from uuid import uuid4

from django.db import NotSupportedError, OperationalError, connection
from django.utils import timezone

from trades.domain.money import calculate_notional
from trades.models import Trade
from trades.schemas.requests import TradeSchemaIn

# Keep RETURNING in Django's concrete field order, independent of physical migration order.
_INSERT = """
    INSERT INTO trades_trade
        (id, symbol, side, price, quantity, exchange_id, trade_id, notional, quote_currency,
         risk_score, is_high_risk, created_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, FALSE, %s)
    ON CONFLICT (exchange_id, trade_id) DO NOTHING
    RETURNING id, symbol, side, price, quantity, exchange_id, trade_id, pnl, notional, quote_currency,
              risk_score, risk_reason, is_high_risk, created_at
"""
_FIELDS = tuple(field.attname for field in Trade._meta.concrete_fields)


def claim(data: TradeSchemaIn) -> tuple[Trade, bool]:
    """Insert one validated event. The caller compares repeats and records risk before commit."""
    if connection.vendor != "postgresql":
        raise NotSupportedError("claim_requires_postgresql")
    if not connection.in_atomic_block:
        raise RuntimeError("claim_requires_transaction")

    notional = calculate_notional(data.price, data.quantity)
    with connection.cursor() as cursor:
        cursor.execute(
            _INSERT,
            (
                uuid4(),
                data.symbol,
                data.side,
                data.price,
                data.quantity,
                data.exchange_id,
                data.trade_id,
                notional,
                data.quote_currency,
                timezone.now(),
            ),
        )
        row = cursor.fetchone()
        if row is not None:
            trade = Trade.from_db(connection.alias, _FIELDS, row)
            # A freshly created ORM object keeps the caller's Decimal scales.
            # Existing rows retain database scale on replay, just as in get_or_create.
            trade.price, trade.quantity, trade.notional = data.price, data.quantity, notional
            trade.risk_score = Decimal(0)
            return trade, True

    # A concurrent inserter may commit while INSERT waits. Use a new statement
    # snapshot, not a SELECT in the INSERT's CTE, to see the committed winner.
    try:
        existing = Trade.objects.using(connection.alias).get(exchange_id=data.exchange_id, trade_id=data.trade_id)
    except Trade.DoesNotExist:
        raise OperationalError("claim_retry_required") from None
    return existing, False
