"""Tests for derived nexus party edges, user cadences, and party timelines."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import override_settings
from rebac import (
    actor_context,
    system_context,
)

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.graphql.testing.documents import assert_private_hasura_insert_access, execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.messaging.managers import MessageQuerySet
from angee.nexus.models import Cadence as AbstractCadence
from angee.nexus.models import Tie as AbstractTie
from angee.nexus.tests.fixtures import console_schema as _schema
from angee.provenance.querysets import model_history

Cadence = apps.get_model("nexus", "Cadence")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
MessageEdge = apps.get_model("messaging", "MessageEdge")
Party = apps.get_model("parties", "Party")
Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")
Person = apps.get_model("parties", "Person")
Recipient = apps.get_model("messaging", "Recipient")
Relationship = apps.get_model("parties", "Relationship")
RelationshipKind = apps.get_model("parties", "RelationshipKind")
Thread = apps.get_model("messaging", "Thread")
ThreadFollower = apps.get_model("messaging", "ThreadFollower")
Tie = apps.get_model("nexus", "Tie")

User = get_user_model()
_T0 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)


def _party(name: str) -> Any:
    return Party._base_manager.create(display_name=name)


def _handle(party: Any | None, value: str, *, platform: str = "email", confirmed: bool = False) -> Any:
    return Handle._base_manager.create(platform=platform, value=value, party=party, party_link_confirmed=confirmed)


def _message(
    *,
    sender: Any,
    thread: Any,
    sent_at: datetime,
    external_id: str,
    reply_to: Any | None = None,
    platform: str = "email",
) -> Any:
    return Message._base_manager.create(
        thread=thread,
        sender=sender,
        sent_at=sent_at,
        external_id=external_id,
        reply_to=reply_to,
        platform=platform,
    )


def _address(message: Any, handle: Any, role: str = "to") -> Any:
    return Recipient._base_manager.create(
        message=message,
        handle=handle,
        role=role,
    )


def _messages_involving(*parties: Any) -> list[Any]:
    """The pks of the messages ``parties`` sent or received, as the correspondence timeline selects them."""

    return sorted(Message._base_manager.filter(pk__in=MessageQuerySet.ids_involving_parties(
        parties,
        handles=Handle._base_manager.all(),
        messages=Message._base_manager.all(),
        recipients=Recipient._base_manager.all(),
    )).values_list("pk", flat=True))



def test_tie_declares_a_canonical_party_pair_with_no_human_columns() -> None:
    """Tie stores only the recomputable pair-edge contract."""

    fields = {field.name for field in AbstractTie._meta.fields}
    assert {
        "party_a",
        "party_b",
        "a_to_b_count",
        "b_to_a_count",
        "message_count",
        "thread_count",
        "platforms",
        "first_interaction_at",
        "last_interaction_at",
        "gravity",
        "is_fading",
    } <= fields
    assert {"party", "outbound_count", "inbound_count", "cadence_days", "touch_due_at"}.isdisjoint(fields)


def test_cadence_declares_the_only_human_fact() -> None:
    """Cadence carries one user-party intent and a server-owned due date."""

    fields = {field.name: field for field in AbstractCadence._meta.fields}
    assert {"user", "party", "cadence_days", "touch_due_at"} <= fields.keys()
    assert fields["user"].remote_field.on_delete.__name__ == "CASCADE"
    assert fields["party"].remote_field.on_delete.__name__ == "CASCADE"
    assert fields["touch_due_at"].editable is False


def test_gravity_uses_the_directional_pair_for_reciprocity() -> None:
    """One-way traffic scores zero; reciprocal fresh traffic scores positively."""

    assert (
        Tie.compute_gravity(
            message_count=40,
            a_to_b_count=40,
            b_to_a_count=0,
            last_at=_T0,
            platform_count=1,
            now=_T0,
        )
        == 0.0
    )
    reciprocal = Tie.compute_gravity(
        message_count=40,
        a_to_b_count=20,
        b_to_a_count=20,
        last_at=_T0,
        platform_count=1,
        now=_T0,
    )
    stale = Tie.compute_gravity(
        message_count=40,
        a_to_b_count=20,
        b_to_a_count=20,
        last_at=_T0 - timedelta(days=90),
        platform_count=1,
        now=_T0,
    )
    diverse = Tie.compute_gravity(
        message_count=40,
        a_to_b_count=20,
        b_to_a_count=20,
        last_at=_T0,
        platform_count=2,
        now=_T0,
    )
    assert reciprocal > stale > 0.0
    assert diverse == pytest.approx(reciprocal * 1.1)


def test_fading_adapts_to_the_edge_rhythm() -> None:
    """The silence threshold is eight average intervals with a sixty-day floor."""

    first = _T0 - timedelta(days=170)
    last = _T0 - timedelta(days=80)
    assert not Tie.check_fading(message_count=10, first_at=first, last_at=last, now=last + timedelta(days=79))
    assert Tie.check_fading(message_count=10, first_at=first, last_at=last, now=last + timedelta(days=81))
    assert not Tie.check_fading(message_count=1, first_at=_T0, last_at=_T0, now=_T0 + timedelta(days=400))


def test_tie_save_canonicalizes_the_pair_and_the_database_rejects_duplicates(db: None) -> None:
    """Save orders both ends while the unique constraint closes alternate write paths."""

    del db
    with system_context(reason="fixtures.load"):
        first = _party("First")
        second = _party("Second")
        tie = Tie.objects.create(party_a=second, party_b=first)

        assert (tie.party_a_id, tie.party_b_id) == (first.pk, second.pk)
        with pytest.raises(IntegrityError):
            Tie.objects.create(party_a=first, party_b=second)


@pytest.mark.parametrize("shared_counterpart", [True, False], ids=["shared-counterpart", "pair-order"])
def test_a_party_merge_leaves_ties_to_the_recompute(db: None, shared_counterpart: bool) -> None:
    """Derived ties neither move nor keep history: merges they once refused succeed and recompute rebuilds them.

    Moving ``(other, merged)`` onto an older survivor would flip the canonical pair
    order; a survivor already tied to ``other`` would collide on the pair.
    """

    del db
    owner = User.objects.create_user(audience="member", username=f"tie-merge-{shared_counterpart}")
    with system_context(reason="fixtures.load"):
        kept, other, merged = (
            Party._base_manager.create(display_name=name, created_by=owner) for name in ("Kept", "Other", "Merged")
        )
        Tie.objects.create(party_a=other, party_b=merged)
        if shared_counterpart:
            Tie.objects.create(party_a=kept, party_b=other)
        before = set(Tie._base_manager.values_list("party_a_id", "party_b_id"))
        message = _message(
            sender=_handle(merged, "merged@example.com"),
            thread=Thread._base_manager.create(platform="email"),
            sent_at=_T0,
            external_id="merged-to-other",
        )
        _address(message, _handle(other, "other@example.com"))

    with actor_context(owner):
        kept.with_actor(owner).merge(records=[merged.public_id])
    assert set(Tie._base_manager.values_list("party_a_id", "party_b_id")) == before
    assert model_history(Tie) is None and Tie not in {reference.model for reference in Party.moved_references()}
    with system_context(reason="fixtures.load"):
        assert Tie.objects.recompute(now=_T0 + timedelta(days=1)) == 1
    assert set(Tie._base_manager.values_list("party_a_id", "party_b_id")) == {(kept.pk, other.pk)}


def test_a_handle_merge_keeps_correspondence_on_the_merged_handle_for_readers_to_resolve(
    db: None,
) -> None:
    """A recipient row stays on the merged handle; ties and party correspondence read it as the survivor's."""

    del db
    owner = User.objects.create_user(audience="member", username="handle-merge-reader")
    with system_context(reason="fixtures.load"):
        # Alice's old address and her new one: her contact manager merges them.
        alice, bob = Party._base_manager.create(display_name="Alice", created_by=owner), _party("Bob")
        old, new = (
            Handle._base_manager.create(platform="email", value=value, created_by=owner)
            for value in ("alice@old.example.com", "alice@example.com")
        )
        for handle in (old, new):
            Party.objects.assert_handle(alice, handle, asserted_by=owner).with_actor(owner).confirm()
        message = _message(
            sender=_handle(bob, "bob@example.com"),
            thread=Thread._base_manager.create(platform="email"),
            sent_at=_T0,
            external_id="bob-to-old",
        )
        recipient = _address(message, old)

    with actor_context(owner):
        new.with_actor(owner).merge(records=[old.public_id])
    with system_context(reason="fixtures.load"):
        assert Recipient._base_manager.get(pk=recipient.pk).handle_id == old.pk
        assert _messages_involving(alice) == [message.pk]
        assert Tie.objects.recompute(now=_T0 + timedelta(days=1)) == 1
        assert list(Tie._base_manager.values_list("party_a_id", "party_b_id")) == [tuple(sorted((alice.pk, bob.pk)))]


