"""Tests for the posts overlay on top of messaging's ingest.

Posts reuses one messaging write path (a public post *is* a ``messaging.Message``)
and adds only the overlay it owns. These cases pin that owned surface: the atomic
API-unit ledger (:class:`~angee.posts.managers.QuotaManager`), the open/close
following edge (:class:`~angee.posts.managers.FeedFollowManager`), the rolled-up
:class:`~angee.posts.models.PostMetrics` an ingest overlays, and
:meth:`~angee.posts.models.Feed.sync` delegating to ``Message.objects.ingest`` under
the public-thread modality with the email quotation builder gated off. The concrete
test models (composed the way the composer folds each source model onto one runtime
table) and feed backend live in ``tests.conftest``.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from psycopg.errors import DeadlockDetected
from rebac import (
    RelationshipTuple,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.base.testing.tables import store_column
from angee.iam.testing import create_platform_admin, create_user
from angee.integrate import scheduler
from angee.integrate.streams import ApplyResult, StreamPage
from angee.integrate.testing.records import make_integration
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart
from angee.posts.backends import ParsedMetrics, ParsedPost, ParsedReaction
from angee.posts.models import ThreadPublic
from angee.posts.tests.backends import StubFeedBackend
from angee.provenance.statements import (
    SourceKind,
    StatementSourceMixin,
)

Channel = apps.get_model("messaging", "Channel")
Feed = apps.get_model("posts", "Feed")
FeedFollow = apps.get_model("posts", "FeedFollow")
Handle = apps.get_model("parties", "Handle")
Integration = apps.get_model("integrate", "Integration")
Message = apps.get_model("messaging", "Message")
MessageEdge = apps.get_model("messaging", "MessageEdge")
PostMetrics = apps.get_model("posts", "PostMetrics")
Quota = apps.get_model("posts", "Quota")
Reaction = apps.get_model("messaging", "Reaction")
Thread = apps.get_model("messaging", "Thread")

_AT = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def posts_tables() -> Iterator[None]:
    """Reset the feed backend after each test."""

    try:
        yield
    finally:
        StubFeedBackend.reset()


def _handle(value: str = "chan-1") -> Any:
    """Create one YouTube handle the posts following edge hangs off."""

    return Handle._base_manager.create(platform="youtube", value=value, display_name=value)


def _feed(slug: str = "feed") -> Any:
    """Create a Feed (an Integration child + Bridge) bound to the stub backend."""

    return make_integration(slug, model=Feed, backend_class="feed", feed_backend_class="stub")


@pytest.mark.django_db
def test_a_feed_is_an_import_statement_source(posts_tables: None) -> None:
    """What an import lands from a feed is the feed's assertion: its integration classifies as IMPORT."""

    del posts_tables
    with system_context(reason="test feed statement source"):
        feed = _feed("import-source")
        integration = Integration._base_manager.get(pk=feed.pk)
    assert StatementSourceMixin.source_kind_for(to_subject_ref(integration)) == SourceKind.IMPORT


def _post(
    external_id: str,
    *,
    text: str = "Body",
    subject: str = "Post",
    is_original_post: bool = True,
    subject_url: str = "",
    tags: tuple[str, ...] = (),
    metrics: ParsedMetrics | None = None,
) -> ParsedPost:
    """Build a neutral public ParsedPost with a single text body part."""

    return ParsedPost(
        message=ParsedMessage(
            external_id=external_id,
            platform="youtube",
            subject=subject,
            sender=ParsedHandle(platform="youtube", value="chan-1", display_name="Channel One"),
            sent_at=_AT,
            body=ParsedPart(type="text/plain", role="body", text=text),
        ),
        is_original_post=is_original_post,
        subject_url=subject_url,
        tags=tags,
        metrics=metrics,
    )


