"""Source models for the posts addon — public feeds, engagement, and following.

Posts is the public-post surface layered on ``messaging``. It reuses the one
idempotent ``Message.objects.ingest`` write path (a public post *is* a
``messaging.Message`` in a ``messaging.Thread``) and adds the posts overlay:

- :class:`Feed` — a ``messaging.Channel`` child that polls an external platform
  for public posts. Its ``FeedBackend`` does transport and parsing, and ``sync()``
  uses integrate streams to land each post through messaging and engagement.
- :class:`FeedFollow` — the following / timeline subscription edge.
- :class:`PostMetrics` — rolled-up public engagement counts for a message.
- per-actor post reactions (like / repost / emoji) reuse the single
  ``messaging.Reaction`` table — posts writes ``like``/``repost`` as reaction values
  on the shared ``messaging.Message`` rather than owning a parallel table.
- :class:`Quota` — the provider-scoped API-unit ledger feed backends spend.
- :class:`ThreadPublic` / :class:`MessagePublic` — the public-thread fields posts
  contributes **onto** ``messaging.Thread`` / ``messaging.Message`` through the
  same-row ``extends`` seam.

The dependency points one way (posts → messaging → parties/integrate/storage);
posts never edits or forks messaging.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.models.expressions import RawSQL
from django.utils import timezone
from django_compose.models import Composable
from rebac import PermissionDenied, system_context
from rebac.mixins import RebacModelBase

from angee.base.fields.implementation import ImplClassField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.merge_references import MergePolicy
from angee.base.models.timestamps import update_fields_with_auto_now
from angee.base.models.trash import TrashQuerySet
from angee.base.querysets import MergeableQuerySet
from angee.integrate.models import IntegrationCreateMode
from angee.messaging.managers import MessageQuerySet
from angee.messaging.models import THREAD_PARENT_REBINDS, ThreadParentMixin
from angee.posts.backends import FeedBackend, ParsedPost
from angee.posts.managers import (
    FeedFollowManager,
    MessagePostsManager,
    PostMetricsManager,
    QuotaManager,
)
from angee.provenance.contrib.angee.history import HistoryMixin

if TYPE_CHECKING:
    from angee.iam.models import User
    from angee.messaging.models import Message


def validate_reply_hold(hours: float | None) -> None:
    """Validate the operator's nullable, finite duration in hours."""

    if hours is not None and (not isfinite(hours) or hours < 0):
        raise ValidationError("Reply hold must be null or finite nonnegative hours.")
    if hours is not None:
        try:
            timezone.now() + timedelta(hours=hours)
        except OverflowError as error:
            raise ValidationError("Reply hold is too large.") from error