def test_involving_parties_reads_sent_messages_from_their_sender(db: None) -> None:
    """A party's messages include those its handles sent, through a merged alias too.

    Membership is ``pk IN``, so a message sent to oneself cannot repeat by construction.
    """

    del db
    owner = User.objects.create_user(audience="member", username="sender-membership-reader")
    with system_context(reason="fixtures.load"):
        alice, bob = Party._base_manager.create(display_name="Alice", created_by=owner), _party("Bob")
        alice_handle, bob_handle = _handle(None, "alice@example.com"), _handle(bob, "bob@example.com", confirmed=True)
        # The fold re-resolves the survivor's party, so the link is a confirmed statement.
        Party.objects.assert_handle(alice, alice_handle, asserted_by=owner).with_actor(owner).confirm()
        alias = _handle(None, "alice@old.example.com")
        sent = _message(sender=alias, thread=Thread._base_manager.create(platform="email"), sent_at=_T0,
                        external_id="alice-to-bob")
        _address(sent, bob_handle)
        to_self = _message(sender=alice_handle, thread=sent.thread, sent_at=_T0, external_id="alice-to-alice")
        _address(to_self, alice_handle)
        alice_handle.fold([alias])

        assert _messages_involving(alice) == sorted([sent.pk, to_self.pk])
        assert _messages_involving(bob) == [sent.pk]


