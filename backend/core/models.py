"""Shared abstract models.

Ported from the source tree (``backend/core/models.py``), where
``TimestampedModel`` is the base every tenant-scoped table builds on. Only the
abstract base is in scope here; ``core`` carries no concrete models, so the app
needs no migrations of its own.
"""

import uuid

from django.db import models


class TimestampedModel(models.Model):
    """Abstract base carrying a UUID primary key and self-updating timestamps.

    The UUID primary key is not decoration: every row in this product is
    reachable by id from a client, and a sequential integer id leaks tenant size
    and creation order across organizations. ``created_at`` is indexed because
    the default ordering is ``-created_at``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.__class__.__name__} {self.id}"
