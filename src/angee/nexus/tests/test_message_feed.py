"""Native message-feed cursors and Nexus record-timeline scopes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from datetime import timezone as datetime_timezone
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context
from rebac.backends import backend

from angee.base.testing.permissions import grant_test_relation as _grant
from angee.graphql.testing.documents import execute_schema, graphql_request, result_data
from angee.nexus.tests.fixtures import console_schema as _schema
from angee.nexus.timeline import CorrespondenceKind
from angee.timeline.testing import read_timeline

Backend = apps.get_model("storage", "Backend")
Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Fragment = apps.get_model("messaging", "Fragment")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
MimeType = apps.get_model("storage", "MimeType")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")
Page = apps.get_model("knowledge", "Page")
Vault = apps.get_model("knowledge", "Vault")
Reaction = apps.get_model("messaging", "Reaction")
Recipient = apps.get_model("messaging", "Recipient")
Thread = apps.get_model("messaging", "Thread")

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 1, 10, 12, tzinfo=UTC)
User = get_user_model()


def _messages(owner: Any, *, size: int = 5, thread: Any = None) -> tuple[Any, list[Any]]:
    """Seed equal send times in an existing thread or a new owner-visible one."""

    with system_context(reason="fixtures.load"):
        if thread is None:
            thread = Thread._base_manager.create(created_by=owner, platform="email")
        rows = [
            Message._base_manager.create(
                thread=thread,
                created_by=owner,
                platform="email",
                sent_at=T0,
                preview=f"needle {index}",
                external_id=f"feed-{thread.pk}-{index}",
            )
            for index in range(size)
        ]
    return thread, rows




def _query(
    kind: str,
    owner: Any,
    root: Any,
    *,
    selection: str = "id preview sent_at created_at feed_order_key",
    **variables: Any,
) -> Any:
    """Execute the real composed GraphQL field under its current request actor."""

    request = graphql_request(owner)
    return execute_schema(
        _schema(),
        f"""
        query Feed(
          $root: ID!, $before: String, $after: String, $through: String, $limit: Int!, $search: String!
        ) {{
          page: {kind}_message_feed(
            {kind}_id: $root, before_cursor: $before, after_cursor: $after,
            through_cursor: $through, limit: $limit, search: $search
          ) {{
            messages {{ {selection} }}
            count older_cursor newer_cursor has_older has_newer has_more_in_window has_older_than_through
          }}
        }}
        """,
        {"root": str(root.sqid), "before": None, "after": None, "through": None, "limit": 2, "search": "", **variables},
        request=request,
    )


def _page(kind: str, owner: Any, root: Any, **variables: Any) -> dict[str, Any]:
    return result_data(_query(kind, owner, root, **variables))["page"]


def _ids(page: dict[str, Any]) -> list[str]:
    return [row["id"] for row in page["messages"]]


def test_equal_timestamps_traverse_both_directions_without_gaps() -> None:
    """Database PK breaks a page boundary containing only equal timestamps."""

    owner = User.objects.create_user(audience="member", username="feed-ties")
    thread, rows = _messages(owner)
    first = _page("thread", owner, thread)
    second = _page("thread", owner, thread, before=first["older_cursor"])
    third = _page("thread", owner, thread, before=second["older_cursor"])
    newer = _page("thread", owner, thread, after=third["newer_cursor"])
    newest = _page("thread", owner, thread, after=newer["newer_cursor"])

    assert _ids(first) == [str(row.sqid) for row in rows[4:2:-1]]
    assert _ids(second) == [str(row.sqid) for row in rows[2:0:-1]]
    assert _ids(third) == [str(rows[0].sqid)]
    assert _ids(newer) == _ids(second)
    assert _ids(newest) == _ids(first)
    assert first["count"] == second["count"] == third["count"] == 5
    assert (first["has_older"], first["has_newer"]) == (True, False)
    assert (second["has_older"], second["has_newer"]) == (True, True)
    assert (third["has_older"], third["has_newer"]) == (False, True)
    assert not _page("thread", owner, thread, before=third["older_cursor"])["messages"]


def test_null_sent_times_share_the_same_stable_coalesced_order() -> None:
    """A full page of null sent times still has a strictly advancing cursor."""

    owner = User.objects.create_user(audience="member", username="feed-null")
    thread, rows = _messages(owner)
    with system_context(reason="fixtures.load"):
        Message._base_manager.filter(thread=thread).update(sent_at=None, created_at=T0)
        Message._base_manager.filter(pk=rows[1].pk).update(sent_at=T0 + timedelta(days=1))
    first = _page("thread", owner, thread)
    second = _page("thread", owner, thread, before=first["older_cursor"])
    third = _page("thread", owner, thread, before=second["older_cursor"])

    assert _ids(first) + _ids(second) + _ids(third) == [str(rows[index].sqid) for index in (1, 4, 3, 2, 0)]
    assert first["older_cursor"] and second["older_cursor"]


@pytest.mark.parametrize("change", ["delete", "edit", "revoke", "move"])
def test_cursor_position_survives_anchor_changes(change: str) -> None:
    """Continuation uses the signed tuple after an anchor is gone or moved."""

    owner = User.objects.create_user(audience="member", username=f"feed-anchor-{change}")
    other = User.objects.create_user(audience="member", username=f"feed-other-{change}")
    thread, rows = _messages(owner)
    first = _page("thread", owner, thread)
    anchor = rows[3]
    with system_context(reason="fixtures.load"):
        if change == "delete":
            anchor.delete()
        elif change == "edit":
            Message._base_manager.filter(pk=anchor.pk).update(sent_at=T0 - timedelta(days=1))
        elif change == "revoke":
            private = Thread._base_manager.create(created_by=other, platform="email")
            Message.objects._bind_source_thread(anchor, private, locked_files=frozenset())
        else:
            elsewhere = Thread._base_manager.create(created_by=owner, platform="email")
            Message.objects._bind_source_thread(anchor, elsewhere, locked_files=frozenset())
    second = _page("thread", owner, thread, before=first["older_cursor"])
    assert _ids(second) == [str(rows[2].sqid), str(rows[1].sqid)]


@pytest.mark.parametrize("change", ["tamper", "root", "search", "actor", "direction", "empty"])
def test_cursor_rejects_different_scope_or_invalid_input(change: str) -> None:
    """A cursor is signed for one actor/root/search and one boundary direction."""

    owner = User.objects.create_user(audience="member", username=f"feed-cursor-{change}")
    thread, rows = _messages(owner)
    first = _page("thread", owner, thread)
    cursor = first["older_cursor"]
    options: dict[str, Any] = {"before": cursor}
    if change == "tamper":
        options["before"] = cursor + "x"
    elif change == "root":
        thread, _ = _messages(owner)
    elif change == "search":
        options["search"] = "needle"
    elif change == "actor":
        reader = User.objects.create_user(audience="member", username="feed-cursor-reader")
        _grant(thread, "viewer", reader)
        owner = reader
    elif change == "direction":
        options["after"] = cursor
    else:
        options["before"] = ""
    result = _query("thread", owner, thread, **options)
    assert result.errors
    assert result.data is None
    # The schema's existing unexpected-error boundary masks resolver ValueErrors.
    assert result.errors[0].message == "An unexpected error occurred."
    assert result.errors[0].extensions == {"code": "INTERNAL"}


def test_search_cursor_uses_the_same_normalized_predicate() -> None:
    """Whitespace normalization does not fork identical search scopes."""

    owner = User.objects.create_user(audience="member", username="feed-search")
    thread, rows = _messages(owner)
    first = _page("thread", owner, thread, search="  needle\t")
    second = _page("thread", owner, thread, search="needle", before=first["older_cursor"])
    assert _ids(second) == [str(rows[2].sqid), str(rows[1].sqid)]


def test_feed_deduplicates_search_matches_without_distinct_on_plain_reads() -> None:
    owner = User.objects.create_user(audience="member", username="feed-search-duplicates")
    thread, rows = _messages(owner, size=2)
    with system_context(reason="fixtures.load"):
        for index in range(3):
            Part._base_manager.create(created_by=owner, message=rows[0], name=f"needle-{index}.txt")
    with actor_context(owner):
        plain = Message.objects.filter(thread=thread).for_feed()
        searched = Message.objects.filter(thread=thread).for_feed("needle")
        assert not plain.query.distinct
        assert plain.count() == searched.count() == 2
        assert len(list(searched)) == 2


def test_each_page_rechecks_message_and_root_permissions() -> None:
    """An existing cursor neither grants message access nor keeps a root readable."""

    owner = User.objects.create_user(audience="member", username="feed-permissions")
    other = User.objects.create_user(audience="member", username="feed-permissions-other")
    thread, rows = _messages(owner)
    first = _page("thread", owner, thread)
    with system_context(reason="fixtures.load"):
        private = Thread._base_manager.create(created_by=other, platform="email")
        Message.objects._bind_source_thread(rows[2], private, locked_files=frozenset())
    second = _page("thread", owner, thread, before=first["older_cursor"])
    assert _ids(second) == [str(rows[1].sqid), str(rows[0].sqid)]
    assert second["count"] == 4
    thread.with_actor(owner).transfer_ownership(other)
    assert thread.created_by_id == owner.pk
    assert _query("thread", owner, thread, before=first["older_cursor"]).errors


def test_record_chatter_never_enters_the_inbox_thread_feed() -> None:
    """Even a readable record-attached thread stays behind its record gate."""

    owner = User.objects.create_user(audience="member", username="feed-record")
    with actor_context(owner):
        record = Page.objects.create(vault=Vault.objects.create(name="Private", owner=owner), title="Private record")
        thread, _ = _messages(owner, thread=record.message_thread())
    with actor_context(owner):
        assert Thread.objects.filter(pk=thread.pk).exists()
    assert _query("thread", owner, thread).errors


def _party_scope(owner: Any, rows: list[Any]) -> tuple[Any, Any, Any]:
    """Address the rows to a party's handle and give the party a visible circle membership."""

    with system_context(reason="fixtures.load"):
        party = Party._base_manager.create(display_name="Feed party", created_by=owner)
        handle = Handle._base_manager.create(
            platform="email",
            value=f"party-{party.pk}@example.com",
            party=party,
            created_by=owner,
        )
        for row in rows:
            Recipient._base_manager.create(
                message=row,
                handle=handle,
                role="to",
                created_by=owner,
            )
        circle = Circle._base_manager.create(name="Feed circle", created_by=owner)
        member = CircleMember._base_manager.create(circle=circle, party=party, created_by=owner, is_confirmed=True)
    return party, circle, member