@pytest.mark.django_db
def test_feed_is_a_channel_with_one_concrete_bridge_kind(posts_tables: None) -> None:
    """The parent carries message access while Feed remains the sync capability."""

    del posts_tables
    with system_context(reason="test.posts.feed_channel_parent"):
        feed = _feed("channel-child")
        channel = Channel._base_manager.get(pk=feed.pk)
        integration = Integration._base_manager.get(pk=feed.pk)
        assert Feed._meta.parents[Channel].primary_key
        assert channel.backend_class == "feed"
        assert channel.backend.category == "feed"
        assert type(feed.backend) is type(channel.backend)
        assert feed.feed_backend.key == "stub"
        assert type(feed.capability_impl) is type(feed.feed_backend)
        assert feed.feed_backend_class == "stub"
        assert feed.live_implementation_field() is None
        assert integration.concrete_capability() == feed
        assert not Channel.objects.of_concrete_type().filter(pk=feed.pk).exists()
        assert Feed.objects.of_concrete_type().filter(pk=feed.pk).exists()

    reader = create_user("feed-channel-reader")
    with actor_context(feed.owner):
        integration.grant_record_access("viewer", reader)
    assert Feed.objects.with_actor(reader).filter(pk=feed.pk).exists()
    integrity, authorized = integration.concrete_children(actor=reader, exposed_model_labels={"posts.Feed"})
    assert integrity == [feed]
    assert authorized == [feed]


@pytest.mark.django_db(transaction=True)
def test_due_feed_is_queued_once_as_feed(posts_tables: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Channel ancestor does not enqueue its Feed child's sync separately."""

    del posts_tables
    with system_context(reason="test.posts.due_feed"):
        feed = _feed("due-feed")
        feed.next_sync_at = _AT
        feed.save(update_fields=["next_sync_at"])
    queued: list[tuple[str, int]] = []
    # Patched on the Channel ancestor so a separate ancestor enqueue would be recorded too.
    monkeypatch.setattr(
        Channel,
        "request_sync",
        lambda bridge, **kwargs: queued.append((bridge._meta.label, bridge.pk)),
    )

    scheduler.enqueue_due_bridges(now=_AT + timedelta(hours=1))

    assert queued == [("posts.Feed", feed.pk)], list(
        Feed._base_manager.filter(pk=feed.pk).values(
            "concrete_type__model",
            "lifecycle",
            "discovery_generation",
            "discovery_retry_at",
            "discovery_completed_at",
        )
    )


@pytest.mark.django_db
def test_integration_feed_children_prefetch_in_fixed_queries(posts_tables: None) -> None:
    """Adding Feed rows does not add a child lookup per Integration row."""

    del posts_tables
    admin = create_platform_admin("feed-prefetch-admin")
    _feed("prefetch-one")

    def read_targets() -> tuple[int, list[Any]]:
        with CaptureQueriesContext(connection) as queries:
            rows = list(
                Integration.objects.sudo(reason="test.posts.feed_prefetch")
                .with_concrete_children(actor=admin, exposed_model_labels={"posts.Feed"})
                .order_by("pk")
            )
            targets = [row.concrete_children(actor=admin, exposed_model_labels={"posts.Feed"})[1][0] for row in rows]
        return len(queries), targets

    one_count, first = read_targets()
    for index in range(4):
        _feed(f"prefetch-more-{index}")
    many_count, targets = read_targets()
    assert len(first) == 1
    assert len(targets) == 5
    assert many_count <= one_count + 1


# --- Quota ledger ---------------------------------------------------------------


@pytest.mark.django_db
def test_quota_consume_debits_the_budget(posts_tables: None) -> None:
    """consume() debits quota_used on the explicitly opened scope period."""

    del posts_tables
    with system_context(reason="posts.quota"):
        integration = _feed("quota-debit")
        period = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=_AT,
        )
        assert Quota.objects.consume(period=period, units=3000, limit=10000, now=_AT) is True
        ledger = Quota._base_manager.get(integration=integration)

    assert ledger.quota_used == 3000
    assert ledger.last_updated == _AT