def test_involving_parties_counts_only_confirmed_links(db: None) -> None:
    """A suggested link does not consolidate identity, as the inbox's party selection reads it."""

    del db
    with system_context(reason="fixtures.load"):
        ada = _party("Ada")
        confirmed = _handle(ada, "ada@example.com", confirmed=True)
        suggested = _handle(ada, "ada@old.example.com")
        thread = Thread._base_manager.create(platform="email")
        sent = _message(sender=confirmed, thread=thread, sent_at=_T0, external_id="from-confirmed")
        received = _message(sender=None, thread=thread, sent_at=_T0, external_id="to-suggested")
        _address(received, suggested)

        assert _messages_involving(ada) == [sent.pk]
        Handle._base_manager.filter(pk=suggested.pk).update(party_link_confirmed=True)
        assert _messages_involving(ada) == sorted([sent.pk, received.pk])


def test_recompute_derives_addressed_reply_and_mention_edges_once(db: None) -> None:
    """The three deliberate sources converge without double-counting one message/pair."""

    del db
    with system_context(reason="fixtures.load"):
        alice = _party("Alice")
        bob = _party("Bob")
        alice_handle = _handle(alice, "alice@example.com")
        bob_handle = _handle(bob, "bob@example.com")
        thread = Thread._base_manager.create(platform="email")
        parent = _message(
            sender=bob_handle,
            thread=thread,
            sent_at=_T0,
            external_id="parent",
        )
        reply = _message(
            sender=alice_handle,
            thread=thread,
            sent_at=_T0 + timedelta(days=1),
            external_id="reply",
            reply_to=parent,
        )
        _address(reply, bob_handle, "to")
        MessageEdge._base_manager.create(
            src=reply,
            dst=parent,
            kind=MessageEdge.EdgeKind.MENTION,
        )

        assert Tie.objects.recompute(now=_T0 + timedelta(days=2)) == 1
        tie = Tie._base_manager.get()
        assert (tie.party_a_id, tie.party_b_id) == tuple(sorted((alice.pk, bob.pk)))
        assert tie.message_count == 1
        assert tie.thread_count == 1
        assert tie.platforms == ["email"]
        assert tie.first_interaction_at == reply.sent_at
        assert tie.last_interaction_at == reply.sent_at
        assert (tie.a_to_b_count, tie.b_to_a_count) == ((1, 0) if alice.pk < bob.pk else (0, 1))


