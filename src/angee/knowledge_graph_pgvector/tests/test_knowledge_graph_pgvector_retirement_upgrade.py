"""A populated PostgreSQL host can retire extraction and keep embedding search data."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.db import connection, migrations, models, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.utils import timezone
from rebac import system_context

from angee.base.testing.migrations import INITIAL, project_history
from angee.integrate.testing.records import make_integration
from angee.knowledge_graph_pgvector.compose_migrations.knowledge import retire_extraction as knowledge_upgrade
from angee.knowledge_graph_pgvector.compose_migrations.knowledge_graph_pgvector import (
    retire_extraction as pgvector_upgrade,
)
from angee.knowledge_graph_pgvector.compose_migrations.messaging import retire_extraction as messaging_upgrade
from angee.knowledge_graph_pgvector.compose_migrations.parties import retire_extraction as parties_upgrade
from angee.knowledge_graph_pgvector.options import default_entity_kinds

LABEL = "knowledge_graph_pgvector"
COPY = "0002_retire_extraction"

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")
Organization = apps.get_model("parties", "Organization")
Page = apps.get_model("knowledge", "Page")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Passage = apps.get_model(LABEL, "Passage")
Embedding = apps.get_model(LABEL, "PassageEmbedding")


def _previous_selection(model):
    historical = model.startswith("historical")
    return [
        migrations.AddField(
            model,
            "extraction_model",
            models.ForeignKey(
                "agents.InferenceModel",
                on_delete=models.DO_NOTHING if historical else models.PROTECT,
                db_constraint=not historical,
                related_name="+",
                null=True,
            ),
        ),
        migrations.AddField(model, "graph_entity_kinds", models.JSONField(default=default_entity_kinds)),
    ]


def _previous_history():
    state = ProjectState.from_apps(apps)
    copied_history = {
        "knowledge": [*_previous_selection("vault"), *_previous_selection("historicalvault")],
        "messaging": [
            migrations.RenameField("channel", "search_index_enabled", "graph_index_enabled"),
            *_previous_selection("channel"),
        ],
        "parties": [
            operation
            for model in ("party", "historicalparty", "historicalorganization", "historicalperson")
            for operation in (
                migrations.RenameField(model, "search_index_enabled", "graph_index_enabled"),
                *_previous_selection(model),
            )
        ],
        LABEL: [
            migrations.AddField("passage", "index_failure", models.JSONField(default=dict)),
            migrations.AddField("passage", "index_attempts", models.PositiveIntegerField(default=0)),
            migrations.AddField("passage", "index_retry_at", models.DateTimeField(null=True)),
            migrations.AddField("passage", "index_error", models.TextField(default="")),
            migrations.AddField("passage", "extraction_model_id", models.BigIntegerField(null=True)),
            migrations.AddField("passage", "extraction_deployment", models.CharField(max_length=64, default="")),
            migrations.AddField("passage", "entity_kinds", models.JSONField(default=list)),
            migrations.AddField(
                "passage",
                "graph_model",
                models.ForeignKey("agents.InferenceModel", on_delete=models.SET_NULL, null=True),
            ),
            migrations.AddField("passage", "graph_kinds", models.JSONField(default=list)),
            migrations.AddField("passage", "graph_deployment", models.CharField(max_length=64, default="")),
            migrations.AddField("passage", "graph_input_revision", models.PositiveSmallIntegerField(default=0)),
            migrations.CreateModel(
                "Entity",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("namespace_content_type", models.ForeignKey("contenttypes.ContentType", on_delete=models.PROTECT)),
                    ("namespace_id", models.PositiveBigIntegerField()),
                    ("key", models.CharField(max_length=200)),
                    ("kind", models.CharField(max_length=64)),
                ],
            ),
            migrations.CreateModel(
                "EntityMention",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("passage", models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE)),
                    ("entity", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE)),
                    ("name", models.CharField(max_length=200)),
                    ("name_key", models.TextField()),
                ],
            ),
            migrations.CreateModel(
                "EntityEdge",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("passage", models.ForeignKey(f"{LABEL}.Passage", on_delete=models.CASCADE)),
                    ("subject", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="+")),
                    ("object", models.ForeignKey(f"{LABEL}.Entity", on_delete=models.CASCADE, related_name="+")),
                    ("predicate", models.CharField(max_length=128)),
                ],
            ),
        ],
    }
    for label, operations in copied_history.items():
        legacy = migrations.Migration("previous_release", label)
        legacy.operations = operations
        with connection.schema_editor() as editor:
            state = legacy.apply(state, editor)
    return state


def _seed_extraction(historical, records, passage):
    historical.get_model(LABEL, "Passage")._base_manager.filter(pk=passage.pk).update(
        index_failure={"message": "extraction only"},
        index_attempts=3,
        index_retry_at=timezone.now(),
        index_error="ExtractionError",
        extraction_model_id=records.model.pk,
        extraction_deployment="former-extraction",
        entity_kinds=["concept"],
        graph_model_id=records.model.pk,
        graph_kinds=["concept"],
        graph_deployment="former-extraction",
        graph_input_revision=1,
    )
    Entity = historical.get_model(LABEL, "Entity")
    Mention = historical.get_model(LABEL, "EntityMention")
    Edge = historical.get_model(LABEL, "EntityEdge")
    scope = {
        "namespace_content_type_id": passage.namespace_content_type_id,
        "namespace_id": records.vault.pk,
        "kind": "concept",
    }
    subject = Entity._base_manager.create(key="alpha", **scope)
    target = Entity._base_manager.create(key="beta", **scope)
    Mention._base_manager.create(passage_id=passage.pk, entity_id=subject.pk, name="Alpha", name_key="alpha")
    Edge._base_manager.create(passage_id=passage.pk, subject_id=subject.pk, object_id=target.pk, predicate="relates_to")
    return {model._meta.db_table for model in (Entity, Mention, Edge)}


def _table_columns(table):
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table)}


def _version(row):
    (version,) = type(row).history.bulk_history_create((row,))
    return version


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Populated pgvector history requires PostgreSQL")
def test_retirement_keeps_embedding_ids_selection_and_retry_state(passage_records, tmp_path):
    records = passage_records
    with system_context(reason="test.pgvector.retire_extraction"):
        channels = (
            make_integration("retirement-on", model=Channel, backend_class="manual"),
            make_integration("retirement-off", model=Channel, backend_class="manual"),
        )
        parties = tuple(
            Party.objects.create(display_name=f"Party {label}", notes="Embedding evidence", owner=records.owner)
            for label in ("on", "off")
        )
        organization = Organization.objects.create(display_name="History organization", owner=records.owner)
        person = Person.objects.create(display_name="History person", owner=records.owner)
        message = Message.objects.create(channel=channels[0], external_id="retained", created_by=records.owner)
        page = Page._base_manager.get(pk=records.page.pk)
        historic_vault = _version(records.vault)
        historic_pages = (_version(page), _version(records.markdown))
        historic_parties = tuple(map(_version, (parties[0], organization, person)))
        passage = records.passages[0]
        embedding = Embedding.objects.create(
            passage=passage, model=records.model, deployment=passage.embedding_deployment, embedding=[0.5, 0.25],
        )
        expected_columns = {
            row._meta.db_table: _table_columns(row._meta.db_table)
            for row in (passage, records.vault, channels[0], parties[0], historic_vault, *historic_parties)
        }
        sources = (
            (records.markdown, records.vault),
            *((version, records.vault) for version in historic_pages),
            (message, channels[0]),
            (parties[0], parties[0]),
            *zip(historic_parties, (parties[0], organization, person), strict=True),
        )
        switches = (
            (channels[0], True),
            (channels[1], False),
            (parties[0], True),
            (parties[1], False),
            *zip(historic_parties, (True, False, True), strict=True),
        )
        retry = {
            "index_attempts": 3,
            "index_retry_at": timezone.now() + timedelta(hours=3),
            "index_error": "ServiceUnavailable",
        }

        # PostgreSQL rolls the temporary catalog and recorder back, even if a copied migration fails.
        with transaction.atomic():
            before = _previous_history()
            retired_tables = _seed_extraction(before.apps, records, passage)
            assert retired_tables <= set(connection.introspection.table_names())
            for row, enabled in ((records.vault, None), (historic_vault, None), *switches):
                selection = {"extraction_model_id": records.model.pk, "embedding_model_id": records.model.pk}
                if enabled is not None:
                    selection["graph_index_enabled"] = enabled
                before.apps.get_model(row._meta.label)._base_manager.order_by().filter(pk=row.pk).update(**selection)

            expected_snapshots = {}
            for row, namespace in sources:
                snapshot = {
                    "body_hash": f"body-{row.pk}",
                    "title": row._meta.label,
                    "namespace": [namespace._meta.label_lower, namespace.pk],
                    "embedding_model": records.model.pk,
                    "embedding_deployment": passage.embedding_deployment,
                    "other": {"kinds": ["keep nested values"]},
                }
                expected_snapshots[row._meta.label] = snapshot
                before.apps.get_model(row._meta.label)._base_manager.order_by().filter(pk=row.pk).update(
                    index_failure={
                        **snapshot,
                        "extraction_model": records.model.pk,
                        "extraction_deployment": "former-extraction",
                        "kinds": ["concept"],
                    },
                    **retry,
                )

            with project_history(tmp_path) as history:
                companion_templates = {
                    "knowledge": knowledge_upgrade,
                    "messaging": messaging_upgrade,
                    "parties": parties_upgrade,
                }
                leaves = (LABEL, *companion_templates)
                history.start(before, *leaves, "agents", "contenttypes", "integrate")
                history.copy(LABEL, pgvector_upgrade, COPY, {f"0000_{label}_leaf": INITIAL for label in leaves})
                for label, template in companion_templates.items():
                    history.copy(
                        label,
                        template,
                        COPY,
                        {f"0000_{label}_leaf": INITIAL, "0000_knowledge_graph_pgvector_retire_extraction": COPY},
                    )
                    history.migrate(label, COPY)
                assert all(history.applied(label, COPY) for label in leaves)

                # A partial rollback would recreate empty configuration and claim the old state is usable.
                with pytest.raises(IrreversibleError):
                    MigrationExecutor(connection).migrate([("parties", INITIAL)])

            assert retired_tables.isdisjoint(connection.introspection.table_names())
            assert {table: _table_columns(table) for table in expected_columns} == expected_columns
            current = Passage.objects.get(pk=passage.pk)
            assert current.source_key == passage.source_key
            assert current.namespace_key == passage.namespace_key
            assert current.embedding_model_id == records.model.pk
            assert current.embedding_deployment == passage.embedding_deployment
            vector = Embedding.objects.get(pk=embedding.pk)
            assert (vector.passage_id, vector.model_id, vector.deployment) == (
                passage.pk, records.model.pk, passage.embedding_deployment,
            )
            assert list(vector.embedding) == [0.5, 0.25]
            for row, enabled in switches:
                row.refresh_from_db()
                assert row.search_index_enabled is enabled
                assert row.embedding_model_id == records.model.pk
            historic_vault.refresh_from_db()
            assert historic_vault.embedding_model_id == records.model.pk
            for row, _namespace in sources:
                row.refresh_from_db()
                assert row.index_failure == expected_snapshots[row._meta.label]
                assert {field: getattr(row, field) for field in retry} == retry
            current.delete()
            assert not Embedding.objects.filter(pk=embedding.pk).exists()
            transaction.set_rollback(True)
