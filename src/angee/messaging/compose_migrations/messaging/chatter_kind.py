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
it that carry a record) follow, as ``Thread.merge_fields`` rewrites them, and
message files move with their messages. Only live chatter attachment rows are
deleted. Reversal recreates those edges from chatter threads (new attachment
ids), reconnecting record bookkeeping, and keeps adopted parents; source edges
retain their ids and data in both directions. Historical chatter attachments
remain evidence, never active links. Invalid legacy bindings, records that no
longer exist and access parents that would not exist are all found before any
row changes; the refusal names their threads and edges (the first 20 of each).
"""

from typing import Any

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

from angee.base.fields.state import StateField

THREAD_FAMILY = ("Message", "ThreadFollower", "ThreadAttachment")
"""Rows naming their thread; they store its canonical access parent (``Thread.merge_fields``)."""

MESSAGE_FAMILY = (("Part", "message"), ("Reaction", "message"), ("Recipient", "message"), ("MessageEdge", "src"))
"""Rows naming a message; they store the same access parent, which is their message's parent."""

NAMED = 20
"""How many rows a refusal names before it counts the rest."""

CHUNK = 500
"""Threads per statement when family rows are rewritten."""


def listing(items: list[str], total: int) -> str:
    """The first refused rows, and how many more there are."""
    text = ", ".join(items[:NAMED])
    return f"{text} and {total - NAMED} more" if total > NAMED else text


def absent(apps: StateApps, alias: str, targets: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """The (content type, id) targets whose record no longer exists, or whose model this history lacks."""
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    missing: set[tuple[int, int]] = set()
    for type_id in sorted({type_id for type_id, _ in targets}):
        ids = {object_id for kind, object_id in targets if kind == type_id}
        label = content_types.filter(pk=type_id).values_list("app_label", "model").first()
        try:
            model = apps.get_model(*label) if label is not None else None
        except LookupError:
            model = None
        present = set() if model is None else set(
            model._base_manager.using(alias).order_by().filter(pk__in=ids).values_list("pk", flat=True),
        )
        missing |= {(type_id, object_id) for object_id in ids - present}
    return missing


def plan(
    apps: StateApps, alias: str, threads: models.QuerySet, chatter: models.QuerySet,
) -> tuple[list[int], dict[int, tuple[int, int]]]:
    """The threads to adopt, and each thread whose canonical access parent that changes, mapped to the new one.

    A parentless, channel-free thread with exactly one chatter edge adopts that edge's
    record. As ``Thread.access_parent`` reads it, a thread with no record or a channel's
    is its own access parent, a merged thread takes its survivor's, and any other its
    record. So the change reaches each adopted thread and every thread merged into one
    that carries a record of its own.
    """
    single = chatter.values("thread_id").annotate(edges=models.Count("pk")).filter(edges=1).values("thread_id")
    adopted = list(
        threads.filter(
            pk__in=single, parent_content_type_id__isnull=True, parent_object_id__isnull=True,
            channel_id__isnull=True,
        ).order_by("pk").values_list("pk", flat=True),
    )
    if not adopted:
        return [], {}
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
    for edge in chatter.filter(thread_id__in=adopted).values("thread_id", "content_type_id", "object_id"):
        rows[edge["thread_id"]].update(
            parent_content_type_id=edge["content_type_id"], parent_object_id=edge["object_id"],
        )
    channel_parents = set(
        channels.filter(
            pk__in=[
                row["parent_object_id"] for row in rows.values() if row["parent_content_type_id"] == integration_type
            ],
        ).values_list("pk", flat=True),
    )

    def own(row: dict[str, Any]) -> bool:
        return row["parent_object_id"] is None or (
            row["parent_content_type_id"] == integration_type and row["parent_object_id"] in channel_parents
        )

    def access_parent(row: dict[str, Any]) -> tuple[int, int]:
        if own(row):
            return thread_type, row["pk"]
        if row["merged_into_id"] is not None:
            return access_parent(rows[row["merged_into_id"]])
        return row["parent_content_type_id"], row["parent_object_id"]

    keys = set(adopted)
    return adopted, {
        pk: access_parent(row)
        for pk, row in sorted(rows.items())
        if pk in keys or (row["merged_into_id"] in keys and not own(row))
    }


def refusals(
    apps: StateApps, alias: str, chatter: models.QuerySet, adopted: list[int], changed: dict[int, tuple[int, int]],
) -> list[str]:
    """Everything the upgrade cannot carry, named by thread and edge, found before any row changes."""
    thread_type = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias).get(
        app_label="messaging", model="thread",
    ).pk
    found: list[str] = []
    edges = list(
        chatter.filter(thread_id__in=adopted).order_by("thread_id", "pk").values_list(
            "thread_id", "pk", "content_type_id", "object_id",
        ),
    )
    records = {(content_type, object_id) for _thread, _edge, content_type, object_id in edges}
    lost = absent(apps, alias, records | {target for target in changed.values() if target[0] != thread_type})
    gone = [f"thread {thread} edge {edge}" for thread, edge, *target in edges if tuple(target) in lost]
    if gone:
        found.append(f"chatter edges name records that no longer exist ({listing(gone, len(gone))})")
    stranded = [f"thread {pk}" for pk, target in changed.items() if target in lost and target not in records]
    if stranded:
        found.append(f"threads would take an access parent that no longer exists ({listing(stranded, len(stranded))})")
    invalid = chatter.exclude(thread_id__in=adopted).exclude(
        thread__parent_content_type_id=models.F("content_type_id"),
        thread__parent_object_id=models.F("object_id"),
        thread__channel_id__isnull=True,
    )
    if total := invalid.count():
        items = [
            f"thread {thread} edge {edge}"
            for thread, edge in invalid.order_by("thread_id", "pk").values_list("thread_id", "pk")[:NAMED]
        ]
        found.append(
            f"chatter attachments must match their thread parent and have no channel ({listing(items, total)})",
        )
    return found