def test_recompute_counts_to_and_cc_but_not_bcc_or_unresolved_handles(db: None) -> None:
    """Only resolved TO/CC envelope targets are deliberate addressed interactions."""

    del db
    with system_context(reason="fixtures.load"):
        alice = _party("Alice")
        bob = _party("Bob")
        carol = _party("Carol")
        dave = _party("Dave")
        alice_handle = _handle(alice, "alice@example.com")
        bob_handle = _handle(bob, "bob@example.com")
        carol_handle = _handle(carol, "carol@example.com")
        dave_handle = _handle(dave, "dave@example.com")
        unresolved = _handle(None, "unknown@example.com")
        thread = Thread._base_manager.create(platform="email")
        message = _message(sender=alice_handle, thread=thread, sent_at=_T0, external_id="envelope")
        _address(message, bob_handle, "to")
        _address(message, carol_handle, "cc")
        _address(message, dave_handle, "bcc")
        _address(message, unresolved, "to")

        assert Tie.objects.recompute(now=_T0) == 2
        pairs = set(Tie._base_manager.values_list("party_a_id", "party_b_id"))
        assert pairs == {
            tuple(sorted((alice.pk, bob.pk))),
            tuple(sorted((alice.pk, carol.pk))),
        }


def test_recompute_excludes_record_chatter_and_public_threads(db: None) -> None:
    """Chatter and public posts stay outside private relationship gravity."""

    del db
    with system_context(reason="fixtures.load"):
        alice = _party("Alice")
        bob = _party("Bob")
        alice_handle = _handle(alice, "alice@example.com")
        bob_handle = _handle(bob, "bob@example.com")
        ticket = Page.objects.create(vault=Vault.objects.create(name="Private"), title="Private record")
        chatter = ticket.message_thread()
        assert chatter is not None
        chatter.platform = "email"
        chatter.save(update_fields=["platform"])
        public = Thread._base_manager.create(
            platform="facebook",
            modality=Thread.Modality.PUBLIC_THREAD,
        )
        for index, thread in enumerate((chatter, public)):
            message = _message(
                sender=alice_handle,
                thread=thread,
                sent_at=_T0 + timedelta(days=index),
                external_id=f"excluded-{index}",
                platform=str(thread.platform),
            )
            _address(message, bob_handle)

        assert Tie.objects.recompute(now=_T0 + timedelta(days=2)) == 0
        assert Tie._base_manager.count() == 0


def test_recompute_deletes_stale_edges_and_refreshes_cadence(db: None) -> None:
    """Derived rows disappear with their evidence while the human cadence survives."""

    del db
    with system_context(reason="fixtures.load"):
        user = User.objects.create_user(audience="member", username="viewer")
        viewer = Person._base_manager.create(display_name="Viewer", user=user, created_by=user)
        target = _party("Target")
        viewer_handle = _handle(viewer, "viewer@example.com")
        target_handle = _handle(target, "target@example.com")
        thread = Thread._base_manager.create(platform="email")
        message = _message(sender=viewer_handle, thread=thread, sent_at=_T0, external_id="cadence")
        _address(message, target_handle)
        cadence = Cadence.objects.create(user=user, party=target, cadence_days=14)

        assert cadence.touch_due_at is None
        Tie.objects.recompute(now=_T0 + timedelta(days=1))
        cadence.refresh_from_db()
        assert cadence.touch_due_at == _T0 + timedelta(days=14)

        Message._base_manager.all().delete()
        assert Tie.objects.recompute(now=_T0 + timedelta(days=2)) == 0
        assert not Tie._base_manager.exists()
        cadence.refresh_from_db()
        assert cadence.cadence_days == 14
        assert cadence.touch_due_at is None


