from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workflows", "0000_workflows_leaf"),
    ]

    operations = [
        migrations.AddField(
            model_name="workflowrun",
            name="generation",
            field=models.PositiveIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