class Feed(Composable, metaclass=RebacModelBase, inherits="messaging.Channel"):
    """A connected public-content source that polls an external platform for posts.

    A ``messaging.Channel`` child (identity, bridge state and message access from
    its parents). The scheduler drives its inherited ``Bridge`` through ``sync``.
    ``feed_backend_class`` selects the platform. Downstream ``posts_integrate_*``
    addons contribute ``youtube`` / ``facebook``; ``manual`` is the neutral null-object.

    A *paused* feed carries a NULL ``next_sync_at`` (not scheduled); activating it
    schedules the first poll. ``handle`` is the ``parties.Handle`` the feed monitors
    and posts as (its OAuth token lives on the handle / the integration credential).
    A handle merge keeps the feed on its handle; the feed posts as, and recognises
    its own comments by, that handle's merge survivor.
    """

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM
    live_impl_field = None
    merge_policies: ClassVar[Mapping[str, Any]] = {"handle": MergePolicy.KEEP}

    feed_backend_class = ImplClassField(
        FeedBackend,
        default="manual",
        create_only=True,
    )
    """Registry key for the feed backend bound to this feed."""

    external_id = models.CharField(max_length=512, blank=True, default="")
    """The external channel/page/account id this feed follows on its platform."""
    handle = models.ForeignKey(
        "parties.Handle",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="monitored_feeds",
    )
    reply_hold = models.FloatField(null=True, blank=True, default=None, validators=(validate_reply_hold,))
    """Hours until release; null is approval-only with no expiry; zero queues now."""
    live_since = models.DateTimeField(null=True, blank=True)
    """Discovery-finish horizon; record timestamps before it are historical."""

    class Meta:
        """Django model options for the feed child model."""

        abstract = True
        ordering = ("-updated_at",)
        rebac_resource_type = "posts/feed"

    @property
    def feed_backend(self) -> FeedBackend:
        """Return this feed's selected backend, bound to this row."""

        backend_class = type(self).feed_backend_class.field.resolve_for(self)
        return backend_class(self)

    def can_reconcile_delivery(self) -> bool:
        """Read the provider hook declaration without constructing its transport."""

        return type(self).feed_backend_class.field.resolve_for(self).reconciles_delivery()

    def delivery_visibility_delay(self) -> timedelta:
        """Read the feed provider's propagation margin from its backend class."""

        return type(self).feed_backend_class.field.resolve_for(self).delivery_visibility_delay

    def test_connection(self) -> str:
        """Use the inherited credential probe for a periodic feed."""

        return self.probe_credential()

    def discovery_finished(self) -> None:
        """Stamp once after discovery, also called by landing to recover a lost receiver."""

        with transaction.atomic():
            row = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            if row.live_since is None:
                row.live_since = row.discovery_completed_at or timezone.now()
                row.save(update_fields=("live_since", "updated_at"))
            self.live_since = row.live_since

    def is_historical(self, record: Any) -> bool:
        """Classify each post independently while history and live streams overlap."""

        return record.message.sent_at is None or self.live_since is None or record.message.sent_at < self.live_since

    def reply_schedule(self) -> datetime | None:
        """Compute an aware release instant from this feed's validated hold policy."""

        hours = self.reply_hold
        validate_reply_hold(hours)
        if hours is None or hours == 0:
            return None
        return timezone.now() + timedelta(hours=hours)