def test_cadence_stays_due_null_until_the_user_has_a_party_identity(db: None) -> None:
    """A cadence cannot infer a viewer edge before Person.user establishes identity."""

    del db
    with system_context(reason="fixtures.load"):
        user = User.objects.create_user(audience="member", username="unlinked")
        target = _party("Target")
        cadence = Cadence.objects.create(user=user, party=target, cadence_days=30)

        assert cadence.touch_due_at is None


def test_tie_read_follows_its_root_and_redacts_the_other_endpoint_for_viewers(db: None) -> None:
    """A root viewer reads the tie but not its other endpoint or private measurements."""

    del db
    reader = User.objects.create_user(audience="member", username="one-sided-reader")
    owner = User.objects.create_user(audience="member", username="pair-owner")
    with system_context(reason="fixtures.load"):
        first = Party._base_manager.create(display_name="First", created_by=owner)
        second = Party._base_manager.create(display_name="Second", created_by=owner)
        Tie._base_manager.create(party_a=first, party_b=second)
    _grant(first, "viewer", reader)

    with actor_context(reader):
        tie = Tie.objects.filter(party_a=first).get()
        assert tie.party_b_id is None
        assert tie.message_count is None
    _grant(first, "editor", reader)
    _grant(second, "viewer", reader)
    with actor_context(reader):
        assert Tie.objects.around_party(first).get().party_b == second


def test_cadence_read_requires_ownership_independently_of_party_access(db: None) -> None:
    """Cadence visibility follows its owner; the party owner gets no cadence access."""

    del db
    owner = User.objects.create_user(audience="member", username="cadence-owner")
    other = User.objects.create_user(audience="member", username="cadence-party-owner")
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Party", created_by=other)
        Cadence._base_manager.create(user=owner, party=party, cadence_days=21)

    with actor_context(owner):
        assert Cadence.objects.count() == 1
        assert not Party.objects.filter(pk=party.pk).exists()
    with actor_context(other):
        assert Cadence.objects.count() == 0


def test_nexus_resource_metadata_separates_derived_ties_from_cadence_writes() -> None:
    """Tie is read-only while Cadence exposes the human-authored CRUD surface."""

    resources = {item.model_label: item for item in _schema().angee_resources}
    tie = resources["nexus.Tie"]
    cadence = resources["nexus.Cadence"]

    assert tie.roots.list_name == "ties"
    assert tie.roots.create_name is None
    assert tie.roots.update_name is None
    assert tie.roots.delete_name is None
    assert cadence.roots.list_name == "cadences"
    assert cadence.roots.create_name == "insert_cadences_one"
    assert cadence.roots.update_name == "update_cadences_by_pk"
    assert cadence.roots.delete_name == "delete_cadences_by_pk"
    assert cadence.create_fields == ("party", "cadence_days")
    assert cadence.update_fields == ("cadence_days",)


def test_party_resource_metadata_projects_the_canonical_party_label() -> None:
    """Party subtypes inherit the timeline capability from canonical MTI ancestry."""

    schema = _schema()
    resources = {item.model_label: item for item in schema.angee_resources}
    for label in ("parties.Party", "parties.Person", "parties.Organization"):
        assert resources[label].canonical_label == "parties.Party"

    wire = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    assert wire["parties.Person"]["canonicalLabel"] == "parties.Party"


def test_cadence_orm_create_defaults_the_queryset_actor(db: None) -> None:
    """The save owner supplies user defaults for bound ORM insertion too."""

    del db
    viewer = User.objects.create_user(audience="member", username="cadence-orm-viewer")
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Party", created_by=viewer)

    cadence = Cadence.objects.as_user(viewer).create(party=party, cadence_days=10)

    assert cadence.user_id == viewer.pk
    assert Cadence._base_manager.get(pk=cadence.pk).user_id == viewer.pk


def test_cadence_clean_defaults_user_before_unique_validation(db: None) -> None:
    """Native full_clean includes the actor-derived user in its uniqueness check."""

    viewer = User.objects.create_user(audience="member", username="cadence-clean-viewer")
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Party", created_by=viewer)
    cadence = Cadence(party=party, cadence_days=10).with_actor(viewer)
    with actor_context(viewer):
        cadence.full_clean()
        assert cadence.user_id == viewer.pk
        cadence.save()

    duplicate = Cadence(party=party, cadence_days=20).with_actor(viewer)
    with actor_context(viewer), pytest.raises(ValidationError, match="already exists"):
        duplicate.full_clean()


