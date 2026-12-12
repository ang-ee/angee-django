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
edge's record as its parent, with its history rows; the family rows whose
canonical access parent that changes (its own, and those of threads merged into
it that carry a record) follow, as Thread.merge_fields rewrites them. Only
live chatter attachment rows are deleted. Reversal recreates those edges from
chatter threads (new attachment ids), reconnecting record bookkeeping, and keeps
adopted parents; source edges retain their ids and data in both directions.
Historical chatter attachments remain evidence, never active links. Invalid
legacy bindings, and an adoption whose record no longer exists, abort the
transaction before any rows change; the refusal names their threads and edges.
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

from angee.base.fields.state import StateField

FAMILY = (
    ("Message", "thread"), ("Part", "message__thread"), ("Reaction", "message__thread"),
    ("Recipient", "message__thread"), ("MessageEdge", "src__thread"), ("ThreadFollower", "thread"),
    ("ThreadAttachment", "thread"),
)
"""The rows that store their thread's canonical access parent, as Thread.merge_fields rewrites them."""

NAMED = 20
"""How many refused threads and edges a refusal names."""


def named(edges: models.QuerySet) -> str:
    """Name refused edges by thread and edge, a bounded few of them."""
    pairs = list(edges.order_by("thread_id", "pk").values_list("thread_id", "pk")[:NAMED])
    text = ", ".join(f"thread {thread} edge {edge}" for thread, edge in pairs)
    extra = edges.count() - len(pairs)
    return f"{text} and {extra} more" if extra > 0 else text


def dangling(apps: StateApps, alias: str, edges: models.QuerySet) -> list[int]:
    """The edges whose record no longer exists, or whose model this history no longer has."""
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    missing: list[int] = []
    for type_id in edges.values_list("content_type_id", flat=True).distinct():
        label = content_types.filter(pk=type_id).values_list("app_label", "model").first()
        try:
            model = apps.get_model(*label) if label is not None else None
        except LookupError:
            model = None
        targets = edges.filter(content_type_id=type_id)
        if model is not None:
            targets = targets.exclude(object_id__in=model._base_manager.using(alias).order_by().values("pk"))
        missing += targets.values_list("pk", flat=True)
    return missing


def adopt(apps: StateApps, alias: str, threads: models.QuerySet, chatter: models.QuerySet) -> list[int]:
    """Give each parentless, channel-free thread with exactly one chatter edge that edge's record.

    Chatter created before threads carried their record has no thread parent; its
    only chatter edge names that record. One correlated update adopts them all.
    """
    single = chatter.values("thread_id").annotate(edges=models.Count("pk")).filter(edges=1).values("thread_id")
    adopted = list(
        threads.filter(
            pk__in=single, parent_content_type_id__isnull=True, parent_object_id__isnull=True,
            channel_id__isnull=True,
        ).order_by("pk").values_list("pk", flat=True),
    )
    if not adopted:
        return []
    if missing := dangling(apps, alias, chatter.filter(thread_id__in=adopted)):
        raise ValueError(
            "Chatter attachments name records that no longer exist; repair before upgrading: "
            f"{named(chatter.filter(pk__in=missing))}."
        )
    edge = chatter.filter(thread_id=models.OuterRef("pk"))
    threads.filter(pk__in=adopted).update(
        parent_content_type_id=models.Subquery(edge.values("content_type_id")[:1]),
        parent_object_id=models.Subquery(edge.values("object_id")[:1]),
    )
    return adopted


