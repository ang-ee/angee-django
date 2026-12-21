"""Personal explorer intersections, grouping and cross-scope read boundaries."""

from datetime import UTC, date, datetime, timedelta

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import BadRequest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context

from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.integrate.testing.records import make_integration
from angee.messaging.inbox import InboxCoverage, InboxSearch
from angee.messaging.inbox_groups import InboxGroupScope
from angee.messaging.inbox_navigator import InboxMembershipSource, InboxNavigator, InboxNavigatorOptions
from angee.messaging.inbox_related import InboxRelated
from angee.messaging.inbox_results import InboxResultOptions, InboxResults
from angee.messaging.inbox_transcript import InboxTranscript
from angee.messaging.testing.schemas import nexus_console_schema as _schema
from angee.messaging.tests.test_messaging import _storage_drive
from angee.nexus.inbox import NexusInboxNavigator, NexusInboxNavigatorOptions

Channel = apps.get_model("messaging", "Channel")
Fragment = apps.get_model("messaging", "Fragment")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Recipient = apps.get_model("messaging", "Recipient")
Thread = apps.get_model("messaging", "Thread")

pytestmark = pytest.mark.django_db
User = get_user_model()
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def test_same_named_conversations_keep_identity_and_show_source_context():
    owner = User.objects.create_user(audience="member", username="explorer-conversation-context")
    account = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed distinct same-named conversations"):
        title = Fragment.objects.upsert(text="Same person", created_by_id=owner.pk)
        threads = [Thread._base_manager.create(
            created_by=owner, channel=account, title=title, platform="email",
        ) for _ in range(2)]
        for index, thread in enumerate(threads):
            Message._base_manager.create(
                created_by=owner, channel=account, thread=thread, status="synced",
                sent_at=T0 + timedelta(days=index),
            )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        groups = InboxResults(inbox, inbox.messages, InboxResultOptions()).groups("conversation").page()
        assert groups.count == 2
        assert [row.value for row in groups.rows] == [f"thread:{thread.sqid}" for thread in reversed(threads)]
        assert [row.label for row in groups.rows] == ["Same person", "Same person"]
        assert [row.latest for row in groups.rows] == [T0 + timedelta(days=1), T0]
        assert all(row.platform == "email" and row.account == account.display_name for row in groups.rows)


def test_file_backlinks_allow_empty_files_and_deduplicate_authorized_messages(tmp_path):
    owner = User.objects.create_user(audience="member", username="explorer-file-uses")
    other = User.objects.create_user(audience="member", username="explorer-file-hidden")
    account = make_integration(owner.username, model=Channel, owner=owner)
    hidden_account = make_integration(other.username, model=Channel, owner=other)
    second_account = make_integration("explorer-second-account", model=Channel, owner=owner)
    File = apps.get_model("storage", "File")
    with system_context(reason="seed readable file without message uses"):
        _storage_drive(tmp_path, owner=owner)
        file, _ = File.objects.ingest_bytes(b"brief", filename="brief.pdf")
        file = file.occurrence(account)
    target = f"file:{file.sqid}"
    with actor_context(owner):
        empty = InboxRelated(Message.objects.all().explorer(), target).page()
        assert (empty.rows, empty.count, empty.message_count) == ([], 0, 0)
    with system_context(reason="fixtures.load"):
        messages = [Message._base_manager.create(
            created_by=other if index == 2 else owner,
            channel=hidden_account if index == 2 else second_account if index == 1 else account,
            status="draft" if index == 3 else "synced", sent_at=T0 + timedelta(days=index),
        ) for index in range(4)]
        hidden_file = file.occurrence(hidden_account)
        second_file = file.occurrence(second_account)
        for message in messages:
            for position in range(2):
                Part._base_manager.create(
                    created_by=message.created_by, message=message,
                    file=hidden_file if message is messages[2] else second_file if message is messages[1] else file,
                    name="original-brief.pdf", disposition="attachment", position=position,
                )
    with actor_context(owner):
        related = InboxRelated(Message.objects.all().explorer(), target, str(messages[0].sqid))
        assert related.summary().count == 2
        first, second = related.page(size=1), related.page(page=2, size=1)
        assert (first.count, first.message_count) == (2, 2)
        assert [row.message_id for row in [*first.rows, *second.rows]] == [str(messages[1].sqid), str(messages[0].sqid)]
        assert [message.pk for message in first.messages] == [messages[1].pk]
        assert [row.part.file_id for row in [*first.rows, *second.rows]] == [second_file.pk, file.pk]
        assert {use.count for use in Message.objects.all().explorer().part_uses(messages[0])} == {2}
    with actor_context(other):
        with pytest.raises(ValueError, match="Related content unavailable"):
            InboxRelated(Message.objects.all().explorer(), target).page()
        related = InboxRelated(Message.objects.all().explorer(), f"file:{hidden_file.sqid}", str(messages[2].sqid))
        assert related.summary().count == 1
        page = related.page()
        assert (page.count, page.message_count) == (1, 1)
        assert [row.message_id for row in page.rows] == [str(messages[2].sqid)]
        assert [message.pk for message in page.messages] == [messages[2].pk]
        assert all(row.part.file_id == hidden_file.pk for row in page.rows)
    stranger = User.objects.create_user(audience="member", username="explorer-file-stranger")
    with actor_context(stranger):
        with pytest.raises(ValueError, match="Related content unavailable"):
            InboxRelated(Message.objects.all().explorer(), target).page()


def test_attachment_page_cost_does_not_grow_with_its_rows(tmp_path):
    reader = User.objects.create_user(audience="member", username="explorer-attachment-cost")
    stranger = User.objects.create_user(audience="member", username="explorer-attachment-cost-hidden")
    account = make_integration(reader.username, model=Channel, owner=reader)
    hidden_account = make_integration(stranger.username, model=Channel, owner=stranger)
    File = apps.get_model("storage", "File")
    with system_context(reason="fixtures.load"):
        _storage_drive(tmp_path, owner=reader)
        files = [
            File.objects.ingest_bytes(
                f"body-{index}".encode(), filename=f"f{index}.pdf",
            )[0].occurrence(account if index < 30 else hidden_account)
            for index in range(40)
        ]
        messages = []
        for index, file in enumerate(files):
            hidden = index >= 30
            messages.append(Message._base_manager.create(
                created_by=stranger if hidden else reader, channel=hidden_account if hidden else account,
                status="synced", sent_at=T0 + timedelta(minutes=index),
            ))
            Part._base_manager.create(
                created_by=messages[-1].created_by, message=messages[-1], file=file,
                name=f"a{index}.pdf", disposition="attachment", position=1,
            )
        reused = [
            Part._base_manager.create(
                created_by=reader, message=messages[29], file=files[0], name="again.pdf",
                disposition="attachment", position=position,
            )
            for position in (2, 3)
        ]
    with actor_context(reader):
        inbox = Message.objects.all().explorer()
        readable = set(inbox.collection("storage", "File").values_list("pk", flat=True))
        results = InboxResults(inbox, inbox.messages, InboxResultOptions(lens="attachments"))

        def cost(size: int) -> tuple[int, int]:
            with CaptureQueriesContext(connection) as captured:
                results.page(size=size)
            return len(captured), max(len(query["sql"]) for query in captured.captured_queries)

        cost(10)  # warm per-process schema and policy caches
        (narrow_statements, narrow_largest), (wide_statements, wide_largest) = cost(10), cost(25)
        page = results.page(size=25)
    # File occurrences share their message's home; hidden messages lend no file access.
    assert files[0].pk in readable and not readable >= {file.pk for file in files}
    assert (len(page.rows), page.count) == (25, 30)
    assert all((row.file is not None) == (row.part.file_id in readable) for row in page.rows)
    # A file's source is its newest use; the higher part breaks a tie in one message.
    source = next(row for row in page.rows if row.id == f"file:{files[0].sqid}")
    assert (source.count, source.part_count, source.part.pk) == (2, 3, reused[-1].pk)
    # The 15 extra rows add only their keys and times to the source read; a file
    # permission compiled once per selected row added tens of kilobytes each.
    assert wide_statements == narrow_statements
    assert wide_largest - narrow_largest < 15 * 100