class FeedFollow(AuditMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """A follow of a :class:`Feed` by a ``parties.Handle`` — the timeline subscription.

    The following edge behind a public timeline: a handle subscribes to a feed's
    posts. ``ended_at`` closes a follow (an open/closed interval), so unfollowing is
    an update, not a delete, and the history is retained. The timeline itself is the
    derived join ``FeedFollow → Feed → Thread → Message`` (a downstream query owner).
    """

    sqid_prefix = "ffl_"

    user: models.ForeignKey[User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.CASCADE,
        related_name="feed_follows",
        editable=False,
    )
    """The account owning this private subscription."""

    feed = models.ForeignKey(
        "posts.Feed",
        on_delete=models.CASCADE,
        related_name="followers",
    )
    handle = models.ForeignKey(
        "parties.Handle",
        on_delete=models.CASCADE,
        related_name="followed_feeds",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True, db_index=True)

    objects = FeedFollowManager()

    merge_identity = (("feed", "handle"),)
    """A handle follows a feed once: a merge folds a moved duplicate follow into the kept one."""

    def merge_collapse(self, duplicate: Any) -> bool:
        """Keep one follow covering both: the earliest start, and open while either is.

        Two handles merged into one that both followed a feed held two dated
        intervals of the same subscription; the kept row spans them.
        """

        starts = [value for value in (self.started_at, duplicate.started_at) if value is not None]
        started_at = min(starts) if starts else None
        ended_at = (
            None if self.ended_at is None or duplicate.ended_at is None else max(self.ended_at, duplicate.ended_at)
        )
        dirty = {
            name for name, value in (("started_at", started_at), ("ended_at", ended_at)) if getattr(self, name) != value
        }
        self.started_at, self.ended_at = started_at, ended_at
        if dirty:
            self.save(update_fields=update_fields_with_auto_now(self, dirty))
        return True

    class Meta:
        """Django model options for the feed-follow source model."""

        abstract = True
        ordering = ("-started_at", "sqid")
        rebac_resource_type = "posts/feed_follow"
        constraints = (
            models.UniqueConstraint(
                fields=("feed", "handle"),
                name="uq_feed_follow_feed_handle",
            ),
        )

    def __str__(self) -> str:
        """Return a readable follow label for Django displays."""

        return f"{self.handle_id} → {self.feed_id}"


class PostMetrics(ThreadParentMixin, AuditMixin, AngeeDataModel, concrete=True):
    """Rolled-up public engagement counts for one message (the platform snapshot).

    Flat one-to-one, not MTI — the counter set overlaps heavily across platforms;
    platform extras go in ``metadata``. Counters are overwritten with the latest
    platform snapshot (no ``F()`` delta), so the feed sync is the single writer.
    """

    system_written = ('create', 'update', 'delete')
    # Who wrote a catalogue row is its audit receipt: an account merge leaves it on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    system_write_reasons = (
        "integrate.run_bridge_session",
        "messaging.message.ingest",
        "integrate.stream.cycle",
        "posts.reply.reconciliation",
    )

    sqid_prefix = "pmx_"

    parent_message_field = "message"
    binding_fields = ("message",)
    binding_move_reasons = dict.fromkeys(("message_id",), THREAD_PARENT_REBINDS)

    message = models.OneToOneField(
        "messaging.Message",
        on_delete=models.CASCADE,
        related_name="post_metrics",
    )
    view_count = models.PositiveIntegerField(default=0)
    like_count = models.PositiveIntegerField(default=0)
    repost_count = models.PositiveIntegerField(default=0)
    quote_count = models.PositiveIntegerField(default=0)
    reply_count = models.PositiveIntegerField(default=0)
    bookmark_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(blank=True, default=dict)

    objects = PostMetricsManager()

    class Meta:
        """Django model options for the post-metrics source model."""

        abstract = True
        verbose_name_plural = "post metrics"
        rebac_resource_type = "posts/post_metrics"

    def __str__(self) -> str:
        """Return a readable metrics label for Django displays."""

        return f"metrics:{self.message_id}"


class Quota(AuditMixin, AngeeDataModel, concrete=True):
    """A provider-scoped API-unit ledger for one billing period.

    Feed backends spend platform API units (search, list, insert) against a per-period
    budget; :meth:`~angee.posts.managers.QuotaManager.consume` atomically debits this
    ledger and refuses when the budget is insufficient. Enforcement is cooperative —
    the backend must ask before it spends.
    """

    system_written = ('create', 'update', 'delete')
    # Who wrote a catalogue row is its audit receipt: an account merge leaves it on the merged account.
    merge_policies: ClassVar[Mapping[str, MergePolicy]] = dict.fromkeys(("created_by", "updated_by"), MergePolicy.KEEP)
    system_write_reasons = (
        "posts.quota",
    )

    sqid_prefix = "qta_"

    integration = models.ForeignKey(
        "integrate.Integration",
        on_delete=models.PROTECT,
        related_name="quotas",
    )
    """Required authorization anchor for this provider budget."""
    scope = models.CharField(max_length=512)
    """Backend-declared budget identity."""
    period_start = models.DateTimeField(db_index=True)
    period_end = models.DateTimeField()
    quota_used = models.PositiveIntegerField(default=0)
    last_updated = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(blank=True, default=dict)

    objects = QuotaManager()

    class Meta:
        """Django model options for the quota source model."""

        abstract = True
        ordering = ("-period_start", "sqid")
        rebac_resource_type = "posts/quota"
        constraints = (
            models.UniqueConstraint(
                fields=("scope", "period_start"),
                name="uq_quota_scope_period",
            ),
        )

    def __str__(self) -> str:
        """Return a readable quota label for Django displays."""

        return f"{self.scope}: {self.quota_used} units"


