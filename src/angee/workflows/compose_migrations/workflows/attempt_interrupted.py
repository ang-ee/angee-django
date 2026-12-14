"""Widen the attempt result on an existing workflows host.

Use the host's makemigrations workflows output or copy this operation with
the project's explicit workflows leaf. Once interrupted attempts exist,
rollback requires restoring the database.
"""

from django.db import migrations

from angee.base.fields.state import StateField


class Migration(migrations.Migration):
    dependencies = [("workflows", "0000_workflows_leaf")]

    operations = [
        migrations.AlterField(
            model_name="stepattempt",
            name="result",
            field=StateField(
                blank=True,
                choices=[
                    ("succeeded", "Succeeded"),
                    ("failed", "Failed"),
                    ("timed_out", "Timed out"),
                    ("superseded", "Superseded"),
                    ("interrupted", "Interrupted"),
                ],
                db_index=False,
                max_length=11,
                null=True,
            ),
        ),
    ]