def test_circle_groups_deduplicate_confirmed_subtrees_and_keep_empty_circles():
    owner = User.objects.create_user(audience="member", username="explorer-circles")
    Circle = apps.get_model("parties", "Circle")
    CircleMember = apps.get_model("parties", "CircleMember")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed circle explorer"):
        root = Circle.objects.create(created_by=owner, name="Friends")
        child = Circle.objects.create(created_by=owner, name="Close friends", parent=root)
        empty = Circle.objects.create(created_by=owner, name="Empty")
        ada = Party._base_manager.create(created_by=owner, display_name="Ada")
        other = Party._base_manager.create(created_by=owner, display_name="Suggested")
        for party in (ada, other):
            handle = Handle._base_manager.create(
                created_by=owner,
                platform="email",
                value=f"circle{party.pk}@example.com",
                party=party,
                party_link_confirmed=True,
            )
            Message._base_manager.create(
                channel=channel,
                created_by=owner, sender=handle, direction="inbound", status="synced", sent_at=T0
            )
        for circle in (root, child):
            CircleMember._base_manager.create(created_by=owner, circle=circle, party=ada, is_confirmed=True)
        CircleMember._base_manager.create(created_by=owner, circle=root, party=other, is_confirmed=False)
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        groups = navigator.groups("circle").page()
        assert groups.record_count == 2
        assert {row.value: row.count for row in groups.rows} == {str(root.sqid): 1, str(child.sqid): 1, None: 1}
        members = navigator.page(scope=InboxGroupScope(axis="circle", value=str(root.sqid)))
        assert [(row.id, row.count) for row in members.rows] == [(f"party:{ada.sqid}", 1)]
        circles = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="circles"))
        assert {row.id: row.count for row in circles.page().rows} == {
            f"circle:{root.sqid}": 1,
            f"circle:{empty.sqid}": 0,
        }
        assert circles.page(parent=str(root.sqid)).rows[0].id == f"circle:{child.sqid}"
        assert navigator.scoped(navigator.messages, circle=str(root.sqid)).count() == 1


class SpacesInboxNavigator(InboxNavigator):
    """Another addon's own grouping, as an axis and a tree lens, from one declared source."""

    membership_axes = {**InboxNavigator.membership_axes, "space": "space_membership_source"}
    tree_lenses = {**InboxNavigator.tree_lenses, "spaces": "space"}

    def space_membership_source(self) -> InboxMembershipSource:
        return InboxMembershipSource(
            self.collection("spaces", "Group"), self.collection("spaces", "Membership"),
            bucket="group", label="name", unassigned="No space", tree=True,
        )


def test_a_declared_membership_source_is_a_navigator_axis_and_a_tree_lens():
    owner = User.objects.create_user(audience="member", username="explorer-spaces")
    stranger = User.objects.create_user(audience="member", username="explorer-spaces-hidden")
    Group = apps.get_model("spaces", "Group")
    Membership = apps.get_model("spaces", "Membership")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        team = Group.objects.create(created_by=owner, owner=owner, name="Team")
        core = Group.objects.create(created_by=owner, owner=owner, name="Core", parent=team)
        empty = Group.objects.create(created_by=owner, owner=owner, name="Empty")
        hidden = Group.objects.create(created_by=stranger, owner=stranger, name="Hidden")
        ada, bob = (Party._base_manager.create(created_by=owner, display_name=name) for name in ("Ada", "Bob"))
        for party in (ada, bob):
            handle = Handle._base_manager.create(
                created_by=owner, platform="email", value=f"space{party.pk}@example.com",
                party=party, party_link_confirmed=True,
            )
            Message._base_manager.create(
                channel=channel, created_by=owner, sender=handle, direction="inbound", status="synced", sent_at=T0,
            )
            if party is ada:
                sent = Message._base_manager.create(
                    channel=channel, created_by=owner, direction="outbound", status="sent", sent_at=T0,
                )
                Recipient._base_manager.create(created_by=owner, message=sent, handle=handle, role="to")
        Membership.objects.create(group=core, party=ada, role="member", is_confirmed=True)
        # The reader cannot read this group, so Bob's seat in it places him nowhere.
        Membership.objects.create(group=hidden, party=bob, role="member", is_confirmed=True)
    with actor_context(owner):
        navigator = SpacesInboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        groups = navigator.groups("space").page()
        # A group holds its subtree's members; Bob, in no readable group, is unassigned.
        assert [(row.value, row.label, row.count) for row in groups.rows] == [
            (str(core.sqid), "Core", 1), (str(team.sqid), "Team", 1), (None, "No space", 1),
        ]
        assert (groups.count, groups.record_count, groups.message_count) == (3, 2, 2)
        members = navigator.page(scope=InboxGroupScope(axis="space", value=str(team.sqid)))
        assert [(row.id, row.count) for row in members.rows] == [(f"party:{ada.sqid}", 1)]
        unassigned = navigator.page(scope=InboxGroupScope(axis="space", value=None))
        assert [row.id for row in unassigned.rows] == [f"party:{bob.sqid}"]
        carried = navigator.group_page("space", leaf_size=1)
        assert [[row.id for row in header.rows] for header in carried.rows] == [
            [f"party:{ada.sqid}"], [f"party:{ada.sqid}"], [f"party:{bob.sqid}"],
        ]
        with pytest.raises(ValueError, match="Group unavailable"):
            navigator.page(scope=InboxGroupScope(axis="space", value=str(hidden.sqid)))

        spaces = SpacesInboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="spaces"))
        roots = spaces.page()
        # The tree counts Ada's sent message as well; the empty group stays selectable.
        assert [(row.id, row.label, row.count, row.has_children, row.parent_id) for row in roots.rows] == [
            (f"space:{team.sqid}", "Team", 2, True, None), (f"space:{empty.sqid}", "Empty", 0, False, None),
        ]
        assert (roots.count, roots.message_count) == (2, 3)
        assert [(row.bucket, row.circle) for row in roots.rows] == [(team, None), (empty, None)]
        children = spaces.page(parent=str(team.sqid))
        assert [(row.id, row.count, row.parent_id) for row in children.rows] == [
            (f"space:{core.sqid}", 2, f"space:{team.sqid}"),
        ]
        found = SpacesInboxNavigator(
            Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="spaces", text="cor")
        ).page()
        assert [(row.id, row.has_children) for row in found.rows] == [(f"space:{core.sqid}", False)]
        with pytest.raises(ValueError, match="Group unavailable"):
            spaces.page(parent=str(hidden.sqid))

        # The declaration belongs to the subclass; Messaging's own navigator is unchanged.
        with pytest.raises(ValueError, match="Unknown navigator grouping"):
            InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions()).groups("space")
        with pytest.raises(ValueError, match="Unknown navigator lens"):
            InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="spaces")).page()


