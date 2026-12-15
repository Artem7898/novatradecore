"""Paper-only projections and a durable stream. No foreign keys to executed trades."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from django.db import models


class PaperBook(models.Model):
    """One row lock serializes all risk decisions for this independent sandbox."""

    name: models.CharField[str, str] = models.CharField(max_length=64, primary_key=True)
    revision: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField(default=0)
    digest: models.CharField[str, str] = models.CharField(max_length=64, default="")
    objects: ClassVar[models.Manager[PaperBook]] = models.Manager()


class PaperOrder(models.Model):
    book: models.ForeignKey[PaperBook, PaperBook] = models.ForeignKey(PaperBook, on_delete=models.PROTECT)
    client_id: models.CharField[str, str] = models.CharField(max_length=64)
    state: models.CharField[str, str] = models.CharField(max_length=24)
    snapshot: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    objects: ClassVar[models.Manager[PaperOrder]] = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["book", "client_id"], name="paper_client_once"),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=[
                        "created",
                        "sent",
                        "acked",
                        "partially_filled",
                        "filled",
                        "canceled",
                        "rejected",
                        "expired",
                    ]
                ),
                name="paper_state_valid",
            ),
        ]
        indexes = [models.Index(fields=["book", "state"], name="paper_live_idx")]


class PaperEvent(models.Model):
    """The sequence, not the timestamp or surrogate ID, defines delivery order."""

    book: models.ForeignKey[PaperBook, PaperBook] = models.ForeignKey(PaperBook, on_delete=models.PROTECT)
    sequence: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    event_key: models.CharField[str, str] = models.CharField(max_length=160)
    client_id: models.CharField[str, str] = models.CharField(max_length=64)
    happened: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    digest: models.CharField[str, str] = models.CharField(max_length=64)
    envelope: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    objects: ClassVar[models.Manager[PaperEvent]] = models.Manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["book", "sequence"], name="paper_event_seq"),
            models.UniqueConstraint(fields=["book", "event_key"], name="paper_event_once"),
            models.CheckConstraint(condition=models.Q(sequence__gte=1), name="paper_seq_positive"),
        ]
        indexes = [models.Index(fields=["book", "client_id", "sequence"], name="paper_order_history")]
