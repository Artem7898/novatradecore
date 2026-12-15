"""PostgreSQL is the durable event source, including retries and dead letters."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import ClassVar

from django.db import models
from django.utils import timezone


class EventFields(models.Model):
    event_id: models.UUIDField[uuid.UUID, uuid.UUID] = models.UUIDField(primary_key=True, default=uuid.uuid4)
    kind: models.CharField[str, str] = models.CharField(max_length=32)
    payload: models.JSONField[dict[str, object], dict[str, object]] = models.JSONField()
    correlation_id: models.CharField[str, str] = models.CharField(max_length=64)
    traceparent: models.CharField[str, str] = models.CharField(max_length=55)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        abstract = True


class OutboxEvent(EventFields):
    state: models.CharField[str, str] = models.CharField(max_length=8, default="pending")
    attempts: models.PositiveIntegerField[int, int] = models.PositiveIntegerField(default=0)
    next_attempt_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(default=timezone.now)
    last_error: models.CharField[str, str] = models.CharField(max_length=64, default="", blank=True)
    objects: ClassVar[models.Manager[OutboxEvent]] = models.Manager()

    class Meta(EventFields.Meta):
        indexes = [models.Index(fields=["state", "next_attempt_at"], name="outbox_ready_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(state__in=["pending", "sent", "done", "dead"]), name="outbox_state_valid"
            )
        ]


class EventNotification(EventFields):
    """One idempotent inbox row per event. Push delivery state is tracked separately."""

    objects: ClassVar[models.Manager[EventNotification]] = models.Manager()
