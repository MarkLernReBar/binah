"""The single session authority: claim keys, mint and terminate.

Ported in shape from ``backend/auth_edge/services/session.py``. The source keeps
this in ``auth_edge`` because it also holds the Cognito path; Binah has one
credential path, so the module lives beside the models it authenticates and
``tenancy.middleware`` imports it, exactly as the source's middleware imports
the ``auth_edge`` version.

WHY THE CLAIMS LIVE IN THE SESSION AT ALL. The Django session already carries
``_auth_user_id``. It does NOT carry the organization, and the organization is
what ``request.organization``, the RLS bind and the permission classes all need.
Reading it from the session -- rather than from the profile on every request --
is what makes the middleware's bind available BEFORE the first tenant read, and
is what lets a request be refused when the claim and the account disagree.

THE CLAIM IS NOT AUTHORITY. ``org_id`` in the session is verified on every
request against the authenticated, active user's own profile and an active
membership in that organization. A cookie cannot name a tenant its account does
not belong to; the middleware refuses and flushes.
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth import login as django_login
from django.contrib.auth import logout as django_logout

#: The session key naming the organization the session was minted for.
SESSION_ORG_ID = "org_id"

#: Authentication methods used for this session. ``pwd`` for a password login;
#: kept because it is the one field a security review asks about and it costs a
#: tuple to record.
SESSION_AMR = "amr"


def mint_session(request, *, user, org_id: str, amr=("pwd",)) -> None:
    """Log ``user`` in and record the organization claim.

    ``django_login`` cycles the session key (session fixation), sets
    ``_auth_user_id``, and rotates the CSRF token. The organization claim is set
    AFTER it, because ``login`` flushes a session that belonged to another user.

    The backend is passed explicitly rather than inferred: ``login()`` otherwise
    reads ``user.backend``, which only ``authenticate()`` sets, and a caller that
    resolved its user by another route (a bootstrap command in a test) would
    raise ``ValueError`` at the worst possible moment.
    """

    backend = getattr(user, "backend", None) or settings.AUTHENTICATION_BACKENDS[0]
    django_login(request, user, backend=backend)
    request.session[SESSION_ORG_ID] = str(org_id)
    request.session[SESSION_AMR] = list(amr)
    # Drop the cached user object so a later reader cannot observe the
    # pre-login instance through ``request.user``.
    request.user = user


def terminate_session(request) -> None:
    """Flush the session. Used on logout and on every fail-closed pin refusal."""

    django_logout(request)