# --- Same-row extensions onto messaging (the public-post payload) ---------------
#
# These fold the payload-only public-post columns into the SINGLE messaging.Thread /
# messaging.Message tables via Angee's same-row ``extends`` seam (abstract +
# ``extends``, NO ``runtime`` — like ``iam_integrate_oidc.OAuthClientOidc``). Only
# fields with no base producer are extended here: ``modality``/``visibility`` STAY
# owned by ``messaging`` (its ``ThreadManager.resolve`` writes both on every thread,
# and its schema/console bind them), so posts sets ``modality=public_thread`` /
# ``visibility=public`` through that owner rather than re-owning the columns. The base
# ``messaging`` slice carries no field of these names, so the composer folds these onto
# the one table with no collision.


class ThreadPublic(Composable, extends="messaging.Thread"):
    """Public-post payload posts contributes onto ``messaging.Thread`` (same row).

    ``subject_url`` links a public thread to its post's canonical URL. It has no
    producer in base messaging, so posts owns it; the structural ``modality``/
    ``visibility`` discriminators stay owned by messaging.
    """


    subject_url = models.URLField(max_length=1024, blank=True, default="")

    class Meta:
        """Abstract same-row extension composed into ``messaging.Thread``."""

        abstract = True

    def set_public_subject_url(self, subject_url: str) -> None:
        """Record this public thread's canonical post URL when the source supplies a new one."""

        if subject_url and self.subject_url != subject_url:
            self.subject_url = subject_url
            self.save(update_fields=("subject_url", "updated_at"))


class CommentAnswered(ValidationError):
    """The comment already has an answer; a new reply is unnecessary."""


