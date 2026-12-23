"""Bind the message family rows stored before their access parent existed.

``r1_schema`` added the access-parent columns (``parent_content_type`` /
``parent_object_id`` since ``parent_link``) to the message family empty, and
the message read rule follows them, so a message stored before that upgrade is
readable by no one but a system reader. A host that held messages then copies
this module to ``runtime/messaging/migrations/<next>_parent_backfill.py``,
replaces ``0000_messaging_parent_link_leaf`` with its own current messaging leaf,
runs ``makemigrations --check`` and migrates. Fresh hosts need only their
initial history: every row they store is bound at insertion. Keep this template
until hosts that held messages before R1 have crossed it.

Only rows whose parent is empty are written, each the parent the binding writer
gives it (``ThreadParentMixin.validate_persistence``). This module freezes that
rule, as ``chatter_kind.plan`` does, because a migration cannot call the live
owners: a thread with no record or a channel's is its own access parent, a
merged thread takes its survivor's, any other its record
(``Thread.access_parent``), and a message without a thread its channel
(``Message.unthreaded_parent``). Rows naming a message take that message's
parent, and history rows their live row's.

The migration is not atomic, so no table holds one long transaction: rows of
threads that are their own access parent, channel messages, message-named rows
and history rows are written ``BATCH`` primary keys a statement, rows of
record-parented threads ``CHUNK`` threads a statement, and each statement
commits on its own. An interrupted run keeps what it wrote; the next one
resumes. A row the rule cannot bind, such as one whose thread's record no
longer exists, stays empty and is refused, named, after every other row is
bound. Reversal keeps the bound parents. Each written row is a new tuple in
every index of its table: follow a large backfill with ``VACUUM (ANALYZE)`` of
the family tables.
"""

from typing import Any

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

THREAD_FAMILY = ("Message", "ThreadFollower", "ThreadAttachment")
"""Rows naming their thread; they store its canonical access parent (``Thread.merge_fields``)."""

MESSAGE_FAMILY = (("Part", "message"), ("Reaction", "message"), ("Recipient", "message"), ("MessageEdge", "src"))
"""Rows naming a message; they store the same access parent, which is their message's parent."""

HISTORY = (
    ("HistoricalReaction", "Reaction"),
    ("HistoricalThreadFollower", "ThreadFollower"),
    ("HistoricalThreadAttachment", "ThreadAttachment"),
)
"""Captured family rows; a restore revalidates their parent, so they take their live row's."""

BATCH = 20000
"""Primary keys per statement."""

CHUNK = 500
"""Record-parented threads per statement."""

NAMED = 20
"""How many rows a refusal names per model before it counts the rest."""


def table(apps: StateApps, alias: str, name: str) -> models.QuerySet:
    """A model's unordered rows: migration state lacks the fields its default ordering names."""
    return apps.get_model("messaging", name)._base_manager.using(alias).order_by()


def type_id(apps: StateApps, alias: str, label: str, model: str) -> int:
    return apps.get_model("contenttypes", "ContentType")._base_manager.using(alias).get(
        app_label=label, model=model,
    ).pk


def windows(rows: models.QuerySet) -> list[tuple[int, int]]:
    """The primary-key windows covering ``rows``, lowest first."""
    bounds = rows.aggregate(low=models.Min("pk"), high=models.Max("pk"))
    if bounds["low"] is None:
        return []
    return [(start, start + BATCH) for start in range(bounds["low"], bounds["high"] + 1, BATCH)]


def own_access(apps: StateApps, alias: str) -> models.Q:
    """The threads that are their own access parent: no record, or a channel's (``Thread.has_channel_parent``)."""
    return models.Q(parent_object_id__isnull=True) | models.Q(
        parent_content_type__app_label="integrate",
        parent_content_type__model="integration",
        parent_object_id__in=table(apps, alias, "Channel").values("pk"),
    )