@pytest.mark.django_db
def test_quota_consume_refuses_when_exhausted_and_leaves_ledger_untouched(posts_tables: None) -> None:
    """A spend that would exceed the budget returns False without debiting."""

    del posts_tables
    with system_context(reason="posts.quota"):
        integration = _feed("quota-exhaustion")
        period = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=_AT,
        )
        assert Quota.objects.consume(period=period, units=6000, limit=10000, now=_AT) is True
        # 6000 + 5000 > 10000 → refused, ledger stays at the prior 6000.
        assert Quota.objects.consume(period=period, units=5000, limit=10000, now=_AT) is False
        after_refusal = Quota._base_manager.get(integration=integration).quota_used
        # 6000 + 4000 == 10000 → the budget is spendable up to the limit.
        assert Quota.objects.consume(period=period, units=4000, limit=10000, now=_AT) is True
        exhausted = Quota._base_manager.get(integration=integration).quota_used

    assert after_refusal == 6000
    assert exhausted == 10000


@pytest.mark.django_db
def test_quota_openers_converge_on_the_window_boundary(
    posts_tables: None,
) -> None:
    """Repeated openers share the same deterministic daily period and budget."""

    del posts_tables
    first_at = _AT
    second_at = _AT + timedelta(microseconds=1)
    with system_context(reason="posts.quota"):
        integration = _feed("quota-concurrent-openers")
        first = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=first_at,
        )
        second = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=second_at,
        )
        assert Quota.objects.consume(period=first, units=3000, limit=10000, now=first_at) is True
        assert Quota.objects.consume(period=second, units=4000, limit=10000, now=second_at) is True
        ledger = Quota._base_manager.get(integration=integration)

    assert first.pk == second.pk == ledger.pk
    assert ledger.period_start == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert ledger.period_end == datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert ledger.quota_used == 7000
    assert Quota._base_manager.filter(integration=integration).count() == 1


