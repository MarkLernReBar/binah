"""The boot session-status contract.

Ported from ``backend/users/session_status.py``. A browser boot has to answer
one question before it can render anything: is there a session? Asking it
through an authenticated endpoint makes every signed-out first visit a 401, and
the shell then tells the operator they were "signed out" of a session that never
existed.

``SessionStatus`` is that question as a typed contract: one boolean, derived
from the request's own credential, answering for anonymous callers too.

WHAT IT DELIBERATELY IS NOT: a second principal or entitlements read. There is
no organization id, user id, email or capability in the body, because a
pre-auth-reachable endpoint must not become an enumeration oracle.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SessionStatus:
    """One request's session verdict."""

    authenticated: bool

    @classmethod
    def for_request(cls, request) -> "SessionStatus":
        """Resolve the verdict from the request's credential and nothing else.

        The body, query and headers are never read. ``is_active`` is checked
        explicitly even though Django's ``ModelBackend.get_user`` already refuses
        a deactivated user: the verdict is what the browser trusts to decide
        whether to render the workspace, so a backend swap that stopped applying
        that rule must not turn a deactivated account into a rendered shell.
        """

        user = getattr(request, "user", None)
        authenticated = bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and getattr(user, "is_active", False)
        )
        return cls(authenticated=authenticated)

    def public_dict(self) -> dict[str, bool]:
        """The exact JSON body. One key, in both arms."""
        return {"authenticated": self.authenticated}
