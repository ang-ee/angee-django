"""Adopt published Page/Vault passages and retire the former graph evidence.

After archiving the pre-upgrade database, copy into the host's retained
knowledge_graph_pgvector migrations and pin its dependency to the host's leaf.
Use the companion Knowledge retirement for the former Vault selection.
The host's next makemigrations authors the remaining schema additions.

Preserve passage and embedding IDs and vectors. The prior schema did not
record embedding deployment identity. Leave that identity unset until the
current indexer can confirm fresh evidence. Page retry records stay intact.

The upgrade is irreversible. Restore the pre-upgrade archive to return to the
previous release.
"""

import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import F
from django_compose.operations import IntendedDeleteModel, IntendedRemoveField


def adopt_page_sources(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Record the original Page and Vault IDs as typed passage references."""

    alias = schema_editor.connection.alias
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    page_type, _ = content_types.get_or_create(app_label="knowledge", model="page")
    vault_type, _ = content_types.get_or_create(app_label="knowledge", model="vault")
    passages = apps.get_model("knowledge_graph_pgvector", "Passage")._base_manager.using(alias)
    passages.order_by().update(
        source_content_type_id=page_type.pk,
        source_id=F("page_id"),
        namespace_content_type_id=vault_type.pk,
        namespace_id=F("source_vault_id"),
    )
    if schema_editor.connection.vendor == "postgresql":
        # Flush deferred foreign-key triggers before tightening the constraints.
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def content_type_field(*, null=False):
    return models.ForeignKey(
        "contenttypes.ContentType",
        on_delete=django.db.models.deletion.PROTECT,
        related_name="+",
        null=null,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("knowledge_graph_pgvector", "0000_knowledge_graph_pgvector_leaf"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]
    operations = [
        migrations.AddField("passage", "source_content_type", content_type_field(null=True)),
        migrations.AddField("passage", "source_id", models.PositiveBigIntegerField(null=True)),
        migrations.AddField("passage", "namespace_content_type", content_type_field(null=True)),
        migrations.AddField("passage", "namespace_id", models.PositiveBigIntegerField(null=True)),
        migrations.RunPython(adopt_page_sources),
        migrations.AlterField("passage", "source_content_type", content_type_field()),
        migrations.AlterField("passage", "source_id", models.PositiveBigIntegerField()),
        migrations.AlterField("passage", "namespace_content_type", content_type_field()),
        migrations.AlterField("passage", "namespace_id", models.PositiveBigIntegerField()),
        migrations.RemoveConstraint("passage", "pgv_passage_page_ordinal"),
        migrations.AddConstraint(
            "passage",
            models.UniqueConstraint(
                fields=("source_content_type", "source_id", "ordinal"),
                name="pgv_passage_source_ordinal",
            ),
        ),
        migrations.AlterModelOptions(
            "passage",
            {
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
                "ordering": ("source_content_type_id", "source_id", "ordinal"),
            },
        ),
        IntendedRemoveField("passage", "page"),
        IntendedRemoveField("passage", "source_vault_id"),
        IntendedDeleteModel("EntityEdge"),
        IntendedDeleteModel("EntityMention"),
        IntendedDeleteModel("Entity"),
        IntendedRemoveField("passage", "index_failure"),
        IntendedRemoveField("passage", "index_attempts"),
        IntendedRemoveField("passage", "index_retry_at"),
        IntendedRemoveField("passage", "index_error"),
        IntendedRemoveField("passage", "graph_model"),
        IntendedRemoveField("passage", "graph_kinds"),
        migrations.AddField("passage", "field", models.CharField(max_length=64, default="body")),
        migrations.AddField("passage", "embedding_model_id", models.BigIntegerField(null=True, editable=False)),
        migrations.AddField(
            "passage", "embedding_deployment", models.CharField(max_length=64, blank=True, default="", editable=False),
        ),
        migrations.AddField(
            "passageembedding", "deployment", models.CharField(max_length=64, blank=True, default="", editable=False),
        ),
    ]