def reparent(apps: StateApps, alias: str, threads: models.QuerySet, adopted: list[int]) -> None:
    """Rewrite the family rows whose canonical access parent the adoption changed.

    Those are each adopted thread's rows and the rows of threads merged into it that
    carry a record of their own; a thread with no record, or a channel's, stays its
    own access parent. Each target is computed as Thread.access_parent does. The
    legacy set is small, so this runs merge_fields' one statement per family for
    each changed thread.
    """
    if not adopted:
        return
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    thread_type = content_types.get(app_label="messaging", model="thread").pk
    integration_type = content_types.filter(app_label="integrate", model="integration").values_list(
        "pk", flat=True,
    ).first()
    channels = apps.get_model("messaging", "Channel")._base_manager.using(alias).order_by()
    fields = ("pk", "parent_content_type_id", "parent_object_id", "merged_into_id")
    rows = {
        row["pk"]: row
        for row in threads.filter(models.Q(pk__in=adopted) | models.Q(merged_into_id__in=adopted)).values(*fields)
    }
    while survivors := {row["merged_into_id"] for row in rows.values()} - set(rows) - {None}:
        rows |= {row["pk"]: row for row in threads.filter(pk__in=survivors).values(*fields)}

    def own(row: dict) -> bool:
        return row["parent_object_id"] is None or (
            row["parent_content_type_id"] == integration_type
            and channels.filter(pk=row["parent_object_id"]).exists()
        )

    def access_parent(row: dict) -> tuple[int, int]:
        if own(row):
            return thread_type, row["pk"]
        if row["merged_into_id"] is not None:
            return access_parent(rows[row["merged_into_id"]])
        return row["parent_content_type_id"], row["parent_object_id"]

    keys = set(adopted)
    for pk, row in sorted(rows.items()):
        if pk not in keys and (row["merged_into_id"] not in keys or own(row)):
            continue
        content_type, object_id = access_parent(row)
        for name, path in FAMILY:
            apps.get_model("messaging", name)._base_manager.using(alias).filter(**{f"{path}_id": pk}).order_by().update(
                parent_content_type_id=content_type, parent_object_id=object_id,
            )


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    threads = apps.get_model("messaging", "Thread")._base_manager.using(alias).order_by()
    edges = apps.get_model("messaging", "ThreadAttachment")._base_manager.using(alias).order_by()
    chatter = edges.filter(role="chatter")
    adopted = adopt(apps, alias, threads, chatter)
    invalid = chatter.exclude(
        thread__parent_content_type_id=models.F("content_type_id"),
        thread__parent_object_id=models.F("object_id"),
        thread__channel_id__isnull=True,
    )
    if invalid.exists():
        raise ValueError(
            "Chatter attachments must match their thread parent and have no channel; repair before upgrading: "
            f"{named(invalid)}."
        )
    reparent(apps, alias, threads, adopted)
    threads.filter(pk__in=chatter.values("thread_id")).update(kind="chatter")
    old_edges = apps.get_model("messaging", "HistoricalThreadAttachment")._base_manager.using(alias).order_by()
    history = apps.get_model("messaging", "HistoricalThread")._base_manager.using(alias).order_by()
    history.filter(
        models.Q(id__in=chatter.values("thread_id"))
        | models.Q(id__in=old_edges.filter(role="chatter").values("thread_id")),
    ).update(kind="chatter")
    # An adopted thread's history names its record too, so its revert guard holds.
    live = threads.filter(pk=models.OuterRef("id"))
    history.filter(id__in=adopted, parent_object_id__isnull=True).update(
        parent_content_type_id=models.Subquery(live.values("parent_content_type_id")[:1]),
        parent_object_id=models.Subquery(live.values("parent_object_id")[:1]),
    )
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


class Migration(migrations.Migration):
    dependencies = [("messaging", "0000_messaging_parent_link_leaf")]

    # The kind columns are indexed in chatter_kind_schema: PostgreSQL cannot build
    # an index on a table that has pending foreign-key checks from the data step.
    operations = [
        migrations.AddField(
            model_name="thread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
                db_index=False,
            ),
        ),
        migrations.AddField(
            model_name="historicalthread",
            name="kind",
            field=StateField(
                choices=[("chatter", "Chatter"), ("conversation", "Conversation")],
                default="conversation",
                db_index=False,
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
