"""Retain Channel search opt-in while retiring its extraction selection.

Copy into the host's messaging migration history and pin the dependencies to the
retained messaging leaf and the host copy of pgvector's retire_extraction.
Restore the pre-upgrade database archive to recover the retired selection.
"""

from django.db import migrations
from django_compose.operations import IntendedRemoveField


class Migration(migrations.Migration):
    dependencies = [
        ("messaging", "0000_messaging_leaf"),
        ("knowledge_graph_pgvector", "0000_knowledge_graph_pgvector_retire_extraction"),
    ]
    operations = [
        migrations.RunPython(migrations.RunPython.noop),
        migrations.RenameField("channel", "graph_index_enabled", "search_index_enabled"),
        IntendedRemoveField("channel", "extraction_model"),
        IntendedRemoveField("channel", "graph_entity_kinds"),
    ]