def _correspondence_page(owner: Any, record: Any, **variables: Any) -> dict[str, Any]:
    """Read current message membership without post-commit callbacks or repair."""
    return read_timeline(record, owner, kinds=[CorrespondenceKind.id], **variables)["timeline"]


@override_settings(ANGEE_TIMELINE_KINDS=["angee.nexus.timeline.timeline_kinds"])
def test_nexus_party_and_circle_use_record_timeline_pages() -> None:
    owner = User.objects.create_user(audience="member", username="feed-nexus")
    thread, rows = _messages(owner)
    party, circle, _ = _party_scope(owner, rows)
    party_page = _correspondence_page(owner, party, limit=2)
    circle_page = _correspondence_page(owner, circle, limit=2)
    expected = _ids(_page("thread", owner, thread))
    assert [row["target_id"] for row in party_page["entries"]] == expected
    assert [row["target_id"] for row in circle_page["entries"]] == expected
    assert party_page["entries"][0]["key"] != circle_page["entries"][0]["key"]
    older = _correspondence_page(owner, party, limit=2, before=party_page["next_before"])
    assert [row["target_id"] for row in older["entries"]] == [str(rows[2].sqid), str(rows[1].sqid)]


@override_settings(ANGEE_TIMELINE_KINDS=["angee.nexus.timeline.timeline_kinds"])
def test_nexus_circle_membership_is_rechecked_for_every_timeline_page() -> None:
    owner = User.objects.create_user(audience="member", username="feed-circle-membership")
    _, rows = _messages(owner)
    party, circle, member = _party_scope(owner, rows)
    first = _correspondence_page(owner, circle, limit=2)
    with system_context(reason="fixtures.load"):
        member.delete()
    second = _correspondence_page(owner, circle, before=first["next_before"])
    assert second["entries"] == []
    assert second["kinds"][0]["count"] == 0
    assert _correspondence_page(owner, party)["kinds"][0]["count"] == 5


