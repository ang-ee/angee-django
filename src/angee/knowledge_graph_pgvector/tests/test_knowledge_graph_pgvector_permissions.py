"""Authorization follows live sources while raw derived evidence stays internal."""

from contextlib import suppress

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import connection
from rebac import (
    RelationshipTuple,
    actor_context,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.models import SchemaOverride, SchemaPermission

from angee.agents.models import InferenceModelUse
from angee.iam.testing import create_platform_admin, create_user
from angee.integrate.testing.records import make_integration
from angee.knowledge_graph_pgvector.retrieval import PgvectorRetrievalBackend
from angee.knowledge_graph_pgvector.sources import SourceKey, snapshots_for

Channel = apps.get_model("messaging", "Channel")
Fragment = apps.get_model("messaging", "Fragment")
Message = apps.get_model("messaging", "Message")
Organization = apps.get_model("parties", "Organization")
Page = apps.get_model("knowledge", "Page")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
PassageEmbedding = apps.get_model("knowledge_graph_pgvector", "PassageEmbedding")
Person = apps.get_model("parties", "Person")
Vault = apps.get_model("knowledge", "Vault")


def evidence_read(read):
    with system_context(reason="test.pgvector.evaluate_actor_bound_evidence"):
        return read()


def test_actor_can_read_current_evidence_with_raw_access_always_denied(passage_records):
    records = passage_records
    reader, outsider = create_user("passage-reader"), create_user("passage-outsider")
    admin = create_platform_admin("passage-admin")
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
    with system_context(reason="test.pgvector.permissions"):
        embedding = PassageEmbedding.objects.create(
            passage=records.passages[0],
            model=records.model,
            embedding=[1, 0],
            deployment=records.passages[0].embedding_deployment,
        )
    for actor, readable in ((records.owner, True), (reader, True), (outsider, False), (admin, True)):
        with actor_context(actor):
            assert (
                evidence_read(Passage.objects.current_readable().filter(pk=records.passages[0].pk).exists) is readable
            )
            assert not Passage.objects.filter(pk=records.passages[0].pk).exists()
            current = Passage.objects.current_readable().filter(pk=records.passages[0].pk)
            assert not current.exists()
            with pytest.raises(PermissionDenied):
                current.create(ordinal=99)
            with suppress(PermissionDenied):
                assert current.update(source_title="Arbitrary write") == 0
            with suppress(PermissionDenied):
                assert current.delete()[0] == 0
            assert not PassageEmbedding.objects.filter(pk=embedding.pk).exists()
            assert not records.passages[0].with_actor(actor).has_access("read")
            assert not embedding.with_actor(actor).has_access("read")
            assert not records.passages[0].with_actor(actor).has_access("write")
            assert not embedding.with_actor(actor).has_access("write")
    with system_context(reason="test.pgvector.check_no_actor_mutation"):
        assert Passage.objects.filter(pk=records.passages[0].pk, source_title=records.page.title).exists()
    with actor_context(outsider), pytest.raises(PermissionDenied):
        records.passages[0].with_actor(outsider).delete()


def test_actor_queryset_stays_bound_through_internal_system_evaluation(passage_records):
    outsider = create_user("passage-lazy-outsider")
    with actor_context(outsider):
        lazy = Passage.objects.current_readable(source_models=("knowledge.page",))
    with system_context(reason="test.pgvector.system_projection"):
        assert Passage.objects.current_readable().count() == 2
        assert not lazy.exists()


def test_trashed_evidence_disappears_and_restores_without_reembedding(passage_records):
    records = passage_records
    reader = create_user("trash-passage-reader")
    ids = [row.pk for row in records.passages]
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
        records.page.trash()
    with actor_context(reader):
        assert not evidence_read(Passage.objects.current_readable().filter(pk__in=ids).exists)
    with system_context(reason="test.pgvector.retained"):
        assert Passage.objects.filter(pk__in=ids).count() == 2
    with actor_context(records.owner):
        records.page.restore()
    with actor_context(reader):
        assert evidence_read(Passage.objects.current_readable().filter(pk__in=ids).count) == 2
    with actor_context(records.owner):
        records.vault.revoke_record_access("viewer", reader)
    with actor_context(reader):
        assert not evidence_read(Passage.objects.current_readable().filter(pk__in=ids).exists)


@pytest.mark.django_db
def test_private_party_notes_require_read_and_field_permission_and_keep_one_parent_identity():
    owner, reader = create_user("notes-owner"), create_user("identity-only")
    with system_context(reason="test.pgvector.party_setup"):
        person = Person.objects.create(display_name="Private person", notes="Private appointment", owner=owner)
        organization = Organization.objects.create(display_name="Private company", notes="Private merger", owner=owner)
        assert not person.search_index_enabled and not organization.search_index_enabled
        Party.objects.filter(pk__in=(person.pk, organization.pk)).update(search_index_enabled=True)
        parties = list(Party.objects.filter(pk__in=(person.pk, organization.pk)).order_by("pk"))
        keys = [SourceKey("parties.party", party.pk) for party in parties]
        snapshots = snapshots_for((*keys, SourceKey("parties.person", person.pk)))
        assert set(snapshots) == set(keys)
        assert {value.citation_model for value in snapshots.values()} == {"parties.party"}
        rows = [Passage.objects.rebuild_for(snapshots[key])[0] for key in keys]
    with actor_context(owner):
        for party in parties:
            party.grant_record_access("identity_reader", reader)
        assert evidence_read(Passage.objects.current_readable(source_models=("parties.party",)).count) == 2
    with actor_context(reader):
        assert Party.objects.filter(pk=person.pk).exists()
        assert not Party.objects.with_action("read__notes").filter(pk=person.pk).exists()
        assert not snapshots_for(keys)
        pending = Passage.objects.current_readable(source_models=("parties.party",))
    with system_context(reason="test.pgvector.notes_projection"):
        assert not pending.exists()
    with actor_context(owner):
        parties[0].grant_record_access("reader", reader)
    with actor_context(reader):
        current = Passage.objects.current_readable().values_list("pk", flat=True)
        assert evidence_read(lambda: list(current)) == [rows[0].pk]


@pytest.mark.django_db
def test_message_passages_require_live_read_of_each_indexed_part():
    channel = make_integration("passage-part-reader", model=Channel, backend_class="manual")
    with system_context(reason="test.pgvector.restricted_parts"):
        Channel.objects.filter(pk=channel.pk).update(search_index_enabled=True)
        message = Message.objects.create(channel=channel)
        title = Part.objects.create(
            message=message, role=Part.PartRole.TITLE, fragment=Fragment.objects.upsert(text="Invented title"),
        )
        body = Part.objects.create(
            message=message, role=Part.PartRole.BODY, fragment=Fragment.objects.upsert(text="Invented indexed text."),
        )
        Part.objects.create(
            message=message, role=Part.PartRole.BODY, type="text/html",
            fragment=Fragment.objects.upsert(text="<p>Invented alternative</p>"),
        )
        key = SourceKey("messaging.message", message.pk)
        snapshot = snapshots_for((key,))[key]
        indexed = [part.pk for part in Passage.objects.rebuild_for(snapshot)]

    reader = channel.owner
    with actor_context(reader):
        assert Message.objects.filter(pk=message.pk).exists()
        baseline = Passage.objects.current_readable(source_models=("messaging.message",))
        assert evidence_read(lambda: list(baseline.values_list("pk", flat=True))) == indexed

    permission = SchemaPermission.objects.get(definition__resource_type="messaging/part", name="read")
    override = SchemaOverride.objects.create(
        kind=SchemaOverride.KIND_TIGHTEN, target=permission, expression="editor",
        reason="test: message parts need a direct grant",
    )
    try:
        title_grant, body_grant = (
            RelationshipTuple(to_object_ref(part), "editor", to_subject_ref(reader)) for part in (title, body)
        )
        write_relationships([title_grant])
        with actor_context(reader):
            assert Message.objects.filter(pk=message.pk).exists()
            assert not snapshots_for((key,))
            restricted = Passage.objects.current_readable(source_models=("messaging.message",))
            assert not evidence_read(restricted.exists)
        write_relationships([body_grant])
        with actor_context(reader):
            assert snapshots_for((key,))[key] == snapshot
            assert set(evidence_read(lambda: list(restricted.values_list("pk", flat=True)))) == set(indexed)
        delete_relationship(title_grant)
        with actor_context(reader):
            assert not snapshots_for((key,))
            assert not evidence_read(restricted.exists)
    finally:
        override.delete()


@pytest.mark.django_db
def test_message_copies_project_full_parts_with_channel_opt_in_and_live_freshness():
    first = make_integration("search-channel-first", model=Channel, backend_class="manual")
    second = make_integration("search-channel-second", model=Channel, backend_class="manual")
    with system_context(reason="test.pgvector.message_setup"):
        assert not first.search_index_enabled and not second.search_index_enabled
        Channel.objects.filter(pk__in=(first.pk, second.pk)).update(search_index_enabled=True)
        shared = Fragment.objects.upsert(text="Shared first paragraph")
        extra = Fragment.objects.upsert(text="The second paragraph is essential")
        title = Fragment.objects.upsert(text="Current title")
        before = {}
        messages = []
        for channel in (first, second):
            message = Message.objects.create(channel=channel)
            messages.append(message)
            Part.objects.create(message=message, role=Part.PartRole.TITLE, fragment=title)
            Part.objects.create(message=message, position=1, fragment=shared)
            Part.objects.create(message=message, position=2, fragment=extra)
            key = SourceKey("messaging.message", message.pk)
            source = snapshots_for((key,))[key]
            assert source.body == Part.objects.plain_body_text(message)
            assert source.title == message.title()
            before[key] = Passage.objects.rebuild_for(source)[0]
        draft = Message.objects.create(channel=first, status=Message.MessageStatus.DRAFT)
        assert not snapshots_for((SourceKey("messaging.message", draft.pk),))
    with actor_context(first.owner):
        visible = Passage.objects.current_readable(source_models=("messaging.message",))
        assert evidence_read(lambda: list(visible.values_list("source_id", flat=True))) == [messages[0].pk]
    with system_context(reason="test.pgvector.part_replacement"):
        old_updated_at = messages[0].updated_at
        Part.objects.filter(message=messages[0], position=2).delete()
        messages[0].refresh_from_db()
        assert messages[0].updated_at == old_updated_at
        assert (
            not Passage.objects.current_readable()
            .filter(pk=before[SourceKey("messaging.message", messages[0].pk)].pk)
            .exists()
        )
    with actor_context(second.owner):
        visible = Passage.objects.current_readable(source_models=("messaging.message",))
        assert evidence_read(lambda: list(visible.values_list("source_id", flat=True))) == [messages[1].pk]


def test_vault_selection_checks_model_read_approval_and_capability(passage_records, monkeypatch, settings):
    records = passage_records
    monkeypatch.setattr(PgvectorRetrievalBackend, "require_database", staticmethod(lambda: None))
    with actor_context(records.owner):
        assert not records.model.with_actor(records.owner).has_access("read")
        records.vault.clean()
    with system_context(reason="test.selection_change"):
        Vault.objects.filter(pk=records.vault.pk).update(embedding_model=None)
    with actor_context(records.owner), pytest.raises(PermissionDenied, match="cannot read"):
        records.vault.clean()
    selector = records.model.provider.owner
    with actor_context(selector):
        records.vault.clean()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_embedding": []}
    with actor_context(selector), pytest.raises(PermissionDenied, match="not approved"):
        records.vault.clean()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    with system_context(reason="test.pgvector.wrong_use"):
        type(records.model).objects.filter(pk=records.model.pk).update(model_use=InferenceModelUse.CHAT)
    records.model.refresh_from_db()
    with actor_context(records.model.provider.owner), pytest.raises(ValueError, match="uses"):
        records.vault.clean()


def test_sqlite_refuses_pgvector_selection_and_dispatch(passage_records, monkeypatch):
    monkeypatch.setattr(connection, "vendor", "sqlite")
    with pytest.raises(ValidationError, match="PostgreSQL"):
        passage_records.vault.clean()
    with pytest.raises(ImproperlyConfigured, match="PostgreSQL"):
        PgvectorRetrievalBackend.search_many([passage_records.vault], "query")


def test_page_deletion_cascades_index_rows(passage_records):
    with system_context(reason="test.pgvector.page_delete"):
        Page.objects.filter(pk=passage_records.page.pk).delete()
        assert not Passage.objects.filter(pk__in=[row.pk for row in passage_records.passages]).exists()
