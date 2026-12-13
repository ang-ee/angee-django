"""A copied chatter template preserves identities, receipts and source edges both ways."""

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.questioner import NonInteractiveMigrationQuestioner
from django.db.migrations.state import ProjectState
from django.utils import timezone
from django_compose.migrations import check_plan_drops
from rebac import system_context

from angee.base.fields import StateField
from angee.base.testing.migrations import project_history
from angee.integrate.testing.records import make_integration
from angee.messaging.models import ChatterHistory

pytest_plugins = ["angee.provenance.testing.fixtures"]


def legacy_state():
    """The pre-kind fields and constraint, frozen independently of the upgrade."""
    state = ProjectState.from_apps(apps)
    for name in ("thread", "historicalthread"):
        model = state.models["messaging", name].clone()
        del model.fields["kind"]
        model.options["constraints"] = [
            item
            for item in model.options.get("constraints", ())
            if item.name not in ("uq_thread_parent_chatter", "ck_thread_chatter_parent_channel")
        ]
        state.add_model(model)
    for name in ("threadattachment", "historicalthreadattachment"):
        model = state.models["messaging", name].clone()
        model.fields["role"] = StateField(choices=[("chatter", "Chatter"), ("source", "Source")], default="chatter")
        if name == "threadattachment":
            model.options["constraints"] = [
                item for item in model.options["constraints"] if item.name != "ck_thread_attachment_source_role"
            ]
            model.options["constraints"].insert(
                0,
                models.UniqueConstraint(
                    fields=("content_type", "object_id"),
                    condition=models.Q(role="chatter"),
                    name="uq_thread_attachment_target_chatter",
                ),
            )
        state.add_model(model)
    return state


def test_chatter_template_matches_current_model_state():
    template = import_module("angee.messaging.compose_migrations.messaging.chatter_kind")
    schema = import_module("angee.messaging.compose_migrations.messaging.chatter_kind_schema")
    before = legacy_state()
    upgraded = before.clone()
    for migration in (
        template.Migration("0002_chatter_kind", "messaging"),
        schema.Migration("0003_chatter_kind_schema", "messaging"),
    ):
        for operation in migration.operations:
            operation.state_forwards("messaging", upgraded)
    assert (
        MigrationAutodetector(
            upgraded,
            ProjectState.from_apps(apps),
            NonInteractiveMigrationQuestioner(defaults={"ask_initial": True}, dry_run=True, verbosity=0),
        ).changes(graph=MigrationGraph())
        == {}
    )


def test_legacy_attachment_history_keeps_its_chatter_vocabulary():
    historical = apps.get_model("messaging", "HistoricalThreadAttachment")._meta.get_field("role")
    live = apps.get_model("messaging", "ThreadAttachment")._meta.get_field("role")
    assert historical.to_python("chatter") == "chatter"
    assert historical.to_python("source") == live.to_python("source")
    with pytest.raises(ValidationError):
        live.to_python("chatter")


@pytest.mark.parametrize("has_previous", [False, True])
def test_legacy_attachment_history_never_recreates_a_chatter_edge(has_previous):
    snapshot = apps.get_model("messaging", "HistoricalThreadAttachment")(role="chatter", history_type="+")
    assert ChatterHistory().revert_row(snapshot, snapshot, snapshot if has_previous else None) == []


