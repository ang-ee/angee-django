"""Exercise the native upgrade from populated published Page/Vault history."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.commands.makemigrations import Command as MakeMigrations
from django.db import connection, migrations, models, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import system_context

from angee.agents.models import InferenceModelUse
from angee.base.fields.text import DiagnosticTextField
from angee.base.testing.migrations import INITIAL, project_history
from angee.integrate.testing.records import make_integration
from angee.knowledge_graph_pgvector.compose_migrations.knowledge import retire_extraction as vault_upgrade
from angee.knowledge_graph_pgvector.compose_migrations.knowledge_graph_pgvector import retire_page_graph
from angee.knowledge_graph_pgvector.options import default_entity_kinds
from angee.knowledge_graph_pgvector.sources import SourceKey

LABEL = "knowledge_graph_pgvector"
COPY = "0002_retire_page_graph"
PINS = {"0000_knowledge_graph_pgvector_leaf": INITIAL, "0002_remove_content_type_name": INITIAL}
InferenceModel = apps.get_model("agents", "InferenceModel")
Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")
Party = apps.get_model("parties", "Party")
Page = apps.get_model("knowledge", "Page")
Passage = apps.get_model(LABEL, "Passage")
Embedding = apps.get_model(LABEL, "PassageEmbedding")


def _previous_graph_models(legacy_base):
    """Published graph tables, including their evidence and identity constraints."""

    return [
        migrations.CreateModel(
            "Entity",
            [
                *legacy_base,
                (
                    "vault",
                    models.ForeignKey("knowledge.Vault", on_delete=models.CASCADE, related_name="graph_entities"),
                ),
                ("key", models.CharField(max_length=200)),
                ("kind", models.CharField(max_length=64)),
            ],
            {
                "verbose_name_plural": "entities",
                "ordering": ("key", "kind", "pk"),
                "constraints": [
                    models.UniqueConstraint(fields=("vault", "key", "kind"), name="pgv_entity_vault_key_kind")
                ],
                "indexes": [GinIndex(fields=("key",), opclasses=("gin_trgm_ops",), name="pgv_entity_key_trgm")],
            },
        ),
        migrations.CreateModel(
            "EntityMention",
            [
                *legacy_base,
                (
                    "passage",
                    models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE, related_name="entity_mentions"),
                ),
                ("entity", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="mentions")),
                ("name", models.CharField(max_length=200)),
                ("description", models.TextField(blank=True)),
            ],
            {"constraints": [models.UniqueConstraint(fields=("passage", "entity"), name="pgv_mention_passage_entity")]},
        ),
        migrations.CreateModel(
            "EntityEdge",
            [
                *legacy_base,
                (
                    "passage",
                    models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE, related_name="entity_edges"),
                ),
                (
                    "subject",
                    models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="outgoing_edges"),
                ),
                (
                    "object",
                    models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="incoming_edges"),
                ),
                ("predicate", models.CharField(max_length=128)),
                ("description", models.TextField(blank=True)),
                ("weight", models.FloatField(default=1)),
            ],
            {
                "constraints": [
                    models.UniqueConstraint(
                        fields=("passage", "subject", "predicate", "object"),
                        name="pgv_edge_evidence",
                    ),
                    models.CheckConstraint(condition=models.Q(weight__gt=0, weight__lte=1), name="pgv_edge_weight"),
                    models.CheckConstraint(
                        condition=~models.Q(subject=models.F("object")), name="pgv_edge_distinct_ends"
                    ),
                ],
            },
        ),
    ]


def _published_history(installed):
    """Recreate the pgvector-contributed schema at published main a3300a11."""

    retry_fields = ("index_failure", "index_attempts", "index_retry_at", "index_error")
    selection_fields = ("search_index_enabled", "embedding_model")
    base_fields = installed.models[LABEL, "passage"].fields
    legacy_base = [(name, base_fields[name]) for name in ("id", "created_at", "updated_at")]

    def old_vault_extraction(model_name):
        live = model_name == "vault"
        return [
            migrations.AddField(
                model_name,
                "extraction_model",
                models.ForeignKey(
                    "agents.InferenceModel",
                    on_delete=models.PROTECT if live else models.DO_NOTHING,
                    related_name="graph_vaults" if live else "+",
                    null=True,
                    blank=True,
                    db_constraint=live,
                    limit_choices_to={"model_use": InferenceModelUse.CHAT},
                ),
            ),
            migrations.AddField(model_name, "graph_entity_kinds", models.JSONField(default=default_entity_kinds)),
        ]

    histories = {
        "knowledge": [
            *old_vault_extraction("vault"),
            *old_vault_extraction("historicalvault"),
            migrations.AlterField(
                "vault",
                "embedding_model",
                models.ForeignKey(
                    "agents.InferenceModel",
                    on_delete=models.PROTECT,
                    related_name="embedding_vaults",
                    null=True,
                    blank=True,
                    limit_choices_to={"model_use": InferenceModelUse.EMBEDDING},
                ),
            ),
            migrations.DeleteModel("MarkdownImportEntry"),
            migrations.DeleteModel("MarkdownImportSource"),
        ],
        "messaging": [
            *(migrations.RemoveField("channel", field) for field in selection_fields),
            *(migrations.RemoveField("message", field) for field in retry_fields),
        ],
        "parties": [
            migrations.RemoveField(model, field)
            for model in ("party", "historicalparty", "historicalorganization", "historicalperson")
            for field in (*selection_fields, *retry_fields)
        ],
        LABEL: [
            migrations.RemoveConstraint("passage", "pgv_passage_source_ordinal"),
            migrations.AlterModelOptions(
                "passage",
                {
                    "base_manager_name": "_angee_base",
                    "default_manager_name": "objects",
                    "ordering": ("page_id", "ordinal"),
                },
            ),
            *(
                migrations.RemoveField("passage", field)
                for field in (
                    "source_content_type",
                    "source_id",
                    "namespace_content_type",
                    "namespace_id",
                    "field",
                    "embedding_model_id",
                    "embedding_deployment",
                )
            ),
            migrations.RemoveField("passageembedding", "deployment"),
            migrations.AddField(
                "passage",
                "page",
                models.ForeignKey("knowledge.Page", on_delete=models.CASCADE, related_name="passages"),
            ),
            migrations.AddField("passage", "source_vault_id", models.BigIntegerField()),
            migrations.AddField(
                "passage",
                "graph_model",
                models.ForeignKey(
                    "agents.InferenceModel",
                    null=True,
                    blank=True,
                    editable=False,
                    on_delete=models.SET_NULL,
                    related_name="extracted_passages",
                ),
            ),
            migrations.AddField("passage", "graph_kinds", models.JSONField(default=list, blank=True, editable=False)),
            migrations.AddField("passage", "index_failure", models.JSONField(default=dict, blank=True, editable=False)),
            migrations.AddField("passage", "index_attempts", models.PositiveIntegerField(default=0, editable=False)),
            migrations.AddField(
                "passage",
                "index_retry_at",
                models.DateTimeField(null=True, blank=True, editable=False),
            ),
            migrations.AddField("passage", "index_error", DiagnosticTextField(blank=True, default="")),
            migrations.AddConstraint(
                "passage",
                models.UniqueConstraint(fields=("page", "ordinal"), name="pgv_passage_page_ordinal"),
            ),
            *_previous_graph_models(legacy_base),
        ],
    }
    state = installed
    for label, operations in histories.items():
        prior = migrations.Migration("published_main", label)
        prior.operations = operations
        with connection.schema_editor() as editor:
            state = prior.apply(state, editor)
    return state


def _seed_published_evidence(previous, records, row, extraction):
    """Write published rows through historical models, including retired graph data."""

    old_passage = previous.get_model(LABEL, "Passage")._base_manager
    passage = old_passage.create(
        page_id=records.page.pk,
        source_vault_id=records.vault.pk,
        ordinal=row.ordinal,
        heading_path=row.heading_path,
        start=row.start,
        end=row.end,
        text_hash=row.text_hash,
        source_body_hash=row.source_body_hash,
        source_title=row.source_title,
        graph_model_id=extraction.pk,
        graph_kinds=["concept"],
        index_failure={
            "text_hash": row.text_hash,
            "model": extraction.pk,
            "kinds": ["concept"],
            "vault": records.vault.pk,
        },
        index_attempts=2,
        index_error="ExtractionError",
    )
    old_passage.filter(pk=passage.pk).order_by().update(
        search=SearchVector(models.Value("retained evidence"), config="simple")
    )
    passage.refresh_from_db()
    embedding = previous.get_model(LABEL, "PassageEmbedding")._base_manager.create(
        passage_id=passage.pk,
        model_id=records.model.pk,
        embedding=[0.5, 0.25],
    )
    entity = previous.get_model(LABEL, "Entity")
    mention = previous.get_model(LABEL, "EntityMention")
    edge = previous.get_model(LABEL, "EntityEdge")
    scope = {"vault_id": records.vault.pk, "kind": "concept"}
    subject = entity._base_manager.create(key="alpha", **scope)
    target = entity._base_manager.create(key="beta", **scope)
    mention._base_manager.create(passage_id=passage.pk, entity_id=subject.pk, name="Alpha", description="Mention")
    edge._base_manager.create(
        passage_id=passage.pk,
        subject_id=subject.pk,
        object_id=target.pk,
        predicate="relates_to",
        description="Edge",
    )
    return passage, embedding, {model._meta.db_table for model in (entity, mention, edge)}


def _version(row):
    (version,) = type(row).history.bulk_history_create((row,))
    return version


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Retained pgvector host history requires PostgreSQL")
@pytest.mark.parametrize("declared", [True, False], ids=["upgrade", "guard"])
def test_published_page_vault_history_preserves_passages_and_vectors(passage_records, tmp_path, declared):
    records = passage_records
    with system_context(reason="fixtures.load"):
        extraction = InferenceModel.objects.create(
            provider=records.model.provider,
            name="extraction-test",
            model_use=InferenceModelUse.CHAT,
        )
    with system_context(reason="test.pgvector.published_history"):
        channel = make_integration("upgraded", model=Channel, backend_class="manual")
        message = Message.objects.create(channel=channel, external_id="retained", created_by=records.owner)
        party = Party.objects.create(display_name="Retained party", notes="Evidence", owner=records.owner)
        page = Page._base_manager.get(pk=records.page.pk)
        historic_pages = (_version(page), _version(records.markdown))
        historic_vault = _version(records.vault)
        historic_party = _version(party)
        snapshot = {
            "body_hash": records.markdown.body_hash,
            "title": page.title,
            "vault": page.vault_id,
            "model": records.model.pk,
        }
        retry = {
            "index_failure": snapshot,
            "index_attempts": 3,
            "index_retry_at": timezone.now() + timedelta(hours=3),
            "index_error": "ServiceUnavailable",
        }

        assert Passage.objects.current_readable().filter(pk=records.passages[0].pk).exists()
        # Commit the removal of current evidence before recreating the published tables.
        Passage.objects.filter(pk__in=[row.pk for row in records.passages]).delete()
        # PostgreSQL restores both test tables and their original migration recorder.
        with transaction.atomic():
            installed = ProjectState.from_apps(apps)
            before = _published_history(installed)
            old, vector, graph_tables = _seed_published_evidence(before.apps, records, records.passages[0], extraction)
            for row in (page, *historic_pages):
                before.apps.get_model(row._meta.label)._base_manager.filter(pk=row.pk).order_by().update(**retry)
            for row in (records.vault, historic_vault):
                before.apps.get_model(row._meta.label)._base_manager.filter(pk=row.pk).order_by().update(
                    extraction_model_id=extraction.pk,
                    graph_entity_kinds=["concept"],
                )
            assert graph_tables <= set(connection.introspection.table_names())
            # The published writes would have committed before the upgrade starts.
            # Check their foreign keys without committing the test's temporary schema.
            connection.check_constraints()

            try:
                with project_history(tmp_path) as history:
                    history.start(before, *sorted({label for label, _ in before.models}))
                    history.copy(LABEL, retire_page_graph, COPY, PINS, declarations=declared)
                    if not declared:
                        with pytest.raises(CommandError) as refused:
                            history.migrate(LABEL, COPY)
                        assert not history.applied(LABEL, COPY)
                        assert old.__class__._base_manager.get(pk=old.pk).page_id == page.pk
                        assert graph_tables <= set(connection.introspection.table_names())
                        assert "holds data" in str(refused.value)
                        assert "IntendedRemoveField" in str(refused.value)
                        return

                    history.copy(
                        "knowledge",
                        vault_upgrade,
                        COPY,
                        {"0000_knowledge_leaf": INITIAL, "0000_knowledge_graph_pgvector_retire_extraction": COPY},
                    )
                    # Host-owned additions and the surviving Vault relation metadata are
                    # generated from the two copied migrations before applying the plan.
                    call_command(MakeMigrations(), interactive=False, verbosity=0)
                    executor = MigrationExecutor(connection)
                    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
                    generated = [migration for migration, _ in plan if migration.name != COPY]
                    assert {migration.app_label for migration in generated} == {"knowledge", "messaging", "parties"}
                    assert all(
                        isinstance(operation, (migrations.AddField, migrations.AlterField, migrations.CreateModel))
                        or (
                            isinstance(operation, migrations.AddConstraint)
                            and migration.app_label == "knowledge"
                            and operation.model_name in {"markdownimportsource", "markdownimportentry"}
                        )
                        for migration in generated
                        for operation in migration.operations
                    )

                    for migration, backwards in plan:
                        assert not backwards
                        history.migrate(migration.app_label, migration.name)
                    assert history.applied("knowledge", COPY)
                    call_command(MakeMigrations(), check_changes=True, dry_run=True, interactive=False, verbosity=0)

                    # Check the published cutover's reverse preflight against its complete
                    # starting state. The fixture's applied initial files stand in for
                    # already-materialized app histories with cross-app dependencies.
                    with CaptureQueriesContext(connection) as queries, pytest.raises(IrreversibleError):
                        executor.unapply_migration(before.clone(), executor.loader.get_migration(LABEL, COPY))
                    assert not any(
                        query["sql"].lstrip().upper().startswith(("ALTER TABLE", "CREATE TABLE", "DROP TABLE"))
                        for query in queries
                    )
                    assert history.applied(LABEL, COPY)

                assert graph_tables.isdisjoint(connection.introspection.table_names())
                current = Passage.objects.get(pk=old.pk)
                assert current.source_key == SourceKey("knowledge.markdownpage", page.pk)
                assert current.namespace_key == SourceKey("knowledge.vault", records.vault.pk)
                assert current.field == "body"
                assert (current.source_body_hash, current.text_hash, current.start, current.end, current.search) == (
                    old.source_body_hash,
                    old.text_hash,
                    old.start,
                    old.end,
                    old.search,
                )
                assert (current.embedding_model_id, current.embedding_deployment) == (None, "")
                retained = Embedding.objects.get(pk=vector.pk)
                assert (retained.passage_id, retained.model_id, retained.deployment) == (old.pk, records.model.pk, "")
                assert list(retained.embedding) == [0.5, 0.25]
                assert not Passage.objects.current_readable().filter(pk=old.pk).exists()

                for row in (records.vault, historic_vault):
                    row.refresh_from_db()
                    assert row.embedding_model_id == records.model.pk
                for row in (page, *historic_pages):
                    row.refresh_from_db()
                    assert {name: getattr(row, name) for name in retry} == retry
                for row in (channel, party, historic_party):
                    row.refresh_from_db()
                    assert row.search_index_enabled is False
                    assert row.embedding_model_id is None
                message.refresh_from_db()
                assert message.index_failure == {}
            finally:
                transaction.set_rollback(True)