def test_cadence_clean_requires_an_actor_for_default_user(db: None) -> None:
    """A field allowed to defer its default still cannot validate without an actor."""

    with pytest.raises(ValidationError) as exc_info:
        Cadence(cadence_days=10).full_clean()
    assert exc_info.value.message_dict["user"] == ["An authenticated user is required."]


def test_cadence_create_binds_the_authenticated_user(db: None) -> None:
    """The CRUD surface accepts intent fields and owns the viewer relation server-side."""

    del db
    viewer = User.objects.create_user(audience="member", username="cadence-create-viewer")
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Party", created_by=viewer)

    created = _data(
        execute_schema(
            _schema(),
            """
            mutation CreateCadence($party: ID!) {
              insert_cadences_one(object: {party: $party, cadence_days: 10}) {
                id
                cadence_days
              }
            }
            """,
            {"party": party.sqid},
            user=viewer,
        )
    )["insert_cadences_one"]

    cadence = Cadence._base_manager.get(sqid=created["id"])
    assert created["cadence_days"] == 10
    assert cadence.user_id == viewer.pk
    assert cadence.party_id == party.pk


def test_cadence_console_insert_establishes_private_creator_access(
    db: None,
) -> None:
    """A non-admin can create/read/write its cadence; an unrelated user cannot read it."""

    del db
    creator = User.objects.create_user(audience="member", username="cadence-private-creator")
    outsider = User.objects.create_user(audience="member", username="cadence-private-outsider")
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Party", created_by=creator)
    schema = _schema()

    created, readable, updated = assert_private_hasura_insert_access(
        schema,
        creator=creator,
        outsider=outsider,
        create_mutation="""
            mutation CreateCadence($party: ID!) {
              insert_cadences_one(object: {party: $party, cadence_days: 10}) {
                id
                cadence_days
              }
            }
            """,
        create_root="insert_cadences_one",
        create_variables={"party": party.sqid},
        detail_query="""
            query Cadence($id: String!) {
              cadences_by_pk(id: $id) { id cadence_days }
            }
            """,
        detail_root="cadences_by_pk",
        update_mutation="""
            mutation UpdateCadence($id: String!) {
              update_cadences_by_pk(
                pk_columns: {id: $id}
                _set: {cadence_days: 21}
              ) { id cadence_days }
            }
            """,
        update_root="update_cadences_by_pk",
    )
    assert created["cadence_days"] == 10
    assert readable == {"id": created["id"], "cadence_days": 10}
    assert updated == {"id": created["id"], "cadence_days": 21}


def test_party_fields_resolve_the_viewers_edge_and_cadence(db: None) -> None:
    """Party tie and cadence are selected through the signed-in Person identity."""

    del db
    viewer_user = User.objects.create_user(audience="member", username="viewer-fields")
    with system_context(reason="fixtures.load"):
        viewer = Person._base_manager.create(display_name="Viewer", user=viewer_user, created_by=viewer_user)
        target = Party._base_manager.create(display_name="Target", created_by=viewer_user)
        other = Party._base_manager.create(display_name="Other", created_by=viewer_user)
        expected = Tie._base_manager.create(
            party_a=viewer,
            party_b=target,
            a_to_b_count=3,
            message_count=3,
        )
        Tie._base_manager.create(party_a=target, party_b=other, message_count=99)
        cadence = Cadence._base_manager.create(user=viewer_user, party=target, cadence_days=14)

    payload = _data(
        execute_schema(
            _schema(),
            """
            query ViewerParty($id: String!) {
              parties_by_pk(id: $id) {
                tie { id message_count }
                cadence { id cadence_days }
              }
            }
            """,
            {"id": target.sqid},
            user=viewer_user,
        )
    )["parties_by_pk"]

    assert payload == {
        "tie": {"id": expected.sqid, "message_count": 3},
        "cadence": {"id": cadence.sqid, "cadence_days": 14},
    }