def absent(apps: StateApps, alias: str, targets: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """The (content type, id) targets whose record no longer exists, or whose model this history lacks."""
    content_types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    missing: set[tuple[int, int]] = set()
    for kind in sorted({kind for kind, _ in targets}):
        ids = {object_id for target_kind, object_id in targets if target_kind == kind}
        label = content_types.filter(pk=kind).values_list("app_label", "model").first()
        try:
            model = apps.get_model(*label) if label is not None else None
        except LookupError:
            model = None
        present = set() if model is None else set(
            model._base_manager.using(alias).order_by().filter(pk__in=ids).values_list("pk", flat=True),
        )
        missing |= {(kind, object_id) for object_id in ids - present}
    return missing


def record_targets(apps: StateApps, alias: str, keys: list[int]) -> dict[int, tuple[int, int]]:
    """Each thread in ``keys`` mapped to its access parent (``Thread.access_parent``); a vanished record left out."""
    threads = table(apps, alias, "Thread")
    fields = ("pk", "parent_content_type_id", "parent_object_id", "merged_into_id")
    rows = {row["pk"]: row for row in threads.filter(pk__in=keys).values(*fields)}
    while survivors := {row["merged_into_id"] for row in rows.values()} - set(rows) - {None}:
        rows |= {row["pk"]: row for row in threads.filter(pk__in=survivors).values(*fields)}
    own = set(threads.filter(own_access(apps, alias), pk__in=list(rows)).values_list("pk", flat=True))
    thread_type = type_id(apps, alias, "messaging", "thread")

    def access_parent(row: dict[str, Any]) -> tuple[int, int]:
        if row["pk"] in own:
            return thread_type, row["pk"]
        if row["merged_into_id"] is not None:
            return access_parent(rows[row["merged_into_id"]])
        return row["parent_content_type_id"], row["parent_object_id"]

    targets = {pk: access_parent(rows[pk]) for pk in keys}
    lost = absent(apps, alias, {target for target in targets.values() if target[0] != thread_type})
    return {pk: target for pk, target in targets.items() if target not in lost}


def bind_thread_rows(apps: StateApps, alias: str, name: str) -> None:
    """Give a thread-naming model's unbound rows their thread's access parent."""
    rows = table(apps, alias, name).filter(parent_content_type_id__isnull=True, thread_id__isnull=False)
    if not rows.exists():
        return
    thread_type = type_id(apps, alias, "messaging", "thread")
    owned = table(apps, alias, "Thread").filter(own_access(apps, alias)).values("pk")
    for low, high in windows(rows):
        rows.filter(pk__gte=low, pk__lt=high, thread_id__in=owned).update(
            parent_content_type_id=thread_type, parent_object_id=models.F("thread_id"),
        )
    recorded = sorted(set(rows.values_list("thread_id", flat=True)))
    for start in range(0, len(recorded), CHUNK):
        targets = record_targets(apps, alias, recorded[start:start + CHUNK])
        if not targets:
            continue
        rows.filter(thread_id__in=list(targets)).update(
            parent_content_type_id=models.Case(
                *(models.When(thread_id=pk, then=models.Value(target[0])) for pk, target in targets.items()),
                output_field=models.IntegerField(),
            ),
            parent_object_id=models.Case(
                *(models.When(thread_id=pk, then=models.Value(target[1])) for pk, target in targets.items()),
                output_field=models.PositiveBigIntegerField(),
            ),
        )


def bind_channel_messages(apps: StateApps, alias: str) -> None:
    """A message without a thread is rooted on its channel (``Message.unthreaded_parent``)."""
    rows = table(apps, alias, "Message").filter(
        parent_content_type_id__isnull=True, thread_id__isnull=True, channel_id__isnull=False,
    )
    if not rows.exists():
        return
    integration_type = type_id(apps, alias, "integrate", "integration")
    for low, high in windows(rows):
        rows.filter(pk__gte=low, pk__lt=high).update(
            parent_content_type_id=integration_type, parent_object_id=models.F("channel_id"),
        )


def copy_parents(rows: models.QuerySet, source: models.QuerySet, key: str) -> None:
    """Give ``rows`` the parent of the ``source`` row their ``key`` names, ``BATCH`` primary keys a statement."""
    owner = source.filter(pk=models.OuterRef(key))
    for low, high in windows(rows):
        rows.filter(pk__gte=low, pk__lt=high).update(
            parent_content_type_id=models.Subquery(owner.values("parent_content_type_id")[:1]),
            parent_object_id=models.Subquery(owner.values("parent_object_id")[:1]),
        )


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    for name in THREAD_FAMILY:
        bind_thread_rows(apps, alias, name)
    bind_channel_messages(apps, alias)
    messages = table(apps, alias, "Message")
    for name, key in MESSAGE_FAMILY:
        rows = table(apps, alias, name).filter(
            parent_content_type_id__isnull=True, **{f"{key}__parent_content_type_id__isnull": False},
        )
        copy_parents(rows, messages, f"{key}_id")
    for name, live in HISTORY:
        source = table(apps, alias, live)
        rows = table(apps, alias, name).filter(
            parent_content_type_id__isnull=True,
            id__in=source.filter(parent_content_type_id__isnull=False).values("pk"),
        )
        copy_parents(rows, source, "id")
    found = []
    for name in (*THREAD_FAMILY, *(name for name, _key in MESSAGE_FAMILY)):
        unbound = table(apps, alias, name).filter(parent_content_type_id__isnull=True)
        if total := unbound.count():
            keys = ", ".join(str(pk) for pk in unbound.order_by("pk").values_list("pk", flat=True)[:NAMED])
            found.append(f"{total} {name} ({keys}{' and more' if total > NAMED else ''})")
    if found:
        refused = "; ".join(found)
        raise ValueError(f"Message family rows have no access parent to bind; repair them, then migrate: {refused}.")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("messaging", "0000_messaging_parent_link_leaf")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
