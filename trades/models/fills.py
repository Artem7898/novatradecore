"""Audit trail and rolling state for the opt-in accounting feed."""

from __future__ import annotations

from typing import ClassVar

from django.db import models

from .ledger import LedgerBook, LedgerEntry
from .trade import Trade


class FillRecord(models.Model):
    trade: models.OneToOneField[Trade, Trade] = models.OneToOneField(Trade, primary_key=True, on_delete=models.PROTECT)
    entry: models.OneToOneField[LedgerEntry, LedgerEntry] = models.OneToOneField(LedgerEntry, on_delete=models.PROTECT)
    context: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    decision: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    objects: ClassVar[models.Manager[FillRecord]] = models.Manager()


class ShadowState(models.Model):
    book: models.OneToOneField[LedgerBook, LedgerBook] = models.OneToOneField(
        LedgerBook, primary_key=True, on_delete=models.PROTECT
    )
    exchange_id: models.CharField[str, str] = models.CharField(max_length=50)
    tenant: models.CharField[str, str] = models.CharField(max_length=128)
    sequence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    snapshot: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    objects: ClassVar[models.Manager[ShadowState]] = models.Manager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["exchange_id"], name="shadow_exchange_unique")]
