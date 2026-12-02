"""Native graph permissions apply to queryset and point reads for every actor."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from rebac import actor_context, system_context

from angee.agents.models import InferenceModelUse
from angee.base.testing.permissions import grant_test_relation as _grant
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.knowledge.testing import vault_for
from angee.knowledge_graph_pgvector.retrieval import search
from angee.knowledge_graph_pgvector.tests.support import graph_page

Entity = apps.get_model("knowledge_graph_pgvector", "Entity")
EntityEdge = apps.get_model("knowledge_graph_pgvector", "EntityEdge")
EntityMention = apps.get_model("knowledge_graph_pgvector", "EntityMention")
InferenceModel = apps.get_model("agents", "InferenceModel")
Passage = apps.get_model("knowledge_graph_pgvector", "Passage")
Vault = apps.get_model("knowledge", "Vault")


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL graph search")
@pytest.mark.django_db(transaction=True)
def test_raw_graph_rows_are_system_only_and_evidence_reads_follow_the_page(graph_records):
    records = graph_records
    page, passage, entities = graph_page(records, "Graph evidence", edges=[("Orion", "Lyra")])
    reader, outsider = create_user("entity-reader"), create_user("entity-outsider")
    page_reader, admin = create_user("entity-page-reader"), create_platform_admin("entity-admin")
    _grant(page, "viewer", page_reader)
    with actor_context(records.owner):
        records.vault.grant_record_access("viewer", reader)
    with system_context(reason="test.pgvector.graph_permission_records"):
        edge = EntityEdge.objects.get(passage=passage)
        mention = EntityMention.objects.get(passage=passage, entity=entities["Orion"])
    for actor in (records.owner, reader, admin, page_reader, outsider):
        with actor_context(actor):
            for row in (passage, edge, mention, entities["Orion"]):
                assert not type(row).objects.filter(pk=row.pk).exists()
                assert not row.with_actor(actor).has_access("read")
                assert not row.with_actor(actor).has_access("write")
            assert bool(search("Orion", include_graph=True).edges) is (actor != outsider)
    with actor_context(reader), pytest.raises(PermissionDenied):
        mention.with_actor(reader).delete()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL graph search")
@pytest.mark.django_db(transaction=True)
def test_trash_withholds_derived_names_and_revival_reuses_current_evidence(graph_records):
    records = graph_records
    reader = create_user("entity-private-reader")
    hidden_vault = vault_for(records.owner, name="Hidden graph")
    page, _, _ = graph_page(records, "Hidden graph evidence", edges=[("Secret", "Partner")], vault=hidden_vault)
    with actor_context(reader):
        assert search("Secret", include_graph=True).nodes == ()
    with actor_context(records.owner):
        assert search("Secret", include_graph=True).edges
        page.trash()
    for actor in (records.owner, reader, create_platform_admin("graph-trash-admin")):
        with actor_context(actor):
            result = search("Secret", include_graph=True)
            assert result.hits == result.nodes == result.edges == ()
    with actor_context(records.owner):
        page.restore()
        assert search("Secret", include_graph=True).edges


def test_diff_cascades_graph_evidence_and_reconciler_collects_only_orphans(graph_records):
    records = graph_records
    page, passage, entities = graph_page(records, "Transient evidence", edges=[("Only here", "Shared")])
    _, retained, _ = graph_page(records, "Retained evidence", names=["Shared"])
    with actor_context(records.owner):
        page.trash()
        page.delete()
    with system_context(reason="test.pgvector.graph_delete"):
        assert not EntityEdge.objects.filter(passage_id=passage.pk).exists()
        assert not EntityMention.objects.filter(passage_id=passage.pk).exists()
        assert Entity.objects.collect_orphans() == 1
        assert not Entity.objects.filter(pk=entities["Only here"].pk).exists()
        assert EntityMention.objects.filter(passage=retained, entity=entities["Shared"]).exists()


@pytest.mark.parametrize("model_use", [InferenceModelUse.CHAT, InferenceModelUse.MULTIMODAL])
def test_extraction_selection_requires_writer_model_access_approval_and_text_use(
    graph_records, monkeypatch, settings, model_use,
):
    records = graph_records
    monkeypatch.setattr(
        "angee.knowledge_graph_pgvector.retrieval.PgvectorRetrievalBackend.require_database",
        lambda: None,
    )
    with system_context(reason="test.selection_change"):
        Vault.objects.filter(pk=records.vault.pk).update(extraction_model=None)
        InferenceModel.objects.filter(pk=records.extraction_model.pk).update(model_use=model_use)
        assert InferenceModel.objects.filter(
            pk=records.extraction_model.pk,
            **Vault._meta.get_field("extraction_model").get_limit_choices_to(),
        ).exists()
    with actor_context(records.owner), pytest.raises(PermissionDenied, match="cannot read"):
        records.vault.clean()
    selector = records.extraction_model.provider.owner
    with actor_context(selector):
        records.vault.clean()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"knowledge_graph_extraction": []}
    with actor_context(selector), pytest.raises(PermissionDenied, match="not approved"):
        records.vault.clean()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    with system_context(reason="test.pgvector.graph_wrong_use"):
        InferenceModel.objects.filter(pk=records.extraction_model.pk).update(model_use=InferenceModelUse.DECISION)
    with actor_context(selector), pytest.raises(ValueError, match="uses"):
        records.vault.clean()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Requires PostgreSQL graph extraction")
@pytest.mark.django_db(transaction=True)
def test_multimodal_text_extraction_publishes_current_evidence(graph_records, monkeypatch):
    records = graph_records
    passage = records.passages[0]
    extractor = records.extraction_model
    infer = Mock(return_value=SimpleNamespace(output={
        "entities": [{"name": "Alpha", "kind": "concept", "description": "Alpha evidence."}],
        "edges": [],
    }))
    monkeypatch.setattr(InferenceModel, "infer", infer)
    with system_context(reason="test.pgvector.multimodal_model"):
        InferenceModel.objects.filter(pk=extractor.pk).update(model_use=InferenceModelUse.MULTIMODAL)

    assert Passage.objects.extract_passage(passage.pk) == 1
    infer.assert_called_once()
    with actor_context(records.owner):
        current = Passage.objects.current_readable().graph_current()
        with system_context(reason="test.pgvector.multimodal_publication"):
            assert current.filter(pk=passage.pk, graph_model=extractor).exists()
            assert EntityMention.objects.filter(passage=passage, name="Alpha").exists()

    with system_context(reason="test.pgvector.unsupported_model_use"):
        InferenceModel.objects.filter(pk=extractor.pk).update(model_use=InferenceModelUse.DECISION)
    with actor_context(records.owner):
        current = Passage.objects.current_readable().graph_current()
        with system_context(reason="test.pgvector.unsupported_publication"):
            assert not current.filter(pk=passage.pk).exists()


def test_graph_opt_in_defaults_and_vocabulary_validation(db):
    vault = Vault(name="Default")
    assert vault.extraction_model_id is None
    assert vault.graph_entity_kinds == ["concept", "event", "organization", "person", "place"]
    for kinds in ([], ["concept", "concept"], [None], "concept"):
        vault.graph_entity_kinds = kinds
        with pytest.raises(ValidationError):
            vault.clean()


def test_extraction_model_and_kinds_are_writable_through_the_vault_resource(graph_records, monkeypatch):
    records = graph_records
    monkeypatch.setattr(
        "angee.knowledge_graph_pgvector.retrieval.PgvectorRetrievalBackend.require_database",
        lambda: None,
    )
    selector = records.extraction_model.provider.owner
    _grant(records.vault, "editor", selector)
    schema = GraphQLSchemas.from_discovery().build("public")
    document = """mutation ($id: String!, $kinds: JSON!) {
      update_vaults_by_pk(pk_columns: {id: $id}, _set: {
        extraction_model: "MODEL", graph_entity_kinds: $kinds
      }) { id extraction_model graph_entity_kinds }
    }""".replace("MODEL", str(records.extraction_model.sqid))
    variables = {"id": str(records.vault.sqid), "kinds": ["concept"]}
    assert execute_schema(schema, document, variables, user=create_user("graph-selection-outsider")).errors
    data = result_data(execute_schema(schema, document, variables, user=selector))["update_vaults_by_pk"]
    assert data["extraction_model"] == str(records.extraction_model.sqid)
    assert data["graph_entity_kinds"] == ["concept"]


def test_unchanged_model_selection_does_not_require_catalogue_read_again(graph_records, monkeypatch):
    records = graph_records
    monkeypatch.setattr(
        "angee.knowledge_graph_pgvector.retrieval.PgvectorRetrievalBackend.require_database",
        lambda: None,
    )
    with actor_context(records.owner):
        assert not records.extraction_model.with_actor(records.owner).has_access("read")
        records.vault.graph_entity_kinds = list(reversed(records.vault.graph_entity_kinds))
        records.vault.clean()
        records.vault.save(update_fields=["graph_entity_kinds"])
    with system_context(reason="test.graph.sorted_kinds"):
        records.vault.refresh_from_db()
    assert records.vault.graph_entity_kinds == sorted(records.vault.graph_entity_kinds)