@pytest.mark.parametrize("day,hours", [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_coverage_local_days_follow_dst(day, hours):
    start, end = InboxCoverage(start=day, end=day, timezone="Europe/Prague").bounds()
    assert start is not None and end is not None
    assert (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() == hours * 3600


@pytest.mark.parametrize(
    "values",
    [
        {"timezone": "Invalid/Timezone"},
        {"start": "2026-02-30"},
        {"start": "2026-09-12", "end": "2026-09-11"},
        {"after": "2026-09-11T00:00:00"},
        {"period": "today", "start": "2026-09-11"},
    ],
)
def test_invalid_coverage_cannot_broaden_results(values):
    with pytest.raises(ValueError):
        InboxCoverage(**values)


def test_missing_attachment_bytes_still_match_attachment_filter():
    owner = User.objects.create_user(audience="member", username="explorer-unavailable-attachment")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        message = Message._base_manager.create(channel=channel, created_by=owner, status="synced", sent_at=T0)
        Part._base_manager.create(created_by=owner, message=message, disposition="attachment", name="missing.pdf")
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        assert inbox.matching(inbox.messages, InboxSearch(attachment="any")).count() == 1
        assert inbox.matching(inbox.messages, InboxSearch(attachment="none")).count() == 0


def test_search_candidates_preserve_terms_roles_and_distinct_message_uses():
    owner = User.objects.create_user(audience="member", username="explorer-search-owner")
    other = User.objects.create_user(audience="member", username="explorer-search-other")
    other_channel = make_integration(other.username, model=Channel, owner=other)
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        document = Fragment.objects.upsert(text="document", created_by_id=owner.pk)
        alpha = Fragment.objects.upsert(text="alpha", created_by_id=owner.pk)
        phrase = Fragment.objects.upsert(text="document alpha", created_by_id=owner.pk)
        public = Thread._base_manager.create(created_by=owner, modality="public_thread")
        messages = {
            name: Message._base_manager.create(
                channel=other_channel if name == "hidden" else channel,
                created_by=other if name == "hidden" else owner,
                status="draft" if name == "draft" else "synced",
                thread=public if name == "public" else None,
                sent_at=T0,
            )
            for name in ("text", "shared", "quoted", "filename", "inline", "hidden", "draft", "public")
        }
        for name in ("text", "shared", "hidden", "draft", "public"):
            for position, fragment in enumerate((document, alpha, document)):
                Part._base_manager.create(
                    created_by=owner, message=messages[name], role="body", fragment=fragment, position=position,
                )
        Part._base_manager.create(created_by=owner, message=messages["quoted"], role="quoted", fragment=phrase)
        for name in ("text", "filename", "inline"):
            Part._base_manager.create(
                created_by=owner, message=messages[name], name="document alpha.pdf",
                disposition="inline" if name == "inline" else "attachment", position=10,
            )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        matches = inbox.results(InboxCoverage(), InboxSearch(text="document alpha"))
        assert set(matches.values_list("pk", flat=True)) == {
            messages[name].pk for name in ("text", "shared", "filename")
        }
        assert matches.count() == 3
        quoted = inbox.results(InboxCoverage(), InboxSearch(text='"document alpha"', quoted=True))
        assert set(quoted.values_list("pk", flat=True)) == {
            messages[name].pk for name in ("text", "quoted", "filename")
        }
        assert inbox.results(InboxCoverage(), InboxSearch(text="document missing-token")).count() == 0
        groups = InboxResults(inbox, matches, InboxResultOptions()).groups("conversation").page()
        assert (groups.count, groups.record_count, groups.message_count) == (3, 3, 3)


def test_conversation_groups_page_before_bounded_leaf_pages():
    owner = User.objects.create_user(audience="member", username="explorer-sections")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        threads = [Thread._base_manager.create(created_by=owner, platform="email") for _ in range(4)]
        for index, thread in enumerate(threads):
            for offset in range(8):
                Message._base_manager.create(
                    created_by=owner, thread=thread, status="synced", sent_at=T0 + timedelta(days=index, minutes=offset)
                )
        standalone = Message._base_manager.create(
            channel=channel, created_by=owner, status="synced", sent_at=T0 + timedelta(days=5)
        )
        Message._base_manager.create(channel=channel, created_by=owner, status="draft")
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        results = InboxResults(inbox, inbox.results(InboxCoverage(), InboxSearch()), InboxResultOptions())
        first = results.groups("conversation").page(size=2)
        second = results.groups("conversation").page(page=2, size=2)
        assert (first.count, first.message_count) == (5, 33)
        assert first.rows[0].value == f"message:{standalone.sqid}"
        assert first.rows[1].count == 8
        leaf = results.page(scope=InboxGroupScope(axis="conversation", value=first.rows[1].value), size=3)
        assert (len(leaf.rows), leaf.count) == (3, 8)
        assert {row.value for row in first.rows}.isdisjoint(row.value for row in second.rows)
        # Each header carries exactly its own leaf page, read in one window over every header.
        carried = results.group_page("conversation", size=2, leaf_size=3)
        assert [row.value for row in carried.rows] == [row.value for row in first.rows]
        for row in carried.rows:
            expected = results.page(scope=InboxGroupScope(axis="conversation", value=row.value), size=3)
            assert [result.id for result in row.rows] == [result.id for result in expected.rows]
        assert sorted(str(message.sqid) for message in carried.messages) == sorted(
            result.message_id for row in carried.rows for result in row.rows
        )
        with CaptureQueriesContext(connection) as two_groups:
            results.group_page("conversation", size=2, leaf_size=3)
        with CaptureQueriesContext(connection) as five_groups:
            results.group_page("conversation", size=5, leaf_size=3)
        assert len(five_groups) == len(two_groups)


def test_confirmed_senders_consolidate_but_suggestions_do_not():
    owner = User.objects.create_user(audience="member", username="explorer-senders")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(created_by=owner, display_name="Ada")
        handles = [
            Handle._base_manager.create(
                created_by=owner, platform="email", value=f"ada{i}@example.com", party=party, party_link_confirmed=i < 2
            )
            for i in range(3)
        ]
        for handle in handles:
            Message._base_manager.create(
                channel=channel,
                created_by=owner, sender=handle, status="synced", direction="inbound", sent_at=T0
            )
        outbound = Message._base_manager.create(
            channel=channel, created_by=owner, status="sent", direction="outbound", sent_at=T0
        )
        for handle in handles[:2]:
            Recipient._base_manager.create(created_by=owner, message=outbound, handle=handle, role="to")
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        inbound = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions()).page()
        assert {row.id: row.count for row in inbound.rows} == {f"party:{party.sqid}": 2, f"handle:{handles[2].sqid}": 1}
        all_activity = InboxNavigator(
            Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(include_sent=True)
        ).page()
        assert {row.id: row.count for row in all_activity.rows}[f"party:{party.sqid}"] == 3
        assert inbox.results(InboxCoverage(), InboxSearch(), sender=f"party:{party.sqid}").count() == 3
        recipients = InboxNavigator(
            Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="recipients")
        ).page()
        assert [(row.id, row.count) for row in recipients.rows] == [(f"party:{party.sqid}", 1)]
        assert recipients.message_count == 1
        exact_handles = InboxNavigator(
            Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="handles")
        ).page()
        assert {row.id for row in exact_handles.rows} == {f"handle:{handle.sqid}" for handle in handles}
        exact = InboxSearch(handle=str(handles[0].sqid))
        assert inbox.results(InboxCoverage(), exact, sender=f"handle:{handles[0].sqid}").count() == 2
        both = inbox.results(InboxCoverage(), exact, sender=f"handle:{handles[1].sqid}")
        assert list(both.values_list("pk", flat=True)) == [outbound.pk]
        assert inbox.results(InboxCoverage(before=T0), exact, sender=f"party:{party.sqid}").count() == 0