@override_settings(ANGEE_TIMELINE_KINDS=["angee.nexus.timeline.timeline_kinds"])
def test_a_persons_circle_add_joins_the_circle_timeline_and_a_suggestion_waits_for_confirmation() -> None:
    owner = User.objects.create_user(audience="member", username="feed-circle-decisions")
    _, rows = _messages(owner)
    with system_context(reason="fixtures.load"):
        circle = Circle._base_manager.create(name="Decided circle", created_by=owner)
        added, suggested = (
            Party._base_manager.create(display_name=name, created_by=owner) for name in ("Added", "Suggested")
        )
        for party, addressed in ((added, rows[:2]), (suggested, rows[2:])):
            handle = Handle._base_manager.create(
                platform="email", value=f"decided-{party.pk}@example.com", party=party, created_by=owner,
            )
            for row in addressed:
                Recipient._base_manager.create(message=row, handle=handle, role="to", created_by=owner)
        suggestion = CircleMember._base_manager.create(
            circle=circle, party=suggested, confidence=0.4, created_by=owner,
        )

    def circle_count() -> int:
        return _correspondence_page(owner, circle)["kinds"][0]["count"]

    assert circle_count() == 0
    result = execute_schema(
        _schema(),
        """
        mutation AddCircleMember($circle: ID!, $party: ID!) {
          insert_circle_members_one(object: {circle: $circle, party: $party}) { is_confirmed }
        }
        """,
        {"circle": str(circle.sqid), "party": str(added.sqid)},
        request=graphql_request(owner),
    )
    assert result_data(result)["insert_circle_members_one"] == {"is_confirmed": True}
    assert circle_count() == 2
    with actor_context(owner):
        CircleMember.objects.get(pk=suggestion.pk).confirm()
    assert circle_count() == 5


