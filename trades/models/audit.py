"""Immutable snapshots of the risk rules applied when a trade is first accepted."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from django.db import models
from django.db.models.base import ModelBase

from .trade import Trade


class RiskDecision(models.Model):
    trade: models.OneToOneField[Trade, Trade] = models.OneToOneField(
        Trade, on_delete=models.PROTECT, primary_key=True, related_name="risk_decision"
    )
    inputs: models.JSONField[dict[str, str], dict[str, str]] = models.JSONField()
    thresholds: models.JSONField[dict[str, str], dict[str, str]] = models.JSONField()
    rules_version: models.CharField[str, str] = models.CharField(max_length=32)
    risk_score: models.DecimalField[Decimal, Decimal] = models.DecimalField(max_digits=5, decimal_places=2)
    is_high_risk: models.BooleanField[bool, bool] = models.BooleanField()
    reason: models.CharField[str | None, str | None] = models.CharField(max_length=200, null=True, blank=True)
    correlation_id: models.CharField[str, str] = models.CharField(max_length=64, db_index=True)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True, db_index=True)

    objects: ClassVar[models.Manager[RiskDecision]] = models.Manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(risk_score__gte=0, risk_score__lte=100), name="decision_score_valid"
            ),
            models.CheckConstraint(condition=~models.Q(correlation_id=""), name="decision_correlation_present"),
            models.CheckConstraint(condition=~models.Q(rules_version=""), name="decision_version_present"),
        ]

    def save(
        self,
        *,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        if not self._state.adding or force_update or update_fields is not None:
            raise ValueError("Risk decisions are append-only")
        # An instance constructed with a previously used trade key must never fall back to UPDATE.
        super().save(force_insert=True, using=using)

    def delete(self, using: str | None = None, keep_parents: bool = False) -> tuple[int, dict[str, int]]:
        raise ValueError("Risk decisions are append-only")