@pytest.mark.django_db
def test_quota_consume_uses_the_backend_gated_lock_contract(
    posts_tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quota consumption locks through locked_get so unsupported backends remain explicit."""

    del posts_tables
    original = Quota.objects.locked_get
    locked_pks: list[Any] = []

    def locked_get(*args: Any, **kwargs: Any) -> Any:
        locked_pks.append(kwargs.get("pk"))
        return original(*args, **kwargs)

    monkeypatch.setattr(Quota.objects, "locked_get", locked_get)
    with system_context(reason="posts.quota"):
        integration = _feed("quota-lock-contract")
        period = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=_AT,
        )
        assert Quota.objects.consume(period=period, units=1, limit=10, now=_AT) is True
        ledger = Quota._base_manager.get(integration=integration)

    assert locked_pks == [ledger.pk]


@pytest.mark.django_db
def test_quota_read_derives_from_its_integration(posts_tables: None) -> None:
    """An integration owner reads its quota even when the system-created row has no creator."""

    del posts_tables
    with system_context(reason="posts.quota"):
        integration = _feed("quota-integration-access")
        quota = Quota.objects.open_period(
            integration=integration,
            scope=f"test:integration:{integration.pk}",
            now=_AT,
        )
    assert quota.created_by_id is None

    with actor_context(integration.owner):
        visible = Quota.objects.filter(pk=quota.pk).exists()

    assert visible is True


# --- Following edge -------------------------------------------------------------


@pytest.mark.django_db
def test_feed_follow_opens_the_edge_and_is_idempotent(posts_tables: None) -> None:
    """follow() opens one dated interval and re-following is a no-op on the same row."""

    del posts_tables
    with system_context(reason="test follow"):
        feed = _feed()
        handle = _handle()
        first = FeedFollow.objects.follow(feed=feed, handle=handle)
        second = FeedFollow.objects.follow(feed=feed, handle=handle)
        active = list(FeedFollow.objects.for_feed(feed).active())

    assert first.pk == second.pk
    assert first.started_at is not None
    assert first.ended_at is None
    assert active == [first]


@pytest.mark.django_db
def test_merging_two_handles_that_follow_a_feed_keeps_one_follow_spanning_both(posts_tables: None) -> None:
    """The kept follow takes the earliest start and stays open while either was: one subscription, not two."""

    del posts_tables
    with system_context(reason="test follow merge"):
        feed = _feed()
        kept_handle, alias = _handle("chan-kept"), _handle("chan-alias")
        kept = FeedFollow.objects.follow(feed=feed, handle=kept_handle)
        moved = FeedFollow.objects.follow(feed=feed, handle=alias)
        FeedFollow.objects.unfollow(feed=feed, handle=kept_handle)
        earliest = kept.started_at - timedelta(days=30)
        FeedFollow._base_manager.filter(pk=moved.pk).update(started_at=earliest)

        kept_handle.fold([alias])

        follows = list(FeedFollow._base_manager.filter(feed=feed))
    assert [(row.pk, row.handle_id, row.started_at, row.ended_at) for row in follows] == [
        (kept.pk, kept_handle.pk, earliest, None)
    ]


@pytest.mark.django_db
def test_feed_unfollow_closes_the_interval_then_follow_reopens_it(posts_tables: None) -> None:
    """unfollow() closes the open interval (retained), and follow() reopens the row."""

    del posts_tables
    with system_context(reason="test unfollow"):
        feed = _feed()
        handle = _handle()
        opened = FeedFollow.objects.follow(feed=feed, handle=handle)

        closed = FeedFollow.objects.unfollow(feed=feed, handle=handle)
        # A second unfollow finds no open interval to close.
        again = FeedFollow.objects.unfollow(feed=feed, handle=handle)
        after_close = FeedFollow._base_manager.get(pk=opened.pk)
        active_after_close = list(FeedFollow.objects.for_feed(feed).active())

        reopened = FeedFollow.objects.follow(feed=feed, handle=handle)
        after_reopen = FeedFollow._base_manager.get(pk=opened.pk)

    assert closed == 1
    assert again == 0
    assert after_close.ended_at is not None
    assert active_after_close == []
    # Reopening updates the retained row in place rather than minting a new one.
    assert reopened.pk == opened.pk
    assert after_reopen.ended_at is None
    assert FeedFollow._base_manager.count() == 1


# --- Feed sync: ingest delegation + engagement overlay --------------------------


@pytest.mark.django_db(transaction=True)
def test_feed_sync_overlays_post_metrics_and_public_payload(posts_tables: None) -> None:
    """sync() lands the message core, then overlays metrics and the public payload."""

    del posts_tables
    feed = _feed()
    metrics = ParsedMetrics(view_count=99, like_count=12, repost_count=3, reply_count=4, bookmark_count=1)
    StubFeedBackend.queue(
        feed,
        [_post("p1", subject_url="https://youtu.be/p1", metrics=metrics)],
    )

    with system_context(reason="test feed sync"):
        ingested = feed.sync()
        message = Message._base_manager.get(external_id="p1")
        row = PostMetrics._base_manager.get(message=message)
        thread = message.thread

    assert ingested == 1
    assert (row.view_count, row.like_count, row.repost_count, row.reply_count, row.bookmark_count) == (99, 12, 3, 4, 1)
    # A public post lands under the COMMENT kind the ingest owner derives from the
    # public-thread shape — no producer names a kind.
    assert message.message_type == Message.MessageKind.COMMENT
    # The public payload folds onto the shared messaging rows (same-row extension).
    assert message.is_original_post is True
    assert thread.subject_url == "https://youtu.be/p1"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failure_at", ["page", "record"])
def test_feed_landing_repairs_discovery_horizon_across_rollbacks(
    posts_tables: None, monkeypatch: pytest.MonkeyPatch, failure_at: str,
) -> None:
    feed = _feed()
    horizon = _AT - timedelta(minutes=1)
    attempts = []
    with system_context(reason="test lost discovery receiver"):
        feed.external_id = "chan-1"
        feed.discovery_completed_at = horizon
        feed.live_since = None
        feed.save(update_fields=("external_id", "discovery_completed_at", "live_since"))
    StubFeedBackend.queue(feed, [_post("first"), _post("second")])

    apply_record = StubFeedBackend.apply_record
    finish_page = StubFeedBackend.finish_page

    def apply_with_refusal(backend: StubFeedBackend, stream: Any, record: ParsedPost) -> ApplyResult:
        result = apply_record(backend, stream, record)
        if failure_at == "record" and record.message.external_id == "first":
            raise ValidationError("refuse the first record")
        return result

    def finish_with_deadlock(
        backend: StubFeedBackend, stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult],
    ) -> None:
        finish_page(backend, stream, page, outcomes)
        attempts.append(stream.pk)
        if failure_at == "page" and len(attempts) == 1:
            raise OperationalError("injected page deadlock") from DeadlockDetected("retry the page")

    monkeypatch.setattr(StubFeedBackend, "apply_record", apply_with_refusal)
    monkeypatch.setattr(StubFeedBackend, "finish_page", finish_with_deadlock)
    with system_context(reason="test feed sync horizon"):
        assert feed.sync() == (2 if failure_at == "page" else 1)
        feed.refresh_from_db()

    assert feed.live_since == horizon
    assert len(attempts) == (2 if failure_at == "page" else 1)
    expected = {"first", "second"} if failure_at == "page" else {"second"}
    assert set(Message._base_manager.filter(channel_id=feed.pk).values_list("external_id", flat=True)) == expected


@pytest.mark.django_db
def test_posts_land_is_the_shared_public_overlay_owner(posts_tables: None) -> None:
    """Archive clients can land the same public shape without a Feed backend."""

    del posts_tables
    feed = _feed("archive-post-owner")
    with system_context(reason="test direct posts owner"):
        landed = Message.posts.land(
            feed,
            [_post("archive-p1", subject_url="https://example.test/archive-p1")],
            owner_id=feed.owner_id,
        )
        message = Message._base_manager.get(external_id="archive-p1")

    assert landed == [message]
    assert message.message_type == Message.MessageKind.COMMENT
    assert message.thread.modality == Thread.Modality.PUBLIC_THREAD
    assert message.thread.visibility == Thread.Visibility.PUBLIC
    assert message.is_original_post is True


@pytest.mark.django_db
def test_reply_counts_report_measured_posts_of_one_channel_and_omit_unmeasured_ones(posts_tables: None) -> None:
    """A measured zero is reported; a post without metrics and another channel's post are absent."""

    del posts_tables
    feed = _feed("reply-counts")
    other = _feed("reply-counts-other")
    with system_context(reason="test reply counts"):
        Message.posts.land(
            feed,
            [
                _post("measured", metrics=ParsedMetrics(reply_count=3)),
                _post("zero", metrics=ParsedMetrics(reply_count=0)),
                _post("unmeasured"),
            ],
            owner_id=feed.owner_id,
        )
        Message.posts.land(other, [_post("elsewhere", metrics=ParsedMetrics(reply_count=9))], owner_id=other.owner_id)
        counts = PostMetrics.objects.reply_counts(
            channel=feed,
            platform="youtube",
            external_ids=["measured", "zero", "unmeasured", "elsewhere"],
        )
    assert counts == {"measured": 3, "zero": 0}


@pytest.mark.django_db
def test_provider_visibility_restores_only_provider_stamped_trash(posts_tables: None) -> None:
    """A provider unhide restores the trash it stamped, never an operator's later removal."""

    del posts_tables
    feed = _feed("provider-moderation")
    with system_context(reason="test provider moderation"):
        Message.posts.land(feed, [replace(_post("moderated"), hidden=True)], owner_id=feed.owner_id)
        message = Message._base_manager.get(external_id="moderated")
        assert message.is_trashed and message.provider_hidden
        assert message.trash_reason == Message.PROVIDER_TRASH_REASON

        message.apply_provider_visibility(hidden=False)
        message.refresh_from_db()
        assert not message.is_trashed
        assert "provider_hidden" not in message.local_metadata

        message.trash(reason="Removed by an operator")
        message.apply_provider_visibility(hidden=False)
        message.refresh_from_db()
        assert message.is_trashed and not message.provider_hidden


def test_thread_public_extension_has_no_json_tags_column() -> None:
    """Public-post hashtags no longer occupy a JSON column on messaging.Thread."""

    assert "tags" not in {field.name for field in ThreadPublic._meta.local_fields}


@pytest.mark.django_db(transaction=True)
def test_feed_sync_preserves_hashtags_in_message_metadata(posts_tables: None) -> None:
    """Feed ingest keeps exact hashtag order, spelling, and duplicates in the lossless envelope."""

    del posts_tables
    feed = _feed()
    tags = ("#Django", "angee", "#Django")
    StubFeedBackend.queue(feed, [_post("p1", tags=tags)])

    with system_context(reason="test feed sync hashtag envelope"):
        feed.sync()
        message = Message._base_manager.get(external_id="p1")

    assert message.metadata["tags"] == list(tags)


@pytest.mark.django_db(transaction=True)
def test_feed_sync_lands_public_threads_without_minting_quote_edges(posts_tables: None) -> None:
    """Posts are born PUBLIC_THREAD; the email quotation builder is gated off."""

    del posts_tables
    feed = _feed()
    # Distinctive verbatim text shared by two posts would mint an email quote edge;
    # the feed sync passes quote_edges=False, so no spurious quote edge is written.
    shared = "A distinctive shared paragraph that both posts quote verbatim."
    StubFeedBackend.queue(feed, [_post("p1", text=shared), _post("p2", text=shared)])

    with system_context(reason="test feed sync modality"):
        ingested = feed.sync()
        threads = {message.thread.modality for message in Message._base_manager.all()}
        quote_edges = MessageEdge._base_manager.filter(kind="quote").count()

    assert ingested == 2
    assert threads == {Thread.Modality.PUBLIC_THREAD}
    assert quote_edges == 0


@pytest.mark.django_db(transaction=True)
def test_feed_sync_lands_public_visibility(posts_tables: None) -> None:
    """A public feed's threads are born PUBLIC, not the private email-thread default."""

    del posts_tables
    feed = _feed()
    StubFeedBackend.queue(feed, [_post("p1")])

    with system_context(reason="test feed sync visibility"):
        feed.sync()
        thread = Message._base_manager.get(external_id="p1").thread

    # visibility rides the messaging owner (threaded through ingest/resolve), so a
    # PUBLIC_THREAD is not mis-scoped to the private default.
    assert thread.visibility == Thread.Visibility.PUBLIC


@pytest.mark.django_db(transaction=True)
def test_feed_sync_threads_public_posts_by_subject(posts_tables: None) -> None:
    """Public posts thread by normalized subject — the email semantics ``subject="Post"`` masks.

    Documents today's behavior: ``Feed.sync`` lands posts through messaging's
    subject-normalized thread resolution, so two posts sharing a normalized subject
    MERGE into one thread while a distinct subject stays separate. Whether public posts
    should thread on subject at all is open for a real feed-source backend (see the lift
    plan C/D); this pins the current behavior so a change there is deliberate, not silent.
    """

    del posts_tables
    feed = _feed()
    StubFeedBackend.queue(
        feed,
        [
            _post("p1", subject="Shared subject"),
            _post("p2", subject="Shared subject"),
            _post("p3", subject="A distinct subject"),
        ],
    )

    with system_context(reason="test feed sync threading"):
        ingested = feed.sync()
        thread_by_post = {message.external_id: message.thread_id for message in Message._base_manager.all()}

    assert ingested == 3
    # p1 and p2 share a normalized subject → one thread; p3's distinct subject → its own.
    assert thread_by_post["p1"] == thread_by_post["p2"]
    assert thread_by_post["p3"] != thread_by_post["p1"]
    assert len(set(thread_by_post.values())) == 2


@pytest.mark.django_db(transaction=True)
def test_feed_sync_attributes_reactions_through_the_reaction_owner(posts_tables: None) -> None:
    """Post reactions land on the reused messaging.Reaction table, batched + idempotent.

    The overlay routes attributed reactions through ``ReactionManager.attribute`` (the
    messaging owner's batched write, not a hand-rolled get_or_create), so a re-sync
    re-landing the same reactions is a no-op on the partial unique constraint.
    """

    del posts_tables
    feed = _feed()
    reactor = ParsedHandle(platform="youtube", value="fan-1", display_name="Fan One")
    post = ParsedPost(
        message=ParsedMessage(
            external_id="p1",
            platform="youtube",
            subject="Post",
            sender=ParsedHandle(platform="youtube", value="chan-1", display_name="Channel One"),
            sent_at=_AT,
            body=ParsedPart(type="text/plain", role="body", text="Body"),
        ),
        is_original_post=True,
        reactions=(
            ParsedReaction(handle=reactor, reaction="like"),
            ParsedReaction(handle=reactor, reaction="repost"),
        ),
    )

    with system_context(reason="test reaction overlay"):
        StubFeedBackend.queue(feed, [post])
        feed.sync()
        first = Reaction._base_manager.filter(message__external_id="p1").count()
        StubFeedBackend.queue(feed, [post])
        feed.sync()
        rows = Reaction._base_manager.filter(message__external_id="p1")
        second = rows.count()
        values = set(rows.values_list("reaction", flat=True))
        attributed = all(row.handle_id is not None for row in rows)

    assert first == 2
    assert second == 2  # re-sync did not duplicate the attributed reactions
    assert values == {"like", "repost"}
    assert attributed is True


# --- Engagement visibility: post metrics ride the message ------------------------


def _grant(resource: Any, relation: str, user: Any) -> None:
    """Write one direct relationship tuple for ``user`` on ``resource``."""

    write_relationships(
        [
            RelationshipTuple(
                resource=to_object_ref(resource),
                relation=relation,
                subject=to_subject_ref(user),
            )
        ]
    )


@pytest.mark.django_db(transaction=True)
def test_post_metrics_read_derives_from_the_message(posts_tables: None) -> None:
    """A user who can read the post can read its rolled-up engagement counts.

    ``posts/post_metrics`` follows the post's thread root, so a thread reader
    sees the public engagement regardless of who wrote the counters.
    """

    del posts_tables
    feed = _feed()
    StubFeedBackend.queue(feed, [_post("p1", metrics=ParsedMetrics(view_count=7, like_count=2))])
    reader = create_user("post-reader")
    with system_context(reason="test metrics read setup"):
        feed.sync()
        message = Message._base_manager.get(external_id="p1")
        row = PostMetrics._base_manager.get(message=message)
        _grant(message.thread, "viewer", reader)

    with actor_context(reader):
        visible = PostMetrics.objects.filter(pk=row.pk).exists()

    assert visible is True


@pytest.mark.django_db(transaction=True)
def test_post_metrics_snapshot_keeps_its_creator(posts_tables: None) -> None:
    """A later snapshot overwrites the counters but never the row's creator."""

    del posts_tables
    feed = _feed("metrics-creator")
    StubFeedBackend.queue(feed, [_post("p1", metrics=ParsedMetrics(view_count=1))])
    later = create_user("metrics-later-writer")
    with system_context(reason="fixtures.load"):
        feed.sync()
        message = Message._base_manager.get(external_id="p1")
        row = PostMetrics.objects.upsert(message=message, metrics=ParsedMetrics(view_count=5), created_by_id=later.pk)

    assert feed.owner_id is not None
    assert (row.view_count, row.created_by_id) == (5, feed.owner_id)


@pytest.mark.django_db
def test_a_feed_s_own_selector_is_repaired_leaving_the_channel_s_selector_and_its_repair_alone() -> None:
    """The feed's selector owns the config: its repair reshapes it and leaves the channel's key, repaired after."""

    feed = make_integration("feed-two-selectors", model=Feed, feed_backend_class="manual")
    store_column(Feed, feed.pk, "feed_backend_class", "retired")
    # The channel's selector lives on the reply_to row (``inherits="messaging.Channel"``).
    store_column(Feed._meta.get_field("backend_class").model, feed.pk, "backend_class", "retired_channel")
    with system_context(reason="test.impl.repair.feed"):
        row = Feed._base_manager.get(pk=feed.pk)
        stored_config = row.config
        row.feed_backend_class = "stub"
        row.save()
        assert Feed._base_manager.values_list("feed_backend_class", "backend_class").get(pk=feed.pk) == (
            "stub", "retired_channel",
        )
        row = Feed._base_manager.get(pk=feed.pk)
        reshaped = row.config
        row.backend_class = "feed"
        row.save()
        stored = Feed._base_manager.values_list("feed_backend_class", "backend_class", "config").get(pk=feed.pk)
    assert stored == ("stub", "feed", reshaped)
    stub = Feed._meta.get_field("feed_backend_class").resolve_class("stub")
    assert reshaped == stub.carried_config(stored_config)