@override_settings(ANGEE_TIMELINE_KINDS=["angee.nexus.timeline.timeline_kinds"])
def test_nexus_timeline_preserves_message_visibility_and_current_party_links() -> None:
    owner = User.objects.create_user(audience="member", username="feed-party-edges")
    other = User.objects.create_user(audience="member", username="feed-party-edges-other")
    thread, rows = _messages(owner)
    _, private_rows = _messages(other, size=1)
    party, _, _ = _party_scope(owner, [*rows, *private_rows])
    page = _correspondence_page(owner, party)
    assert [row["target_id"] for row in page["entries"]] == [str(row.sqid) for row in reversed(rows)]
    assert page["kinds"][0]["count"] == 5
    with system_context(reason="fixtures.load"):
        Handle._base_manager.filter(party=party).update(party=None)
    assert not _correspondence_page(owner, party)["entries"]
    assert _page("thread", owner, thread)["count"] == 5


def test_queryset_feed_clamps_native_page_size() -> None:
    """Caller limits remain bounded without changing the whole-scope count."""

    owner = User.objects.create_user(audience="member", username="feed-limits")
    thread, rows = _messages(owner, size=205)
    with actor_context(owner):
        query = Message.objects.inbox().for_thread(thread)
        scope = ("thread", str(thread.sqid))
        small = query.feed_page(scope=scope, limit=0)
        large = query.feed_page(scope=scope, limit=1000)
    assert len(list(small.rows)) == 1
    assert len(list(large.rows)) == 200
    assert large.count == len(rows)
    assert large.has_older


def _revalidate(
    kind: str,
    owner: Any,
    root: Any,
    ids: list[str],
    *,
    search: str = "",
    selection: str = "id preview sent_at created_at feed_order_key",
) -> Any:
    """Read the complete survivor partition through the composed schema."""

    request = graphql_request(owner)
    return execute_schema(
        _schema(),
        f"""query Revalidate($root: ID!, $ids: [ID!]!, $search: String!) {{
          result: {kind}_message_feed_revalidate({kind}_id: $root, ids: $ids, search: $search) {{
            messages {{ {selection} }} absent_ids
          }}
        }}""",
        {"root": str(root.sqid), "ids": ids, "search": search},
        request=request,
    )


def test_fixed_window_keeps_inclusive_lower_cut_and_separate_older_history() -> None:
    owner = User.objects.create_user(audience="member", username="feed-window")
    thread, rows = _messages(owner, size=8)
    first = _page("thread", owner, thread)
    cut = first["older_cursor"]
    window = _page("thread", owner, thread, through=cut, limit=1)
    assert _ids(window) == [str(rows[-1].sqid)]
    assert window["has_more_in_window"] and window["has_older_than_through"]
    tail = _page("thread", owner, thread, before=window["older_cursor"], through=cut, limit=1)
    assert _ids(tail) == [str(rows[-2].sqid)]
    assert not tail["has_more_in_window"]
    assert tail["has_older"] and tail["has_older_than_through"]
    with system_context(reason="fixtures.load"):
        Message._base_manager.filter(pk__in=[rows[-1].pk, rows[-2].pk]).delete()
    empty = _page("thread", owner, thread, through=cut)
    assert empty["messages"] == [] and empty["older_cursor"] is None
    assert not empty["has_more_in_window"] and empty["has_older_than_through"]
    assert _ids(_page("thread", owner, thread, before=cut)) == [str(rows[-3].sqid), str(rows[-4].sqid)]