class MessagePublic(Composable, extends="messaging.Message"):
    """Public-post fields posts contributes onto ``messaging.Message`` (same row).

    ``is_original_post`` marks the root post of a public thread (a post with no reply_to).
    It has no producer in base messaging, so posts owns it and the composer folds it
    onto the single ``messaging.Message`` table. ``Message.posts`` is the separately
    named manager carrying public-post landing; ``Message.objects`` stays the
    message's default manager.
    """

    posts = MessagePostsManager()

    hasura_filterable_fields: ClassVar[tuple[str, ...]] = ("is_original_post",)

    is_original_post = models.BooleanField(default=False)

    PROVIDER_TRASH_REASON: ClassVar[str] = "Hidden by the source."
    """Trash reason stamped when the source platform hides a post or comment."""

    def apply_public_post(self, post: ParsedPost) -> None:
        """Fold the parsed public-post facts posts owns onto this landed message and its thread."""

        message = cast("Message", self)
        if self.is_original_post != post.is_original_post:
            self.is_original_post = post.is_original_post
            message.save(update_fields=("is_original_post", "updated_at"))
        thread = message.thread
        if thread is not None and post.is_original_post:
            thread.set_public_subject_url(post.subject_url)

    def apply_provider_visibility(self, *, hidden: bool) -> None:
        """Mirror the source's hidden flag, restoring only trash the provider itself stamped.

        An operator's independent removal survives a provider unhide; the stamp
        records which trash the provider owns.
        """

        message = cast("Message", self)
        with system_context(reason="posts.message.moderation"):
            local = message.local_metadata
            if hidden and not message.is_trashed:
                message.trash(reason=self.PROVIDER_TRASH_REASON)
                local = message.local_metadata
                local["provider_hidden"] = cast(datetime, message.trashed_at).isoformat()
            elif not hidden and self.provider_hidden:
                message.restore()
                local = message.local_metadata
            if not hidden:
                local.pop("provider_hidden", None)
            if local != message.local_metadata:
                message.metadata = {**(message.metadata or {}), "local": local}
                message.save(update_fields=("metadata", "updated_at"))

    @property
    def provider_hidden(self) -> bool:
        """Whether this row's current trash is the provider's moderation, stamped at ingest."""

        message = cast("Message", self)
        return (
            message.trashed_at is not None
            and message.local_metadata.get("provider_hidden") == message.trashed_at.isoformat()
        )

    def top_level_comment(self) -> Any:
        """Resolve the provider anchor once within this feed's parent chain."""

        message = cast("Message", self)
        reply_to = message.reply_to
        visited = {message.pk}
        while reply_to is not None:
            if reply_to.pk in visited or reply_to.channel_id != message.channel_id or not reply_to.external_id:
                raise ValidationError("The comment reply_to chain is invalid.")
            visited.add(reply_to.pk)
            ancestor = reply_to.reply_to
            if reply_to.is_original_post or (
                ancestor is not None and ancestor.is_original_post and ancestor.channel_id == message.channel_id
            ):
                return reply_to
            reply_to = ancestor
        raise ValidationError("The comment's original post is unavailable.")

    def has_ambiguous_delivery_reply(self, *, since: datetime) -> bool:
        """Compare anchors and bodies in one query, regardless of window size.

        UNION bounds cyclic parent walks. Invalid or cross-channel chains produce
        no anchor and cannot wedge recovery of an unrelated reply. The part owner
        projects the exact plain body without per-candidate reads. Candidates are
        reply_state's answer evidence: active replies, plus possibly public ones
        even when trashed, such as a SENT attempt settled onto an ingested reply.
        """

        message = cast("Message", self)
        table = connection.ops.quote_name(message._meta.db_table)
        parts = apps.get_model("messaging", "Part").objects
        body = parts.plain_body_expression(RawSQL("c.id", ()))
        compiler = type(message)._base_manager.all().query.get_compiler(connection=connection)
        body_sql, body_params = compiler.compile(body)
        active, possible = message.ACTIVE_OUTBOUND_STATUSES, message.POSSIBLY_PUBLIC_STATUSES
        active_in, possible_in = (", ".join(["%s"] * len(statuses)) for statuses in (active, possible))
        lower_bound = message._meta.get_field("created_at").get_db_prep_value(since, connection)
        sql = f"""WITH RECURSIVE candidates AS (
            SELECT id, reply_to_id FROM {table}
            WHERE id = %s OR (
                channel_id = %s AND direction = 'outbound' AND reply_to_id IS NOT NULL
                AND (created_at >= %s OR delivery_started_at >= %s)
                AND ((NOT is_trashed AND status IN ({active_in}))
                     OR status IN ({possible_in}) OR delivery_possibly_accepted)
            )
        ), chain AS (
            SELECT c.id AS candidate_id, p.id AS reply_to_id
            FROM candidates c JOIN {table} p ON p.id = c.reply_to_id
            WHERE p.channel_id = %s AND p.external_id <> ''
            UNION
            SELECT c.candidate_id, a.id
            FROM chain c JOIN {table} p ON p.id = c.reply_to_id
            JOIN {table} a ON a.id = p.reply_to_id
            WHERE NOT p.is_original_post AND NOT a.is_original_post
                AND a.channel_id = %s AND a.external_id <> ''
        ), anchors AS (
            SELECT c.candidate_id, p.id AS anchor_id
            FROM chain c JOIN {table} p ON p.id = c.reply_to_id
            LEFT JOIN {table} a ON a.id = p.reply_to_id
            WHERE p.is_original_post OR (a.is_original_post AND a.channel_id = %s)
        ), bodies AS (
            SELECT c.id, {body_sql} AS body FROM candidates c
        ) SELECT 1 FROM anchors own
            JOIN anchors other ON other.anchor_id = own.anchor_id AND other.candidate_id <> own.candidate_id
            JOIN bodies own_body ON own_body.id = own.candidate_id
            JOIN bodies other_body ON other_body.id = other.candidate_id AND other_body.body = own_body.body
            WHERE own.candidate_id = %s LIMIT 1"""
        params = [
            message.pk,
            message.channel_id,
            lower_bound,
            lower_bound,
            *active,
            *possible,
            message.channel_id,
            message.channel_id,
            message.channel_id,
            *body_params,
            message.pk,
        ]
        with system_context(reason="posts.reply.reconciliation"):
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchone() is not None

    def reply_state(self) -> bool:
        """Whether this comment is channel-authored or already has an active reply.

        Answer evidence is checked elevated: another author's held reply still
        excludes a second reply even when the caller cannot read that draft.
        """

        message = cast("Message", self)
        # A handle merge keeps messages and the feed on their handles: both compare as survivors.
        sender = MergeableQuerySet.survivor_id("sender__")
        with system_context(reason="posts.reply.evidence"):
            sender_id, channel_id = (
                type(message)
                ._base_manager.filter(pk=message.pk)
                .values_list(sender, "channel_id")
                .get()
            )
            handle_id = (
                apps.get_model("posts", "Feed")
                ._base_manager.filter(
                    pk=channel_id,
                )
                .values_list(MergeableQuerySet.survivor_id("handle__"), flat=True)
                .first()
            )
            if handle_id is not None and sender_id == handle_id:
                return True
            replies = (
                type(message)
                ._base_manager.filter(reply_to_id=message.pk, channel_id=channel_id)
                .alias(
                    _sender=sender,
                )
            )
            active = TrashQuerySet.untrashed_q() & models.Q(
                direction=message.Direction.OUTBOUND, status__in=message.ACTIVE_OUTBOUND_STATUSES,
            )
            if handle_id is not None:
                active |= MessageQuerySet.published_q() & models.Q(_sender=handle_id)
            possible = models.Q(direction=message.Direction.OUTBOUND) & (
                models.Q(status__in=message.POSSIBLY_PUBLIC_STATUSES) | models.Q(delivery_possibly_accepted=True)
            )
            return replies.filter(active | possible).exists()

    def reply_to_comment(
        self,
        *,
        body: str,
        actor: Any,
        local: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Message:
        """Apply feed reply policy over messaging's idempotent Python-only factory.

        The actor needs readable comment context and channel reply, never feed
        write. None holds for approval indefinitely; positive hours schedule a
        draft; zero queues now. Replays keep the original hold and settlement.
        """

        if actor is None:
            raise PermissionDenied("Comment read access is required.")
        with transaction.atomic():
            reply_to = type(self).objects.with_actor(actor).lock_if_supported(no_key=True).filter(pk=self.pk).first()
            if reply_to is None:
                raise PermissionDenied("Comment read access is required.")
            if (
                reply_to.is_trashed
                or reply_to.direction != reply_to.Direction.INBOUND
                or reply_to.is_original_post
                or reply_to.reply_to_id is None
            ):
                raise ValidationError("Reply requires an inbound comment with an available reply_to.")
            if reply_to.channel_id is None:
                raise ValidationError("The comment's feed has no publishing identity.")
            feed = apps.get_model("posts", "Feed").objects.with_actor(actor).filter(pk=reply_to.channel_id).first()
            if feed is None or feed.handle is None:
                raise ValidationError("The comment's feed has no publishing identity.")
            handle = feed.handle.canonical()

            def admit() -> None:
                if reply_to.reply_state():
                    raise CommentAnswered("The comment is already answered.")

            return apps.get_model("messaging", "Message").objects.compose(
                reply_to=reply_to,
                text=body,
                sender=handle,
                actor=actor,
                local=local,
                idempotency_key=idempotency_key,
                scheduled_at=feed.reply_schedule(),
                queued=feed.reply_hold == 0,
                admit=admit,
            )

    class Meta:
        """Abstract same-row extension composed into ``messaging.Message``."""

        abstract = True
