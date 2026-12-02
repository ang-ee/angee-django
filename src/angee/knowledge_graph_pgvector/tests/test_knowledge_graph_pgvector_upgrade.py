"""The staged generic-source upgrade preserves populated evidence and its IDs."""

import pytest
from django.apps import apps
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from rebac import system_context

from angee.base.testing.migrations import INITIAL, project_history
from angee.knowledge_graph_pgvector.compose_migrations.knowledge_graph_pgvector import generic_sources as template
from angee.knowledge_graph_pgvector.sources import SourceKey

LABEL = "knowledge_graph_pgvector"
COPY = "0002_generic_sources"
PINS = {
    "0000_knowledge_graph_pgvector_leaf": INITIAL,
    "0002_remove_content_type_name": INITIAL,
}
Passage = apps.get_model(LABEL, "Passage")
Embedding = apps.get_model(LABEL, "PassageEmbedding")


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Retained pgvector host history requires PostgreSQL")
@pytest.mark.parametrize("declared", [True, False])
def test_populated_page_vault_history_adopts_evidence_only_with_declared_drops(passage_records, tmp_path, declared):
    records = passage_records
    with system_context(reason="test.pgvector.retained_history"):
        row = records.passages[0]
        namespace = SourceKey("knowledge.vault", records.vault.pk)
        embedding = Embedding.objects.create(passage=row, model=records.model, embedding=[1, 0])

        installed = ProjectState.from_apps(apps)
        legacy = migrations.Migration("previous_release", LABEL)
        legacy.operations = [
            migrations.AddField(
                "passage", "page", models.ForeignKey("knowledge.Page", on_delete=models.CASCADE, null=True)
            ),
            migrations.AddField("passage", "source_vault_id", models.BigIntegerField(null=True)),
            migrations.RemoveConstraint("passage", "pgv_passage_source_ordinal"),
            migrations.AlterModelOptions("passage", {"ordering": ("page_id", "ordinal")}),
            migrations.RemoveField("passage", "source_content_type"),
            migrations.RemoveField("passage", "source_id"),
            migrations.RemoveField("passage", "namespace_content_type"),
            migrations.RemoveField("passage", "namespace_id"),
            migrations.AddConstraint(
                "passage",
                models.UniqueConstraint(
                    fields=("page", "ordinal"),
                    name="pgv_passage_page_ordinal",
                ),
            ),
            # This fixture models pre-generic host history. The retired rows
            # exist only in this migration state and its temporary tables.
            migrations.CreateModel(
                "Entity",
                fields=[
                    ("id", models.BigAutoField(primary_key=True)),
                    ("vault", models.ForeignKey("knowledge.Vault", on_delete=models.CASCADE)),
                    ("key", models.CharField(max_length=200)),
                    ("kind", models.CharField(max_length=64)),
                ],
                options={
                    "constraints": [
                        models.UniqueConstraint(fields=("vault", "key", "kind"), name="pgv_entity_vault_key_kind")
                    ],
                },
            ),
            migrations.CreateModel(
                "EntityMention",
                fields=[
                    ("id", models.BigAutoField(primary_key=True)),
                    ("passage", models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE)),
                    ("entity", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE)),
                    ("name", models.CharField(max_length=200)),
                ],
            ),
            migrations.CreateModel(
                "EntityEdge",
                fields=[
                    ("id", models.BigAutoField(primary_key=True)),
                    ("passage", models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE)),
                    ("subject", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="+")),
                    ("object", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="+")),
                    ("predicate", models.CharField(max_length=128)),
                ],
            ),
        ]
        with connection.schema_editor() as editor:
            before = legacy.apply(installed, editor)
        Entity = before.apps.get_model(LABEL, "Entity")
        Mention = before.apps.get_model(LABEL, "EntityMention")
        Edge = before.apps.get_model(LABEL, "EntityEdge")
        old_passages = before.apps.get_model(LABEL, "Passage")._base_manager
        old_passages.filter(pk__in=[passage.pk for passage in records.passages]).update(
            page_id=records.page.pk,
            source_vault_id=records.vault.pk,
        )
        subject = Entity._base_manager.create(vault_id=records.vault.pk, key="alpha", kind="concept")
        target = Entity._base_manager.create(vault_id=records.vault.pk, key="beta", kind="concept")
        mention = Mention._base_manager.create(passage_id=row.pk, entity=subject, name=" ＡLPHA\tName ")
        edge = Edge._base_manager.create(passage_id=row.pk, subject=subject, object=target, predicate="relates_to")

        try:
            with project_history(tmp_path) as history:
                history.start(before, LABEL, "contenttypes")
                history.copy(LABEL, template, COPY, PINS, declarations=declared)
                if not declared:
                    try:
                        with pytest.raises(CommandError) as refused:
                            history.migrate(LABEL, COPY)
                        assert not history.applied(LABEL, COPY)
                        assert old_passages.filter(pk=row.pk).values_list("page_id", flat=True).get() == records.page.pk
                        message = str(refused.value)
                        assert "holds data" in message and "IntendedRemoveField" in message
                        assert Passage._meta.db_table in message and Entity._meta.db_table in message
                    finally:
                        # Restore the installed schema for the next test without changing
                        # the refusal result left in the isolated project's recorder.
                        with connection.schema_editor() as editor:
                            template.Migration(COPY, LABEL).apply(before.clone(), editor)
                    return

                history.migrate(LABEL, COPY)
                assert history.applied(LABEL, COPY)
                migrated_state = MigrationExecutor(connection).loader.project_state([(LABEL, COPY)])
                executor = MigrationExecutor(connection)
                with CaptureQueriesContext(connection) as queries, pytest.raises(IrreversibleError):
                    executor.migrate([(LABEL, INITIAL)])
                assert not any(query["sql"].lstrip().upper().startswith("ALTER TABLE") for query in queries)
                assert history.applied(LABEL, COPY)
                with connection.cursor() as cursor:
                    columns = {
                        column.name
                        for column in connection.introspection.get_table_description(cursor, Passage._meta.db_table)
                    }
                assert {"page_id", "source_vault_id"}.isdisjoint(columns)

            migrated = Passage.objects.get(pk=row.pk)
            assert migrated.source_key == SourceKey("knowledge.markdownpage", records.page.pk)
            assert migrated.namespace_key == namespace
            assert Embedding.objects.get(pk=embedding.pk).passage_id == row.pk
            migrated_mention = migrated_state.apps.get_model(LABEL, "EntityMention")._base_manager.get(pk=mention.pk)
            assert migrated_mention.passage_id == row.pk
            assert migrated_mention.name_key == "alpha name"
            migrated_edge = migrated_state.apps.get_model(LABEL, "EntityEdge")._base_manager.get(pk=edge.pk)
            assert migrated_edge.subject_id == subject.pk
            assert migrated_edge.object_id == target.pk
        finally:
            with connection.schema_editor() as editor:
                for model in (Edge, Mention, Entity):
                    editor.delete_model(model)
