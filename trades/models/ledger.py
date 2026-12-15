"""Versioned account books, current inventory and the ordered event journal."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from django.db import models

# NUMERIC(38,18) has 20 integral digits. An explicit upper bound also excludes
# PostgreSQL's numeric NaN, which compares greater than every finite number.
_LIMIT = Decimal("100000000000000000000")


class LedgerBook(models.Model):
    class Method(models.TextChoices):
        FIFO = "FIFO", "FIFO"
        LIFO = "LIFO", "LIFO"
        AVERAGE = "AVERAGE", "Average cost"

    account: models.CharField[str, str] = models.CharField(max_length=100, unique=True)
    method: models.CharField[str, str] = models.CharField(max_length=7, choices=Method.choices)
    version: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(default=1)

    objects: ClassVar[models.Manager[LedgerBook]] = models.Manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(method__in=["FIFO", "LIFO", "AVERAGE"]), name="ledger_method_valid"
            ),
            models.CheckConstraint(condition=models.Q(version__gte=1), name="ledger_version_positive"),
        ]


class Position(models.Model):
    book: models.ForeignKey[LedgerBook, LedgerBook] = models.ForeignKey(LedgerBook, on_delete=models.PROTECT)
    asset: models.CharField[str, str] = models.CharField(max_length=64)
    quantity: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        max_digits=38, decimal_places=18, default=Decimal("0")
    )
    cost: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        max_digits=38, decimal_places=18, default=Decimal("0")
    )
    realized: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        max_digits=38, decimal_places=18, default=Decimal("0")
    )
    fees: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        max_digits=38, decimal_places=18, default=Decimal("0")
    )
    funding: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        max_digits=38, decimal_places=18, default=Decimal("0")
    )

    objects: ClassVar[models.Manager[Position]] = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["book", "asset"], name="position_book_asset_unique"),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=0, quantity__lt=_LIMIT), name="position_quantity_valid"
            ),
            models.CheckConstraint(condition=models.Q(cost__gte=0, cost__lt=_LIMIT), name="position_cost_valid"),
            models.CheckConstraint(condition=models.Q(fees__gte=0, fees__lt=_LIMIT), name="position_fees_valid"),
            models.CheckConstraint(
                condition=models.Q(realized__gt=-_LIMIT, realized__lt=_LIMIT), name="position_realized_valid"
            ),
            models.CheckConstraint(
                condition=models.Q(funding__gt=-_LIMIT, funding__lt=_LIMIT), name="position_funding_valid"
            ),
        ]


class PositionLot(models.Model):
    position: models.ForeignKey[Position, Position] = models.ForeignKey(Position, on_delete=models.CASCADE)
    ordinal: models.PositiveIntegerField[int, int] = models.PositiveIntegerField()
    origin: models.CharField[str, str] = models.CharField(max_length=128)
    quantity: models.DecimalField[Decimal, Decimal] = models.DecimalField(max_digits=38, decimal_places=18)
    cost: models.DecimalField[Decimal, Decimal] = models.DecimalField(max_digits=38, decimal_places=18)

    objects: ClassVar[models.Manager[PositionLot]] = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["position", "ordinal"], name="lot_position_ordinal_unique"),
            models.CheckConstraint(condition=models.Q(quantity__gt=0, quantity__lt=_LIMIT), name="lot_quantity_valid"),
            models.CheckConstraint(condition=models.Q(cost__gte=0, cost__lt=_LIMIT), name="lot_cost_valid"),
        ]


class LedgerEntry(models.Model):
    book: models.ForeignKey[LedgerBook, LedgerBook] = models.ForeignKey(LedgerBook, on_delete=models.PROTECT)
    event_id: models.CharField[str, str] = models.CharField(max_length=128)
    sequence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    payload: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    report: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True)

    objects: ClassVar[models.Manager[LedgerEntry]] = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["book", "event_id"], name="ledger_book_event_unique"),
            models.UniqueConstraint(fields=["book", "sequence"], name="ledger_book_sequence_unique"),
        ]
