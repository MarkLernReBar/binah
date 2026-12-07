import json

from django.contrib.auth import authenticate
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from users.session_service import mint_session, terminate_session
from users.access_roles import resolve_actor_platform_role


def _identity(user):
    if not user.is_authenticated or not user.is_active:
        return None
    profile = getattr(user, "profile", None)
    if profile is None or not profile.is_active:
        return None
    organization = profile.organization
    if not organization.is_active:
        return None
    role = resolve_actor_platform_role(actor=user, organization=organization)
    if not role:
        return None
    return {
        "authenticated": True, "user_id": str(user.pk), "username": user.get_username(), "role": role,
        "organization": {"id": str(organization.pk), "name": organization.name},
    }


@never_cache
@ensure_csrf_cookie
@require_GET
def current_session(request):
    return JsonResponse(_identity(request.user) or {"authenticated": False})


@never_cache
@csrf_protect
@require_POST
def sign_in(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data[key] for key in ("username", "password")
    ):
        return JsonResponse({"detail": "Enter your username and password."}, status=400)
    user = authenticate(request, username=data["username"], password=data["password"])
    identity = _identity(user) if user else None
    if identity is None:
        return JsonResponse({"detail": "Sign-in failed."}, status=401)
    mint_session(request, user=user, org_id=identity["organization"]["id"])
    return JsonResponse(identity)


@never_cache
@csrf_protect
@require_POST
def sign_out(request):
    terminate_session(request)
    return JsonResponse({"authenticated": False})


@require_GET
def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        role = cursor.fetchone()
    if role is None or any(role):
        return JsonResponse({"detail": "Application database role bypasses tenant policies."}, status=503)
    return JsonResponse({"status": "ok"})
