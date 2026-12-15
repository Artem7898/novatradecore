"""Durable delivery cursor, one row per notification and one operator endpoint."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from django.db import models

if TYPE_CHECKING:
    from trades.models import EventNotification


class WebhookDelivery(models.Model):
    event: models.OneToOneField[EventNotification, EventNotification] = models.OneToOneField(
        "trades.EventNotification", on_delete=models.PROTECT, primary_key=True, related_name="webhook_delivery"
    )
    state: models.CharField[str, str] = models.CharField(max_length=8)
    attempts: models.PositiveBigIntegerField[int, int] = models.PositiveBigIntegerField()
    cycle_attempt: models.PositiveSmallIntegerField[int, int] = models.PositiveSmallIntegerField()
    last_attempt_at: models.DateTimeField[datetime, datetime] = models.DateTimeField()
    next_attempt_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(null=True)
    delivered_at: models.DateTimeField[datetime | None, datetime | None] = models.DateTimeField(null=True)
    last_error: models.CharField[str, str] = models.CharField(max_length=32, default="", blank=True)

    objects: ClassVar[models.Manager[WebhookDelivery]] = models.Manager()

    class Meta:
        indexes = [models.Index(fields=["state", "next_attempt_at"], name="webhook_due")]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(state__in=["sending", "retry"], next_attempt_at__isnull=False, delivered_at__isnull=True)
                    | models.Q(state="sent", next_attempt_at__isnull=True, delivered_at__isnull=False)
                    | models.Q(state="failed", next_attempt_at__isnull=True, delivered_at__isnull=True)
                ),
                name="webhook_state_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(cycle_attempt__gte=1, cycle_attempt__lte=5, attempts__gte=models.F("cycle_attempt")),
                name="webhook_attempts_valid",
            ),
        ]