@pytest.mark.django_db(transaction=True)
def test_chatter_template_preserves_populated_history_and_reverses(tmp_path):
    template = import_module("angee.messaging.compose_migrations.messaging.chatter_kind")
    schema = import_module("angee.messaging.compose_migrations.messaging.chatter_kind_schema")
    migration = template.Migration("0002_chatter_kind", "messaging")
    schema_migration = schema.Migration("0003_chatter_kind_schema", "messaging")
    before = legacy_state()
    middle = before.clone()
    for operation in migration.operations:
        operation.state_forwards("messaging", middle)
    with system_context(reason="fixtures.load"):
        record = apps.get_model("chatterdemo", "ChatterDoc").objects.create(title="Populated chatter")
        thread = record.message_thread()
        message = record.message_post("Kept message")
        user = get_user_model().objects.create_user(username="migration-reader", audience="member")
        party = apps.get_model("parties", "Party").objects.for_user(user)
        follower = apps.get_model("messaging", "ThreadFollower").objects.create(
            thread=thread,
            party=party,
            notification_policy="email",
            subtype_keys=["comment"],
            last_read_message=message,
        )
        notice = apps.get_model("messaging", "ThreadNotification").objects.create(
            thread=thread,
            message=message,
            user=user,
            read_at=timezone.now(),
        )
        survivor_record = apps.get_model("chatterdemo", "ChatterDoc").objects.create(title="Surviving chatter")
        survivor = survivor_record.message_thread()
        survivor.fold([thread])
        channel = make_integration(
            "migration-source",
            model=apps.get_model("messaging", "Channel"),
            backend_class="manual",
        )
        source = apps.get_model("messaging", "Thread").objects.create(parent=record, channel=channel)
        edge = apps.get_model("messaging", "ThreadAttachment").objects.bind_source_thread(record, source)
        source_values = apps.get_model("messaging", "ThreadAttachment")._base_manager.filter(pk=edge.pk).values().get()
    executor = MigrationExecutor(connection)
    executor.unapply_migration(middle.clone(), schema_migration)
    executor.unapply_migration(before.clone(), migration)
    legacy = True
    try:
        old_thread = before.apps.get_model("messaging", "Thread")
        old_edge = before.apps.get_model("messaging", "ThreadAttachment")
        chatter = old_edge.objects.get(thread_id=thread.pk, role="chatter")
        surviving_edge = old_edge.objects.get(thread_id=survivor.pk, role="chatter")
        old_ids = set(old_edge.objects.order_by().values_list("pk", flat=True))
        old_follower = before.apps.get_model("messaging", "ThreadFollower")
        old_notice = before.apps.get_model("messaging", "ThreadNotification")
        assert old_follower.objects.get(pk=follower.pk).attachment_id == surviving_edge.pk
        assert old_notice.objects.get(pk=notice.pk).attachment_id == surviving_edge.pk
        assert chatter.parent_object_id == survivor_record.pk
        old_history = before.apps.get_model("messaging", "HistoricalThreadAttachment")
        historical = old_history.objects.filter(id=edge.pk).order_by().values().get()
        del historical["history_id"]
        historical.update(id=chatter.pk, thread_id=thread.pk, role="chatter")
        historical_id = old_history.objects.create(**historical).pk
        history_values = list(old_history.objects.order_by("history_id").values())
        assert old_thread.objects.filter(pk=source.pk).exists()
        with project_history(tmp_path) as history:
            history.start(before, *sorted({label for label, _ in before.models}))
            history.copy(
                "messaging",
                template,
                "0002_chatter_kind",
                {"0000_messaging_parent_link_leaf": "0001_initial"},
            )
            history.copy(
                "messaging",
                schema,
                "0003_chatter_kind_schema",
                {"0000_messaging_chatter_kind": "0002_chatter_kind"},
            )
            old_edge.objects.filter(pk=chatter.pk).update(object_id=survivor_record.pk + 1000000)
            with pytest.raises(ValueError, match="must match their thread parent"):
                history.migrate("messaging", "0002_chatter_kind")
            assert set(old_edge.objects.order_by().values_list("pk", flat=True)) == old_ids
            old_edge.objects.filter(pk=chatter.pk).update(object_id=record.pk)
            # Chatter from before threads carried their record adopts its edge's record.
            old_thread.objects.filter(pk=thread.pk).update(parent_content_type=None, parent_object_id=None)
            history.migrate("messaging", "0003_chatter_kind_schema")
            legacy = False
            thread.refresh_from_db()
            assert thread.parent_content_type_id == chatter.content_type_id
            source.refresh_from_db()
            assert thread.kind == "chatter" and source.kind == "conversation"
            assert thread.pk == message.thread_id and thread.parent_object_id == record.pk
            edges = apps.get_model("messaging", "ThreadAttachment")._base_manager
            assert set(edges.values_list("pk", flat=True)) == old_ids - {chatter.pk, surviving_edge.pk}
            assert edges.filter(pk=edge.pk).values().get() == source_values
            assert apps.get_model("messaging", "Message")._base_manager.filter(pk=message.pk).exists()
            follower.refresh_from_db()
            notice.refresh_from_db()
            assert follower.thread_id == thread.pk and follower.attachment_id is None
            assert follower.last_read_message_id == message.pk
            assert (follower.notification_policy, follower.subtype_keys) == ("email", ["comment"])
            assert notice.thread_id == thread.pk and notice.attachment_id is None and notice.read_at is not None
            assert list(old_history.objects.order_by("history_id").values()) == history_values
            assert old_history.objects.get(pk=historical_id).role == "chatter"
            assert set(
                apps.get_model("messaging", "HistoricalThread")
                .objects.filter(
                    id=thread.pk,
                )
                .values_list("kind", flat=True)
            ) == {"chatter"}
            # The synthetic initials have no cross-app dependencies. Reverse just
            # the copied upgrade with its complete prior state, rather than render
            # an unrelated partial project state from that dependency-free graph.
            reverse = MigrationExecutor(connection)
            copied = reverse.loader.get_migration("messaging", "0002_chatter_kind")
            copied_schema = reverse.loader.get_migration("messaging", "0003_chatter_kind_schema")
            plan = reverse.migration_plan([("messaging", "0001_initial")])
            assert plan == [(copied_schema, True), (copied, True)]
            check_plan_drops(plan, using=connection.alias)
            reverse.unapply_migration(middle.clone(), copied_schema)
            reverse.unapply_migration(before.clone(), copied)
            legacy = True
            assert history.applied("messaging", "0001_initial")
            assert not history.applied("messaging", "0002_chatter_kind")
            assert not history.applied("messaging", "0003_chatter_kind_schema")
            recreated = old_edge.objects.get(thread_id=thread.pk, role="chatter")
            recreated_survivor = old_edge.objects.get(thread_id=survivor.pk, role="chatter")
            assert recreated.object_id == record.pk
            assert recreated.parent_object_id == survivor_record.pk
            assert old_follower.objects.get(pk=follower.pk).attachment_id == recreated_survivor.pk
            assert old_notice.objects.get(pk=notice.pk).attachment_id == recreated_survivor.pk
            assert old_edge.objects.filter(pk=edge.pk).order_by().values().get() == source_values
            history.migrate("messaging", "0003_chatter_kind_schema")
            legacy = False
    finally:
        if legacy:
            executor.apply_migration(before.clone(), migration)
            executor.apply_migration(middle.clone(), schema_migration)


