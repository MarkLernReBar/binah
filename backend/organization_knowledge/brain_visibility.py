"""Brain visibility: a level plus a resolvable target, enforced before any reader.

D50 (``docs/v3-architecture-and-design.md``) and
``docs/contracts/organization-knowledge/brain-core-pack.md`` make visibility a
precondition of the always-on core rather than a cleanup after it. The field
existed and nothing read it, so an accepted ``team`` or ``role`` page was served
org-wide by every public Brain read and by publication. This module is the one
place that answers "may this reader see this page" and "may this page be
published", and every reader calls it.

THE VOCABULARY IS A LEVEL, AND A LEVEL IS NOT AN AUDIENCE

``VISIBILITY_LEVELS`` (``models.py``) is the one knowledge visibility
vocabulary: ``org``, ``team``, ``role``, ``private``. This module writes
"visibility role" for the ``role`` level, because ``BrainPage.roles`` and
``list_pages_with_role`` mean something else entirely -- the page subject's
tenant relationship.

A level without a resolvable target is **unresolved**, and unresolved never
means "widen":

===========  ==============================================  ==================
Level        Target it needs                                 Publication
===========  ==============================================  ==================
``org``      none                                            allowed
``team``     a team key recorded on the page, resolved        only when the key
             against the organization's declared teams        resolves
``role``     one or more names from the declared role         only when every
             vocabulary (``users.models``)                    named role is
                                                              declared
``private``  a resolved author identity, by real user lookup  **never**
===========  ==============================================  ==================

``private`` resolves by user lookup and never by string equality on
``author_ref``: that field is free text and heterogeneous by writer (a review
writes ``context.actor_id``, a bundle writes a label, a migration override
writes the operator's YAML owner), so comparing it to an actor id would match
the wrong person.

TEAMS ARE DECLARED, NOT INVENTED

There is no team table in this tree, so a team key resolves against
``Organization.settings["brain_teams"]`` -- ``{team_key: [identity, ...]}``
where an identity is a user id, a membership id or an email. A key that is
absent, empty or names nobody is unresolved, and an unresolved team page is
refused rather than served org-wide. That is the intended failure direction: an
unconfigured organization sees fewer pages.

WHAT THIS MODULE DOES NOT DO

It writes nothing, opens no transaction and reads no page body. It is a pure
decision over rows a caller already loaded, so a reader cannot accidentally
widen a scope by calling it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from .models import VISIBILITY_LEVELS, BrainPage
from .services import KnowledgeAuthorizationError

#: The organization setting that declares team keys and their members.
TEAM_SETTING = "brain_teams"

#: The declared role vocabulary, imported lazily so this module stays importable
#: from a migration-free context (``users`` models are always available, but the
#: import is kept local to make the dependency explicit at the one call site).
def declared_roles() -> tuple[str, ...]:
    from users.models import DECLARED_ROLE_VOCABULARY

    return tuple(DECLARED_ROLE_VOCABULARY)


class VisibilityRefusal(KnowledgeAuthorizationError):
    """A visibility level or target that cannot be resolved. Never a fallback."""

    def __init__(self, reason: str, *, level: str = "", detail: str = "") -> None:
        self.reason = reason
        self.level = level
        self.detail = detail
        message = f"visibility {reason}"
        if level:
            message = f"visibility {level!r} {reason}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


@dataclass(frozen=True)
class ReaderIdentity:
    """Who is reading, resolved once per read.

    ``user_id`` is ``""`` when the actor is not a member of the organization --
    a system principal, a stale id, an agent label. Such a reader sees ``org``
    pages only, which is the fail-closed direction.
    """

    user_id: str = ""
    email: str = ""
    role: str = ""
    teams: frozenset[str] = frozenset()

    @property
    def resolved(self) -> bool:
        return bool(self.user_id)


@dataclass(frozen=True)
class VisibilityTarget:
    """The level a page declares and the target it must resolve against."""

    level: str
    team_key: str = ""
    roles: tuple[str, ...] = ()
    author_ref: str = ""


def normalise_level(value: Any) -> str:
    """The page's level, or a refusal. A blank or unknown level is never ``org``."""

    level = str(value or "").strip()
    if not level:
        raise VisibilityRefusal("level is blank", level=level)
    if level not in VISIBILITY_LEVELS:
        raise VisibilityRefusal("level is not a visibility level", level=level)
    return level


