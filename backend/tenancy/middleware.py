"""Bind the request's organization to tenant context, and refuse when it cannot.

Ported from ``backend/tenancy/middleware.py``, narrowed to the credential paths
this build actually has. Two arms, and the discriminator is the presence of the
server-side session ``org_id`` claim -- never ``is_authenticated`` alone:

**Session arm** (a cookie-authenticated request)
    The Django auth linkage is re-checked first: a stale ``org_id`` claim that
    outlives its user must fail closed, not bind organization context and serve
    the request as ``AnonymousUser``. Then the claim is verified against the
    account:

    1. the organization must exist and be active;
    2. the actor's ``UserProfile`` must be active and must name that same
       organization;
    3. an ACTIVE ``Membership`` row must exist for the pair.

    A failure at any step is a uniform 401 with a fixed ``reason`` token, a
    session flush, and no organization context. It is never a silent re-pin:
    the session claim identifies, it never authorizes.

**Profile arm** (an authenticated request with no session claim)
    The organization comes from ``request.user.profile.organization``. This is
    what ``force_authenticate``, ``APIRequestFactory`` and a management-command
    request context receive. No fail-closed refusal happens here, because there
    is no claim to contradict -- but a user with no profile, or an inactive one,
    gets ``request.organization = None`` and every permission class then denies.

REMAINING REQUEST CONTRACT, after this middleware runs:

    ``request.user``            Django ``auth.User`` (``is_authenticated``)
    ``request.organization``    ``users.Organization`` or ``None``
    ``request.membership``      the active ``Membership`` for the pair, or ``None``
    ``request.session_principal`` ``SessionPrincipal`` on the session arm only
    ambient context            ``tenancy.context.get_current_organization_id()``

The organization is a real ``Organization`` instance everywhere; the session
principal only WRAPS the context and never becomes a competing org authority.

WHAT THIS BUILD DOES NOT PORT, AND WHY: the source's host->tenant resolution and
pin (a subdomain identifies the workspace) has no counterpart here -- Binah
serves one origin, so there is no host to disagree with the session claim and
therefore nothing to pin. The source's deferred principal bind (an authenticator
resolving the organization at VIEW DISPATCH, i.e. a bearer token) is likewise
absent: every authenticator in this build runs behind
``AuthenticationMiddleware``, so the organization is always known before dispatch
and the bind is never deferred. Adding a token authenticator means reintroducing
that seam -- ``bind_authenticated_principal`` plus the offer it opens -- not
bypassing this one.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any

from django.db import DEFAULT_DB_ALIAS, transaction
from django.http import JsonResponse

from core.otel import bind_trace_id, parse_traceparent
from tenancy.context import clear_current_organization, set_current_organization
from tenancy.rls import (
    bind_organization_session,
    clear_organization_session,
    is_rls_txn_exempt_path,
    rls_enabled,
)
from users.session_service import SESSION_AMR, SESSION_ORG_ID, terminate_session

logger = logging.getLogger(__name__)

#: One stable machine code for the whole class of pin refusals. The body also
#: carries the fixed ``reason`` token the security log already emits, and one
#: operator sentence for that reason. A client must never read a pin refusal as
#: "you are not signed in": the local sign-in minted a session and the next
#: request threw it away, which is the shape that leaves a user in a dead login.
PIN_FAILURE_CODE = "tenant_pin_failed"

#: Marker written to the security log when the GUC cannot be bound. A security
#: alert greps for it, so the shape is a contract rather than a message.
RLS_TXN_BIND_FAILURE_MARKER = "SECURITY rls_txn_bind_failure"


class PinFailureReason:
    """The client-readable vocabulary of a fail-closed pin decision.

    Fixed tokens, countable. The body names no host, no organization id, no user
    and no free text -- only what the server already writes to its log -- which
    is the minimum a truthful client needs and cannot enumerate anything more.
    """

    UNAUTHENTICATED_SESSION = "unauthenticated_session"
    UNKNOWN_ORGANIZATION = "unknown_organization"
    NON_ROUTABLE = "non_routable"
    ORG_UNRESOLVED = "org_unresolved"
    ORG_MISMATCH = "org_mismatch"
    MEMBERSHIP_REVOKED = "membership_revoked"

    ALL = (
        UNAUTHENTICATED_SESSION,
        UNKNOWN_ORGANIZATION,
        NON_ROUTABLE,
        ORG_UNRESOLVED,
        ORG_MISMATCH,
        MEMBERSHIP_REVOKED,
    )


_PIN_FAILURE_DETAIL = {
    PinFailureReason.UNAUTHENTICATED_SESSION: (
        "Your session is no longer valid. Sign in again to continue."
    ),
    PinFailureReason.UNKNOWN_ORGANIZATION: (
        "You were signed out because your session names a workspace that does not "
        "exist. Sign in again to continue."
    ),
    PinFailureReason.NON_ROUTABLE: (
        "You were signed out because your workspace is not accepting requests "
        "right now. Ask an administrator to check it, then sign in again."
    ),
    PinFailureReason.ORG_UNRESOLVED: (
        "You were signed out because your workspace could not be loaded. Ask an "
        "administrator to check it, then sign in again."
    ),
    PinFailureReason.ORG_MISMATCH: (
        "You were signed out because your session belongs to a different "
        "organization than your account. Sign in again to continue."
    ),
    PinFailureReason.MEMBERSHIP_REVOKED: (
        "You were signed out because your access to this organization was "
        "revoked. Ask an administrator to restore it."
    ),
}

_FALLBACK_PIN_FAILURE_DETAIL = "Your session was signed out. Sign in again to continue."


def _pin_failure_response(reason: str) -> JsonResponse:
    detail = _PIN_FAILURE_DETAIL.get(reason, _FALLBACK_PIN_FAILURE_DETAIL)
    return JsonResponse(
        {"detail": detail, "code": PIN_FAILURE_CODE, "reason": reason},
        status=401,
    )


@dataclass
class SessionPrincipal:
    """A validated cookie-session principal that WRAPS the tenant contextvar.

    The organization it carries is the single org authority already written to
    ``tenancy.context``; this object only exposes the session claims (``amr``) to
    downstream consumers. It is not a parallel org context.
    """

    organization: Any
    org_id: str
    amr: tuple[str, ...] = field(default_factory=tuple)


class TenantContextMiddleware:
    """Attach the organization to the request and bind ``app.org_id`` for the view.

    A plain callable rather than ``MiddlewareMixin``: the split
    ``process_request`` / ``process_response`` shape cannot host a
    ``transaction.atomic()`` that spans the view, and a GUC bound in autocommit
    evaporates before the view runs (``is_local=true``).

    Hook wiring, on purpose:

    * ``process_request`` is called EXPLICITLY by :meth:`__call__` -- Django does
      not auto-call it for new-style middleware.
    * ``process_exception`` IS auto-wired by Django: it runs inside
      ``get_response``, before the exception becomes a 5xx, and marks the
      request so the request-level atomic ROLLS BACK instead of committing a
      view's partial writes behind that 5xx.
    * There is no ``process_response``; response-path cleanup runs in
      :meth:`__call__`'s ``finally``.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with self._request_trace(request):
            try:
                session_org_id = self._session_org_id(request)
                if rls_enabled() and session_org_id and not is_rls_txn_exempt_path(request.path):
                    # THE ATOMIC ENCLOSES process_request. The session claim is read
                    # from ``django_session``, which carries no organization column
                    # and no policy, so the claim is available BEFORE any
                    # tenant-scoped read -- and the profile read inside
                    # process_request is then covered by the bind rather than running
                    # unbound and (under a fail-closed policy) returning nothing.
                    return self._run_rls_bound(
                        request, session_org_id, enclosing_process_request=True
                    )

                early = self.process_request(request)
                if early is not None:
                    return early
                organization = getattr(request, "organization", None)
                org_id = str(organization.id) if organization is not None else ""
                if self._should_bind_rls(request, org_id):
                    return self._run_rls_bound(request, org_id)
                return self.get_response(request)
            finally:
                # Sole cleanup site: success, fail-closed refusal, or a view
                # exception already converted to a 5xx.
                self._clear_context()

    # -- trace correlation ------------------------------------------------
    @staticmethod
    def _request_trace(request):
        """Bind the caller's W3C trace id for the request, then restore.

        A caller that sends ``traceparent`` is opting into trace correlation:
        ``core.otel.current_trace_id`` then answers the id the caller is already
        tracing, and ``organization_knowledge``'s page-read observer -- which
        attaches ONLY when the header's trace id equals the current one -- fires
        against the caller's trace. A request with no header (or an unusable
        one) runs with no trace id, which is the honest answer rather than a
        fresh id that correlates with nothing.
        """

        parsed = parse_traceparent(request.META.get("HTTP_TRACEPARENT"))
        if parsed is None:
            return nullcontext()
        return bind_trace_id(parsed[0], span_id=parsed[1])

    # -- resolution -------------------------------------------------------
    @staticmethod
    def _session_org_id(request) -> str:
        session = getattr(request, "session", None)
        if session is None:
            return ""
        return str(session.get(SESSION_ORG_ID) or "")

    @staticmethod
    def _should_bind_rls(request, org_id) -> bool:
        """Whether this request takes the RLS-bound branch.

        The second arm is a NON-EMPTY organization id, not an object, and the
        truthiness is load-bearing rather than incidental: ``is not None`` would
        admit an empty string, open the atomic, bind ``app.org_id = ''``, and let
        every fail-closed table return zero rows while the request is served as
        though all were well.
        """

        return rls_enabled() and bool(org_id) and not is_rls_txn_exempt_path(request.path)

    def process_request(self, request):
        session = getattr(request, "session", None)
        if session is not None and SESSION_ORG_ID in session:
            return self._process_session_principal(request, session)
        return self._process_profile(request)

    def process_exception(self, request, exception):
        # Auto-wired by Django, and run INSIDE get_response when a view raises.
        # Mark the request so the request-level atomic rolls back rather than
        # committing partial writes behind the 5xx. Returns None so Django
        # proceeds with its normal exception-to-response conversion.
        request._tenant_rls_view_exception = True
        self._clear_context()
        return None

    # -- the cookie-session arm -------------------------------------------
    def _process_session_principal(self, request, session):
        session_org_id = str(session.get(SESSION_ORG_ID) or "")

        # THE AUTH LINKAGE IS RE-CHECKED BEFORE THE CLAIM IS TRUSTED. The claim
        # can outlive the account (user deactivated or deleted after sign-in, or
        # ``get_user()`` degraded to AnonymousUser), and trusting it alone would
        # bind full organization and RLS context and run the view AS AnonymousUser.
        user = getattr(request, "user", None)
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return self._fail_closed(request, PinFailureReason.UNAUTHENTICATED_SESSION)

        organization = self._load_organization(session_org_id)
        if organization is None:
            return self._fail_closed(request, PinFailureReason.UNKNOWN_ORGANIZATION)
        if not getattr(organization, "is_active", False):
            return self._fail_closed(request, PinFailureReason.NON_ROUTABLE)

        profile = getattr(user, "profile", None)
        if profile is None:
            return self._fail_closed(request, PinFailureReason.ORG_UNRESOLVED)
        if str(getattr(profile, "organization_id", "")) != session_org_id:
            # The claim names one organization and the account belongs to
            # another. Deny; never re-pin to the profile's organization, which
            # would silently serve a request the caller did not ask for.
            return self._fail_closed(request, PinFailureReason.ORG_MISMATCH)
        if not getattr(profile, "is_active", False):
            return self._fail_closed(request, PinFailureReason.UNAUTHENTICATED_SESSION)

        # THE ROLE AUTHORITY, AND THE REVOCATION CHECK. An active membership row
        # is what makes this account a member of this organization at all; a
        # profile mirror alone would keep a revoked account working.
        from users.access_roles import active_membership

        membership = active_membership(organization=organization, user=user)
        if membership is None:
            return self._fail_closed(request, PinFailureReason.MEMBERSHIP_REVOKED)

        request.session_principal = SessionPrincipal(
            organization=organization,
            org_id=session_org_id,
            amr=tuple(session.get(SESSION_AMR) or ()),
        )
        request.organization = organization
        request.membership = membership
        set_current_organization(organization)
        return None

    # -- the profile arm ---------------------------------------------------
    def _process_profile(self, request):
        organization = None
        membership = None
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            profile = getattr(user, "profile", None)
            organization = getattr(profile, "organization", None)
            if organization is not None:
                from users.access_roles import active_membership

                membership = active_membership(organization=organization, user=user)
        request.organization = organization
        request.membership = membership
        set_current_organization(organization)
        return None

    # -- refusal ----------------------------------------------------------
    def _fail_closed(self, request, reason):
        """Flush the session, drop context, answer 401 with a truthful reason.

        ``terminate_session`` runs BEFORE the context is cleared so the flush is
        the last thing that needed the request. Nothing tenant-scoped is written
        here: a pin refusal is not a tenant write, and the audit line goes to the
        log.
        """

        logger.warning(
            "SECURITY tenant_pin_failure reason=%s path=%s",
            reason,
            getattr(request, "path", ""),
        )
        terminate_session(request)
        request.session_principal = None
        request.organization = None
        request.membership = None
        set_current_organization(None)
        clear_organization_session(using=DEFAULT_DB_ALIAS)
        return _pin_failure_response(reason)

    @staticmethod
    def _load_organization(org_id):
        from users.models import Organization

        if not org_id:
            return None
        return Organization.objects.filter(id=org_id).first()

    # -- the RLS-bound unit ------------------------------------------------
    def _run_rls_bound(self, request, org_id, *, enclosing_process_request=False):
        """Run the view inside one transaction, with the GUC as its first statement.

        A bind failure raises, which rolls the transaction back and answers 503:
        the request is refused rather than served with an organization context
        the connection does not actually carry.

        ``enclosing_process_request`` is True on the session arm only, and it is
        what makes that arm's ordering meaningful: ``process_request`` runs
        INSIDE the atomic, so the profile read it performs is covered by the GUC.
        On the profile arm the caller has ALREADY run it -- it needed the result
        to decide -- so this must not run it twice.

        A view exception does not propagate out of ``get_response``: Django's
        exception machinery has already caught it and returned a 5xx from inside
        this call. Without honoring the marker ``process_exception`` set, the
        atomic would exit normally and COMMIT the view's partial writes behind
        that 5xx.
        """

        using = DEFAULT_DB_ALIAS
        try:
            with transaction.atomic(using=using):
                if not bind_organization_session(str(org_id), using=using):
                    raise _RlsBindFailure()
                if enclosing_process_request:
                    early = self.process_request(request)
                    if early is not None:
                        return early
                response = self.get_response(request)
                if getattr(request, "_tenant_rls_view_exception", False):
                    transaction.set_rollback(True, using=using)
                return response
        except _RlsBindFailure:
            logger.warning(
                "%s path=%s org_id=%s",
                RLS_TXN_BIND_FAILURE_MARKER,
                getattr(request, "path", ""),
                org_id,
            )
            return JsonResponse({"detail": "Service unavailable."}, status=503)

    @staticmethod
    def _clear_context():
        """Drop the ambient organization and the GUC on the shared alias.

        Three call paths reach this and they do not agree about whether the GUC
        is live: the outer ``finally`` runs AFTER the atomic has committed or
        rolled back; ``process_exception`` runs INSIDE that still-open atomic;
        and the profile arm never bound at all. Capturing a bind alias instead
        would be worse -- it would blank ``app.org_id`` mid-transaction on the
        exception path. The clear is idempotent and costs a statement only when
        RLS is enabled.
        """

        clear_current_organization()
        clear_organization_session(using=DEFAULT_DB_ALIAS)


class _RlsBindFailure(Exception):
    """The GUC could not be set. Raised to roll the request unit back."""