def test_navigator_headers_and_members_page_independently_with_distinct_root_counts():
    owner = User.objects.create_user(audience="member", username="explorer-platform-groups")
    with system_context(reason="seed reply_to thread"):
        thread = Thread._base_manager.create(owner=owner, created_by=owner)
    with system_context(reason="seed independently paged groups"):
        handles = [
            Handle._base_manager.create(created_by=owner, platform="email", value=f"sender{index}@example.com")
            for index in range(27)
        ]
        for handle in handles:
            Message._base_manager.create(
                thread=thread,
                created_by=owner, sender=handle, status="synced", direction="inbound", platform="email", sent_at=T0
            )
        Message._base_manager.create(
            thread=thread,
            created_by=owner, sender=handles[0], status="synced", direction="inbound", platform="slack", sent_at=T0
        )
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        first = navigator.groups("platform").page(size=1)
        second = navigator.groups("platform").page(size=1, page=2)
        assert (first.count, first.record_count, first.message_count) == (2, 27, 28)
        assert [(row.value, row.count) for row in first.rows] == [("email", 27)]
        assert [(row.value, row.count) for row in second.rows] == [("slack", 1)]
        leaves = navigator.page(scope=InboxGroupScope(axis="platform", value="email"), page=2)
        assert leaves.count == 27 and len(leaves.rows) == 2
        assert all(row.count == 1 for row in leaves.rows)
        empty_account = navigator.groups("account").page()
        assert [(row.value, row.label, row.count) for row in empty_account.rows] == [(None, "No account", 27)]


def test_group_windows_keep_exact_totals_on_empty_and_out_of_range_pages():
    owner = User.objects.create_user(audience="member", username="explorer-window-counts")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed paged activity"):
        handle = Handle._base_manager.create(created_by=owner, platform="email", value="window@example.com")
        message = Message._base_manager.create(
            channel=channel,
            created_by=owner, sender=handle, status="synced", direction="inbound", sent_at=T0
        )
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        inbox = Message.objects.all().explorer()
        groups = InboxResults(inbox, inbox.messages, InboxResultOptions()).groups("conversation")
        for page in (1, 2, 20):
            result = groups.page(page=page, size=1)
            senders = navigator.page(page=page, size=1)
            assert (result.count, result.record_count, result.message_count) == (1, 1, 1)
            assert (senders.count, senders.message_count) == (1, 1)
            assert len(result.rows) == len(senders.rows) == (1 if page == 1 else 0)
        empty = InboxResults(inbox, inbox.messages.exclude(pk=message.pk), InboxResultOptions())
        for page in (1, 2):
            result = empty.groups("conversation").page(page=page)
            assert (result.rows, result.count, result.record_count, result.message_count) == ([], 0, 0, 0)


def test_message_group_totals_span_pages_and_conversation_titles_remain_exact():
    owner = User.objects.create_user(audience="member", username="explorer-partition-totals")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed disjoint message groups"):
        title = Fragment.objects.upsert(text="A document conversation", created_by_id=owner.pk)
        thread = Thread._base_manager.create(created_by=owner, title=title)
        untitled = Thread._base_manager.create(created_by=owner)
        for index, conversation in enumerate((thread, thread, untitled, None)):
            Message._base_manager.create(
                channel=channel,
                created_by=owner, thread=conversation, status="synced", direction="inbound",
                platform="email" if index < 2 else "slack", sent_at=T0 + timedelta(days=index),
            )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        results = InboxResults(inbox, inbox.messages, InboxResultOptions())
        for axis, count in (("conversation", 3), ("platform", 2), ("account", 1), ("day", 4)):
            groups = results.groups(axis)
            for page in (1, 2, 20):
                result = groups.page(page=page, size=1)
                assert (result.count, result.record_count, result.message_count) == (count, 4, 4)
            assert sum(row.message_count for row in groups.page().rows) == 4
        conversations = results.groups("conversation").page()
        # An untitled thread with no known people is unlabelled; clients translate it.
        assert [row.label for row in conversations.rows] == [
            "Standalone message", "", "A document conversation",
        ]
        assert [row.message_count for row in conversations.rows] == [1, 1, 2]


def test_navigator_name_fallbacks_and_recipient_overlap_keep_exact_totals():
    owner = User.objects.create_user(audience="member", username="explorer-name-totals")
    other = User.objects.create_user(audience="member", username="explorer-private-name")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        blank = Party._base_manager.create(created_by=owner, display_name="")
        private = Party._base_manager.create(created_by=other, display_name="Hidden party name")
        handles = [
            Handle._base_manager.create(
                created_by=owner, platform="email", value=f"label{index}@example.com", display_name=name,
                party=blank if index < 2 else private if index == 2 else None, party_link_confirmed=True,
            )
            for index, name in enumerate(("Zulu", "Alpha", "Beta", "Gamma"))
        ]
        for handle in handles[:3]:
            Message._base_manager.create(
                channel=channel,
                created_by=owner, sender=handle, status="synced", direction="inbound", sent_at=T0,
            )
        outbound = Message._base_manager.create(
            channel=channel, created_by=owner, status="sent", direction="outbound", sent_at=T0
        )
        for handle in handles:
            Recipient._base_manager.create(created_by=owner, message=outbound, handle=handle, role="to")
    with actor_context(owner):
        for options, count, messages, labels in (
            (InboxNavigatorOptions(sort="name"), 2, 3, ["Alpha", "Beta"]),
            (InboxNavigatorOptions(sort="name", include_sent=True), 3, 4, ["Alpha", "Beta", "Gamma"]),
            (InboxNavigatorOptions(sort="name", lens="recipients"), 3, 1, ["Alpha", "Beta", "Gamma"]),
            (InboxNavigatorOptions(sort="name", lens="handles"), 3, 3, ["Alpha", "Beta", "Zulu"]),
        ):
            navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), options)
            result = navigator.page()
            assert (result.count, result.message_count) == (count, messages)
            assert [row.label for row in result.rows] == labels
            for page in (1, 2, 20):
                result = navigator.page(page=page, size=1)
                assert (result.count, result.message_count) == (count, messages)


def test_accounts_require_readable_account_and_include_channel_readable_messages():
    owner = User.objects.create_user(audience="member", username="explorer-account-owner")
    other = User.objects.create_user(audience="member", username="explorer-account-other")
    with system_context(reason="seed source account eligibility"):
        accounts = {
            name: make_integration(f"explorer-{name}", model=Channel, owner=owner, created_by=owner)
            for name in ("eligible", "draft", "public", "owned-channel-other-author", "empty")
        }
        hidden = make_integration("explorer-hidden", model=Channel, owner=other, created_by=other)
        public = Thread._base_manager.create(created_by=owner, modality="public_thread")
        for name, account in accounts.items():
            if name != "empty":
                Message._base_manager.create(
                    created_by=other if name == "owned-channel-other-author" else owner,
                    channel=account,
                    status="draft" if name == "draft" else "synced",
                    thread=public if name == "public" else None,
                )
        Message._base_manager.create(created_by=owner, channel=hidden, status="synced")
    with actor_context(owner):
        assert [account.pk for account in Message.objects.all().explorer().accounts()] == [
            accounts["eligible"].pk,
            accounts["owned-channel-other-author"].pk,
        ]


def test_recency_classifies_latest_identity_activity_and_keeps_older_messages(monkeypatch):
    owner = User.objects.create_user(audience="member", username="explorer-recency")
    today = datetime(2026, 9, 11, 12, tzinfo=UTC)
    monkeypatch.setattr("angee.messaging.inbox_navigator.timezone.now", lambda: today)
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed recent and old activity"):
        handle = Handle._base_manager.create(created_by=owner, platform="email", value="recent@example.com")
        for instant in (T0, today):
            Message._base_manager.create(
                channel=channel,
                created_by=owner, sender=handle, status="synced", direction="inbound", sent_at=instant
            )
    with actor_context(owner):
        navigator = InboxNavigator(
            Message.objects.all(), InboxCoverage(timezone="Europe/Prague"), InboxNavigatorOptions()
        )
        groups = navigator.groups("recency").page()
        assert [(row.value, row.count, row.message_count) for row in groups.rows] == [("today", 1, 2)]
        scoped = navigator.page(scope=InboxGroupScope(axis="recency", value="today"))
        assert scoped.rows[0].count == 2