def page_target(page: BrainPage | Any) -> VisibilityTarget:
    """The declared level and target of one page row."""

    level = normalise_level(getattr(page, "visibility", ""))
    raw_roles = getattr(page, "visibility_roles", None)
    roles: tuple[str, ...] = ()
    if isinstance(raw_roles, (list, tuple)):
        roles = tuple(
            dict.fromkeys(str(role).strip() for role in raw_roles if str(role).strip())
        )
    return VisibilityTarget(
        level=level,
        team_key=str(getattr(page, "visibility_team_key", "") or "").strip(),
        roles=roles,
        author_ref=str(getattr(page, "author_ref", "") or "").strip(),
    )


def _user_lookup(User: Any, value: str) -> Any:
    """Find one user by primary key or email — the only two identities in this tree.

    ``auth.User`` has an integer primary key here, so an actor id that is a
    decimal string is a PK, while the same function must still accept a UUID PK
    if the user model ever changes. Every miss returns ``None``; there is no
    fallback that could bind a wrong person.
    """

    if not value:
        return None
    if value.startswith("user:"):
        value = value[len("user:") :].strip()
        if not value:
            return None
    if value.isdigit():
        user = User.objects.filter(pk=int(value)).first()
        if user is not None:
            return user
    try:
        key = uuid.UUID(value)
    except (TypeError, ValueError):
        key = None
    if key is not None:
        user = User.objects.filter(pk=key).first()
        if user is not None:
            return user
    return User.objects.filter(email__iexact=value).first()


def _team_members(organization: Any, team_key: str) -> frozenset[str]:
    """The declared identities of one team key, or an empty set when unresolved."""

    if not team_key:
        return frozenset()
    settings = getattr(organization, "settings", None) or {}
    declared = settings.get(TEAM_SETTING)
    if not isinstance(declared, dict):
        return frozenset()
    members = declared.get(team_key)
    if not isinstance(members, (list, tuple)):
        return frozenset()
    return frozenset(str(member).strip() for member in members if str(member).strip())


def _organization(organization_id: Any) -> Any:
    from users.models import Organization

    return Organization.objects.filter(id=organization_id).first()


def reader_identity(context: Any) -> ReaderIdentity:
    """Resolve the reading actor to a member of the organization, or to nobody.

    The role comes from the one platform-role resolver, so a revoked membership
    confers nothing. A reader that does not resolve sees ``org`` pages only.
    """

    from users.access_roles import organization_bound
    from users.models import User

    actor = str(getattr(context, "actor_id", "") or "").strip()
    if not actor:
        return ReaderIdentity()
    # ``users_organization`` and ``users_userprofile`` are fail-closed tables, so
    # this resolution binds its own organization rather than assuming the caller
    # already holds one. ``organization_bound`` restores the caller's live bind on
    # exit, so a read that is already scoped keeps the scope it had.
    with organization_bound(str(context.organization_id)):
        organization = _organization(context.organization_id)
        if organization is None:
            return ReaderIdentity()
        user = _user_lookup(User, actor)
        if user is None:
            return ReaderIdentity()
        from users.access_roles import resolve_actor_platform_role

        role = resolve_actor_platform_role(actor=user, organization=organization) or ""
        settings = getattr(organization, "settings", None) or {}
        declared = settings.get(TEAM_SETTING)
        teams: set[str] = set()
        if isinstance(declared, dict):
            identities = {str(user.id), str(user.email or "").casefold()}
            for team_key, members in declared.items():
                if not isinstance(members, (list, tuple)):
                    continue
                resolved = {str(member).strip().casefold() for member in members}
                if identities & resolved:
                    teams.add(str(team_key))
        return ReaderIdentity(
            user_id=str(user.id),
            email=str(user.email or ""),
            role=role,
            teams=frozenset(teams),
        )


def _author_user_id(organization: Any, author_ref: str) -> str:
    """Resolve a page's free-text author to a real user of the organization.

    A user lookup, never string equality on the field: the value is matched
    against a user id and an email, and anything else resolves to nobody.
    """

    from users.models import User

    if not author_ref:
        return ""
    user = _user_lookup(User, author_ref)
    if user is None:
        return ""
    from users.models import UserProfile

    if not UserProfile.objects.filter(user=user, organization=organization).exists():
        return ""
    return str(user.id)


