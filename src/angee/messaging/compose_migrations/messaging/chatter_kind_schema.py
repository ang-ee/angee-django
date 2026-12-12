"""Chatter as a thread kind, schema step: the indexes and constraints that follow the data step.

Copy this module to ``runtime/messaging/migrations/<next>_chatter_kind_schema.py``
directly after the copied ``chatter_kind``, replacing ``0000_messaging_chatter_kind``
with it. It runs in its own transaction after the data step has committed, so the
table changes never meet the data step's pending constraint checks. Keep it with
``chatter_kind``.
"""

from django.db import migrations, models

from angee.base.fields.state import StateField


class Migration(migrations.Migration):
    dependencies = [("messaging", "0000_messaging_chatter_kind")]

    operations = [
        migrations.AlterField(
            model_name="thread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
            ),
        ),
        migrations.AlterField(
            model_name="historicalthread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
            ),
        ),
        migrations.AddConstraint(
            model_name="thread",
            constraint=models.UniqueConstraint(
                fields=("parent_content_type", "parent_object_id"),
                condition=models.Q(kind="chatter"),
                name="uq_thread_parent_chatter",
            ),
        ),
        migrations.AddConstraint(
            model_name="thread",
            constraint=models.CheckConstraint(
                condition=~models.Q(kind="chatter")
                | models.Q(
                    parent_content_type__isnull=False,
                    parent_object_id__isnull=False,
                    channel__isnull=True,
                ),
                name="ck_thread_chatter_parent_channel",
            ),
        ),
        migrations.RemoveConstraint(model_name="threadattachment", name="uq_thread_attachment_target_chatter"),
        migrations.AlterField(
            model_name="threadattachment",
            name="role",
            field=StateField(choices=[("source", "Source")], default="source", max_length=7),
        ),
        migrations.AlterField(
            model_name="historicalthreadattachment",
            name="role",
            field=StateField(choices=[("chatter", "Chatter"), ("source", "Source")], default="source", max_length=7),
        ),
        migrations.AddConstraint(
            model_name="threadattachment",
            constraint=models.CheckConstraint(
                condition=models.Q(role="source"),
                name="ck_thread_attachment_source_role",
            ),
        ),
    ]
