"""R1 projects cutover: activities get their history, and tasks drop retired fields.

For a host upgrading across R1, copy this module to
``runtime/projects/migrations/<next>_r1_cutover.py`` after the projects
``r1_schema`` template and before ``parent_link``; replace each
``0000_<app>_leaf`` placeholder with that host's explicit leaf (``projects``:
the copied ``r1_schema``). Generated from a host composing projects with
proposals, whose clarification fields this retires from tasks; a host without
proposals drops those ``IntendedRemoveField`` operations. Retain this template
until pre-R1 hosts have crossed R1.

It refuses, before changing anything, a task that still holds what R1 retires
from tasks: an activity type, a subject, or a clarification (its round, asker or
passed time). R1 models those as ``Activity`` and proposals ``Note`` rows; an
operator decides how to carry them.
"""

import django.db.models.deletion
import simple_history.models
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django_compose.operations import IntendedRemoveField

import angee.base.fields.state
import angee.base.models.audit


def refuse_retired_task_state(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse tasks whose retired activity, subject or clarification state holds data."""

    tasks = apps.get_model("projects", "Task")._base_manager.using(schema_editor.connection.alias).order_by()
    held = tasks.filter(
        models.Q(activity_type__isnull=False)
        | models.Q(subject_content_type__isnull=False)
        | models.Q(clarification_round__isnull=False)
        | models.Q(clarification_asker__isnull=False)
        | models.Q(clarification_passed_at__isnull=False),
    )
    if count := held.count():
        raise RuntimeError(
            f"projects r1_cutover refused: {count} task(s) hold an activity type, subject or "
            "clarification that R1 retires from tasks"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("projects", "0000_projects_leaf"),
        migrations.swappable_dependency(settings.ANGEE_CHANGESET_MODEL),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(refuse_retired_task_state, migrations.RunPython.noop),
        migrations.CreateModel(
            name="HistoricalActivity",
            fields=[
                ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
                ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
                ("root_object_id", models.PositiveBigIntegerField(editable=False)),
                ("title", models.CharField(max_length=240)),
                ("note", models.TextField(blank=True, default="")),
                ("due_date", models.DateField(blank=True, db_default=None, default=None, editable=False, null=True)),
                (
                    "state",
                    angee.base.fields.state.StateField(
                        choices=[("open", "Open"), ("done", "Done"), ("dropped", "Dropped")],
                        db_default="open",
                        db_index=True,
                        default="open",
                        editable=False,
                        max_length=7,
                    ),
                ),
                ("history_id", models.AutoField(primary_key=True, serialize=False)),
                ("history_date", models.DateTimeField(db_index=True)),
                ("history_change_reason", models.TextField(null=True)),
                (
                    "history_type",
                    models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
                ),
            ],
            options={
                "verbose_name": "historical activity",
                "verbose_name_plural": "historical activitys",
                "ordering": ("-history_date", "-history_id"),
                "get_latest_by": ("history_date", "history_id"),
            },
            bases=(simple_history.models.HistoricalChanges, models.Model),
        ),
        migrations.AlterModelOptions(
            name="activity",
            options={
                "base_manager_name": "_angee_base",
                "default_manager_name": "objects",
                "ordering": ("-state", "due_date", "pk"),
            },
        ),
        migrations.RemoveConstraint(
            model_name="task",
            name="ck_projects_task_subject_pair",
        ),
        migrations.RemoveIndex(
            model_name="task",
            name="projects_ta_subject_640410_idx",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="activity_type",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_asker",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_by_manager",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_default_visibility",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_passed_at",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_passed_audience",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_round",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="clarification_surrendered",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="subject_content_type",
        ),
        IntendedRemoveField(
            model_name="historicaltask",
            name="subject_object_id",
        ),
        migrations.AddField(
            model_name="activity",
            name="note",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="activity",
            name="activity_type",
            field=models.ForeignKey(
                blank=True,
                db_default=None,
                default=None,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="projects.activitytype",
                to_field="key",
            ),
        ),
        migrations.AlterField(
            model_name="activity",
            name="assignee",
            field=models.ForeignKey(
                blank=True,
                db_default=None,
                default=None,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="activity",
            name="root_content_type",
            field=models.ForeignKey(
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AlterField(
            model_name="activity",
            name="root_object_id",
            field=models.PositiveBigIntegerField(editable=False),
        ),
        migrations.AlterField(
            model_name="activity",
            name="title",
            field=models.CharField(max_length=240),
        ),
        migrations.AlterField(
            model_name="milestone",
            name="reached_by",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="task",
            name="project",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=angee.base.models.audit.retained_set_null,
                related_name="tasks",
                to="projects.project",
            ),
        ),
        migrations.AddField(
            model_name="historicalactivity",
            name="activity_type",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_default=None,
                default=None,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="projects.activitytype",
                to_field="key",
            ),
        ),
        migrations.AddField(
            model_name="historicalactivity",
            name="assignee",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_default=None,
                default=None,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="historicalactivity",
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
            model_name="historicalactivity",
            name="history_user",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="historicalactivity",
            name="root_content_type",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        IntendedRemoveField(
            model_name="task",
            name="activity_type",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_asker",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_by_manager",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_default_visibility",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_passed_at",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_passed_audience",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_round",
        ),
        IntendedRemoveField(
            model_name="task",
            name="clarification_surrendered",
        ),
        IntendedRemoveField(
            model_name="task",
            name="subject_content_type",
        ),
        IntendedRemoveField(
            model_name="task",
            name="subject_object_id",
        ),
    ]