def test_groups_lens_contains_only_readable_group_chats():
    owner = User.objects.create_user(audience="member", username="explorer-group-lens")
    other = User.objects.create_user(audience="member", username="explorer-private-group")
    with system_context(reason="seed group chat lens"):
        threads = [
            Thread._base_manager.create(created_by=user, modality=modality)
            for user, modality in [(owner, "group"), (owner, "direct"), (other, "group")]
        ]
        for thread in threads:
            Message._base_manager.create(created_by=owner, thread=thread, status="synced", sent_at=T0)
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions(lens="groups"))
        page = navigator.page()
        assert page.count == 1
        assert page.rows[0].thread.pk == threads[0].pk
        assert page.rows[0].id == f"thread:{threads[0].sqid}"
        assert navigator.groups("platform").page().record_count == 1


def test_related_is_distinct_cross_scope_and_excludes_unreadable_uses():
    owner = User.objects.create_user(audience="member", username="explorer-related")
    other = User.objects.create_user(audience="member", username="explorer-private")
    other_channel = make_integration(other.username, model=Channel, owner=other)
    channel = make_integration(owner.username, model=Channel, owner=owner)
    channels = {owner.pk: channel, other.pk: other_channel}
    with system_context(reason="fixtures.load"):
        fragment = Fragment.objects.upsert(text="shared document text", created_by_id=owner.pk)
        rows = [
            Message._base_manager.create(
                channel=channels[user.pk], created_by=user, status=status, platform=platform, sent_at=T0
            )
            for user, status, platform in [
                (owner, "synced", "email"),
                (owner, "sent", "slack"),
                (other, "synced", "email"),
                (owner, "draft", "email"),
            ]
        ]
        for row in rows:
            Part._base_manager.create(
                created_by=row.created_by, message=row, role="body", fragment=fragment, position=0
            )
        Part._base_manager.create(created_by=owner, message=rows[0], role="quoted", fragment=fragment, position=1)
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        related = inbox.related(inbox.target_parts(f"fragment:{fragment.sqid}"))
        assert related.count == related.message_count == 2
        assert {row.pk for row in related.rows} == {row.pk for row in rows[:2]}
        shared = InboxResults(inbox, inbox.messages, InboxResultOptions(lens="text"))
        for axis in ("platform", "conversation"):
            groups = shared.groups(axis).page(size=1)
            assert (groups.count, groups.record_count, groups.message_count) == (2, 1, 2)
        results = inbox.results(InboxCoverage(platforms=["email"]), InboxSearch(text='"shared document"'))
        assert list(results.values_list("pk", flat=True)) == [rows[0].pk]
        content = InboxResults(inbox, results, InboxResultOptions(lens="text"))
        page = content.page()
        assert page.count == page.message_count == 1
        assert page.rows[0].count == 1 and page.rows[0].part_count == 2
        assert page.rows[0].id == f"fragment:{fragment.sqid}"
        assert content.groups("platform").page().record_count == 1
        assert content.page(scope=InboxGroupScope(axis="platform", value="email")).rows[0].count == 1
        related_target = InboxRelated(inbox, f"fragment:{fragment.sqid}", str(rows[1].sqid))
        assert related_target.page(text="no matching text").count == 0
        assert related_target.summary().count == 2
        assert related_target.summary().source.pk == rows[1].pk
        with system_context(reason="remove the only other eligible shared-text use"):
            Message._base_manager.filter(pk=rows[1].pk).update(status="draft")
        # Repeated parts in one message, private uses and drafts cannot qualify
        # a fragment as shared once the other accessible message disappears.
        assert content.page().count == 0


def test_related_relations_authorize_both_endpoints_and_keep_reply_provenance():
    owner = User.objects.create_user(audience="member", username="explorer-relations")
    other = User.objects.create_user(audience="member", username="explorer-unreadable-endpoint")
    Edge = apps.get_model("messaging", "MessageEdge")
    other_channel = make_integration(other.username, model=Channel, owner=other)
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        source = Message._base_manager.create(channel=channel, created_by=owner, status="synced", sent_at=T0)
        reply = Message._base_manager.create(
            channel=channel, created_by=owner, status="synced", reply_to=source, sent_at=T0 + timedelta(days=1)
        )
        hidden = Message._base_manager.create(channel=other_channel, created_by=other, status="synced", sent_at=T0)
        edge = Edge._base_manager.create(created_by=owner, src=source, dst=reply, kind="quote")
        Edge._base_manager.create(created_by=owner, src=source, dst=hidden, kind="forward")
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        related = InboxRelated(inbox, f"relations:{source.sqid}")
        page = related.page()
        rows = page.rows
        assert related.summary().count == 2
        assert {row.id for row in rows} == {f"edge:{edge.sqid}", f"reply:{reply.sqid}"}
        assert {row.label for row in rows} == {"quote", "reply"}
        assert all(row.src_id == str(source.sqid) and row.dst_id == str(reply.sqid) for row in rows)
        assert [message.pk for message in page.messages] == sorted([source.pk, reply.pk])
        assert inbox.relation_kinds() == ["quote", "reply"]


def test_related_participants_list_the_message_sender_then_its_recipients():
    """The pane lists the sender from the message, as the pane token ``sender``, then the recipient rows."""
    owner = User.objects.create_user(audience="member", username="explorer-participants")
    other = User.objects.create_user(audience="member", username="explorer-participants-hidden")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        ada, bob = (
            Handle._base_manager.create(created_by=owner, platform="email", value=f"{name}@example.com",
                                        display_name=name.title())
            for name in ("ada", "bob")
        )
        hidden = Handle._base_manager.create(created_by=other, platform="email", value="hidden@example.com")
        message, unattributed, unsent = (
            Message._base_manager.create(
                channel=channel, created_by=owner, sender=sender, status="synced", direction="inbound", sent_at=T0,
            )
            for sender in (ada, hidden, None)
        )
        to, cc, unsent_to = (
            Recipient._base_manager.create(created_by=owner, message=row, handle=handle, role=role)
            for row, handle, role in ((message, bob, "to"), (message, hidden, "cc"), (unsent, bob, "to"))
        )
        for minutes, row in enumerate((to, cc)):
            Recipient._base_manager.filter(pk=row.pk).update(created_at=T0 + timedelta(minutes=minutes))
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        related = InboxRelated(inbox, f"participants:{message.sqid}")
        assert (related.summary().label, related.summary().count) == ("Participants", 3)
        page = related.page(oldest=True)
        assert [(row.id, row.label, row.role, row.handle) for row in page.rows] == [
            (f"sender:{message.sqid}", "Ada", "sender", ada),
            (str(to.sqid), "Bob", "to", bob),
            (str(cc.sqid), "Unavailable identity", "cc", None),
        ]
        assert (page.count, page.message_count) == (3, 3)
        # The sender leads either order; the recipients' window shifts past it.
        assert [row.id for row in related.page().rows] == [f"sender:{message.sqid}", str(cc.sqid), str(to.sqid)]
        assert [[row.id for row in related.page(page=number, size=1).rows] for number in (1, 2, 3, 4)] == [
            [f"sender:{message.sqid}"], [str(cc.sqid)], [str(to.sqid)], [],
        ]
        assert [[row.id for row in related.page(oldest=True, page=number, size=2).rows] for number in (1, 2, 3)] == [
            [f"sender:{message.sqid}", str(to.sqid)], [str(cc.sqid)], [],
        ]
        # A message without a sender lists its recipients alone.
        recipients_only = InboxRelated(inbox, f"participants:{unsent.sqid}")
        assert recipients_only.summary().count == 1
        assert [(row.id, row.label, row.role) for row in recipients_only.page().rows] == [
            (str(unsent_to.sqid), "Bob", "to"),
        ]
        assert recipients_only.page(page=2, size=1).rows == []
        for text, expected in (("ada", f"sender:{message.sqid}"), ("bob", str(to.sqid))):
            searched = related.page(text=text)
            assert ([row.id for row in searched.rows], searched.count, searched.message_count) == ([expected], 1, 3)
        # An unreadable sender is listed without its identity and never matches a search.
        hidden_sender = InboxRelated(inbox, f"participants:{unattributed.sqid}")
        assert [(row.id, row.label, row.role, row.handle) for row in hidden_sender.page().rows] == [
            (f"sender:{unattributed.sqid}", "Unavailable identity", "sender", None),
        ]
        assert hidden_sender.page(text="hidden").count == 0


