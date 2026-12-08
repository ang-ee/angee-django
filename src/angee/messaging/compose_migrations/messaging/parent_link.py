"""Rename the messaging access links without dropping stored columns.

For a host upgrading from the pre-parent field names, copy this module to
``runtime/messaging/migrations/<next>_parent_link.py`` after composition and
before makemigrations/provision. Replace ``0000_messaging_leaf`` with the
host's explicit previous migration. Keep the copied history; then run
``makemigrations --check`` and migrate. Fresh hosts need only their initial
history. Retain this template until pre-parent hosts have crossed this upgrade.

Column-only SQL keeps foreign keys and large tables in place on both databases.
SeparateDatabaseAndState retargets Meta indexes/constraints; RenameIndex uses
PostgreSQL metadata renames (SQLite recreates only the named indexes).
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("messaging", "0000_messaging_leaf"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "parent_id" TO "reply_to_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "reply_to_id" TO "parent_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_message" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_messageedge" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_messageedge" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_messageedge" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_messageedge" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "parent_id" TO "parent_part_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "parent_part_id" TO "parent_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_part" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_reaction" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_reaction" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_reaction" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_reaction" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_recipient" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_recipient" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_recipient" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_recipient" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_thread" '
                        'RENAME COLUMN "home_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_thread" '
                        'RENAME COLUMN "parent_content_type_id" TO "home_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_thread" '
                        'RENAME COLUMN "home_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_thread" '
                        'RENAME COLUMN "parent_object_id" TO "home_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_threadattachment" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_threadattachment" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_threadattachment" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_threadattachment" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_threadfollower" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_threadfollower" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_threadfollower" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_threadfollower" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalreaction" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalreaction" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalreaction" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalreaction" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthread" '
                        'RENAME COLUMN "home_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthread" '
                        'RENAME COLUMN "parent_content_type_id" TO "home_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthread" '
                        'RENAME COLUMN "home_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthread" '
                        'RENAME COLUMN "parent_object_id" TO "home_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthreadattachment" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthreadattachment" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthreadattachment" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthreadattachment" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthreadfollower" '
                        'RENAME COLUMN "root_content_type_id" TO "parent_content_type_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthreadfollower" '
                        'RENAME COLUMN "parent_content_type_id" TO "root_content_type_id"'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "messaging_historicalthreadfollower" '
                        'RENAME COLUMN "root_object_id" TO "parent_object_id"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "messaging_historicalthreadfollower" '
                        'RENAME COLUMN "parent_object_id" TO "root_object_id"'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name="message",
                    name="messaging_m_root_co_4c763c_idx",
                ),
                migrations.RenameField(
                    model_name="message",
                    old_name="parent",
                    new_name="reply_to",
                ),
                migrations.RenameField(
                    model_name="message",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="message",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="message",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_m_root_co_4c763c_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="messageedge",
                    name="messaging_m_root_co_45d8e3_idx",
                ),
                migrations.RenameField(
                    model_name="messageedge",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="messageedge",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="messageedge",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_m_root_co_45d8e3_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="part",
                    name="messaging_p_root_co_a58db0_idx",
                ),
                migrations.RenameField(
                    model_name="part",
                    old_name="parent",
                    new_name="parent_part",
                ),
                migrations.RenameField(
                    model_name="part",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="part",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="part",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_p_root_co_a58db0_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="reaction",
                    name="messaging_r_root_co_bbf737_idx",
                ),
                migrations.RenameField(
                    model_name="reaction",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="reaction",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="reaction",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_r_root_co_bbf737_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="recipient",
                    name="messaging_r_root_co_9b01d7_idx",
                ),
                migrations.RenameField(
                    model_name="recipient",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="recipient",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="recipient",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_r_root_co_9b01d7_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="thread",
                    name="messaging_t_home_co_84c53e_idx",
                ),
                migrations.RenameField(
                    model_name="thread",
                    old_name="home_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="thread",
                    old_name="home_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="thread",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_t_home_co_84c53e_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="threadattachment",
                    name="messaging_t_root_co_20d093_idx",
                ),
                migrations.RenameField(
                    model_name="threadattachment",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="threadattachment",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="threadattachment",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_t_root_co_20d093_idx"
                    ),
                ),
                migrations.RemoveIndex(
                    model_name="threadfollower",
                    name="messaging_t_root_co_d6236c_idx",
                ),
                migrations.RenameField(
                    model_name="threadfollower",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="threadfollower",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.AddIndex(
                    model_name="threadfollower",
                    index=models.Index(
                        fields=["parent_content_type", "parent_object_id"], name="messaging_t_root_co_d6236c_idx"
                    ),
                ),
                migrations.RenameField(
                    model_name="historicalreaction",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalreaction",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.RenameField(
                    model_name="historicalthread",
                    old_name="home_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalthread",
                    old_name="home_object_id",
                    new_name="parent_object_id",
                ),
                migrations.RenameField(
                    model_name="historicalthreadattachment",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalthreadattachment",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
                migrations.RenameField(
                    model_name="historicalthreadfollower",
                    old_name="root_content_type",
                    new_name="parent_content_type",
                ),
                migrations.RenameField(
                    model_name="historicalthreadfollower",
                    old_name="root_object_id",
                    new_name="parent_object_id",
                ),
            ],
        ),
        migrations.RenameIndex(
            model_name="message",
            new_name="messaging_m_parent__4d33b3_idx",
            old_name="messaging_m_root_co_4c763c_idx",
        ),
        migrations.RenameIndex(
            model_name="messageedge",
            new_name="messaging_m_parent__c7360d_idx",
            old_name="messaging_m_root_co_45d8e3_idx",
        ),
        migrations.RenameIndex(
            model_name="part",
            new_name="messaging_p_parent__6f8655_idx",
            old_name="messaging_p_root_co_a58db0_idx",
        ),
        migrations.RenameIndex(
            model_name="reaction",
            new_name="messaging_r_parent__ac815f_idx",
            old_name="messaging_r_root_co_bbf737_idx",
        ),
        migrations.RenameIndex(
            model_name="recipient",
            new_name="messaging_r_parent__f61a92_idx",
            old_name="messaging_r_root_co_9b01d7_idx",
        ),
        migrations.RenameIndex(
            model_name="thread",
            new_name="messaging_t_parent__1f1aad_idx",
            old_name="messaging_t_home_co_84c53e_idx",
        ),
        migrations.RenameIndex(
            model_name="threadattachment",
            new_name="messaging_t_parent__e3baee_idx",
            old_name="messaging_t_root_co_20d093_idx",
        ),
        migrations.RenameIndex(
            model_name="threadfollower",
            new_name="messaging_t_parent__eb56fc_idx",
            old_name="messaging_t_root_co_d6236c_idx",
        ),
    ]
