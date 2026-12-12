"""Migration template: pin existing versions' subject type and add empty reference maps.

Copy into the project's runtime/workflows/migrations before automatic field
authoring, replacing the placeholder with its explicit workflows leaf. Retain
through the reference-admission upgrade cutoff: projects preceding this release
need this template; fresh installations need only their initial schema.

The historical workflow owns the only pre-upgrade subject declaration. Copy it
to every retained version, including finished runs' versions. No permission is
invented, and document hashes keep their existing graph-only byte contract.
The reverse removes these newly added fields; the legacy workflow subject and
every graph, hash, run and evidence row remain unchanged.
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

from angee.base.fields.text import ModelLabelField


def pin_subject_models(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Use historical models and the migration's database, without runtime policy bypasses."""
    alias = schema_editor.connection.alias
    workflows = apps.get_model("workflows", "Workflow")._base_manager.using(alias).order_by()
    versions = apps.get_model("workflows", "WorkflowVersion")._base_manager.using(alias).order_by()
    versions.update(subject_model=models.Subquery(
        workflows.filter(pk=models.OuterRef("workflow_id")).values("subject_model")[:1],
    ))


class Migration(migrations.Migration):
    # Replace with the project's explicit leaf before any of these fields exist.
    dependencies = [("workflows", "0000_workflows_leaf")]
    operations = [
        migrations.AddField(
            model_name="workflow", name="reference_admission",
            field=models.JSONField(default=dict, blank=True, editable=False),
        ),
        migrations.AddField(
            model_name="workflowversion", name="reference_admission",
            field=models.JSONField(default=dict, blank=True, editable=False),
        ),
        migrations.AddField(
            model_name="workflowversion", name="subject_model",
            field=ModelLabelField(max_length=200, blank=True, default=""),
        ),
        migrations.RunPython(pin_subject_models, migrations.RunPython.noop),
    ]