def test_party_tie_is_null_without_a_viewer_party_identity(db: None) -> None:
    """A signed-in user without Person.user has no viewer-relative edge."""

    del db
    viewer = User.objects.create_user(audience="member", username="viewer-without-person")
    with system_context(reason="fixtures.load"):
        target = Party._base_manager.create(display_name="Target", created_by=viewer)

    payload = _data(
        execute_schema(
            _schema(),
            "query ViewerParty($id: String!) { parties_by_pk(id: $id) { tie { id } } }",
            {"id": target.sqid},
            user=viewer,
        )
    )["parties_by_pk"]

    assert payload == {"tie": None}


@override_settings(REBAC_FIELD_READ_MODE="redact")
def test_party_network_applies_pair_intersection_to_every_edge(
    db: Any,
) -> None:
    """The network requires private endpoints and omits redacted node counts."""

    del db
    reader = User.objects.create_user(audience="member", username="network-reader")
    identity_reader = User.objects.create_user(audience="member", username="network-identity-reader")
    owner = User.objects.create_user(audience="member", username="network-owner")
    with system_context(reason="fixtures.load"):
        center = Party._base_manager.create(display_name="Center", created_by=owner, handle_count=7)
        visible = Party._base_manager.create(display_name="Visible", created_by=owner)
        hidden = Party._base_manager.create(display_name="Hidden", created_by=owner)
        shown = Tie._base_manager.create(party_a=center, party_b=visible)
        hidden_tie = Tie._base_manager.create(party_a=center, party_b=hidden)
        thread = Thread._base_manager.create(created_by=owner)
        ThreadFollower._base_manager.create(thread=thread, party=center, created_by=owner)
    _grant(center, "editor", reader)
    _grant(visible, "editor", reader)
    _grant(center, "viewer", identity_reader)

    payload = _data(
        execute_schema(
            _schema(),
            """
            query PartyNetwork($id: ID!) {
              party_network(party_id: $id) { id }
            }
            """,
            {"id": center.sqid},
            user=reader,
        )
    )["party_network"]

    assert payload == [{"id": shown.sqid}, {"id": hidden_tie.sqid}]

    query = "query PartyGraph($id: ID!) { party_graph(root_id: $id) { nodes } }"
    schema = _schema()
    private_graph = _data(execute_schema(schema, query, {"id": center.sqid}, user=reader))["party_graph"]
    nodes = {node["id"]: node for node in private_graph["nodes"]}
    assert nodes[center.sqid]["detail"] == "7 handles"
    assert nodes[center.sqid]["meta"]["handle_count"] == 7
    assert nodes[visible.sqid]["detail"] == "0 handles"
    assert nodes[visible.sqid]["meta"]["handle_count"] == 0

    identity_graph = _data(execute_schema(schema, query, {"id": center.sqid}, user=identity_reader))["party_graph"]
    assert len(identity_graph["nodes"]) == 1
    node = identity_graph["nodes"][0]
    assert node["id"] == center.sqid
    assert "detail" not in node
    assert "handle_count" not in node["meta"]


def test_party_graph_requires_a_readable_canonical_party_root(db: None) -> None:
    """A direct root id uses the same operational Party scope as the picker."""

    owner = User.objects.create_user(audience="member", username="graph-canonical-owner")
    reader = User.objects.create_user(audience="member", username="graph-canonical-reader")
    with system_context(reason="fixtures.load"):
        kept, merged, trashed, hidden = (
            Party._base_manager.create(display_name=name, created_by=owner)
            for name in ("Kept", "Merged", "Trashed", "Hidden")
        )
        trashed.trash(reason="No longer an operational record.")
    with actor_context(owner):
        kept.with_actor(owner).merge(records=[merged.public_id])
    for party in (kept, merged, trashed):
        _grant(party, "editor", reader)

    with actor_context(reader):
        assert Party.objects.including_trashed().scoped().from_public_id(trashed.public_id) is not None
    query = "query PartyGraph($id: ID!) { party_graph(root_id: $id) { nodes } }"
    schema = _schema()
    graph = _data(execute_schema(schema, query, {"id": kept.public_id}, user=reader))["party_graph"]
    assert [node["id"] for node in graph["nodes"]] == [kept.public_id]
    for party in (merged, trashed, hidden):
        result = execute_schema(schema, query, {"id": party.public_id}, user=reader)
        assert result.data is None
        assert result.errors and [error.message for error in result.errors] == ["party not found"]


