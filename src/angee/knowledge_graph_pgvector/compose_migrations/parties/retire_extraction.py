"""Retain Party search opt-in in live and historical rows while retiring extraction.

Copy into the host's parties migration history and pin the dependencies to the
retained parties leaf and the host copy of pgvector's retire_extraction.
Restore the pre-upgrade database archive to recover the retired selection.
"""

from django.db import migrations
from django_compose.operations import IntendedRemoveField


class Migration(migrations.Migration):
    dependencies = [
        ("parties", "0000_parties_leaf"),
        ("knowledge_graph_pgvector", "0000_knowledge_graph_pgvector_retire_extraction"),
    ]
    operations = [
        migrations.RunPython(migrations.RunPython.noop),
        *(
            operation
            for model in ("party", "historicalparty", "historicalorganization", "historicalperson")
            for operation in (
                migrations.RenameField(model, "graph_index_enabled", "search_index_enabled"),
                IntendedRemoveField(model, "extraction_model"),
                IntendedRemoveField(model, "graph_entity_kinds"),
            )
        ),
    ]
