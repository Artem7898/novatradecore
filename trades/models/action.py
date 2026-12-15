"""Pseudonymous, append-only records for the protected REST surface."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from django.db import models


class AccessRecord(models.Model):
    action: models.CharField[str, str] = models.CharField(max_length=32)
    actor: models.CharField[str, str] = models.CharField(max_length=64)
    tenant: models.CharField[str, str] = models.CharField(max_length=64)
    status: models.PositiveSmallIntegerField[int, int] = models.PositiveSmallIntegerField()
    correlation_id: models.CharField[str, str] = models.CharField(max_length=64, db_index=True)
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(auto_now_add=True, db_index=True)
    objects: ClassVar[models.Manager[AccessRecord]] = models.Manager()
