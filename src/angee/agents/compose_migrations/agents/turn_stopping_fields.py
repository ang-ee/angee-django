"""M1. Copy into the project's agents history and pin the dependency to its applied turn-fence leaf.

The new timestamps are nullable. The status choice changes migration state only.
"""

from django.db import migrations, models

import angee.base.fields.state


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_agents_turn_fence_leaf")]
    operations = [
        migrations.AddField(
            model_name="agentturn",
            name="deadline_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="agentturn",
            name="dispatch_expires",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="agentturn",
            name="dispatched_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="agentturn",
            name="started_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="agentturn",
            name="status",
            field=angee.base.fields.state.StateField(
                choices=[
                    ("pending", "Pending"),
                    ("running", "Running"),
                    ("stopping", "Stopping"),
                    ("awaiting_approval", "Awaiting approval"),
                    ("completed", "Completed"),
                    ("failed", "Failed"),
                    ("canceled", "Canceled"),
                ],
                db_index=True,
                default="pending",
                max_length=17,
            ),
        ),
    ]
