"""Serializers for the identity surface.

Narrow on purpose: a login payload, an organization, and a profile. Nothing here
accepts a role, an organization or an actor as input -- those are what an
attacker would most want to name, and no request body in this build may name
them. The one writable profile field set is the self-service subset below; role
and organization changes go through an administrator path, not a serializer.
"""

from django.contrib.auth.models import User
from rest_framework import serializers

from users.access_roles import resolve_actor_platform_role
from users.models import Organization, UserProfile


class LoginSerializer(serializers.Serializer):
    """Login request. Both fields are write-only by construction: nothing echoes them."""

    email = serializers.EmailField(required=True)
    password = serializers.CharField(required=True, write_only=True)


class OrganizationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        fields = ["id", "name", "slug", "is_active"]
        read_only_fields = fields


class UserProfileSerializer(serializers.ModelSerializer):
    """The organization directory entry.

    ``role`` is the RESOLVED authority, not the ``UserProfile.role`` mirror. A
    serializer that published the mirror would answer a different role than every
    permission class enforces, and the mirror is exactly the field a revoked
    membership leaves stale.

    The resolved role falls back to ``""`` rather than to the mirror. An empty
    resolved role means "no authority", which is what both deny branches of the
    authority resolver emit; falling back to the mirror would silently
    reintroduce it on a revoked membership.
    """

    role = serializers.SerializerMethodField()
    email = serializers.EmailField(source="user.email", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)

    class Meta:
        model = UserProfile
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "is_active",
            "phone",
            "avatar_url",
            "timezone",
            "organization",
            "last_active_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "is_active",
            "organization",
            "last_active_at",
            "created_at",
            "updated_at",
        ]

    def get_role(self, obj) -> str:
        request = self.context.get("request")
        actor = getattr(request, "user", None)
        # A list route resolves every role in ONE query rather than per row; the
        # view attaches the mapping. Absent it, resolve for this row.
        resolved = self.context.get("resolved_roles")
        if resolved is not None:
            return resolved.get(obj.pk) or ""
        if actor is None:
            return ""
        return (
            resolve_actor_platform_role(actor=obj.user, organization=obj.organization) or ""
        )


def session_identity_payload(*, user: User, profile: UserProfile, organization: Organization) -> dict:
    """The signed-in identity body, in the camelCase shape the SPA reads.

    ``role`` is the resolved authority for the pair, ``or ""`` when there is
    none. An empty resolved role must NOT become a login refusal: refusing here
    would take a credential that authenticated successfully and turn it into a
    dead end with no actionable message. The permission classes deny the writes
    that role guards; the session itself is still a valid session.
    """

    role = resolve_actor_platform_role(actor=user, organization=organization) or ""
    organization_name = getattr(organization, "name", "") or ""
    organization_slug = getattr(organization, "slug", "") or organization_name.lower().replace(
        " ", "-"
    )
    return {
        "id": str(profile.id),
        "email": user.email,
        "firstName": user.first_name,
        "lastName": user.last_name,
        "role": role,
        "organizationId": str(organization.id),
        "organizationName": organization_name,
        "organizationSlug": organization_slug,
    }