def target_resolves(organization: Any, target: VisibilityTarget) -> tuple[bool, str]:
    """Whether a page's target resolves at all, and the named reason when it does not.

    Resolution is about the target, not the reader: a ``team`` page whose key is
    undeclared is unresolved for everyone, and publication refuses it.
    """

    if target.level == "org":
        return True, ""
    if target.level == "team":
        if not target.team_key:
            return False, "team_key_missing"
        if not _team_members(organization, target.team_key):
            return False, "team_key_unresolved"
        return True, ""
    if target.level == "role":
        if not target.roles:
            return False, "visibility_roles_missing"
        declared = set(declared_roles())
        undeclared = [role for role in target.roles if role not in declared]
        if undeclared:
            return False, f"visibility_role_undeclared:{','.join(sorted(undeclared))}"
        return True, ""
    if target.level == "private":
        if not _author_user_id(organization, target.author_ref):
            return False, "private_author_unresolved"
        return True, ""
    return False, "level_unknown"


def page_is_visible(
    page: BrainPage | Any,
    reader: ReaderIdentity,
    *,
    organization: Any,
) -> tuple[bool, str]:
    """Whether ``reader`` may see ``page``, and the named reason when not.

    An unresolved target is a refusal for every reader, including the author:
    the level is not an audience until its target resolves.
    """

    target = page_target(page)
    resolves, reason = target_resolves(organization, target)
    if not resolves:
        return False, reason
    if target.level == "org":
        return True, ""
    if not reader.resolved:
        return False, "reader_unresolved"
    if target.level == "team":
        if target.team_key in reader.teams:
            return True, ""
        return False, "reader_not_on_team"
    if target.level == "role":
        if reader.role and reader.role in target.roles:
            return True, ""
        return False, "reader_lacks_visibility_role"
    if target.level == "private":
        if _author_user_id(organization, target.author_ref) == reader.user_id:
            return True, ""
        return False, "reader_is_not_author"
    return False, "level_unknown"


def visible_pages(
    pages: Iterable[BrainPage],
    reader: ReaderIdentity,
    *,
    organization: Any,
) -> list[BrainPage]:
    """The pages of ``pages`` this reader may see, in the order given."""

    return [
        page
        for page in pages
        if page_is_visible(page, reader, organization=organization)[0]
    ]


def publication_allowed(page: BrainPage | Any, *, organization: Any) -> tuple[bool, str]:
    """Whether a page may be published into the accepted store, and why not.

    Publication is the wider door -- it feeds content generation, the Builder
    catalogue and Research -- so it carries the same gate as the reads, plus one
    rule of its own: a ``private`` page is never published org-wide.
    """

    try:
        target = page_target(page)
    except VisibilityRefusal as refusal:
        # A blank or unknown level is a refusal, and the reconciling command
        # reports the row rather than failing the pass.
        return False, refusal.reason.replace(" ", "_")
    if target.level == "private":
        return False, "private_never_published"
    resolves, reason = target_resolves(organization, target)
    if not resolves:
        return False, reason
    return True, ""


def visibility_fields(
    *,
    level: str,
    team_key: str = "",
    roles: Sequence[str] = (),
) -> dict[str, Any]:
    """The three page columns one visibility decision writes, validated.

    Used by the mark and by the migration override so both writers validate the
    same way. A level that needs a target and carries none is refused here, at
    the writer, rather than producing a page no reader can honour.
    """

    normalised = normalise_level(level)
    key = str(team_key or "").strip()
    role_list = tuple(
        dict.fromkeys(str(role).strip() for role in roles if str(role).strip())
    )
    if normalised == "team" and not key:
        raise VisibilityRefusal("team_key_missing", level=normalised)
    if normalised != "team" and key:
        raise VisibilityRefusal("team_key_not_allowed", level=normalised)
    if normalised == "role":
        if not role_list:
            raise VisibilityRefusal("visibility_roles_missing", level=normalised)
        declared = set(declared_roles())
        undeclared = [role for role in role_list if role not in declared]
        if undeclared:
            raise VisibilityRefusal(
                "visibility_role_undeclared",
                level=normalised,
                detail=",".join(sorted(undeclared)),
            )
    if normalised != "role" and role_list:
        raise VisibilityRefusal("visibility_roles_not_allowed", level=normalised)
    return {
        "visibility": normalised,
        "visibility_team_key": key,
        "visibility_roles": list(role_list) or None,
    }


__all__ = [
    "TEAM_SETTING",
    "ReaderIdentity",
    "VisibilityRefusal",
    "VisibilityTarget",
    "declared_roles",
    "normalise_level",
    "page_is_visible",
    "page_target",
    "publication_allowed",
    "reader_identity",
    "target_resolves",
    "visibility_fields",
    "visible_pages",
]
