"""R1 proposals cutover, schema step: the changes that follow the data step.

Copy this module to ``runtime/proposals/migrations/<next>_r1_cutover_schema.py``
directly after the copied ``r1_cutover``, replacing ``0000_proposals_leaf`` with
it. It runs in its own transaction, after the data step has committed, so the
table changes never meet the data step's pending constraint checks. Retain this
template until pre-R1 hosts have crossed R1.
"""

import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models
from django_compose.operations import IntendedRemoveField


class Migration(migrations.Migration):
    dependencies = [
        ("proposals", "0000_proposals_leaf"),
        migrations.swappable_dependency(settings.ANGEE_CHANGESET_MODEL),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="round",
            name="call",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, related_name="rounds", to="proposals.call"
            ),
        ),
        migrations.AlterField(
            model_name="topic",
            name="call",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, related_name="topics", to="proposals.call"
            ),
        ),
        migrations.AddIndex(
            model_name="topic",
            index=models.Index(fields=["call", "sort_order", "id"], name="proposals_t_call_id_43b205_idx"),
        ),
        migrations.AddConstraint(
            model_name="topic",
            constraint=models.UniqueConstraint(
                models.F("call"), django.db.models.functions.text.Lower("key"), name="uq_proposals_topic_call_key_ci"
            ),
        ),
        migrations.AddConstraint(
            model_name="topic",
            constraint=models.UniqueConstraint(fields=("call", "sort_order"), name="uq_proposals_topic_call_rank"),
        ),
        IntendedRemoveField(
            model_name="historicalround",
            name="clarification_askers",
        ),
        IntendedRemoveField(
            model_name="historicalround",
            name="clarification_queue",
        ),
        IntendedRemoveField(
            model_name="historicalround",
            name="clarifications_shared_until",
        ),
        IntendedRemoveField(
            model_name="round",
            name="clarification_askers",
        ),
        IntendedRemoveField(
            model_name="round",
            name="clarification_queue",
        ),
        IntendedRemoveField(
            model_name="round",
            name="clarifications_shared_until",
        ),
        IntendedRemoveField(
            model_name="topic",
            name="round",
        ),
    ]