def test_related_handles_rows_carry_no_role_and_keep_their_handles_platform():
    """A Handles row's role is empty: the platform is its handle's own, so ``role`` holds one vocabulary."""
    owner = User.objects.create_user(audience="member", username="explorer-handles")
    make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed party handles"):
        party = Party._base_manager.create(created_by=owner, display_name="Ada")
        email, phone = (
            Handle._base_manager.create(
                created_by=owner, platform=platform, value=value, party=party, party_link_confirmed=True,
            )
            for platform, value in (("email", "ada@example.com"), ("whatsapp", "+15550001"))
        )
    with actor_context(owner):
        related = InboxRelated(Message.objects.all().explorer(), f"handles:{party.sqid}")
        assert sorted((row.id, row.role, row.handle.platform) for row in related.page().rows) == sorted([
            (str(email.sqid), "", "email"), (str(phone.sqid), "", "whatsapp"),
        ])


def test_unreadable_thread_is_not_exposed_as_a_group():
    owner = User.objects.create_user(audience="member", username="explorer-readable")
    other = User.objects.create_user(audience="member", username="explorer-hidden-thread")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        thread = Thread._base_manager.create(created_by=other)
        message = Message._base_manager.create(
            channel=channel, created_by=owner, thread=thread, status="synced", sent_at=T0
        )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        results = InboxResults(inbox, inbox.messages, InboxResultOptions())
        groups = results.groups("conversation").page()
        assert not groups.rows
        assert results.page().count == 0
        assert not inbox.messages.filter(pk=message.pk).exists()
        with pytest.raises(ValueError, match="Conversation unavailable"):
            results.page(scope=InboxGroupScope(axis="conversation", value=f"thread:{thread.sqid}"))


def test_merged_threads_group_under_their_readable_survivor():
    owner = User.objects.create_user(audience="member", username="explorer-merged-threads")
    other = User.objects.create_user(audience="member", username="explorer-merged-hidden")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed merged conversations"):
        survivor = Thread._base_manager.create(created_by=owner, channel=channel, platform="email")
        # Redirects retain their own audiences; only readable copies enter the group.
        hidden = Thread._base_manager.create(created_by=other, merged_into=survivor)
        visible = Thread._base_manager.create(created_by=owner, channel=channel, merged_into=survivor)
        # A readable redirect whose survivor is unreadable stays its own conversation.
        unreadable_survivor = Thread._base_manager.create(created_by=other)
        stranded = Thread._base_manager.create(created_by=owner, channel=channel, merged_into=unreadable_survivor)
        for index, thread in enumerate((survivor, hidden, visible, stranded)):
            Message._base_manager.create(
                channel=channel, created_by=owner, thread=thread, status="synced", sent_at=T0 + timedelta(days=index)
            )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        results = InboxResults(inbox, inbox.messages, InboxResultOptions())
        groups = results.groups("conversation").page()
        assert [(row.value, row.count) for row in groups.rows] == [
            (f"thread:{stranded.sqid}", 1), (f"thread:{survivor.sqid}", 2),
        ]
        assert groups.message_count == 3
        survivor_scope = InboxGroupScope(axis="conversation", value=f"thread:{survivor.sqid}")
        assert results.page(scope=survivor_scope).count == 2
        carried = results.group_page("conversation", leaf_size=5)
        assert [len(row.rows) for row in carried.rows] == [1, 2]
        stranded_scope = InboxGroupScope(axis="conversation", value=f"thread:{stranded.sqid}")
        assert results.page(scope=stranded_scope).count == 1
        # A redirect under a readable survivor is not a conversation key of its own.
        for redirect in (hidden, visible):
            with pytest.raises(ValueError, match="Conversation unavailable"):
                results.page(scope=InboxGroupScope(axis="conversation", value=f"thread:{redirect.sqid}"))


def test_live_schema_projects_sections_and_independent_message():
    owner = User.objects.create_user(audience="member", username="explorer-schema")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        handle = Handle._base_manager.create(created_by=owner, value="sender@example.com", platform="email")
        message = Message._base_manager.create(
            channel=channel,
            created_by=owner, sender=handle, status="synced", direction="inbound", sent_at=T0
        )
    request = graphql_request(owner)
    result = execute_schema(
        _schema(),
        """query($id: ID!) {
      inbox_senders { count rows { id count handle { id value } } }
      inbox_navigator { count rows { id label count handle { id } thread { id } } }
      inbox_navigator_groups(axis: "platform") { count record_count rows { value label count } }
      inbox_results { count message_count rows { id latest message_id } messages { id } }
      inbox_result_groups(axis: "day") { count record_count rows { value label count } }
      carried_results: inbox_result_groups(axis: "conversation", leaf_size: 3) {
        rows { value rows { message_id } } messages { id }
      }
      carried_navigator: inbox_navigator_groups(axis: "platform", leaf_size: 2) { rows { value rows { id } } }
      inbox_message(id: $id, coverage: {platforms: ["slack"]}) {
        matches message { id starred } uses { part_id target count }
      }
    }""",
        {"id": str(message.sqid)},
        request=request,
    )
    data = result_data(result)
    assert data["inbox_results"]["rows"][0]["message_id"] == str(message.sqid)
    assert data["inbox_results"]["messages"] == [{"id": str(message.sqid)}]
    assert data["carried_results"]["rows"][0]["rows"] == [{"message_id": str(message.sqid)}]
    assert data["carried_results"]["messages"] == [{"id": str(message.sqid)}]
    assert data["carried_navigator"]["rows"][0]["rows"] == [{"id": f"handle:{handle.sqid}"}]
    assert data["inbox_senders"]["count"] == 1
    assert data["inbox_navigator"]["rows"][0]["label"] == "sender@example.com"
    assert data["inbox_navigator_groups"]["record_count"] == 1
    assert data["inbox_message"]["matches"] is False
    starred = result_data(
        execute_schema(
            _schema(),
            """mutation($id: ID!) {
      set_inbox_message_starred(id: $id, starred: true) { id starred }
    }""",
            {"id": str(message.sqid)},
            request=request,
        )
    )
    assert starred["set_inbox_message_starred"]["starred"] is True


