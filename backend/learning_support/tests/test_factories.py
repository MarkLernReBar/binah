"""Test factories for the learning-support slice.

Separate from ``trainer/tests/factories.py`` on purpose: ``learning_support`` is
the lower layer and must be provable without importing the trainer's test package.
"""

from __future__ import annotations

import itertools
import uuid

from django.contrib.auth.models import User

from users.models import Organization

_counter = itertools.count(1)


def make_organization(*, name: str | None = None, slug: str | None = None, **kwargs) -> Organization:
    n = next(_counter)
    return Organization.objects.create(
        name=name or f"Org {n}",
        slug=slug or f"org-{n}-{uuid.uuid4().hex[:6]}",
        **kwargs,
    )


def make_user(*, email: str | None = None, **kwargs) -> User:
    n = next(_counter)
    email = email or f"user-{n}-{uuid.uuid4().hex[:6]}@example.test"
    return User.objects.create_user(username=email, email=email, password="test-pass", **kwargs)