def reparent(apps: StateApps, alias: str, changed: dict[int, tuple[int, int]]) -> None:
    """Give the changed threads' family rows their new canonical access parent, as ``merge_fields`` does.

    Rows naming a thread take its target; rows naming a message then take their
    message's parent, which is that same target. A few statements per family.
    """

    def rows(name: str) -> models.QuerySet:
        return apps.get_model("messaging", name)._base_manager.using(alias).order_by()

    keys = sorted(changed)
    for start in range(0, len(keys), CHUNK):
        chunk = keys[start:start + CHUNK]
        target = {
            "parent_content_type_id": models.Case(
                *(models.When(thread_id=pk, then=models.Value(changed[pk][0])) for pk in chunk),
                output_field=models.IntegerField(),
            ),
            "parent_object_id": models.Case(
                *(models.When(thread_id=pk, then=models.Value(changed[pk][1])) for pk in chunk),
                output_field=models.PositiveBigIntegerField(),
            ),
        }
        for name in THREAD_FAMILY:
            rows(name).filter(thread_id__in=chunk).update(**target)
        for name, key in MESSAGE_FAMILY:
            message = rows("Message").filter(pk=models.OuterRef(f"{key}_id"))
            rows(name).filter(**{f"{key}__thread_id__in": chunk}).update(
                parent_content_type_id=models.Subquery(message.values("parent_content_type_id")[:1]),
                parent_object_id=models.Subquery(message.values("parent_object_id")[:1]),
            )


def move_files(apps: StateApps, alias: str, adopted: list[int], changed: dict[int, tuple[int, int]]) -> None:
    """Move message files with their messages: a part's file belongs to its message's parent.

    A file left on an adopted thread follows that thread's new access parent. Where that
    parent already holds the same content (one file per parent and hash), the parts take
    that file instead. Only files of the adopted threads' messages are read.
    """
    thread_type = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias).get(
        app_label="messaging", model="thread",
    ).pk
    files = apps.get_model("storage", "File")._base_manager.using(alias).order_by()
    parts = apps.get_model("messaging", "Part")._base_manager.using(alias).order_by().filter(
        message__thread_id__in=list(changed),
    )
    left = files.filter(
        parent_content_type_id=thread_type, parent_object_id__in=adopted, pk__in=parts.values("file_id"),
    )
    for file in left.values("pk", "parent_object_id", "content_hash"):
        content_type, object_id = changed[file["parent_object_id"]]
        twin = None if file["content_hash"] is None else files.filter(
            parent_content_type_id=content_type, parent_object_id=object_id, content_hash=file["content_hash"],
        ).values_list("pk", flat=True).first()
        if twin is None:
            files.filter(pk=file["pk"]).update(parent_content_type_id=content_type, parent_object_id=object_id)
        else:
            parts.filter(file_id=file["pk"]).update(file_id=twin)


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    threads = apps.get_model("messaging", "Thread")._base_manager.using(alias).order_by()
    edges = apps.get_model("messaging", "ThreadAttachment")._base_manager.using(alias).order_by()
    chatter = edges.filter(role="chatter")
    adopted, changed = plan(apps, alias, threads, chatter)
    if found := refusals(apps, alias, chatter, adopted, changed):
        raise ValueError(f"Chatter cannot be upgraded; repair these rows, then migrate again: {'; '.join(found)}.")
    edge = chatter.filter(thread_id=models.OuterRef("pk"))
    threads.filter(pk__in=adopted).update(
        parent_content_type_id=models.Subquery(edge.values("content_type_id")[:1]),
        parent_object_id=models.Subquery(edge.values("object_id")[:1]),
    )
    reparent(apps, alias, changed)
    move_files(apps, alias, adopted, changed)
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