def test_fixed_head_window_enumerates_all_arrivals_and_rejects_foreign_lower_cut() -> None:
    owner = User.objects.create_user(audience="member", username="feed-window-arrivals")
    thread, rows = _messages(owner)
    cut = _page("thread", owner, thread)["older_cursor"]
    with system_context(reason="fixtures.load"):
        arrivals = [
            Message._base_manager.create(thread=thread, created_by=owner, sent_at=T0 + timedelta(days=1))
            for _ in range(5)
        ]
    before = None
    collected = []
    while True:
        page = _page("thread", owner, thread, before=before, through=cut)
        collected.extend(_ids(page))
        if not page["has_more_in_window"]:
            break
        before = page["older_cursor"]
    assert collected == [str(row.sqid) for row in reversed(arrivals)] + [str(row.sqid) for row in rows[:2:-1]]
    other, _ = _messages(owner)
    assert _query("thread", owner, other, through=cut).errors
    assert _query("thread", owner, thread, after=cut, through=cut).errors


def test_revalidation_partitions_current_scope_search_and_moved_rows() -> None:
    kind = "thread"
    owner = User.objects.create_user(audience="member", username=f"feed-revalidate-{kind}")
    other = User.objects.create_user(audience="member", username=f"feed-revalidate-other-{kind}")
    thread, rows = _messages(owner)
    root = thread
    ids = [str(row.sqid) for row in rows]
    with system_context(reason="fixtures.load"):
        private = Thread._base_manager.create(created_by=other, platform="email")
        rows[0].delete()
        Message.objects._bind_source_thread(rows[1], private, locked_files=frozenset())
        Message._base_manager.filter(pk=rows[2].pk).update(preview="excluded")
        Message._base_manager.filter(pk=rows[3].pk).update(sent_at=T0 - timedelta(days=10), preview="needle moved")
    result = result_data(_revalidate(kind, owner, root, [*ids, ids[-1]], search="  needle\t"))["result"]
    assert _ids(result) == [ids[4], ids[3]]
    assert result["absent_ids"] == ids[:3]
    assert result["messages"][1]["preview"] == "needle moved"
    assert [row["feed_order_key"] for row in result["messages"]] == sorted(
        [row["feed_order_key"] for row in result["messages"]], reverse=True
    )
    root.with_actor(owner).transfer_ownership(other)
    assert root.created_by_id == owner.pk
    assert _revalidate(kind, owner, root, ids).errors


@override_settings(ANGEE_TIMELINE_KINDS=["angee.nexus.timeline.timeline_kinds"])
@pytest.mark.parametrize("kind", ["party", "circle"])
def test_nexus_timeline_rechecks_current_message_scope(kind: str) -> None:
    owner = User.objects.create_user(audience="member", username=f"timeline-current-{kind}")
    other = User.objects.create_user(audience="member", username=f"timeline-private-{kind}")
    _, rows = _messages(owner)
    party, circle, member = _party_scope(owner, rows)
    root = party if kind == "party" else circle
    assert _correspondence_page(owner, root)["kinds"][0]["count"] == 5
    with system_context(reason="fixtures.load"):
        private = Thread._base_manager.create(created_by=other, platform="email")
        rows[0].delete()
        Message.objects._bind_source_thread(rows[1], private, locked_files=frozenset())
    page = _correspondence_page(owner, root)
    assert [row["target_id"] for row in page["entries"]] == [str(row.sqid) for row in rows[:1:-1]]
    with system_context(reason="fixtures.load"):
        member.delete()
    assert not _correspondence_page(owner, circle)["entries"]
    assert _correspondence_page(owner, party)["kinds"][0]["count"] == 3


