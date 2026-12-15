"""Deterministic risk rules for supported USD-denominated quote markets."""

from decimal import Decimal

from trades.domain.money import calculate_notional
from trades.schemas.requests import TradeSchemaIn
from trades.schemas.responses import RiskAssessmentOut


class RiskEngineService:
    """Score nominal quote amounts; this service is not an FX oracle."""

    RULES_VERSION = "nominal-v1"
    MAX_SINGLE_TRADE_NOTIONAL = Decimal("1000000")
    MAX_QUANTITY = Decimal("10000")
    NOTIONAL_POINTS = Decimal("60")
    QUANTITY_POINTS = Decimal("40")
    HIGH_RISK_SCORE = Decimal("50")

    def thresholds(self) -> dict[str, str]:
        """Store comparison operators and actual configured values with each decision."""
        return {
            "notional_gt": format(self.MAX_SINGLE_TRADE_NOTIONAL, "f"),
            "notional_points": format(self.NOTIONAL_POINTS, "f"),
            "quantity_gt": format(self.MAX_QUANTITY, "f"),
            "quantity_points": format(self.QUANTITY_POINTS, "f"),
            "high_risk_gte": format(self.HIGH_RISK_SCORE, "f"),
        }

    def assess_trade_risk(self, trade: TradeSchemaIn) -> RiskAssessmentOut:
        score = Decimal("0")
        reasons: list[str] = []
        if calculate_notional(trade.price, trade.quantity) > self.MAX_SINGLE_TRADE_NOTIONAL:
            score += self.NOTIONAL_POINTS
            reasons.append("Large trade volume")
        if trade.quantity > self.MAX_QUANTITY:
            score += self.QUANTITY_POINTS
            reasons.append("Suspicious qty")
        return RiskAssessmentOut(
            is_high_risk=score >= self.HIGH_RISK_SCORE, risk_score=score, reason="; ".join(reasons) or None
        )