FAMILY = (
    ("Message", "thread"), ("Part", "message__thread"), ("Reaction", "message__thread"),
    ("Recipient", "message__thread"), ("MessageEdge", "src__thread"), ("ThreadFollower", "thread"),
    ("ThreadAttachment", "thread"),
)


def family(state_apps, thread_ids):
    """The rows of these threads that store their thread's canonical access parent, per family model."""
    return [
        state_apps.get_model("messaging", name)._base_manager.filter(**{f"{path}_id__in": thread_ids}).order_by()
        for name, path in FAMILY
    ]


def family_parents(state_apps, thread_ids) -> set:
    return {
        (row["parent_content_type_id"], row["parent_object_id"])
        for rows in family(state_apps, thread_ids)
        for row in rows.values("parent_content_type_id", "parent_object_id")
    }


def kind_indexed(model) -> bool:
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, model._meta.db_table)
    return any(item["index"] and item["columns"] == ["kind"] for item in constraints.values())


@pytest.mark.django_db(transaction=True)
def test_parentless_chatter_adopts_its_record_with_its_family_files_and_history(tmp_path):
    """A thread from before threads carried their record adopts its only chatter edge's record.

    The rows whose canonical access parent that changes follow (``Thread.access_parent``):
    the adopted thread's, those of threads merged into it that carry a record, message
    files (reusing a twin already at the new parent), and its history. Two edges, a
    channel, or a record that no longer exists are refused together, and nothing changes.
    """
    from angee.messaging.testing.fixtures import attachment_drive

    template = import_module("angee.messaging.compose_migrations.messaging.chatter_kind")
    schema = import_module("angee.messaging.compose_migrations.messaging.chatter_kind_schema")
    migration = template.Migration("0002_chatter_kind", "messaging")
    schema_migration = schema.Migration("0003_chatter_kind_schema", "messaging")
    before = legacy_state()
    middle = before.clone()
    for operation in migration.operations:
        operation.state_forwards("messaging", middle)
    Doc = apps.get_model("chatterdemo", "ChatterDoc")
    Thread = apps.get_model("messaging", "Thread")
    Part = apps.get_model("messaging", "Part")
    StorageFile = apps.get_model("storage", "File")
    with system_context(reason="fixtures.load"):
        user = get_user_model().objects.create_user(username="adoption-reader", audience="member")
        attachment_drive(tmp_path / "files", owner=user)
        brief, _created = StorageFile.objects.ingest_bytes(b"Adopted brief", filename="brief.txt")
        shared, _created = StorageFile.objects.ingest_bytes(b"Shared quote", filename="quote.txt")
        record = Doc.objects.create(title="Adopted chatter")
        adopted = record.message_thread()
        adopted_message = record.message_post("Posted before threads carried their record", attachments=(brief,))
        party = apps.get_model("parties", "Party").objects.for_user(user)
        follower = apps.get_model("messaging", "ThreadFollower").objects.create(
            thread=adopted, party=party, notification_policy="email", subtype_keys=["comment"],
        )
        member_record = Doc.objects.create(title="Merged into the adopted chatter")
        member = member_record.message_thread()
        member_record.message_post("Kept on the merged thread")
        unrecorded_record = Doc.objects.create(title="Merged without a record")
        unrecorded = unrecorded_record.message_thread()
        unrecorded_record.message_post("Kept on a thread with no record")
        adopted.fold([member, unrecorded])
        survivor_record = Doc.objects.create(title="Survivor of an adopted thread")
        survivor = survivor_record.message_thread()
        survivor_record.message_post("The survivor holds this content already", attachments=(shared,))
        folded_record = Doc.objects.create(title="Adopted, then merged")
        folded = folded_record.message_thread()
        folded_message = folded_record.message_post("Merged after adoption", attachments=(shared,))
        doubled_record = Doc.objects.create(title="Two chatter edges")
        doubled = doubled_record.message_thread()
        second_record = Doc.objects.create(title="A second edge's record")
        channelled = Doc.objects.create(title="Chatter on a channel thread").message_thread()
        control_record = Doc.objects.create(title="Untouched chatter")
        control = control_record.message_thread()
        control_record.message_post("Not adopted")
        channel = make_integration(
            "adoption-source", model=apps.get_model("messaging", "Channel"), backend_class="manual",
        )
    doc_type = ContentType.objects.get_for_model(Doc).pk
    thread_type = ContentType.objects.get_for_model(Thread).pk
    adopted_file = Part._base_manager.get(message=adopted_message, file__isnull=False).file_id
    folded_part = Part._base_manager.get(message=folded_message, file__isnull=False)
    survivor_file = StorageFile._base_manager.get(
        parent_content_type_id=doc_type, parent_object_id=survivor_record.pk, content_hash=shared.content_hash,
    )
    control_parents = family_parents(apps, [control.pk])
    executor = MigrationExecutor(connection)
    executor.unapply_migration(middle.clone(), schema_migration)
    executor.unapply_migration(before.clone(), migration)
    legacy = True
    old_thread = before.apps.get_model("messaging", "Thread")
    old_edge = before.apps.get_model("messaging", "ThreadAttachment")
    old_history = before.apps.get_model("messaging", "HistoricalThread")
    old_file = before.apps.get_model("storage", "File")
    edge = second_edge = None

    def repair() -> None:
        if edge is not None:
            old_edge.objects.filter(pk=edge.pk).update(object_id=record.pk)
        if second_edge is not None:
            old_edge.objects.filter(pk=second_edge.pk)._raw_delete(connection.alias)
        old_edge.objects.filter(thread_id=channelled.pk, role="chatter")._raw_delete(connection.alias)

    try:
        edge = old_edge.objects.get(thread_id=adopted.pk, role="chatter")
        parentless = [adopted.pk, unrecorded.pk, folded.pk, doubled.pk, channelled.pk]
        old_thread.objects.filter(pk__in=parentless).update(parent_content_type=None, parent_object_id=None)
        old_history.objects.filter(id=adopted.pk).update(parent_content_type=None, parent_object_id=None)
        old_thread.objects.filter(pk=channelled.pk).update(channel_id=channel.pk)
        # Merged while parentless: a runtime fold cannot carry a message file (its part keeps the file's parent).
        old_thread.objects.filter(pk=folded.pk).update(merged_into_id=survivor.pk)
        old_edge.objects.filter(thread_id=unrecorded.pk, role="chatter")._raw_delete(connection.alias)
        # A parentless thread is its own access parent; so is the one merged into it with no record,
        # while one that carries a record takes the parentless survivor's, the thread itself.
        for rows in family(before.apps, [adopted.pk, member.pk]):
            rows.update(parent_content_type_id=thread_type, parent_object_id=adopted.pk)
        for rows in family(before.apps, [unrecorded.pk]):
            rows.update(parent_content_type_id=thread_type, parent_object_id=unrecorded.pk)
        for rows in family(before.apps, [folded.pk]):
            rows.update(parent_content_type_id=thread_type, parent_object_id=folded.pk)
        old_file.objects.filter(pk=adopted_file).update(parent_content_type_id=thread_type, parent_object_id=adopted.pk)
        old_file.objects.filter(pk=folded_part.file_id).update(
            parent_content_type_id=thread_type, parent_object_id=folded.pk,
        )
        # Rows from before the parent link have none at all.
        follower_model = before.apps.get_model("messaging", "ThreadFollower")
        follower_model.objects.filter(pk=follower.pk).update(parent_content_type=None, parent_object_id=None)
        second = old_edge.objects.filter(thread_id=doubled.pk, role="chatter").values().get()
        del second["id"]
        second_edge = old_edge.objects.create(**{**second, "object_id": second_record.pk})
        old_edge.objects.filter(pk=edge.pk).update(object_id=record.pk + 1000000)
        with project_history(tmp_path) as history:
            history.start(before, *sorted({label for label, _ in before.models}))
            history.copy(
                "messaging", template, "0002_chatter_kind", {"0000_messaging_parent_link_leaf": "0001_initial"},
            )
            history.copy(
                "messaging", schema, "0003_chatter_kind_schema", {"0000_messaging_chatter_kind": "0002_chatter_kind"},
            )
            with pytest.raises(ValueError, match="must match their thread parent") as refused:
                history.migrate("messaging", "0002_chatter_kind")
            message = str(refused.value)
            assert f"no longer exist (thread {adopted.pk} edge {edge.pk})" in message
            for thread in (doubled, channelled):
                assert f"thread {thread.pk} edge" in message
            assert old_thread.objects.get(pk=adopted.pk).parent_object_id is None
            assert old_file.objects.get(pk=adopted_file).parent_object_id == adopted.pk
            repair()
            history.migrate("messaging", "0003_chatter_kind_schema")
            legacy = False
            threads = Thread._base_manager.in_bulk(
                [adopted.pk, member.pk, unrecorded.pk, folded.pk, doubled.pk, channelled.pk],
            )
            assert (threads[adopted.pk].parent_content_type_id, threads[adopted.pk].parent_object_id) == (
                doc_type, record.pk,
            )
            assert (threads[folded.pk].parent_object_id, threads[folded.pk].merged_into_id) == (
                folded_record.pk, survivor.pk,
            )
            assert (threads[doubled.pk].parent_object_id, threads[doubled.pk].kind) == (doubled_record.pk, "chatter")
            assert threads[member.pk].parent_object_id == member_record.pk
            assert (threads[unrecorded.pk].parent_object_id, threads[unrecorded.pk].kind) == (None, "conversation")
            assert (threads[channelled.pk].parent_object_id, threads[channelled.pk].kind) == (None, "conversation")
            messages, parts, *_, followers, _edges = family(apps, [adopted.pk, member.pk])
            assert set(messages.values_list("thread_id", flat=True)) == {adopted.pk, member.pk}
            assert parts.exists() and followers.filter(pk=follower.pk).exists()
            assert family_parents(apps, [adopted.pk, member.pk]) == {(doc_type, record.pk)}
            assert family_parents(apps, [unrecorded.pk]) == {(thread_type, unrecorded.pk)}
            assert family_parents(apps, [folded.pk]) == {(doc_type, survivor_record.pk)}
            assert family_parents(apps, [control.pk]) == control_parents
            moved = StorageFile._base_manager.get(pk=adopted_file)
            assert (moved.parent_content_type_id, moved.parent_object_id) == (doc_type, record.pk)
            folded_part.refresh_from_db()
            assert folded_part.file_id == survivor_file.pk
            HistoricalThread = apps.get_model("messaging", "HistoricalThread")
            assert set(
                HistoricalThread.objects.filter(id=adopted.pk).values_list(
                    "parent_content_type_id", "parent_object_id", "kind",
                ),
            ) == {(doc_type, record.pk, "chatter")}
            assert kind_indexed(Thread) and kind_indexed(HistoricalThread)
    finally:
        if legacy:
            repair()
            executor.apply_migration(before.clone(), migration)
            executor.apply_migration(middle.clone(), schema_migration)
