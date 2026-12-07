"""The actor-private notepad: one person's notes, and nobody else's.

The safety property is carried by data, not by remembering to check:

* A note lives under a namespace that contains the organization, the agent and
  the **authenticated actor**. A different actor's namespace cannot address it.
* Every note also stores an *authority envelope*: audience, actor, the source
  grants required to read it, provenance and an expiry. Reads, listings and
  searches drop any row whose envelope does not admit the reader.
* Copying restricted text into another note inherits the writer's grants, so a
  copy can never widen who may read it. An unstamped row fails closed: a note
  with no envelope is not readable by anyone, including its writer.
* A private read of an ineligible row answers the *same* "not found" message a
  genuinely missing file gets. Whether another person's note exists is not
  disclosed to someone who may not read it.

The store is an interface, so this logic is tested without a database and a
deployment can put notes in whatever durable store it uses.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from .contracts import (
    AGENT_NOTEPAD_NAMESPACE_ROOT,
    AGENT_SHARED_MEMORY_NAMESPACE_ROOT,
    MEMORY_AUTHORITY_SCHEMA_VERSION,
    PRIVATE_MEMORY_AUDIENCE,
    PRIVATE_NOTE_MAX_CHARS,
    PRIVATE_NOTE_MAX_PATH,
    SHARED_MEMORY_AUDIENCE,
    SYSTEM_ACTOR_SEGMENT,
    NoteReadResult,
    NoteWriteResult,
)

#: Private notes are personal working memory, not an archive.
PRIVATE_NOTE_RETENTION = timedelta(days=180)
#: A shared note is organisation-visible, so it expires sooner.
SHARED_NOTE_RETENTION = timedelta(days=30)
#: A listing or search answers at most this many notes.
MAX_LISTED_NOTES = 50
_DEFAULT_ACTOR_AGENT = "global_assistant"


class NoteAuthorityError(ValueError):
    """A note's authority cannot be expressed safely, so nothing is written."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_grants(value: Any) -> tuple[str, ...]:
    """Grant names a reader must hold, deduplicated and sorted.

    A malformed value raises instead of reading as "no restriction": a mapping
    contributes the names whose values are truthy, a string is one grant, and a
    sequence is its non-blank items. Anything else is refused.
    """

    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if isinstance(value, Mapping):
        names: Iterable[Any] = [key for key, flag in value.items() if flag]
    elif isinstance(value, Sequence):
        names = value
    else:
        raise NoteAuthorityError(
            "source grants must be a list of grant names or a mapping of grant to evidence"
        )
    cleaned: set[str] = set()
    for name in names:
        text = str(name or "").strip()
        if text:
            cleaned.add(text)
    return tuple(sorted(cleaned))


def normalize_agent_key(agent_key: Any) -> str:
    text = str(agent_key or "").strip()
    if not text:
        return _DEFAULT_ACTOR_AGENT
    if len(text) > 80:
        raise NoteAuthorityError("an agent key is at most 80 characters")
    return text


def actor_segment(actor_key: Any) -> str:
    text = str(actor_key or "").strip()
    return f"user:{text}" if text else SYSTEM_ACTOR_SEGMENT


