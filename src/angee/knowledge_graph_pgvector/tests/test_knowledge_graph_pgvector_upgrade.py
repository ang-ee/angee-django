"""The staged generic-source upgrade preserves populated evidence and its IDs."""

import pytest
from django.apps import apps
from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.knowledge_graph_pgvector.compose_migrations.knowledge_graph_pgvector import generic_sources as template
from angee.knowledge_graph_pgvector.sources import SourceKey

LABEL = "knowledge_graph_pgvector"
Passage = apps.get_model(LABEL, "Passage")
Embedding = apps.get_model(LABEL, "PassageEmbedding")
Entity = apps.get_model(LABEL, "Entity")
Mention = apps.get_model(LABEL, "EntityMention")
Edge = apps.get_model(LABEL, "EntityEdge")


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Retained pgvector host history requires PostgreSQL")
def test_populated_page_vault_migration_preserves_dependent_evidence(passage_records):
    records = passage_records
    with system_context(reason="test.pgvector.retained_history"):
        row = records.passages[0]
        namespace = SourceKey("knowledge.vault", records.vault.pk)
        subject = Entity.objects.resolve_in(namespace, "Alpha", "concept", candidate_id=None)
        target = Entity.objects.resolve_in(namespace, "Beta", "concept", candidate_id=None)
        embedding = Embedding.objects.create(passage=row, model=records.model, embedding=[1, 0])
        mention = Mention.objects.create(passage=row, entity=subject, name=" ＡLPHA\tName ")
        edge = Edge.objects.create(passage=row, subject=subject, object=target, predicate="relates_to")

        installed = ProjectState.from_apps(apps)
        legacy = migrations.Migration("previous_release", LABEL)
        legacy.operations = [
            migrations.AddField(
                "passage", "page", models.ForeignKey("knowledge.Page", on_delete=models.CASCADE, null=True)
            ),
            migrations.AddField("passage", "source_vault_id", models.BigIntegerField(null=True)),
            migrations.AddField(
                "entity", "vault", models.ForeignKey("knowledge.Vault", on_delete=models.CASCADE, null=True)
            ),
            migrations.RemoveConstraint("passage", "pgv_passage_source_ordinal"),
            migrations.RemoveConstraint("entity", "pgv_entity_namespace_key"),
            migrations.AlterModelOptions("passage", {"ordering": ("page_id", "ordinal")}),
            migrations.RemoveField("passage", "source_content_type"),
            migrations.RemoveField("passage", "source_id"),
            migrations.RemoveField("passage", "namespace_content_type"),
            migrations.RemoveField("passage", "namespace_id"),
            migrations.RemoveField("entity", "namespace_content_type"),
            migrations.RemoveField("entity", "namespace_id"),
            migrations.RemoveField("entitymention", "name_key"),
            migrations.AddConstraint(
                "passage",
                models.UniqueConstraint(
                    fields=("page", "ordinal"),
                    name="pgv_passage_page_ordinal",
                ),
            ),
            migrations.AddConstraint(
                "entity",
                models.UniqueConstraint(
                    fields=("vault", "key", "kind"),
                    name="pgv_entity_vault_key_kind",
                ),
            ),
        ]
        with connection.schema_editor() as editor:
            before = legacy.apply(installed, editor)
        old_passages = before.apps.get_model(LABEL, "Passage")._base_manager
        old_entities = before.apps.get_model(LABEL, "Entity")._base_manager
        old_passages.filter(pk__in=[passage.pk for passage in records.passages]).update(
            page_id=records.page.pk,
            source_vault_id=records.vault.pk,
        )
        old_entities.filter(pk__in=(subject.pk, target.pk)).update(vault_id=records.vault.pk)

        with connection.schema_editor() as editor:
            after = template.Migration("generic_sources", LABEL).apply(before, editor)

        assert {"page", "source_vault_id"}.isdisjoint(after.models[LABEL, "passage"].fields)
        assert "vault" not in after.models[LABEL, "entity"].fields
        migrated = Passage.objects.get(pk=row.pk)
        assert migrated.source_key == SourceKey("knowledge.markdownpage", records.page.pk)
        assert migrated.namespace_key == namespace
        assert Embedding.objects.get(pk=embedding.pk).passage_id == row.pk
        assert Mention.objects.get(pk=mention.pk).passage_id == row.pk
        assert Mention.objects.get(pk=mention.pk).name_key == "alpha name"
        assert Edge.objects.get(pk=edge.pk).subject_id == subject.pk
        assert Edge.objects.get(pk=edge.pk).object_id == target.pk
