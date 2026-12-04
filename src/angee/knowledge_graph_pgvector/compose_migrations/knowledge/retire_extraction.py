"""Retire live and historical Vault extraction selection after the pgvector cutover.

Copy into the host's knowledge migration history and pin the dependencies to the
retained knowledge leaf and the copied pgvector retirement migration for your
retained schema.
Restore the pre-upgrade database archive to recover the retired selection.
"""

from django.db import migrations
from django_compose.operations import IntendedRemoveField


class Migration(migrations.Migration):
    dependencies = [
        ("knowledge", "0000_knowledge_leaf"),
        ("knowledge_graph_pgvector", "0000_knowledge_graph_pgvector_retire_extraction"),
    ]
    operations = [
        migrations.RunPython(migrations.RunPython.noop),
        IntendedRemoveField("vault", "extraction_model"),
        IntendedRemoveField("vault", "graph_entity_kinds"),
        IntendedRemoveField("historicalvault", "extraction_model"),
        IntendedRemoveField("historicalvault", "graph_entity_kinds"),
    ]