def test_revalidation_enforces_submitted_limit_and_empty_partition() -> None:
    owner = User.objects.create_user(audience="member", username="feed-revalidation-bound")
    thread, rows = _messages(owner)
    ids = [str(row.sqid) for row in rows]
    assert _revalidate("thread", owner, thread, [ids[0]] * 201).errors
    assert result_data(_revalidate("thread", owner, thread, []))["result"] == {"messages": [], "absent_ids": []}
    assert len(result_data(_revalidate("thread", owner, thread, [ids[0]] * 200))["result"]["messages"]) == 1


def test_order_key_preserves_full_pk_microseconds_timezone_and_null_send_order() -> None:
    rows = [
        Message(pk=pk, sent_at=at, created_at=T0)
        for pk, at in [
            (2**63 - 1, T0),
            (9, T0),
            (10, T0),
            (11, None),
            (12, (T0 + timedelta(microseconds=1)).astimezone(datetime_timezone(timedelta(hours=5)))),
        ]
    ]
    assert sorted(rows, key=lambda row: row.feed_order_key) == sorted(rows, key=lambda row: row.chronological_key)
    assert all(len(row.feed_order_key) == len(rows[0].feed_order_key) for row in rows)


@pytest.mark.parametrize("size", [50, 200, 1000])
def test_revalidation_sql_cost_with_native_authorization(size: int, capsys: Any) -> None:
    """Measure fresh-request native scope work and real transcript projections."""

    owner = User.objects.create_user(audience="member", username=f"feed-cost-{size}")
    with system_context(reason="fixtures.load"):
        thread = Thread._base_manager.create(created_by=owner, platform="email")
        party = Party._base_manager.create(display_name="Cost party", created_by=owner)
        handle = Handle._base_manager.create(
            platform="email", value=f"cost-{size}@example.com", party=party, created_by=owner
        )
        fragment = Fragment.objects.upsert(text=f"Cost fragment {size}", created_by_id=owner.pk)
        thread.title = fragment
        thread.save(update_fields=["title"])
        rows = Message._base_manager.bulk_create(
            [
                Message(
                    thread=thread,
                    sender=handle,
                    created_by=owner,
                    platform="email",
                    sent_at=T0,
                    preview=f"cost {index}",
                )
                for index in range(size)
            ]
        )
        storage_backend = Backend._base_manager.create(slug="feed-cost", backend_class="local")
        drive = Drive._base_manager.create(backend=storage_backend, slug="feed-cost", created_by=owner)
        mime, _ = MimeType._base_manager.get_or_create(
            mime_type="application/pdf", defaults={"category": "document", "label": "PDF"}
        )
        files = File._base_manager.bulk_create(
            [
                File(
                    drive=drive,
                    parent=thread,
                    owner=None,
                    mime_type=mime,
                    filename=f"{index}.pdf",
                    content_hash=f"{index:064x}",
                    storage_path=f"feed/{index}.pdf",
                    created_by=owner,
                )
                for index in range(size)
            ]
        )
        Part._base_manager.bulk_create(
            [Part(message=row, role="body", fragment=fragment, created_by=owner) for row in rows]
            + [
                Part(message=row, position=1, disposition="attachment", file=file, created_by=owner)
                for row, file in zip(rows, files, strict=True)
            ]
        )
        Reaction._base_manager.bulk_create(
            [Reaction(message=row, handle=handle, reaction="like", created_by=owner) for row in rows]
        )
    ids = [str(row.sqid) for row in rows]
    active_backend = backend()
    original = active_backend.accessible
    selection = """id feed_order_key preview direction message_type sent_at created_at
        sender { id display_name value party_link_confirmed party { display_name } }
        parts {
          id role disposition cid fragment { text }
          file { id filename title size_bytes url mime_type { mime_type label } }
        }
        reaction_groups { reaction count self_reacted handles { id display_name value } }
        thread { id title { text } }
    """
    before = None
    while True:
        discovery = _page("thread", owner, thread, before=before, limit=200)
        through = discovery["older_cursor"]
        if not discovery["has_older"]:
            break
        before = through
    for operation in ["revalidate", "window"]:
        for projection in ["id feed_order_key", selection]:
            calls = []

            def counted(**kwargs: Any) -> Any:
                result = list(original(**kwargs))
                calls.append({"resource": kwargs["resource_type"], "allowed": len(result)})
                return result

            returned = []
            before = None
            with (
                patch.object(active_backend, "accessible", side_effect=counted),
                CaptureQueriesContext(connection) as captured,
            ):
                for start in range(0, size, 200):
                    if operation == "revalidate":
                        result = result_data(
                            _revalidate(
                                "thread",
                                owner,
                                thread,
                                ids[start : start + 200],
                                selection=projection,
                            )
                        )["result"]
                        assert result["absent_ids"] == []
                    else:
                        result = _page(
                            "thread",
                            owner,
                            thread,
                            before=before,
                            through=through,
                            limit=200,
                            selection=projection,
                        )
                        before = result["older_cursor"]
                        assert result["has_more_in_window"] == (start + 200 < size)
                    assert len(result["messages"]) <= 200
                    if projection == selection:
                        for message in result["messages"]:
                            attachments = [part["file"] for part in message["parts"] if part["file"]]
                            assert len(attachments) == 1
                            assert attachments[0]["mime_type"] == {"mime_type": "application/pdf", "label": "PDF"}
                    returned.extend(_ids(result))
            assert set(returned) == set(ids) and len(returned) == size
            # Protected prefixes must retain both unprotected terminal lookups;
            # nested fragments and MIME types are one batched SELECT per request.
            for model in (Fragment, MimeType):
                table = connection.ops.quote_name(model._meta.db_table)
                reads = sum(f"FROM {table}" in query["sql"] for query in captured)
                assert reads <= (size + 199) // 200
            with capsys.disabled():
                print(
                    "FEED_SQL_COST "
                    + json.dumps(
                        {
                            "vendor": connection.vendor,
                            "retained": size,
                            "operation": operation,
                            "projection": "scalar" if projection == "id feed_order_key" else "full",
                            "requests": (size + 199) // 200,
                            "sql": len(captured),
                            "accessible": calls,
                        }
                    )
                )