def normalize_note_path(file_path: Any) -> str:
    """The canonical path inside a notepad.

    Absolute notepad paths are accepted (``/notes/idea.md``) and stored without
    the leading slash. Traversal, control characters, empty names and oversized
    paths are refused: a path is not a way out of the namespace.
    """

    text = str(file_path or "").strip()
    if not text:
        raise NoteAuthorityError("a note needs a file name")
    if len(text) > PRIVATE_NOTE_MAX_PATH:
        raise NoteAuthorityError(f"a note path is at most {PRIVATE_NOTE_MAX_PATH} characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        raise NoteAuthorityError("a note path cannot contain control characters")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise NoteAuthorityError("a note path cannot leave the notepad")
    return "/".join(parts)


@dataclass(frozen=True)
class StoredNote:
    """One stored note, exactly as the store holds it."""

    path: str
    content: str
    envelope: Mapping[str, Any]
    source_grants: tuple[str, ...]
    written_at: datetime


@dataclass(frozen=True)
class NoteAuthority:
    """Who may read a note, why it exists, and when it stops existing."""

    audience: str
    actor_key: str
    source_grants: tuple[str, ...]
    agent_key: str
    writer: str
    run_id: str
    written_at: datetime
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.audience not in (PRIVATE_MEMORY_AUDIENCE, SHARED_MEMORY_AUDIENCE):
            raise NoteAuthorityError(f"unknown memory audience {self.audience!r}")
        if self.audience == PRIVATE_MEMORY_AUDIENCE and not str(self.actor_key or "").strip():
            raise NoteAuthorityError("a private note needs an actor")

    def as_envelope(self) -> dict[str, Any]:
        return {
            "schema_version": MEMORY_AUTHORITY_SCHEMA_VERSION,
            "audience": self.audience,
            "actor_id": str(self.actor_key or ""),
            "source_grants": list(self.source_grants),
            "provenance": {
                "writer": self.writer,
                "agent_key": self.agent_key,
                "run_id": self.run_id,
                "written_at": self.written_at.isoformat(),
            },
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }

    @classmethod
    def from_envelope(cls, envelope: Any) -> NoteAuthority | None:
        """The envelope as typed authority, or ``None`` for anything malformed."""

        if not isinstance(envelope, Mapping):
            return None
        if str(envelope.get("schema_version") or "") != MEMORY_AUTHORITY_SCHEMA_VERSION:
            return None
        audience = str(envelope.get("audience") or "")
        if audience not in (PRIVATE_MEMORY_AUDIENCE, SHARED_MEMORY_AUDIENCE):
            return None
        provenance = envelope.get("provenance")
        if not isinstance(provenance, Mapping):
            return None
        written_at = _parse_moment(provenance.get("written_at"))
        if written_at is None:
            return None
        expires_at = _parse_moment(envelope.get("expires_at")) if envelope.get("expires_at") else None
        try:
            grants = normalize_grants(envelope.get("source_grants") or ())
        except NoteAuthorityError:
            return None
        return cls(
            audience=audience,
            actor_key=str(envelope.get("actor_id") or ""),
            source_grants=grants,
            agent_key=str(provenance.get("agent_key") or ""),
            writer=str(provenance.get("writer") or ""),
            run_id=str(provenance.get("run_id") or ""),
            written_at=written_at,
            expires_at=expires_at,
        )

    def admits(
        self,
        *,
        audience: str,
        actor_key: str,
        grants: Sequence[str],
        now: datetime,
    ) -> bool:
        """Whether this envelope lets the reader see the note."""

        if self.audience != audience:
            return False
        if audience == PRIVATE_MEMORY_AUDIENCE and str(self.actor_key) != str(actor_key or ""):
            return False
        if self.expires_at is not None and now >= self.expires_at:
            return False
        return set(self.source_grants).issubset(set(grants))


def _parse_moment(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        return None
    return moment


@runtime_checkable
class MemoryStore(Protocol):
    """Durable storage keyed by a namespace tuple and a path."""

    def fetch(self, namespace: tuple[str, ...], path: str) -> StoredNote | None: ...

    def upsert(self, namespace: tuple[str, ...], note: StoredNote) -> None: ...

    def list_notes(self, namespace: tuple[str, ...]) -> list[StoredNote]: ...


class InMemoryMemoryStore:
    """A store for tests and for single-process tooling."""

    def __init__(self) -> None:
        self._notes: dict[tuple[tuple[str, ...], str], StoredNote] = {}

    def fetch(self, namespace: tuple[str, ...], path: str) -> StoredNote | None:
        return self._notes.get((tuple(namespace), path))

    def upsert(self, namespace: tuple[str, ...], note: StoredNote) -> None:
        self._notes[(tuple(namespace), note.path)] = note

    def list_notes(self, namespace: tuple[str, ...]) -> list[StoredNote]:
        return [
            note
            for (note_namespace, _path), note in sorted(self._notes.items())
            if note_namespace == tuple(namespace)
        ]


class DatabaseMemoryStore:
    """The Django-backed store. One row per note, addressed by its namespace."""

    def __init__(self, *, using: str | None = None) -> None:
        self._using = using

    def _manager(self) -> Any:
        from .models import PrivateNote

        manager = PrivateNote.objects
        return manager.using(self._using) if self._using else manager

    def _scope(self, namespace: tuple[str, ...]) -> dict[str, Any]:
        root = namespace[0] if namespace else ""
        if root == AGENT_NOTEPAD_NAMESPACE_ROOT and len(namespace) == 4:
            actor = namespace[3]
            actor_key = actor[len("user:") :] if actor.startswith("user:") else ""
            return {
                "organization_id": _uuid(namespace[1]),
                "agent_key": namespace[2],
                "audience": PRIVATE_MEMORY_AUDIENCE,
                "actor_key": actor_key,
            }
        if root == AGENT_SHARED_MEMORY_NAMESPACE_ROOT and len(namespace) == 3:
            return {
                "organization_id": _uuid(namespace[1]),
                "agent_key": namespace[2],
                "audience": SHARED_MEMORY_AUDIENCE,
                "actor_key": "",
            }
        raise NoteAuthorityError("unrecognised memory namespace")

    def fetch(self, namespace: tuple[str, ...], path: str) -> StoredNote | None:
        row = self._manager().filter(**self._scope(namespace), file_path=path).first()
        return _row_to_note(row)

    def upsert(self, namespace: tuple[str, ...], note: StoredNote) -> None:
        scope = self._scope(namespace)
        manager = self._manager()
        row = manager.filter(**scope, file_path=note.path).first()
        if row is None:
            row = manager.model(**scope, file_path=note.path)
        row.content = note.content
        row.envelope = dict(note.envelope)
        row.source_grants = list(note.source_grants)
        row.written_at = note.written_at
        expires = NoteAuthority.from_envelope(note.envelope)
        row.expires_at = expires.expires_at if expires else None
        if self._using:
            row.save(using=self._using)
        else:
            row.save()

    def list_notes(self, namespace: tuple[str, ...]) -> list[StoredNote]:
        rows = (
            self._manager()
            .filter(**self._scope(namespace))
            .order_by("file_path")[:MAX_LISTED_NOTES]
        )
        return [note for note in (_row_to_note(row) for row in rows) if note is not None]


def _uuid(value: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise NoteAuthorityError("a memory namespace needs a real organization id") from exc


def _row_to_note(row: Any) -> StoredNote | None:
    if row is None:
        return None
    return StoredNote(
        path=str(row.file_path),
        content=str(row.content or ""),
        envelope=dict(row.envelope or {}),
        source_grants=tuple(str(grant) for grant in (row.source_grants or ())),
        written_at=row.written_at,
    )


def _not_found(file_path: str) -> str:
    """The same message a genuinely missing file gets, so existence is not disclosed."""

    return f"File '{file_path}' not found"


class AuthorityScopedNotepad:
    """One actor's view of one agent's memory, with the envelope enforced on read."""

    def __init__(
        self,
        *,
        store: MemoryStore,
        organization_id: Any,
        agent_key: str,
        audience: str = PRIVATE_MEMORY_AUDIENCE,
        actor_key: Any = "",
        source_grants: Any = (),
        retention: timedelta | None = None,
        run_id: str = "",
        clock: Any = None,
    ) -> None:
        if audience not in (PRIVATE_MEMORY_AUDIENCE, SHARED_MEMORY_AUDIENCE):
            raise NoteAuthorityError(f"unknown memory audience {audience!r}")
        self._store = store
        self._organization_text = str(organization_id)
        self._agent_text = normalize_agent_key(agent_key)
        self._audience = audience
        self._actor_key = str(actor_key or "").strip()
        self._grants = normalize_grants(source_grants)
        self._retention = retention
        self._run_id = str(run_id or "")
        self._clock = clock or utc_now
        if audience == PRIVATE_MEMORY_AUDIENCE and not self._actor_key:
            raise NoteAuthorityError("a private notepad needs an authenticated actor")

    # -- addressing ------------------------------------------------------

    def namespace(self) -> tuple[str, ...]:
        if self._audience == SHARED_MEMORY_AUDIENCE:
            return (
                AGENT_SHARED_MEMORY_NAMESPACE_ROOT,
                self._organization_text,
                self._agent_text,
            )
        return (
            AGENT_NOTEPAD_NAMESPACE_ROOT,
            self._organization_text,
            self._agent_text,
            actor_segment(self._actor_key),
        )

    def for_actor(self, actor_key: Any) -> AuthorityScopedNotepad:
        """The same notepad bound to the trusted run actor, for work outside a request."""

        return AuthorityScopedNotepad(
            store=self._store,
            organization_id=self._organization_text,
            agent_key=self._agent_text,
            audience=self._audience,
            actor_key=str(actor_key or "").strip(),
            source_grants=self._grants,
            retention=self._retention,
            run_id=self._run_id,
            clock=self._clock,
        )

    @property
    def actor_key(self) -> str:
        return self._actor_key

    @property
    def grants(self) -> tuple[str, ...]:
        return self._grants

    # -- writing ---------------------------------------------------------

    def write(self, file_path: str, content: str) -> NoteWriteResult:
        try:
            path = normalize_note_path(file_path)
        except NoteAuthorityError as problem:
            return NoteWriteResult(file_path=str(file_path or ""), error=str(problem))
        refusal = self._writer_refusal()
        if refusal is not None:
            return NoteWriteResult(file_path=path, error=refusal)
        text = str(content or "")
        if len(text) > PRIVATE_NOTE_MAX_CHARS:
            return NoteWriteResult(
                file_path=path,
                error=(
                    f"that note is {len(text):,} characters; the limit is "
                    f"{PRIVATE_NOTE_MAX_CHARS:,}"
                ),
            )
        now = self._clock()
        authority = NoteAuthority(
            audience=self._audience,
            actor_key=self._actor_key,
            source_grants=self._grants,
            agent_key=self._agent_text,
            writer=f"actor:{self._actor_key}" if self._actor_key else "actor:unknown",
            run_id=self._run_id,
            written_at=now,
            expires_at=(now + self._retention) if self._retention is not None else None,
        )
        self._store.upsert(
            self.namespace(),
            StoredNote(
                path=path,
                content=text,
                envelope=authority.as_envelope(),
                source_grants=self._grants,
                written_at=now,
            ),
        )
        return NoteWriteResult(file_path=path, error=None, written_at=now)

    def _writer_refusal(self) -> str | None:
        if self._audience == SHARED_MEMORY_AUDIENCE and not self._actor_key:
            return "shared memory requires an authenticated actor; nothing was written"
        return None

    # -- reading ---------------------------------------------------------

    def read(self, file_path: str, *, offset: int = 0, limit: int = 2000) -> NoteReadResult:
        try:
            path = normalize_note_path(file_path)
        except NoteAuthorityError:
            # An unusable path is answered like a missing file: a reader who may
            # not address a note is not told why.
            return NoteReadResult(file_path=str(file_path or ""), error=_not_found(str(file_path or "")))
        note = self._eligible(path)
        if note is None:
            return NoteReadResult(file_path=path, error=_not_found(path))
        lines = note.content.splitlines(keepends=True)
        window = "".join(lines[max(0, offset) : max(0, offset) + max(1, limit)])
        return NoteReadResult(
            file_path=path, content=window, error=None, source_grants=note.source_grants
        )

    def list_files(self) -> tuple[str, ...]:
        return tuple(
            note.path
            for note in self._store.list_notes(self.namespace())[:MAX_LISTED_NOTES]
            if self._admits(note)
        )

    def search(self, query: str) -> tuple[tuple[str, str], ...]:
        """Paths and a short snippet for eligible notes containing ``query``."""

        needle = str(query or "").strip().lower()
        if not needle:
            return ()
        hits: list[tuple[str, str]] = []
        for note in self._store.list_notes(self.namespace()):
            if len(hits) >= MAX_LISTED_NOTES:
                break
            if not self._admits(note):
                continue
            index = note.content.lower().find(needle)
            if index < 0:
                continue
            start = max(0, index - 60)
            snippet = " ".join(note.content[start : index + 120].split())
            hits.append((note.path, snippet))
        return tuple(hits)

    # -- async twins -----------------------------------------------------

    async def awrite(self, file_path: str, content: str) -> NoteWriteResult:
        from asgiref.sync import sync_to_async

        return await sync_to_async(self.write, thread_sensitive=True)(file_path, content)

    async def aread(self, file_path: str, *, offset: int = 0, limit: int = 2000) -> NoteReadResult:
        from asgiref.sync import sync_to_async

        return await sync_to_async(self.read, thread_sensitive=True)(
            file_path, offset=offset, limit=limit
        )

    # -- eligibility -----------------------------------------------------

    def _admits(self, note: StoredNote) -> bool:
        authority = NoteAuthority.from_envelope(note.envelope)
        if authority is None:
            return False
        return authority.admits(
            audience=self._audience,
            actor_key=self._actor_key,
            grants=self._grants,
            now=self._clock(),
        )

    def _eligible(self, path: str) -> StoredNote | None:
        note = self._store.fetch(self.namespace(), path)
        if note is None or not self._admits(note):
            return None
        return note


# ---------------------------------------------------------------------------
# The registered port callables
# ---------------------------------------------------------------------------


def notepad_for_actor(
    *,
    organization: Any,
    user: Any,
    agent_key: str,
    source_grants: Any = (),
    store: MemoryStore | None = None,
    retention: timedelta | None = None,
    clock: Any = None,
) -> AuthorityScopedNotepad:
    """One person's private notepad for one agent, with the default retention."""

    actor = getattr(user, "pk", None)
    if actor is None:
        actor = getattr(user, "id", None)
    if actor is None and isinstance(user, (str, int)):
        actor = user
    return AuthorityScopedNotepad(
        store=store if store is not None else DatabaseMemoryStore(),
        organization_id=getattr(organization, "id", organization),
        agent_key=agent_key,
        audience=PRIVATE_MEMORY_AUDIENCE,
        actor_key=actor,
        source_grants=source_grants,
        retention=PRIVATE_NOTE_RETENTION if retention is None else retention,
        clock=clock,
    )


def write_private_note(
    *,
    organization: Any,
    user: Any,
    agent_key: str,
    file_path: str,
    content: str,
    source_grants: Any = (),
    store: MemoryStore | None = None,
    clock: Any = None,
) -> str | None:
    """Save one note. ``None`` means saved; otherwise the plain reason it was not."""

    notepad = notepad_for_actor(
        organization=organization,
        user=user,
        agent_key=agent_key,
        source_grants=source_grants,
        store=store,
        clock=clock,
    )
    return notepad.write(file_path, content).error


def read_private_note(
    *,
    organization: Any,
    user: Any,
    agent_key: str,
    file_path: str,
    source_grants: Any = (),
    store: MemoryStore | None = None,
    clock: Any = None,
) -> NoteReadResult:
    """Read one note back for the same actor. Never another actor's note."""

    notepad = notepad_for_actor(
        organization=organization,
        user=user,
        agent_key=agent_key,
        source_grants=source_grants,
        store=store,
        clock=clock,
    )
    return notepad.read(file_path)


__all__ = [
    "AuthorityScopedNotepad",
    "DatabaseMemoryStore",
    "InMemoryMemoryStore",
    "MAX_LISTED_NOTES",
    "MemoryStore",
    "NoteAuthority",
    "NoteAuthorityError",
    "PRIVATE_NOTE_RETENTION",
    "SHARED_NOTE_RETENTION",
    "StoredNote",
    "actor_segment",
    "normalize_agent_key",
    "normalize_grants",
    "normalize_note_path",
    "notepad_for_actor",
    "read_private_note",
    "utc_now",
    "write_private_note",
]