def test_party_graph_projects_visible_typed_relationships(db: Any) -> None:
    """Tracked and free-text relationships render using the current statement model."""

    del db
    reader = User.objects.create_user(audience="member", username="graph-reader")
    owner = User.objects.create_user(audience="member", username="graph-owner")
    with system_context(reason="fixtures.load"):
        center = Party._base_manager.create(display_name="Center", created_by=owner)
        visible = Party._base_manager.create(display_name="Visible", created_by=owner)
        hidden = Party._base_manager.create(display_name="Hidden", created_by=owner)
        kind = RelationshipKind._base_manager.create(slug="mentor", name="Mentor", inverse_name="Mentee")
        tracked = Relationship._base_manager.create(party=center, other_party=visible, kind=kind, created_by=owner)
        untracked = Relationship._base_manager.create(
            party=center, other_name="Untracked mentor", title="Advisor", kind=kind, created_by=owner
        )
        Relationship._base_manager.create(
            party=center, other_party=hidden, kind=kind, created_by=owner
        )
    _grant(center, "editor", reader)
    _grant(visible, "editor", reader)

    graph = _data(
        execute_schema(
            _schema(),
            "query PartyGraph($id: ID!) { party_graph(root_id: $id) { nodes edges truncated } }",
            {"id": center.sqid},
            user=reader,
        )
    )["party_graph"]

    untracked_target = f"relationship-target:{untracked.sqid}"
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert set(nodes) == {center.sqid, visible.sqid, untracked_target}
    assert nodes[untracked_target]["title"] == "Untracked mentor"
    assert nodes[untracked_target]["meta"]["record_id"] == untracked.sqid
    edges = {edge["id"]: edge for edge in graph["edges"]}
    assert set(edges) == {tracked.sqid, untracked.sqid}
    assert edges[tracked.sqid]["target"] == visible.sqid
    assert edges[tracked.sqid]["label"] == "Mentor"
    assert edges[untracked.sqid]["target"] == untracked_target
    assert edges[untracked.sqid]["label"] == "Advisor"
    for edge in edges.values():
        assert edge["source"] == center.sqid
        assert edge["kind"] == "relationship"
        assert edge["meta"]["kind_name"] == "Mentor"
        assert edge["meta"]["kind_inverse_name"] == "Mentee"
    assert graph["truncated"] is False


def test_party_graph_identity_lens_uses_the_reader_statement_scope(db: Any) -> None:
    """The identity lens uses the shared statement owner with its reader gate."""

    del db
    reader = User.objects.create_user(audience="member", username="identity-lens-reader")
    with system_context(reason="fixtures.load"):
        root = Party._base_manager.create(display_name="Identity root", created_by=reader)
    _grant(root, "editor", reader)

    graph = _data(
        execute_schema(
            _schema(),
            'query IdentityGraph($id: ID!) { party_graph(root_id: $id, lenses: ["identity"]) { nodes edges } }',
            {"id": root.sqid},
            user=reader,
        )
    )["party_graph"]

    assert [node["id"] for node in graph["nodes"]] == [root.sqid]
    assert graph["edges"] == []


def test_viewer_relative_party_resolvers_remain_objects() -> None:
    """Computed object projections must not become default relation reads/pickers."""

    resources = {item.model_label: item for item in _schema().angee_resources}
    for label, names in {
        "parties.Party": ["tie", "cadence"],
    }.items():
        resource = resources[label]
        fields = {field.name: field for field in resource.fields}
        for name in names:
            assert fields[name].kind == "object"
            assert fields[name].scalar is None
            assert not fields[name].relation_object
            assert resource.query.fields[name].kind == "object"
            assert resource.query.fields[name].relation is None
            assert resource.query.fields[name].row is None
