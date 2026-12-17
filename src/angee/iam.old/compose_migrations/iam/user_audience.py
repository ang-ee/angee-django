"""Frozen R1 classification, inserted by IAM's native makemigrations extension.

The template remains importable for retained host migrations. Automatic authoring
inserts the same RunPython after AddField or CreateModel, before provisioning can
start. On a fresh host it records initialization on the empty account table;
factories classify accounts subsequently created there.
Reversing AddField removes the fact, so the reverse data operation is empty.
"""

from itertools import batched

from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def classify_existing_accounts(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Give all pre-release accounts member tier, using historical models and the migration's database."""

    users = apps.get_model("iam", "User")._base_manager.using(schema_editor.connection.alias).exclude(
        username__in=getattr(settings, "ANGEE_IAM_INITIAL_GUESTS", ()),
    )
    for batch in batched(users.order_by("pk").iterator(chunk_size=500), 500):
        for user in batch:
            user.audience = "member"
        users.bulk_update(batch, ["audience"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("iam", "0000_iam_leaf")]
    operations = [
        migrations.AddField(
            model_name="user", name="audience",
            field=models.CharField(
                max_length=6, choices=[("member", "Member"), ("guest", "Guest")],
                default="guest", db_default="guest", db_index=True,
            ),
        ),
        migrations.RunPython(classify_existing_accounts, migrations.RunPython.noop),
    ]
