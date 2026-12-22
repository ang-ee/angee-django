"""A copied parent backfill binds message family rows stored before their access parent existed."""

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection, models
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.base.testing.migrations import project_history
from angee.integrate.testing.records import make_integration
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart, ParsedRecipient

pytest_plugins = ["angee.provenance.testing.fixtures"]

FAMILY = (
    "Message", "ThreadFollower", "ThreadAttachment", "Part", "Reaction", "Recipient", "MessageEdge",
    "HistoricalThreadFollower", "HistoricalThreadAttachment", "HistoricalReaction",
)


def parents() -> dict[tuple[str, int], tuple[int | None, int | None]]:
    """Every family and history row's stored access parent, by model and primary key."""
    return {
        (name, row["pk"]): (row["parent_content_type_id"], row["parent_object_id"])
        for name in FAMILY
        for row in apps.get_model("messaging", name)._base_manager.values(
            "pk", "parent_content_type_id", "parent_object_id",
        )
    }


def raw(name: str, **lookups) -> models.QuerySet:
    """Rows past the binding rules, as a host stored them before the access-parent columns existed."""
    return models.QuerySet(model=apps.get_model("messaging", name)).filter(**lookups)


@pytest.mark.django_db(transaction=True)
def test_backfill_binds_every_unbound_family_row_names_refusals_and_resumes(tmp_path):
    template = import_module("angee.messaging.compose_migrations.messaging.parent_backfill")
    Thread = apps.get_model("messaging", "Thread")
    Message = apps.get_model("messaging", "Message")
    Doc = apps.get_model("chatterdemo", "ChatterDoc")
    with system_context(reason="fixtures.load"):
        user = get_user_model().objects.create_user(username="backfill-reader", audience="member")
        party = apps.get_model("parties", "Party").objects.for_user(user)
        channel = make_integration(
            "backfill-source", model=apps.get_model("messaging", "Channel"), backend_class="manual",
        )
        first, reply = Message.objects.ingest(
            [
                ParsedMessage(
                    external_id=f"<{key}@example.test>",
                    platform="email",
                    subject="Quarterly figures",
                    in_reply_to="<first@example.test>" if key == "reply" else "",
                    sender=ParsedHandle(platform="email", value=f"{key}@example.test"),
                    recipients=(ParsedRecipient(handle=ParsedHandle(platform="email", value="desk@example.test")),),
                    body=ParsedPart(text=f"Body of {key}"),
                )
                for key in ("first", "reply")
            ],
            channel=channel,
        )
        conversation = Thread._base_manager.get(pk=first.thread_id)
        apps.get_model("messaging", "Reaction").objects.create(message=first, handle=first.sender, reaction="ok")
        apps.get_model("messaging", "MessageEdge").objects.create(src=reply, dst=first, kind="quote")
        apps.get_model("messaging", "ThreadFollower").objects.create(thread=conversation, party=party)
        record = Doc.objects.create(title="Record chatter")
        chatter = record.message_thread()
        record.message_post("On the record")
        apps.get_model("messaging", "ThreadAttachment").objects.bind_source_thread(record, conversation)
        merged_record = Doc.objects.create(title="Merged chatter")
        merged = merged_record.message_thread()
        merged_record.message_post("Folded into the record")
        chatter.fold([merged])
        gone_record = Doc.objects.create(title="Record deleted after its chatter")
        gone = gone_record.message_thread()
        gone_record.message_post("Its record is gone")
        loose = Message.objects.create(channel=channel, external_id="loose-event")
    expected = parents()
    # A channel conversation is its own access parent; merged chatter takes its survivor's record.
    assert expected[("Message", first.pk)][1] == conversation.pk
    assert expected[("Message", loose.pk)][1] == channel.pk
    merged_rows = Message._base_manager.filter(thread=merged).values_list("pk", flat=True)
    assert merged_rows and {expected[("Message", pk)][1] for pk in merged_rows} == {record.pk}
    assert set(FAMILY) - {"HistoricalReaction"} <= {name for name, _pk in expected}
    assert None not in {value for pair in expected.values() for value in pair}
    for name in FAMILY:
        raw(name).update(parent_content_type=None, parent_object_id=None)
    models.QuerySet(model=Doc).filter(pk=gone_record.pk)._raw_delete(connection.alias)
    gone_messages = sorted(Message._base_manager.filter(thread=gone).values_list("pk", flat=True))
    with project_history(tmp_path) as history:
        history.start(ProjectState.from_apps(apps), "messaging")
        history.copy("messaging", template, "0002_parent_backfill", {"0000_messaging_parent_link_leaf": "0001_initial"})
        # Two primary keys a statement: every table takes many windows.
        import_module(f"{history.package}.messaging.0002_parent_backfill").BATCH = 2
        with pytest.raises(ValueError, match="have no access parent") as refused:
            history.migrate("messaging", "0002_parent_backfill")
        assert f"{len(gone_messages)} Message ({', '.join(map(str, gone_messages))})" in str(refused.value)
        assert not history.applied("messaging", "0002_parent_backfill")
        unreachable = {key for key, value in parents().items() if value == (None, None)}
        assert {key for key in unreachable if key[0] == "Message"} == {("Message", pk) for pk in gone_messages}
        assert {key: value for key, value in parents().items() if key not in unreachable} == {
            key: value for key, value in expected.items() if key not in unreachable
        }
        # Repaired, the next run binds what is left.
        with system_context(reason="fixtures.load"):
            Doc.objects.create(pk=gone_record.pk, title="Record restored")
        raw("Part", message=first).update(parent_content_type=None, parent_object_id=None)
        history.migrate("messaging", "0002_parent_backfill")
        assert history.applied("messaging", "0002_parent_backfill")
    assert parents() == expected