def test_revalidation_projection_prefetch_preserves_related_permissions() -> None:
    """Parts and reactions inherit the readable message regardless of attribution."""

    owner = User.objects.create_user(audience="member", username="feed-prefetch-owner")
    other = User.objects.create_user(audience="member", username="feed-prefetch-other")
    thread, rows = _messages(owner, size=1)
    _, private_rows = _messages(other, size=1)
    with system_context(reason="fixtures.load"):
        fragment = Fragment.objects.upsert(text="Shared text", created_by_id=owner.pk)
        visible = Part._base_manager.create(message=rows[0], fragment=fragment, created_by=owner)
        inherited = Part._base_manager.create(message=rows[0], fragment=fragment, position=1, created_by=other)
        handle = Handle._base_manager.create(platform="email", value="reaction@example.com", created_by=owner)
        Reaction._base_manager.create(message=rows[0], handle=handle, reaction="visible", created_by=owner)
        Reaction._base_manager.create(message=rows[0], handle=handle, reaction="inherited", created_by=other)
        hidden = Part._base_manager.create(message=private_rows[0], fragment=fragment, created_by=owner)
        hidden_reaction = Reaction._base_manager.create(
            message=private_rows[0], handle=handle, reaction="hidden", created_by=owner
        )
    result = result_data(
        _revalidate(
            "thread",
            owner,
            thread,
            [str(rows[0].sqid), str(private_rows[0].sqid)],
            selection="id parts { id fragment { text } } reaction_groups { reaction count }",
        )
    )["result"]
    assert result["absent_ids"] == [str(private_rows[0].sqid)]
    assert not Part.objects.with_actor(owner).scoped().filter(pk=hidden.pk).exists()
    assert not Reaction.objects.with_actor(owner).scoped().filter(pk=hidden_reaction.pk).exists()
    assert result["messages"][0]["parts"] == [
        {"id": str(visible.sqid), "fragment": {"text": "Shared text"}},
        {"id": str(inherited.sqid), "fragment": {"text": "Shared text"}},
    ]
    assert result["messages"][0]["reaction_groups"] == [
        {"reaction": "visible", "count": 1},
        {"reaction": "inherited", "count": 1},
    ]


def test_revalidation_keeps_record_attached_chatter_behind_its_record_gate() -> None:
    owner = User.objects.create_user(audience="member", username="feed-retained-record")
    with actor_context(owner):
        record = Page.objects.create(vault=Vault.objects.create(name="Private", owner=owner), title="Private record")
        thread, rows = _messages(owner, thread=record.message_thread())
    with actor_context(owner):
        assert Thread.objects.filter(pk=thread.pk).exists()
    assert _revalidate("thread", owner, thread, [str(row.sqid) for row in rows]).errors
