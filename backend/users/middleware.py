"""User activity tracking middleware.

Ported from ``backend/users/middleware.py``. It records ``last_active_at`` on
the profile of an authenticated request, and it is deliberately defensive about
two failure modes the source measured:

* it takes the profile row with ``FOR UPDATE SKIP LOCKED`` before writing. The
  tenant middleware runs the rest of the request -- this middleware and the view
  included -- inside ONE transaction, so an unbounded row lock would make a
  concurrent request from the same user wait, and a lock timeout turns that wait
  into an ERROR. A row another transaction holds comes back empty: the request
  goes on without the timestamp, nothing waits, no statement fails.
* it swallows exactly two operations-level causes (lock-not-available,
  serialization failure) and re-raises anything else. A best-effort touch must
  not degrade into a request blocker, and it must not hide a real database
  problem either.

REQUIRES ``tenancy.middleware.TenantContextMiddleware`` to be EARLIER in
``MIDDLEWARE``: this reads ``request.organization``, which that sets.
"""

import logging

from django.db import OperationalError, transaction
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin

from tenancy.connection_manager import current_tenant_db_alias
from tenancy.rls import bind_organization_session

logger = logging.getLogger(__name__)

#: PostgreSQL ``lock_not_available``. The touch takes the row with SKIP LOCKED,
#: so row contention never raises it; the handler is a guard in case the request
#: transaction ever sets its own ``lock_timeout``.
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

#: PostgreSQL ``serialization_failure``. A request running at REPEATABLE READ
#: raises it when another request of the same user updated the profile row after
#: this request's snapshot.
SERIALIZATION_FAILURE_SQLSTATE = "40001"


def _has_sqlstate(exc: BaseException, sqlstate: str) -> bool:
    """Walk the cause chain: Django keeps the driver error on ``__cause__``."""

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "sqlstate", None) == sqlstate:
            return True
        current = current.__cause__
    return False


class UserActivityMiddleware(MiddlewareMixin):
    """Track an authenticated user's last activity timestamp."""

    def process_request(self, request):
        if not getattr(request, "user", None) or not request.user.is_authenticated:
            return None

        # A request with no organization has nothing to bind, and a binder is
        # never called with a missing organization: an empty GUC is
        # indistinguishable from an unbind, so the read would silently deny.
        organization = getattr(request, "organization", None)
        if organization is None:
            return None
        organization_id = str(getattr(organization, "id", "") or "")
        if not organization_id:
            return None

        # ``users_userprofile`` carries a tenant policy. Bind the
        # transaction-local GUC on the alias the write resolves to, as the first
        # statement, and read the boolean so a failed ``set_config`` skips the
        # write instead of running it unbound.
        using = current_tenant_db_alias()
        with transaction.atomic(using=using):
            if not bind_organization_session(organization_id, using=using):
                return None
            # Inside the bind, so ``hasattr`` measures the policy-bound read
            # rather than an unbound zero-row one.
            if hasattr(request.user, "profile"):
                self._touch_last_active(request.user, using)
        return None

    @staticmethod
    def _touch_last_active(user, using):
        from users.models import UserProfile

        try:
            with transaction.atomic(using=using):
                profile_pk = (
                    UserProfile.all_objects.using(using)
                    .filter(user=user)
                    .select_for_update(skip_locked=True)
                    .values_list("pk", flat=True)
                    .first()
                )
                if profile_pk is None:
                    logger.info(
                        "user activity write skipped: profile row locked or not "
                        "visible user_id=%s",
                        user.pk,
                    )
                    return
                # ``update()`` rather than ``save()``: no signals, one statement.
                UserProfile.all_objects.using(using).filter(pk=profile_pk).update(
                    last_active_at=timezone.now()
                )
        except OperationalError as error:
            # ``ROLLBACK TO SAVEPOINT`` has already undone the statement.
            if _has_sqlstate(error, LOCK_NOT_AVAILABLE_SQLSTATE):
                logger.warning(
                    "user activity write skipped: profile row locked user_id=%s",
                    user.pk,
                )
            elif _has_sqlstate(error, SERIALIZATION_FAILURE_SQLSTATE):
                logger.warning(
                    "user activity write skipped: profile row changed after this "
                    "request's snapshot user_id=%s",
                    user.pk,
                )
            else:
                raise
