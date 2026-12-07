"""Identity, organization and membership models for the multi-tenant core.

Ported from ``backend/users/models.py`` in the source tree, narrowed to what a
standalone Django/session build actually uses. Three models, three distinct
jobs:

``Organization``
    The tenant. A UUID primary key, because organization ids travel in session
    claims, URLs and row policies, and a sequential id would leak tenant count
    and creation order.

``UserProfile``
    One row per Django ``auth.User``. Carries the person's ORGANIZATION and a
    ``role`` column. That ``role`` is a MIRROR: ``Membership.role`` is the only
    authority, and ``users.access_roles.resolve_actor_platform_role`` reads the
    membership, never this column. Keeping the mirror is deliberate (the source
    keeps it too): it is what a join or a payload reads, and every write path
    that changes authority writes both.

``Membership``
    The org-side identity record and the role AUTHORITY. The decision rules the
    source settled on are preserved exactly:

    * an actor with NO active membership row resolves to NO role;
    * a Django ``is_superuser`` flag confers no platform role;
    * the newest active row for an ``(organization, user)`` pair wins.

Out of scope on purpose (source columns omitted rather than stubbed): the
Cognito linkage (``cognito_sub``, ``mfa_enrolled``), the CRM/time-zone sync
columns, per-org SSO/API-key/AI-settings tables and ``RoleEntitlement``. This
build authenticates with a Django password over a session cookie; there is no
identity provider to link. A future slice that adds one re-adds those columns
to ``Membership`` rather than inventing a second role store.
"""

import uuid

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.utils.text import slugify

#: The roles a human may be assigned through a form or serializer.
PLATFORM_ROLE_CHOICES = [
    ("superadmin", "Super Admin"),
    ("admin", "Admin"),
    ("user", "User"),
    ("viewer", "Viewer"),
]

#: Roles that are LIVE in the source system but deliberately not offered as a
#: choice: ``operator`` appears in a capability contract's ``allowed_roles``,
#: and ``platform_admin`` / ``owner`` are members of the entitlements-layer
#: admin set. They are admitted by the constraints below because the product
#: creates such rows on purpose, and they are kept out of the choices list
#: because neither is assignable by a human through a form.
UNDECLARED_LIVE_ROLES = ("operator", "platform_admin", "owner")

#: The set the CHECK constraints admit. ``member`` is deliberately ABSENT: the
#: source's migration 0014 converged that legacy value away, and re-admitting it
#: would make a revoked-then-restored role ambiguous again.
DECLARED_ROLE_VOCABULARY = (
    tuple(choice for choice, _label in PLATFORM_ROLE_CHOICES) + UNDECLARED_LIVE_ROLES
)


class Organization(models.Model):
    """The tenant boundary.

    Every tenant-scoped row in this product names one of these by
    ``organization_id``, and both the RLS policy (``tenancy.rls``) and the
    scoped manager (``tenancy.scoping``) key on that column. ``is_active`` is
    the gate the middleware and the permission classes read; an inactive
    organization is not a tenant a request may act for.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True, max_length=255)
    is_active = models.BooleanField(default=True)

    # Free-form per-tenant configuration. Read through the accessor that owns a
    # given key rather than directly, so one tenant's untyped blob cannot become
    # another surface's schema.
    settings = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Organization"
        verbose_name_plural = "Organizations"
        indexes = [
            models.Index(fields=["slug"]),
            models.Index(fields=["is_active"]),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class UserProfile(models.Model):
    """The person-to-organization binding, one row per Django user.

    The reverse accessor is ``user.profile`` and it is load-bearing: the
    middleware, the permission classes and the login view all reach for it.
    ``on_delete=CASCADE`` on ``user`` matches the source, and it is what makes a
    deleted account unable to leave an organization-less profile behind.
    """

    # Kept as a class attribute because serializers and the bootstrap command
    # offer it as the picker; the definitions live at module scope above.
    ROLE_CHOICES = PLATFORM_ROLE_CHOICES

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="members")

    #: The MIRROR. See the module docstring: authority is ``Membership.role``.
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="user")
    is_active = models.BooleanField(default=True)

    phone = models.CharField(max_length=20, blank=True)
    avatar_url = models.URLField(blank=True)

    #: The user's manually set IANA working zone, or NULL for "no manual
    #: choice". NULLABLE ON PURPOSE: a NOT NULL column with a default makes an
    #: untouched profile indistinguishable from a deliberate choice, which is
    #: exactly the ambiguity the source removed in its migration 0016.
    timezone = models.CharField(max_length=50, null=True, blank=True, default=None)

    settings = models.JSONField(default=dict, blank=True)
    last_active_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"
        indexes = [
            models.Index(fields=["organization", "role"]),
            models.Index(fields=["is_active"]),
            models.Index(fields=["last_active_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=DECLARED_ROLE_VOCABULARY),
                name="users_userprofile_role_vocabulary",
            ),
        ]

    def __str__(self):
        return f"{self.user.email} ({self.organization.name})"


class Membership(models.Model):
    """The organization-side identity record, and the role authority.

    Two constraints carry the semantics rather than the comment:

    * ``uniq_membership_org_user`` is PARTIAL (``user IS NOT NULL``). The DB
      enforces one membership per user per organization, which is what makes a
      backfill idempotent and a concurrent link race-safe. ``user`` is nullable
      because the record outlives the Django bridge row: ``on_delete=SET_NULL``
      means deleting the ``auth.User`` does not destroy the org membership.
    * ``users_membership_role_vocabulary`` constrains the AUTHORITY column to
      the same vocabulary as the mirror. An off-vocabulary gate row is a grant
      nobody can ever match; worse, a row folded onto a live role would be a
      grant handed to everyone holding it.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="memberships",
        help_text="Bridge to the Django auth user; nullable, survives user deletion.",
    )
    role = models.CharField(max_length=20, choices=UserProfile.ROLE_CHOICES, default="user")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Membership"
        verbose_name_plural = "Memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"],
                condition=models.Q(user__isnull=False),
                name="uniq_membership_org_user",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=DECLARED_ROLE_VOCABULARY),
                name="users_membership_role_vocabulary",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "is_active"]),
        ]

    def __str__(self):
        return f"{self.organization.slug}:{self.user_id or 'unlinked'} ({self.role})"
