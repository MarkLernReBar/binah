"""The private notepad: actor isolation, evidence grants, expiry, and refusals."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase, TestCase

from binah_providers.contracts import PRIVATE_MEMORY_AUDIENCE, SHARED_MEMORY_AUDIENCE
from binah_providers.private_notes import (
    AuthorityScopedNotepad,
    DatabaseMemoryStore,
    InMemoryMemoryStore,
    NoteAuthority,
    NoteAuthorityError,
    normalize_grants,
    normalize_note_path,
    read_private_note,
    write_private_note,
)

ORG = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER_ORG = uuid.UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


class FakeUser:
    def __init__(self, pk: str) -> None:
        self.pk = pk


class Clock:
    def __init__(self, moment: datetime = NOW) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def notepad(**overrides) -> AuthorityScopedNotepad:
    options = {
        "store": InMemoryMemoryStore(),
        "organization_id": ORG,
        "agent_key": "aria",
        "audience": PRIVATE_MEMORY_AUDIENCE,
        "actor_key": "user-1",
        "clock": Clock(),
    }
    options.update(overrides)
    return AuthorityScopedNotepad(**options)


class PathAndGrantTest(SimpleTestCase):
    def test_paths_are_canonicalised_and_traversal_is_refused(self):
        self.assertEqual(normalize_note_path("/notes/idea.md"), "notes/idea.md")
        self.assertEqual(normalize_note_path("notes//idea.md"), "notes/idea.md")
        for bad in ("", "/", "../secrets", "notes/../../etc/passwd", "notes/\x00x"):
            with self.assertRaises(NoteAuthorityError, msg=bad):
                normalize_note_path(bad)

    def test_grants_are_sorted_and_a_mapping_keeps_the_truthy_names(self):
        self.assertEqual(normalize_grants(["b", "a", "a", " "]), ("a", "b"))
        self.assertEqual(
            normalize_grants({"evidence:deal-1": True, "evidence:x": False}), ("evidence:deal-1",)
        )
        self.assertEqual(normalize_grants("evidence:one"), ("evidence:one",))
        self.assertEqual(normalize_grants(None), ())

    def test_a_malformed_grant_list_is_refused_not_read_as_no_restriction(self):
        with self.assertRaises(NoteAuthorityError):
            normalize_grants(42)


class ActorIsolationTest(SimpleTestCase):
    def test_the_writer_reads_their_own_note(self):
        pad = notepad()
        result = pad.write("/notes/q3.md", "Four people are over target.")
        self.assertTrue(result.saved)
        read = pad.read("/notes/q3.md")
        self.assertTrue(read.found)
        self.assertIn("over target", read.content)

    def test_another_actor_cannot_address_or_read_the_note(self):
        store = InMemoryMemoryStore()
        first = notepad(store=store, actor_key="user-1")
        first.write("/notes/q3.md", "private")
        second = notepad(store=store, actor_key="user-2")
        read = second.read("/notes/q3.md")
        self.assertFalse(read.found)
        # The message is the same one a genuinely missing file gets.
        self.assertEqual(read.error, "File 'notes/q3.md' not found")
        self.assertEqual(second.list_files(), ())

    def test_another_organization_is_a_different_notepad(self):
        store = InMemoryMemoryStore()
        notepad(store=store, actor_key="user-1").write("/n.md", "x")
        elsewhere = notepad(store=store, organization_id=OTHER_ORG, actor_key="user-1")
        self.assertFalse(elsewhere.read("/n.md").found)

    def test_an_unstamped_note_fails_closed(self):
        store = InMemoryMemoryStore()
        pad = notepad(store=store)
        pad.write("/n.md", "x")
        note = store.fetch(pad.namespace(), "n.md")
        assert note is not None
        store.upsert(
            pad.namespace(),
            type(note)(path="n.md", content="x", envelope={}, source_grants=(), written_at=NOW),
        )
        self.assertFalse(pad.read("/n.md").found)

    def test_an_edited_envelope_cannot_widen_its_audience(self):
        store = InMemoryMemoryStore()
        pad = notepad(store=store)
        pad.write("/n.md", "x")
        note = store.fetch(pad.namespace(), "n.md")
        assert note is not None
        envelope = dict(note.envelope)
        envelope["actor_id"] = "user-2"
        store.upsert(
            pad.namespace(),
            type(note)(
                path="n.md",
                content="x",
                envelope=envelope,
                source_grants=note.source_grants,
                written_at=NOW,
            ),
        )
        self.assertFalse(pad.read("/n.md").found)


class EvidenceGrantTest(SimpleTestCase):
    def test_a_note_needing_evidence_grants_is_hidden_without_them(self):
        # The private namespace is per actor, so a grant change is tested within
        # one actor's own notepad: losing evidence access hides the note that
        # quoted it.
        store = InMemoryMemoryStore()
        writer = notepad(store=store, actor_key="user-1", source_grants=["evidence:deal-1"])
        self.assertTrue(writer.write("/n.md", "deal detail").saved)

        without = notepad(store=store, actor_key="user-1", source_grants=[])
        self.assertFalse(without.read("/n.md").found)

        with_grant = notepad(
            store=store, actor_key="user-1", source_grants=["evidence:deal-1"]
        )
        self.assertTrue(with_grant.read("/n.md").found)

        with_more = notepad(
            store=store,
            actor_key="user-1",
            source_grants=["evidence:deal-1", "evidence:other"],
        )
        self.assertTrue(with_more.read("/n.md").found)

    def test_expiry_hides_the_note_from_its_own_writer(self):
        clock = Clock()
        pad = notepad(clock=clock, retention=timedelta(days=1))
        self.assertTrue(pad.write("/n.md", "x").saved)
        clock.moment = NOW + timedelta(days=2)
        self.assertFalse(pad.read("/n.md").found)
        self.assertEqual(pad.list_files(), ())

    def test_expiry_round_trips_through_the_envelope(self):
        authority = NoteAuthority(
            audience=PRIVATE_MEMORY_AUDIENCE,
            actor_key="user-1",
            source_grants=("a",),
            agent_key="aria",
            writer="actor:user-1",
            run_id="run-1",
            written_at=NOW,
            expires_at=NOW + timedelta(days=3),
        )
        parsed = NoteAuthority.from_envelope(authority.as_envelope())
        assert parsed is not None
        self.assertEqual(parsed.source_grants, ("a",))
        self.assertEqual(parsed.expires_at, NOW + timedelta(days=3))
        self.assertIsNone(NoteAuthority.from_envelope({"audience": "private"}))


class WriteRefusalTest(SimpleTestCase):
    def test_a_shared_note_needs_an_authenticated_actor(self):
        pad = notepad(audience=SHARED_MEMORY_AUDIENCE, actor_key="")
        result = pad.write("/shared/n.md", "x")
        self.assertFalse(result.saved)
        self.assertIn("authenticated actor", result.error)

    def test_a_private_notepad_cannot_be_built_without_an_actor(self):
        with self.assertRaises(NoteAuthorityError):
            notepad(actor_key="")

    def test_an_oversized_note_is_refused_with_its_size(self):
        result = notepad().write("/n.md", "a" * 100_001)
        self.assertFalse(result.saved)
        self.assertIn("limit", result.error)

    def test_a_bad_path_is_refused_and_not_written(self):
        result = notepad().write("../escape.md", "x")
        self.assertFalse(result.saved)
        self.assertIn("leave the notepad", result.error)


class ListingTest(SimpleTestCase):
    def test_listing_and_search_show_only_eligible_notes(self):
        store = InMemoryMemoryStore()
        pad = notepad(store=store)
        pad.write("/one.md", "capacity is over target")
        pad.write("/two.md", "something else")
        hidden = notepad(store=store, actor_key="user-2")
        hidden.write("/three.md", "not yours")
        self.assertEqual(pad.list_files(), ("one.md", "two.md"))
        hits = pad.search("capacity")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0], "one.md")
        self.assertEqual(pad.search(""), ())


class DatabaseStoreTest(TestCase):
    def test_a_note_survives_the_round_trip_and_stays_actor_scoped(self):
        store = DatabaseMemoryStore()
        writer = notepad(store=store, actor_key="user-1")
        self.assertTrue(writer.write("/notes/q3.md", "stored").saved)
        self.assertEqual(writer.read("/notes/q3.md").content.strip(), "stored")

        other = notepad(store=store, actor_key="user-2")
        self.assertFalse(other.read("/notes/q3.md").found)
        other.write("/notes/q3.md", "theirs")
        self.assertEqual(writer.read("/notes/q3.md").content.strip(), "stored")
        self.assertEqual(other.read("/notes/q3.md").content.strip(), "theirs")

    def test_a_shared_note_is_readable_by_another_actor_in_the_same_scope(self):
        store = DatabaseMemoryStore()
        writer = notepad(store=store, audience=SHARED_MEMORY_AUDIENCE, actor_key="user-1")
        self.assertTrue(writer.write("/shared/team.md", "shared fact").saved)
        reader = notepad(store=store, audience=SHARED_MEMORY_AUDIENCE, actor_key="user-2")
        self.assertTrue(reader.read("/shared/team.md").found)

    def test_the_registerable_port_saves_and_reads_back(self):
        organization = type("Organization", (), {"id": ORG})()
        user = FakeUser("user-9")
        error = write_private_note(
            organization=organization,
            user=user,
            agent_key="aria",
            file_path="/notes/port.md",
            content="from the port",
            source_grants={"evidence:deal-1": True},
        )
        self.assertIsNone(error)
        read = read_private_note(
            organization=organization,
            user=user,
            agent_key="aria",
            file_path="/notes/port.md",
            source_grants=["evidence:deal-1"],
        )
        self.assertTrue(read.found)
        self.assertIn("from the port", read.content)

        refused = write_private_note(
            organization=organization,
            user=user,
            agent_key="aria",
            file_path="/notes/port.md",
            content="x" * 100_001,
        )
        self.assertIsInstance(refused, str)