def test_day_content_and_navigator_group_pages_carry_their_first_pages():
    owner = User.objects.create_user(audience="member", username="explorer-carried-pages")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        handle = Handle._base_manager.create(created_by=owner, value="sender@example.com", platform="email")
        fragment = Fragment.objects.upsert(text="shared carried text", created_by_id=owner.pk)
        for index, (platform, sent_at) in enumerate(
            (("email", T0), ("email", T0 + timedelta(hours=1)), ("slack", T0 + timedelta(days=1)))
        ):
            message = Message._base_manager.create(
                channel=channel, created_by=owner, sender=handle, status="synced", direction="inbound",
                platform=platform, sent_at=sent_at,
            )
            Part._base_manager.create(created_by=owner, message=message, role="body", fragment=fragment, position=index)
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        for options, axis in (
            (InboxResultOptions(lens="timeline"), "day"),
            (InboxResultOptions(lens="timeline"), "platform"),
            (InboxResultOptions(lens="text"), "platform"),
        ):
            results = InboxResults(inbox, inbox.messages, options)
            carried = results.group_page(axis, leaf_size=1)
            assert carried.rows
            for row in carried.rows:
                expected = results.page(scope=InboxGroupScope(axis=axis, value=row.value), size=1)
                assert [result.id for result in row.rows] == [result.id for result in expected.rows]
            named = {result.message_id for row in carried.rows for result in row.rows}
            assert {str(message.sqid) for message in carried.messages} == named
        assert InboxResults(inbox, inbox.messages, InboxResultOptions()).group_page("platform").messages.count() == 0
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        groups = navigator.group_page("platform", leaf_size=2)
        assert [row.value for row in groups.rows] == ["email", "slack"]
        for row in groups.rows:
            expected = navigator.page(scope=InboxGroupScope(axis="platform", value=row.value), size=2)
            assert [identity.id for identity in row.rows] == [identity.id for identity in expected.rows]


def test_result_page_loads_each_message_relation_once():
    owner = User.objects.create_user(audience="member", username="explorer-page-relations")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        handle = Handle._base_manager.create(created_by=owner, value="sender@example.com", platform="email")
        title = Fragment.objects.upsert(text="A conversation", created_by_id=owner.pk)

    def seed(count: int, start: int) -> None:
        with system_context(reason="fixtures.load"):
            for index in range(start, start + count):
                thread = Thread._base_manager.create(created_by=owner, channel=channel, title=title, platform="email")
                message = Message._base_manager.create(
                    channel=channel, created_by=owner, sender=handle, thread=thread, status="synced",
                    direction="inbound", sent_at=T0 + timedelta(days=index),
                )
                Part._base_manager.create(created_by=owner, message=message, role="title", fragment=title, position=0)

    query = """{
      inbox_results(options: {lens: "timeline"}) {
        count rows { id message_id }
        messages { id title sender { id display_name } thread { id title { text } } channel { id display_name } }
      }
    }"""
    request = graphql_request(owner)

    def statements() -> int:
        with CaptureQueriesContext(connection) as captured:
            data = result_data(execute_schema(_schema(), query, request=request))
        assert len(data["inbox_results"]["messages"]) == data["inbox_results"]["count"]
        assert all(message["title"] == "A conversation" for message in data["inbox_results"]["messages"])
        assert all(
            message["channel"]["display_name"] == "Explorer-Page-Relations (connected)"
            for message in data["inbox_results"]["messages"]
        )
        return len(captured)

    seed(1, 0)
    statements()  # warm per-process schema and policy caches
    one = statements()
    seed(3, 1)
    # Rows name their messages; the page loads each selected relation once.
    assert statements() == one


def test_transcript_anchor_is_bounded_and_can_continue_both_directions():
    owner = User.objects.create_user(audience="member", username="explorer-anchor")
    with system_context(reason="seed anchored transcript"):
        thread = Thread._base_manager.create(created_by=owner)
        rows = [
            Message._base_manager.create(
                created_by=owner, thread=thread, status="synced", sent_at=T0 + timedelta(minutes=index)
            )
            for index in range(100)
        ]
    with actor_context(owner):
        queryset = Message.objects.inbox().for_thread(thread)
        options = {"scope": ("thread", str(thread.sqid)), "limit": 10}
        page = queryset.feed_page(anchor=f"message:{rows[40].sqid}", **options)
        assert [row.pk for row in page.rows] == [row.pk for row in rows[36:46][::-1]]
        assert page.count == 100 and page.has_older and page.has_newer
        newer = queryset.feed_page(after_cursor=page.newer_cursor, **options)
        older = queryset.feed_page(before_cursor=page.older_cursor, **options)
        assert [row.pk for row in newer.rows] == [row.pk for row in rows[46:56][::-1]]
        assert [row.pk for row in older.rows] == [row.pk for row in rows[26:36][::-1]]
        with pytest.raises(ValueError, match="unavailable"):
            queryset.feed_page(anchor="message:msg_invalid", **options)


def test_transcript_matches_navigate_without_filtering_full_context():
    owner = User.objects.create_user(audience="member", username="explorer-transcript")
    outsider = User.objects.create_user(audience="member", username="explorer-transcript-hidden")
    outsider_channel = make_integration(outsider.username, model=Channel, owner=outsider)
    with system_context(reason="seed transcript matches"):
        thread = Thread._base_manager.create(created_by=owner, modality="direct")
        messages = [
            Message._base_manager.create(
                created_by=owner,
                thread=thread,
                status="synced",
                sent_at=T0 + timedelta(minutes=i),
                direction="inbound" if i % 2 == 0 else "outbound",
            )
            for i in range(5)
        ]
        hidden = Message._base_manager.create(
            channel=outsider_channel, created_by=outsider, status="synced", sent_at=T0
        )
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        matching = inbox.matching(inbox.messages, InboxSearch(direction="inbound"))
        transcript = InboxTranscript(inbox, matching, thread.public_id)
        result = transcript.matches(
            visible=[message.public_id for message in messages] + [hidden.public_id], at=messages[2].public_id
        )
        assert result.total == 5
        assert result.count == 3
        assert set(result.visible) == {message.public_id for message in messages[::2]}
        assert result.previous == messages[0].public_id
        assert result.next == messages[4].public_id
        outside = transcript.matches(visible=[], at=messages[1].public_id)
        assert outside.previous == messages[0].public_id
        assert outside.next == messages[2].public_id
        with pytest.raises(ValueError, match="unavailable"):
            transcript.matches(visible=[], at=hidden.public_id)


def test_navigator_selection_label_is_independent_of_finder_and_read_gated():
    owner = User.objects.create_user(audience="member", username="explorer-selection")
    outsider = User.objects.create_user(audience="member", username="explorer-selection-hidden")
    with system_context(reason="seed independent selection"):
        handle = Handle._base_manager.create(
            created_by=owner, platform="email", value="ada@example.com", display_name="Ada"
        )
        hidden = Handle._base_manager.create(created_by=outsider, platform="email", value="hidden@example.com")
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        selected = inbox.selection(sender=f"handle:{handle.public_id}")
        assert selected.label == "Ada"
        assert selected.handle == handle
        with pytest.raises(BadRequest, match="unavailable"):
            inbox.selection(sender=f"handle:{hidden.public_id}")


@pytest.mark.parametrize(
    ("field", "arguments", "message"),
    [
        ("inbox_selection", {"sender": "handle:any", "circle": "any"}, "Choose one sender or one circle."),
        ("inbox_results", {"sender": "handle:any", "circle": "any"}, "Choose one sender or one circle."),
        ("inbox_selection", {"sender": "thread:any"}, "Unknown sender selection."),
        ("inbox_selection", {"sender": "hidden handle"}, "Sender unavailable."),
        ("inbox_selection", {"circle": "hidden circle"}, "Circle unavailable."),
    ],
)
def test_a_refused_selection_reaches_the_client_as_its_message(field, arguments, message):
    """A selection the client must change answers its own words, never the masked unexpected error."""

    owner = User.objects.create_user(audience="member", username="explorer-refused-selection")
    outsider = User.objects.create_user(audience="member", username="explorer-refused-selection-hidden")
    with system_context(reason="seed unreadable selections"):
        handle = Handle._base_manager.create(created_by=outsider, platform="email", value="hidden@example.com")
        circle = apps.get_model("parties", "Circle").objects.create(created_by=outsider, name="Hidden")
    hidden = {"hidden handle": f"handle:{handle.public_id}", "hidden circle": circle.public_id}
    selection = "count" if field == "inbox_results" else "id"
    result = execute_schema(
        _schema(),
        f"query($sender: String!, $circle: String!) {{ {field}(sender: $sender, circle: $circle) {{ {selection} }} }}",
        {"sender": "", "circle": "", **{key: hidden.get(value, value) for key, value in arguments.items()}},
        request=graphql_request(owner),
    )
    assert [(error.message, error.extensions) for error in result.errors or []] == [
        (message, {"code": "BAD_USER_INPUT"}),
    ]


