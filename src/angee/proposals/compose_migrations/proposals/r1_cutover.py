"""R1 proposals cutover: every round gets its own call, and its topics follow it.

For a host upgrading across R1, copy this module to
``runtime/proposals/migrations/<next>_r1_cutover.py`` after the proposals
``r1_schema`` template, follow it with ``r1_cutover_schema``, then run
makemigrations; replace each ``0000_<app>_leaf`` placeholder with that host's
explicit leaf (``proposals``: the copied ``r1_schema``). Quiesce web and workers
first. Retain this template until pre-R1 hosts have crossed R1. This data step
cannot be reversed: restore the archive.

A round without a call gets one named after it, owned by its facilitator, in its
team, as provisioning creates it today; each topic moves from its round to that
round's call. It refuses, before changing anything, a round still holding retired
clarification state (an asker audience other than hidden, a clarification queue
or a shared-until milestone): R1 has no clarifications, so an operator decides.
"""

import django.db.models.deletion
import django.db.models.functions.text
import simple_history.models
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

import angee.base.models.audit


def cut_over(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse retired clarification state, then give rounds calls and topics their call."""

    alias = schema_editor.connection.alias
    rounds = apps.get_model("proposals", "Round")._base_manager.using(alias).order_by()
    topics = apps.get_model("proposals", "Topic")._base_manager.using(alias).order_by()
    calls = apps.get_model("proposals", "Call")._base_manager.using(alias).order_by()
    held = rounds.exclude(clarification_askers="hidden") | rounds.filter(
        models.Q(clarification_queue__isnull=False) | models.Q(clarifications_shared_until__isnull=False),
    )
    if count := held.distinct().count():
        raise RuntimeError(
            f"proposals r1_cutover refused: {count} round(s) hold clarification state R1 retires "
            "(askers other than hidden, a clarification queue or a shared-until milestone)"
        )
    for round in rounds.filter(call__isnull=True).order_by("pk").iterator():
        call = calls.create(
            name=round.name[:240],
            owner_id=round.facilitator_id,
            team_id=round.team_id,
            created_by_id=round.created_by_id,
            updated_by_id=round.updated_by_id,
        )
        rounds.filter(pk=round.pk).update(call=call)
    for round_id, call_id in rounds.values_list("pk", "call_id"):
        topics.filter(round_id=round_id, call__isnull=True).update(call_id=call_id)


class Migration(migrations.Migration):
    dependencies = [
        ("proposals", "0000_proposals_leaf"),
        ("spaces", "0000_spaces_leaf"),
        migrations.swappable_dependency(settings.ANGEE_CHANGESET_MODEL),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="HistoricalCall",
            fields=[
                ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
                ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("name", models.CharField(max_length=240)),
                ("body", models.TextField(blank=True, default="")),
                ("history_id", models.AutoField(primary_key=True, serialize=False)),
                ("history_date", models.DateTimeField(db_index=True)),
                ("history_change_reason", models.TextField(null=True)),
                (
                    "history_type",
                    models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
                ),
            ],
            options={
                "verbose_name": "historical call",
                "verbose_name_plural": "historical calls",
                "ordering": ("-history_date", "-history_id"),
                "get_latest_by": ("history_date", "history_id"),
            },
            bases=(simple_history.models.HistoricalChanges, models.Model),
        ),
        migrations.CreateModel(
            name="HistoricalNote",
            fields=[
                ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
                ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("body", models.TextField()),
                ("history_id", models.AutoField(primary_key=True, serialize=False)),
                ("history_date", models.DateTimeField(db_index=True)),
                ("history_change_reason", models.TextField(null=True)),
                (
                    "history_type",
                    models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
                ),
            ],
            options={
                "verbose_name": "historical note",
                "verbose_name_plural": "historical notes",
                "ordering": ("-history_date", "-history_id"),
                "get_latest_by": ("history_date", "history_id"),
            },
            bases=(simple_history.models.HistoricalChanges, models.Model),
        ),
        migrations.DeleteModel(
            name="ProposalsRole",
        ),
        migrations.AlterModelOptions(
            name="call",
            options={"base_manager_name": "_angee_base", "default_manager_name": "objects", "ordering": ("name", "pk")},
        ),
        migrations.AlterModelOptions(
            name="topic",
            options={
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
                "ordering": ("call", "sort_order", "sqid"),
            },
        ),
        migrations.RemoveConstraint(
            model_name="topic",
            name="uq_proposals_topic_round_key_ci",
        ),
        migrations.RemoveConstraint(
            model_name="topic",
            name="uq_proposals_topic_round_rank",
        ),
        migrations.RemoveIndex(
            model_name="topic",
            name="proposals_t_round_i_b8c286_idx",
        ),
        migrations.AddField(
            model_name="call",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="call",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="call",
            name="updated_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalround",
            name="call",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="proposals.call",
            ),
        ),
        migrations.AddField(
            model_name="note",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="note",
            name="updated_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="round",
            name="call",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, related_name="rounds", to="proposals.call"
            ),
        ),
        migrations.AddField(
            model_name="topic",
            name="call",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, related_name="topics", to="proposals.call"
            ),
        ),
        migrations.AlterField(
            model_name="call",
            name="body",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="call",
            name="name",
            field=models.CharField(max_length=240),
        ),
        migrations.AlterField(
            model_name="call",
            name="team",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="spaces.group"
            ),
        ),
        migrations.AlterField(
            model_name="note",
            name="body",
            field=models.TextField(),
        ),
        migrations.AlterField(
            model_name="note",
            name="proposal",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="proposals.proposal",
            ),
        ),
        migrations.AlterField(
            model_name="note",
            name="round",
            field=models.ForeignKey(
                editable=False, on_delete=django.db.models.deletion.PROTECT, related_name="notes", to="proposals.round"
            ),
        ),
        migrations.AlterField(
            model_name="note",
            name="topic",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="proposals.topic",
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="changeset",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.ANGEE_CHANGESET_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="history_user",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="team",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="spaces.group",
            ),
        ),
        migrations.AddField(
            model_name="historicalcall",
            name="updated_by",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="changeset",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.ANGEE_CHANGESET_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="history_user",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="proposal",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="proposals.proposal",
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="round",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="proposals.round",
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="topic",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="proposals.topic",
            ),
        ),
        migrations.AddField(
            model_name="historicalnote",
            name="updated_by",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(cut_over),
    ]
