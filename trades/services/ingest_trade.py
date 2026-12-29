"""Transactional ingestion, shared by HTTP and bounded batches."""

from __future__ import annotations

from functools import partial

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, connection, transaction

from trades.domain.money import calculate_notional
from trades.models import FillRecord, RiskDecision, Trade
from trades.schemas.fills import AccountedTrade, FillPolicy
from trades.schemas.requests import TradeSchemaIn
from trades.services.claim import claim
from trades.services.events import enqueue
from trades.services.fills import InvalidFill, matches_fill, process_fill
from trades.services.risk_engine import RiskEngineService
from trades.telemetry import correlation_id, observe_risk, span


class TradeConflictError(ValueError):
    """An event key was reused with different trade data."""

    def __init__(self, trade: Trade) -> None:
        super().__init__("The event key already exists with different trade data")
        self.trade = trade


class IngestTradeService:
    def __init__(self, risk_service: RiskEngineService | None = None) -> None:
        self.risk_service = risk_service or RiskEngineService()

    @transaction.atomic(savepoint=False)
    def persist(self, data: TradeSchemaIn) -> tuple[Trade, bool]:
        """Claim the unique event before assessment, sharing any outer batch transaction."""
        policy: FillPolicy | None = settings.NOVA_FILL_POLICY
        if isinstance(data, AccountedTrade) and (policy is None or data.exchange_id not in policy.exchanges):
            raise InvalidFill
        if settings.NOVA_PG_INSERT and connection.vendor == "postgresql":
            trade, created = claim(data)
        else:
            trade, created = Trade.objects.get_or_create(
                exchange_id=data.exchange_id,
                trade_id=data.trade_id,
                defaults={
                    "symbol": data.symbol,
                    "side": data.side,
                    "price": data.price,
                    "quantity": data.quantity,
                    "notional": calculate_notional(data.price, data.quantity),
                    "quote_currency": data.quote_currency,
                },
            )
        if not created and (trade.symbol, trade.side, trade.price, trade.quantity) != (
            data.symbol,
            data.side,
            data.price,
            data.quantity,
        ):
            raise TradeConflictError(trade)
        shadow = None
        if isinstance(data, AccountedTrade) and policy is not None:
            if created:
                shadow = process_fill(trade, data, policy)
            elif not matches_fill(trade, data, policy.exchanges[data.exchange_id]):
                raise TradeConflictError(trade)
        elif policy is not None and data.exchange_id in policy.exchanges:
            # Permit exact replays of legacy trades, but never skip an opted-in posting.
            if created or FillRecord.objects.filter(trade=trade).exists():
                raise InvalidFill
        if created:
            with span("risk"):
                self._record_decision(data, trade)
                enqueue(trade)
                if shadow is not None:
                    transaction.on_commit(partial(observe_risk, trade.is_high_risk, *shadow), robust=True)
        return trade, created

    def _record_decision(self, data: TradeSchemaIn, trade: Trade) -> None:
        risk = self.risk_service.assess_trade_risk(data)
        # No other transaction can observe the new row before these writes commit.
        if (trade.risk_score, trade.risk_reason, trade.is_high_risk) != (
            risk.risk_score,
            risk.reason,
            risk.is_high_risk,
        ):
            trade.risk_score = risk.risk_score
            trade.risk_reason = risk.reason
            trade.is_high_risk = risk.is_high_risk
            trade.save(update_fields=["risk_score", "risk_reason", "is_high_risk"])

        RiskDecision.objects.create(
            trade=trade,
            inputs={
                "symbol": data.symbol,
                "side": data.side,
                "price": format(data.price, "f"),
                "quantity": format(data.quantity, "f"),
                "notional": format(trade.notional, "f"),
                "quote_currency": data.quote_currency,
            },
            thresholds=self.risk_service.thresholds(),
            rules_version=self.risk_service.RULES_VERSION,
            risk_score=risk.risk_score,
            is_high_risk=risk.is_high_risk,
            reason=risk.reason,
            correlation_id=correlation_id(),
        )

    def _ingest(self, data: TradeSchemaIn) -> tuple[Trade, bool]:
        close_old_connections()
        try:
            return self.persist(data)
        finally:
            # Non-HTTP callers do not receive Django's request-finished cleanup.
            close_old_connections()

    async def ingest(self, data: TradeSchemaIn) -> tuple[Trade, bool]:
        # Django ORM remains synchronous; keep the whole transaction on one thread.
        return await sync_to_async(self._ingest, thread_sensitive=True)(data)