def test_fading_is_a_persisted_viewer_relative_fact_not_message_age():
    owner = User.objects.create_user(audience="member", username="explorer-fading")
    Person = apps.get_model("parties", "Person")
    Tie = apps.get_model("nexus", "Tie")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="fixtures.load"):
        viewer = Person._base_manager.create(created_by=owner, user=owner, display_name="Viewer")
        targets = [
            Party._base_manager.create(created_by=owner, display_name=name)
            for name in ("Fading", "Active", "Unrelated")
        ]
        for index, party in enumerate(targets):
            handle = Handle._base_manager.create(
                created_by=owner,
                platform="email",
                value=f"fading{index}@example.com",
                party=party,
                party_link_confirmed=True,
            )
            Message._base_manager.create(
                channel=channel,
                created_by=owner,
                sender=handle,
                status="synced",
                direction="inbound",
                sent_at=T0 + timedelta(days=100 if index == 0 else 0),
            )
        Tie._base_manager.create(party_a=viewer, party_b=targets[0], is_fading=True)
        Tie._base_manager.create(party_a=viewer, party_b=targets[1], is_fading=False)
        Tie._base_manager.create(party_a=targets[1], party_b=targets[2], is_fading=True)
    with actor_context(owner):
        navigator = NexusInboxNavigator(Message.objects.all(), InboxCoverage(), NexusInboxNavigatorOptions(fading=True))
        assert [(row.id, row.count) for row in navigator.page().rows] == [(f"party:{targets[0].sqid}", 1)]


def test_organization_groups_use_current_readable_edges_and_distinct_root_totals():
    owner = User.objects.create_user(audience="member", username="explorer-organizations")
    stranger = User.objects.create_user(audience="member", username="explorer-private-organization")
    Organization = apps.get_model("parties", "Organization")
    Relationship = apps.get_model("parties", "Relationship")
    Kind = apps.get_model("parties", "RelationshipKind")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed organization memberships"):
        kind = Kind._base_manager.create(slug="explorer-member", name="Member")
        party = Party._base_manager.create(created_by=owner, display_name="Member")
        handle = Handle._base_manager.create(
            created_by=owner, platform="email", value="member@example.com", party=party, party_link_confirmed=True
        )
        Message._base_manager.create(
            channel=channel, created_by=owner, sender=handle, direction="inbound", status="synced", sent_at=T0
        )
        organizations = [
            Organization._base_manager.create(
                created_by=owner if index < 3 else stranger, display_name=f"Organization {index}"
            )
            for index in range(4)
        ]
        for index, organization in enumerate(organizations):
            Relationship._base_manager.create(
                created_by=owner,
                party=party,
                other_party=organization,
                kind=kind,
                ended_at=date(2025, 1, 1) if index == 2 else None,
            )
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        groups = navigator.groups("organization").page(size=1)
        assert (groups.count, groups.record_count, groups.message_count) == (2, 1, 1)
        assert groups.rows[0].value == str(organizations[0].sqid)
        assert navigator.groups("organization").page(page=2, size=1).rows[0].value == str(organizations[1].sqid)
        assert navigator.page(scope=InboxGroupScope(axis="organization", value=str(organizations[0].sqid))).count == 1


def test_group_chat_buckets_keep_coverage_totals_without_misclassifying_direct_activity():
    owner = User.objects.create_user(audience="member", username="explorer-group-direct")
    channel = make_integration(owner.username, model=Channel, owner=owner)
    with system_context(reason="seed covered group and direct activity"):
        handle = Handle._base_manager.create(created_by=owner, platform="email", value="group@example.com")
        group = Thread._base_manager.create(created_by=owner, modality="group")
        for thread in (group, None):
            Message._base_manager.create(
                channel=channel,
                created_by=owner, thread=thread, sender=handle, direction="inbound", status="synced", sent_at=T0
            )
    with actor_context(owner):
        navigator = InboxNavigator(Message.objects.all(), InboxCoverage(), InboxNavigatorOptions())
        groups = navigator.groups("group").page()
        assert (groups.count, groups.record_count, groups.message_count) == (1, 1, 2)
        assert groups.rows[0].message_count == 1
        assert navigator.page(scope=InboxGroupScope(axis="group", value=None)).count == 0


def test_status_feeds_are_explicit_coverage_and_never_named_after_unrelated_authors():
    owner = User.objects.create_user(audience="member", username="status-owner")
    hidden = User.objects.create_user(audience="member", username="status-hidden")
    account = make_integration(owner.username, model=Channel, owner=owner)
    private_account = make_integration(hidden.username, model=Channel, owner=hidden)
    with system_context(reason="seed shared status feed and actual conversation"):
        feed = Thread._base_manager.create(created_by=owner, channel=account, platform="whatsapp", modality="status")
        chat = Thread._base_manager.create(created_by=owner, channel=account, platform="whatsapp", modality="direct")
        hidden_feed = Thread._base_manager.create(
            created_by=hidden, channel=private_account, platform="whatsapp", modality="status")
        authors = [Handle._base_manager.create(platform="whatsapp", value=value, display_name=name, created_by=owner)
                   for value, name in [("+4917000001", "Ada"), ("+4917000002", "Bob")]]
        updates = [Message._base_manager.create(created_by=owner, channel=account, thread=feed,
                   platform="whatsapp", sender=author, status="synced", sent_at=T0) for author in authors]
        direct = Message._base_manager.create(created_by=owner, channel=account, thread=chat, platform="whatsapp",
                                              sender=authors[0], status="synced", sent_at=T0)
        Message._base_manager.create(created_by=hidden, channel=private_account, thread=hidden_feed,
                                     platform="whatsapp", status="synced", sent_at=T0)
    with actor_context(owner):
        inbox = Message.objects.all().explorer()
        assert set(inbox.coverage(InboxCoverage()).values_list("pk", flat=True)) == {direct.pk}
        for kinds in (["direct"], ["group"], ["other"]):
            assert not inbox.coverage(InboxCoverage(kinds=kinds)).filter(thread=feed).exists()
        updates_scope = inbox.coverage(InboxCoverage(kinds=["updates"], accounts=[account.sqid]))
        assert set(updates_scope.values_list("pk", flat=True)) == {row.pk for row in updates}
        assert Thread.objects.filter(pk=feed.pk).conversation_labels() == {feed.pk: "Status updates"}
        groups = InboxResults(inbox, updates_scope, InboxResultOptions()).groups("conversation").page()
        assert [(row.label, row.modality, row.account, row.count) for row in groups.rows] == [
            ("Status updates", "status", account.display_name, 2)]
        assert set(inbox.coverage(InboxCoverage(kinds=["direct", "updates"])).values_list("pk", flat=True)) == {
            direct.pk, *(row.pk for row in updates)}
        assert not inbox.coverage(InboxCoverage(kinds=["updates"], after=T0 + timedelta(days=1))).exists()
