"""Adopt retained Page/Vault evidence into typed native generic identities.

Copy into the host's retained knowledge_graph_pgvector migrations and replace
the placeholder with its explicit dependency leaf. Run makemigrations after
adoption for the source opt-in fields and current deployment fingerprints.
Old evidence remains attached to its passage IDs. Since old rows did not record
deployment identity, the reconciler must confirm new provider output before it
can expose their embeddings and extracted relationships.

The upgrade is intentionally irreversible. The previous schema has mandatory
Page/Vault references and cannot represent Message/Party evidence; Django's
irreversible-operation preflight refuses to apply any reverse DDL. Restore a
pre-upgrade database backup if the host must run the previous release.
"""

import unicodedata
from itertools import batched

import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models import F
from django_compose.operations import IntendedRemoveField


def adopt_generic_sources(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Backfill without importing runtime models or using the default alias."""

    alias = schema_editor.connection.alias
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    page_type, _ = content_types.get_or_create(app_label="knowledge", model="page")
    vault_type, _ = content_types.get_or_create(app_label="knowledge", model="vault")
    passages = apps.get_model("knowledge_graph_pgvector", "Passage")._base_manager.using(alias)
    entities = apps.get_model("knowledge_graph_pgvector", "Entity")._base_manager.using(alias)
    mentions = apps.get_model("knowledge_graph_pgvector", "EntityMention")._base_manager.using(alias)
    passages.order_by().update(
        source_content_type_id=page_type.pk,
        source_id=F("page_id"),
        namespace_content_type_id=vault_type.pk,
        namespace_id=F("source_vault_id"),
    )
    entities.order_by().update(namespace_content_type_id=vault_type.pk, namespace_id=F("vault_id"))
    for batch in batched(mentions.order_by("pk").iterator(chunk_size=500), 500):
        for row in batch:
            row.name_key = " ".join(unicodedata.normalize("NFKC", row.name).casefold().split())
        mentions.bulk_update(batch, ("name_key",))
    if schema_editor.connection.vendor == "postgresql":
        # Flush deferred foreign-key triggers before the same atomic migration
        # tightens constraints on these populated rows.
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
        migrations.AddField("entity", "namespace_content_type", content_type_field(null=True)),
        migrations.AddField("entity", "namespace_id", models.PositiveBigIntegerField(null=True)),
        migrations.AddField("entitymention", "name_key", models.TextField(null=True, editable=False)),
        migrations.RunPython(adopt_generic_sources, reverse_code=None),
        migrations.AlterField("passage", "source_content_type", content_type_field()),
        migrations.AlterField("passage", "source_id", models.PositiveBigIntegerField()),
        migrations.AlterField("passage", "namespace_content_type", content_type_field()),
        migrations.AlterField("passage", "namespace_id", models.PositiveBigIntegerField()),
        migrations.AlterField("entity", "namespace_content_type", content_type_field()),
        migrations.AlterField("entity", "namespace_id", models.PositiveBigIntegerField()),
        migrations.AlterField("entitymention", "name_key", models.TextField(db_index=True, editable=False)),
        migrations.RemoveConstraint("passage", "pgv_passage_page_ordinal"),
        migrations.RemoveConstraint("entity", "pgv_entity_vault_key_kind"),
        migrations.AddConstraint(
            "passage",
            models.UniqueConstraint(
                fields=("source_content_type", "source_id", "ordinal"),
                name="pgv_passage_source_ordinal",
            ),
        ),
        migrations.AddConstraint(
            "entity",
            models.UniqueConstraint(
                fields=("namespace_content_type", "namespace_id", "key", "kind"),
                name="pgv_entity_namespace_key",
            ),
        ),
        migrations.AlterModelOptions("passage", {"ordering": ("source_content_type_id", "source_id", "ordinal")}),
        IntendedRemoveField("passage", "page"),
        IntendedRemoveField("passage", "source_vault_id"),
        IntendedRemoveField("entity", "vault"),
    ]
