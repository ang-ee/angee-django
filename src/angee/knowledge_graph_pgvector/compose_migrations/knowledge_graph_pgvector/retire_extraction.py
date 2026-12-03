"""Retire archived extraction evidence while retaining passages and embeddings.

After archiving the pre-upgrade database, copy this and the companion knowledge,
messaging and parties templates into the host's respective migration histories.
Pin the dependencies below to the host's retained pre-upgrade leaves. Point the
companion templates' pgvector dependency at this migration's copied name.
This upgrade destroys derived data and cannot be reversed. Restore the archived
pre-upgrade database to return to the previous release.
"""

from itertools import batched

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django_compose.operations import IntendedDeleteModel, IntendedRemoveField


def retain_embedding_failure_identity(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Remove the retired inputs from live retries and retained provenance snapshots."""

    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    retired_inputs = ("extraction_model", "extraction_deployment", "kinds")
    alias = schema_editor.connection.alias
    for label, name in (
        ("knowledge", "Page"),
        ("knowledge", "HistoricalPage"),
        ("knowledge", "HistoricalMarkdownPage"),
        ("messaging", "Message"),
        ("parties", "Party"),
        ("parties", "HistoricalParty"),
        ("parties", "HistoricalOrganization"),
        ("parties", "HistoricalPerson"),
    ):
        sources = apps.get_model(label, name)._base_manager.using(alias).order_by()
        failures = sources.filter(index_failure__has_any_keys=retired_inputs).only("index_failure").order_by("pk")
        for batch in batched(failures.iterator(chunk_size=500), 500):
            updates = []
            for row in batch:
                if isinstance(row.index_failure, dict):
                    for key in retired_inputs:
                        row.index_failure.pop(key, None)
                    updates.append(row)
            sources.bulk_update(updates, ("index_failure",))


class Migration(migrations.Migration):
    dependencies = [
        ("knowledge_graph_pgvector", "0000_knowledge_graph_pgvector_leaf"),
        ("knowledge", "0000_knowledge_leaf"),
        ("messaging", "0000_messaging_leaf"),
        ("parties", "0000_parties_leaf"),
    ]
    operations = [
        migrations.RunPython(retain_embedding_failure_identity),
        IntendedDeleteModel("EntityEdge"),
        IntendedDeleteModel("EntityMention"),
        IntendedDeleteModel("Entity"),
        IntendedRemoveField("passage", "index_failure"),
        IntendedRemoveField("passage", "index_attempts"),
        IntendedRemoveField("passage", "index_retry_at"),
        IntendedRemoveField("passage", "index_error"),
        IntendedRemoveField("passage", "extraction_model_id"),
        IntendedRemoveField("passage", "extraction_deployment"),
        IntendedRemoveField("passage", "entity_kinds"),
        IntendedRemoveField("passage", "graph_model"),
        IntendedRemoveField("passage", "graph_kinds"),
        IntendedRemoveField("passage", "graph_deployment"),
        IntendedRemoveField("passage", "graph_input_revision"),
    ]
