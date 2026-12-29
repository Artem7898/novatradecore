"""Each posting is an inseparable debit and credit for one amount in USD."""

from __future__ import annotations

from decimal import Decimal
from typing import ClassVar

from django.db import models

from .ledger import LedgerEntry


class JournalPosting(models.Model):
    entry: models.ForeignKey[LedgerEntry, LedgerEntry] = models.ForeignKey(
        LedgerEntry, on_delete=models.PROTECT, related_name="postings"
    )
    line: models.PositiveSmallIntegerField[int, int] = models.PositiveSmallIntegerField()
    debit: models.CharField[str, str] = models.CharField(max_length=96)
    credit: models.CharField[str, str] = models.CharField(max_length=96)
    amount_usd: models.DecimalField[Decimal, Decimal] = models.DecimalField(max_digits=38, decimal_places=18)
    objects: ClassVar[models.Manager[JournalPosting]] = models.Manager()

    class Meta:
        ordering = ["line"]
        constraints = [
            models.UniqueConstraint(fields=["entry", "line"], name="posting_event_line_unique"),
            models.CheckConstraint(condition=models.Q(line__gt=0), name="posting_line_positive"),
            models.CheckConstraint(
                condition=~models.Q(debit="") & ~models.Q(credit="") & ~models.Q(debit=models.F("credit")),
                name="posting_accounts_distinct",
            ),
            models.CheckConstraint(
                condition=models.Q(amount_usd__gt=0, amount_usd__lt=Decimal("1e20")), name="posting_amount_valid"
            ),
        ]
