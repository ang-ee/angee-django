"""Move chatter identity from attachment rows onto their existing threads.

After the host has applied ``parent_link``, copy this module to
``runtime/messaging/migrations/<next>_chatter_kind.py`` before makemigrations or
provision. Replace ``0000_messaging_parent_link_leaf`` with that host's explicit
post-parent-link leaf. Keep the copied migration, run ``makemigrations --check``,
then migrate. Copy ``chatter_kind_schema`` directly after it (its placeholder
names this migration): the constraint and role changes run in their own
transaction after this data step commits. Fresh hosts need only their initial
history.

The upgrade preserves thread/message identity, history, followers and receipts.
A parentless, channel-free thread with exactly one chatter edge adopts that
edge's record as its parent. Only live chatter attachment rows are deleted. Reversal recreates those edges
from chatter threads (new attachment ids), reconnecting record bookkeeping;
source edges retain their ids and data in both directions. Historical chatter
attachments remain evidence, never active links. Invalid legacy bindings abort
the transaction before any rows are removed.
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

from angee.base.fields.state import StateField


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    threads = apps.get_model("messaging", "Thread")._base_manager.using(alias).order_by()
    edges = apps.get_model("messaging", "ThreadAttachment")._base_manager.using(alias).order_by()
    chatter = edges.filter(role="chatter")
    # Chatter created before threads carried their record has no thread parent;
    # its only chatter edge names that record, so adopt it before validating.
    parentless = (
        chatter.filter(
            thread__parent_content_type_id__isnull=True,
            thread__parent_object_id__isnull=True,
            thread__channel_id__isnull=True,
        )
        .values("thread_id")
        .annotate(edges=models.Count("pk"))
        .filter(edges=1)
        .values("thread_id")
    )
    for edge in chatter.filter(thread_id__in=parentless).values("thread_id", "content_type_id", "object_id"):
        threads.filter(pk=edge["thread_id"]).update(
            parent_content_type_id=edge["content_type_id"],
            parent_object_id=edge["object_id"],
        )
    invalid = chatter.exclude(
        thread__parent_content_type_id=models.F("content_type_id"),
        thread__parent_object_id=models.F("object_id"),
        thread__channel_id__isnull=True,
    )
    if invalid.exists():
        raise ValueError(
            "Chatter attachments must match their thread parent and have no channel; repair before upgrading."
        )
    threads.filter(pk__in=chatter.values("thread_id")).update(kind="chatter")
    old_edges = apps.get_model("messaging", "HistoricalThreadAttachment")._base_manager.using(alias).order_by()
    apps.get_model("messaging", "HistoricalThread")._base_manager.using(alias).filter(
        models.Q(id__in=chatter.values("thread_id"))
        | models.Q(id__in=old_edges.filter(role="chatter").values("thread_id")),
    ).update(kind="chatter")
    # These keys used to cascade through the redundant edge. Membership and
    # acknowledgement already live on thread/message; keep those physical rows.
    for name in ("ThreadFollower", "HistoricalThreadFollower", "ThreadNotification"):
        apps.get_model("messaging", name)._base_manager.using(alias).filter(
            attachment_id__in=chatter.values("pk"),
        ).update(attachment_id=None)
    # Every dependent row was detached above, so delete without the collector:
    # its related lookups use historical models whose ordering names a field
    # (sqid) that migration state does not carry.
    chatter._raw_delete(alias)
    # Fire the deferred foreign-key checks now: on PostgreSQL the AddField
    # indexes are created after this step, and an ALTER cannot meet pending
    # trigger events from these updates in the same transaction.
    schema_editor.connection.check_constraints()


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    threads = apps.get_model("messaging", "Thread")._base_manager.using(alias).order_by()
    edges = apps.get_model("messaging", "ThreadAttachment")._base_manager.using(alias).order_by()
    chatter = list(
        threads.filter(kind="chatter")
        .select_related(
            "title",
            "merged_into__parent_content_type",
        )
        .order_by("pk")
    )
    edge_ids = {}
    for thread in chatter:
        parent = thread.merged_into or thread
        parent_type_id, parent_id = parent.parent_content_type_id, parent.parent_object_id
        if parent_id is None or (
            parent.parent_content_type.app_label,
            parent.parent_content_type.model,
        ) == ("integrate", "integration"):
            # A parentless/channel survivor owns its conversation's access.
            parent_type_id = (
                apps.get_model("contenttypes", "ContentType")
                ._base_manager.using(alias)
                .get(
                    app_label="messaging",
                    model="thread",
                )
                .pk
            )
            parent_id = parent.pk
        edge, _created = edges.get_or_create(
            content_type_id=thread.parent_content_type_id,
            object_id=thread.parent_object_id,
            role="chatter",
            defaults={
                "thread_id": thread.pk,
                "parent_content_type_id": parent_type_id,
                "parent_object_id": parent_id,
                "label": thread.title.text[:256] if thread.title_id is not None else "",
                "created_by_id": thread.created_by_id,
            },
        )
        edge_ids[thread.pk] = edge.pk
    for thread in threads.filter(models.Q(pk__in=edge_ids) | models.Q(merged_into_id__in=edge_ids)).iterator():
        # Include retained containers whose former record was deleted after the upgrade.
        edge_id = edge_ids.get(thread.merged_into_id) or edge_ids.get(thread.pk)
        for name in ("ThreadFollower", "HistoricalThreadFollower", "ThreadNotification"):
            apps.get_model("messaging", name)._base_manager.using(alias).filter(
                thread_id=thread.pk,
                attachment_id__isnull=True,
            ).update(attachment_id=edge_id)
    schema_editor.connection.check_constraints()


class Migration(migrations.Migration):
    dependencies = [("messaging", "0000_messaging_parent_link_leaf")]

    operations = [
        migrations.AddField(
            model_name="thread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
            ),
        ),
        migrations.AddField(
            model_name="historicalthread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
