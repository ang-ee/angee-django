"""Managers that own the messaging write path — the channel-sync ingest.

A channel backend parses a source into neutral ``ParsedMessage`` rows; these
managers turn each into a :class:`~angee.messaging.models.Message` with its thread,
its recursive :class:`~angee.messaging.models.Part` tree (text content-addressed
into :class:`~angee.messaging.models.Fragment`\\s, including the sparse ``TITLE``
and ``HEADER`` parts), its recipients, and its quotation edges. They encode the
invariants a high-volume email sync depends on:

- ``(channel, external_id)`` keys make re-sync idempotent; every external-id lookup
  rides the ``MD5(external_id)`` expression index (:func:`_external_id_q`), so an
  unbounded provider id stays indexed.
- null bytes (``\\x00``) are stripped before every write (Postgres rejects them).
- thread resolution is the 4-step RFC-5322 priority under ``select_for_update``,
  with the subject tier matching on the thread's title-fragment pointer.
- denormalised counters use insert deltas and state-change recounts; record read
  progress is a follower cursor, while each delivered inbox item owns its acknowledgement.
- the quotation graph FK-joins on shared fragments, skipping boilerplate quoted by
  more than :data:`_BOILERPLATE_CUTOFF` messages and the title/header roles.

The sync runs under ``system_context``; ``created_by`` is set to the channel owner.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from email.utils import getaddresses
from functools import partial, reduce
from itertools import batched
from operator import or_
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Self, TypedDict, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.search import SearchQuery
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import DNS_NAME, make_msgid
from django.db import IntegrityError, NotSupportedError, models, transaction
from django.db.models.deletion import ProtectedError
from django.db.models.functions import MD5, Coalesce, Greatest
from django.db.models.lookups import In
from django.utils import timezone
from django.utils.html import strip_tags
from django.views.decorators.debug import sensitive_variables
from rebac import (
    PermissionDenied,
    RebacMixin,
    SubjectRef,
    actor_context,
    current_actor,
    evaluator_scope,
    generic_target,
    is_anonymous_actor,
    is_sudo,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.audit import audit_denials, naming_denial
from rebac.field_visibility import mark_denied_fields
from rebac.relation_loading import relation_actor
from rebac.resources import model_resource_type

from angee.base.email_addresses import ADDRESS_WHITESPACE
from angee.base.locks import task_locks_are_cross_process
from angee.base.managers import AngeeManager, AngeeUnscopedManager
from angee.base.models.base import AngeeModel
from angee.base.models.identity import instances_from_public_ids
from angee.base.models.ownership import OwnerQuerySet
from angee.base.models.rules import lock_binding_targets, system_write_reason
from angee.base.models.trash import TrashQuerySet
from angee.base.pagination import InvalidKeysetCursor, KeysetOrder, KeysetPage
from angee.base.permissions import (
    actor_user_id,
    reader_queryset,
    relation_read_queryset,
    require_rebac_queryset,
    scoped_relation_read,
)
from angee.base.prefetch import InstancePrefetch, ReaderMemo, prefetched_objects
from angee.base.querysets import (
    AngeeQuerySet,
    AngeeUnscopedQuerySet,
    MergeableQuerySet,
    MergeableUnscopedQuerySet,
    by_key,
    query_batch_size,
    row_lock_queryset,
)
from angee.base.refs import generic_pointer_model, generic_pointer_target
from angee.base.search import SEARCH_CONFIG, stamp_search_vector
from angee.base.serialization import STRINGIFIED_JSON, canonical_json, strip_null_bytes
from angee.base.signals import mute_changes, publish_change
from angee.graphql.actions import ActionResult, ActionSelectionInput, many_actions, validate_action_selection
from angee.integrate.errors import IntegrationError, doubling_backoff, safe_integration_failure
from angee.integrate.impl import LiveBridgeImpl
from angee.integrate.live import session_store_path
from angee.integrate.models import IntegrationLifecycle, IntegrationManager, IntegrationQuerySet
from angee.integrate.net import AddressNotAllowedError
from angee.jobs.timeouts import task_claim_lease
from angee.messaging.authorship import (
    PART_CONTENT_FIELDS,
    _assemble_new_content,
    clear_locked_author_proof,
    invalidate_author_proof,
    lock_content_files,
    lock_content_messages,
    part_parent_messages,
)
from angee.messaging.backends import (
    DeliveryOutcome,
    DeliveryUncertain,
    OutboundEmailChannelMissing,
    OutboundEmailNotConfigured,
    PairingActionError,
    ParsedPart,
    SystemChannelMissing,
)
from angee.messaging.constants import (
    DELIVERY_TASK_EXPIRES,
    MAX_DELIVERY_ATTEMPTS,
    MAX_RECONCILE_ATTEMPTS,
    RECONCILE_BACKOFF,
    SYSTEM_CHANNEL_BACKEND,
    SYSTEM_CHANNEL_XREF,
)
from angee.messaging.delivery import ConfirmedDeliveryAbsent, DeliveryAdmission, DeliveryAdmissionRef, DeliveryDeferred
from angee.messaging.email import header_text, require_carried
from angee.messaging.events import message_ingested
from angee.messaging.evidence import authenticated_author_id
from angee.messaging.expressions import AttachedFileSkipReason
from angee.messaging.mixins import NotificationPreference, ThreadedModelMixin
from angee.messaging.source_copies import observe_email_identity
from angee.parties.managers import Signing
from angee.parties.models import Handle
from angee.provenance.context import changeset, changeset_model, require_changeset
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet, AngeeHistoryUnscopedQuerySet
from angee.provenance.evidence import EvidenceReference
from angee.storage.uploads import attachment_extension, fallback_attachment_name, truncate_filename

if TYPE_CHECKING:
    from typing import Protocol

    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.models.sql.compiler import SQLCompiler, _AsSqlType
    from django_stubs_ext import WithAnnotations

    from angee.messaging.backends import ParsedMessage, ParsedThread
    from angee.messaging.email import SystemChannelBackend
    from angee.messaging.inbox import MessageInbox
    from angee.messaging.models import (
        Channel,
        Fragment,
        Message,
        MessageEdge,
        MessageStar,
        MessageSubtype,
        NotificationPolicy,
        Part,
        Reaction,
        Thread,
        ThreadAttachment,
        ThreadBindingMixin,
        ThreadFollower,
        ThreadNotification,
    )

# A fragment quoted by more than this many messages is boilerplate (a disclaimer or
# repeated signature); quote-linking it would join the whole corpus, so skip it.
_BOILERPLATE_CUTOFF = 100
_SIGNING_TEXT_BATCH = 2000
"""Signature fragments whose texts one query loads for signature mining."""
logger = logging.getLogger(__name__)


class DeliveryReconciliationBusy(ValidationError):
    """An operator cannot supersede a live reconciliation worker."""

    def __init__(self) -> None:
        super().__init__("Delivery reconciliation is running; wait for it to finish.", code="delivery-reconciling")


AUTOMATED_MAIL_HEADERS: Mapping[str, models.Q] = {
    "auto-submitted": ~models.Q(fragment__text__iexact="no"),
    "list-id": models.Q(),
    "list-unsubscribe": models.Q(),
    "precedence": models.Q(fragment__text__iregex=r"^\s*(bulk|list|junk)\s*$"),
}
"""Header parts that mark automated mail, each with the value test it must pass.

A mail channel retains these headers as header parts, and
:meth:`MessageQuerySet.automated_sender_ids` reads them.
"""
AUTOMATED_MAIL_UNMARKED = 20
"""One message in this many from an automated sender may carry none of :data:`AUTOMATED_MAIL_HEADERS`.

A system's address sends the odd transactional notice without a list header, and
mail older than its sender's list headers carries none.
"""

_SUBJECT_PREFIX_RE = re.compile(r"^\s*(?:re|fwd|fw|aw|sv|vs|ref|tr|rif)\s*(?:\[\d+\])?\s*:\s*", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def normalize_subject(subject: str) -> str:
    """Strip repeated ``Re:``/``Fwd:``/… prefixes and collapse whitespace for matching."""

    text = strip_null_bytes(subject or "")
    while True:
        stripped = _SUBJECT_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped
    # Casing is preserved (only the prefix match is case-insensitive) so the
    # normalized subject still reads naturally and two subjects differing only in
    # case stay distinct conversations.
    return text.strip()


# One rule for naming a message part that arrived without its own filename. It lives
# here beside the ingest write path — its only live caller — because the facts that
# select the name stem are messaging's: a chat message's id (carried in the message
# ``external_id`` a chat backend composes as ``<chat>/<id>``) and an email part's
# Content-ID. Storage's ``uploads`` module is ORM-free and messaging-agnostic, so the
# rule cannot live there; it composes storage's ``attachment_extension`` for the
# extension and ``fallback_attachment_name`` for the shared floor instead, keeping the
# byte→extension map owned once by storage. The backfill migration freezes its own copy.
_CID_SLUG_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9._-]")
_CID_SLUG_MAX = 80


def _cid_slug(cid: str) -> str:
    """Slug an email Content-ID into a filename stem.

    Strips the ``<>`` delimiters, keeps only ``[A-Za-z0-9._-]`` (dropping the rest,
    so a ``local@domain`` cid concatenates), and caps the length so a long cid never
    blows past the ``Part.name``/``File.filename`` column width.
    """

    core = (cid or "").strip().strip("<>")
    return _CID_SLUG_DISALLOWED_RE.sub("", core)[:_CID_SLUG_MAX]


def derived_part_name(*, mime: str, cid: str, external_id: str, is_email: bool, index: int = 0) -> str:
    """Return the display filename for a message part that arrived without its own name.

    One rule, applied at ingest for every backend and frozen into the backfill:

    - an **email** part (``is_email`` — the message's ``EMAIL`` kind) carrying a
      ``Content-ID`` (an inline image — the near-universal nameless email part)
      takes ``inline-{cid-slug}{ext}``;
    - any **other** message part takes the vendor message id — the segment after
      the last ``/`` of the ``<chat>/<id>`` ``external_id`` every chat backend
      composes — as ``{id}{ext}``, with a ``-{index}`` suffix distinguishing the
      second and later nameless parts of one message. This covers every chat
      kind, not just ``CHAT``: a Telegram broadcast post lands as a ``COMMENT``
      yet carries the same id-shaped ``external_id``;
    - anything left keeps storage's shared ``attachment{ext}`` fallback.

    ``is_email`` is the discriminator because ``Message.message_type`` is the
    framework's own classification — derived at ingest from the thread shape and
    denormalised onto every row — so the identical fact drives the live rule and
    the historical backfill, while ``external_id``'s ``/`` shape only *carries*
    the id the non-email branch reads. The extension is storage's
    ``attachment_extension``.
    """

    extension = attachment_extension(mime)
    if is_email:
        slug = _cid_slug(cid)
        if slug:
            return f"inline-{slug}{extension}"
    else:
        message_id = (external_id or "").rsplit("/", 1)[-1]
        if message_id:
            suffix = f"-{index}" if index else ""
            return f"{message_id}{suffix}{extension}"
    return fallback_attachment_name(mime)


# Parsed metadata is an externally controlled JSON envelope. Bound its canonical
# UTF-8 representation at the same conservative size as fragment vector input;
# reject rather than truncate because the envelope is explicitly lossless.
_MESSAGE_METADATA_MAX_BYTES = 512 * 1024


class ChannelQuerySet[ChannelT: Channel](IntegrationQuerySet[ChannelT]):
    """Chainable scopes over messaging channels and their pairing attempts."""

    def for_backend(self, backend_class: str) -> Self:
        """Constrain this channel selection to one declared backend."""

        return self.filter(backend_class=backend_class)

    def outbound_email(self, *, backend_class: str | None = None) -> Self:
        """Connected channels people send from whose declared backend has outbound email configured.

        ``backend_class`` narrows the selection to one declared backend. This
        predicate remains lazy and chainable; ``require_outbound_email`` refuses
        an empty selection with its coded reason.
        """

        return self.filter(self.outbound_email_rule(backend_class=backend_class))

    def outbound_email_rule(self, *, backend_class: str | None = None) -> models.Q:
        """:meth:`outbound_email` as a condition, for an expression that decides it per row.

        It reads the backend registry and settings, never a row, so it builds on
        any selection of this model, an empty one included. It does not check the
        channel's sender, which lives in its config or the settings, beyond SQL:
        that is checked when a message is sent (the backend's ``outbound_sender``),
        so a channel this admits can still refuse a message under ``channel``.
        """

        return models.Q(
            backend_class__in=self._outbound_email_backends(backend_class), lifecycle=IntegrationLifecycle.CONNECTED,
        )

    def public_backend_keys(self) -> tuple[str, ...]:
        """Channel implementations intended for user-visible messages."""

        field = self.model.backend_class.field
        return tuple(key for key in field.registered_keys() if not field.resolve_class(key).system_only)

    def _outbound_email_backends(self, backend_class: str | None) -> list[str]:
        """Configured email implementations people send from, in the channel's declared registry."""

        field = self.model.backend_class.field
        candidates = field.registered_keys() if backend_class is None else (backend_class,)
        return [
            key for key in candidates
            if not (backend := field.resolve_class(key)).system_only and backend.outbound_email_configured()
        ]

    def require_outbound_email(self, *, backend_class: str | None = None) -> Self:
        """Require configured transport and at least one connected channel in this selection."""

        if not self._outbound_email_backends(backend_class):
            raise OutboundEmailNotConfigured
        channels = self.outbound_email(backend_class=backend_class)
        if not channels.exists():
            raise OutboundEmailChannelMissing
        return channels

    def require_backend_target(self, public_id: str, *, backend_class: str, actor: Any = None) -> ChannelT:
        """Resolve an explicit import target, refusing a missing or other-backend channel uniformly.

        Without ``actor`` the caller already authorized the import: the target is
        read elevated and only its backend and public id decide it. With
        ``actor`` it is read through that actor's access, so a channel the actor
        cannot read is refused exactly as a missing one.
        """

        backend = self.model.backend_class.field.resolve_class(backend_class)
        readable = (
            self.with_actor(actor) if actor is not None
            else self.system_context(reason="messaging.channel.confirm_target")
        )
        channel = readable.for_backend(backend_class).from_public_id(public_id)
        if channel is None:
            raise ValidationError({"target": f"No {backend.label} channel {public_id!r}."})
        return channel

    def unfinished_pairing(self, user: Any, backend_class: str) -> Self:
        """Return the user's empty, never-claimed, non-paused channels, newest first.

        "Claimed" is the durable identity under the live implementation's
        ``state_identity_key``. A pairing report's ``own_id`` is diagnostic — a
        duplicate rejection or logout keeps it after releasing the claim — so
        it does not disqualify reuse. Message membership is the message owner's
        ``for_channel`` predicate; callers run elevated so it sees every message.
        """

        field = self.model.live_implementation_field()
        if field is None:
            raise ValueError("Unfinished pairing requires a live channel backend.")
        impl_class = field.resolve_class(backend_class)
        if not issubclass(impl_class, LiveBridgeImpl):
            raise ValueError("Unfinished pairing requires a live channel backend.")
        identity_key = impl_class.state_identity_key
        identity = f"subscription_state__{identity_key}"
        claimed = (
            models.Q(subscription_state__has_key=identity_key)
            & ~models.Q(**{identity: ""})
            & ~models.Q(**{identity: None})
        )
        message_model = apps.get_model("messaging", "Message")
        return (
            self.filter(
                ~models.Exists(message_model.objects.for_channel(models.OuterRef("pk"))),
                owner_id=user.pk,
                backend_class=backend_class,
            )
            .exclude(lifecycle=IntegrationLifecycle.PAUSED)
            .exclude(claimed)
            .order_by("-created_at", "-pk")
        )


_ChannelManagerBase = IntegrationManager.from_queryset(ChannelQuerySet)


class ChannelManager[ChannelT: Channel](_ChannelManagerBase[ChannelT]):
    """Channel factory + delete owner, bound as ``Channel.objects``.

    A Channel is a multi-table-inheritance child of the concrete ``Integration``, so
    its abstract source declares this manager for Django to inherit. It extends
    ``IntegrationManager`` and adds the
    channel-specific verbs: ``create_disconnected`` (vendor connect services) and the
    purge owner (:meth:`purge`/:meth:`inventory`) that deletes everything a channel
    ingested and forecasts the same scope for the delete-confirmation preview — one
    owner for both the destructive path and its forecast, so the preview cannot drift.
    """

    def claim_own_addresses(self) -> tuple[int, int]:
        """Claim each connected or paused, discovered channel's account handles for its owner; the repair.

        It runs ``Channel.claim_own_addresses`` for the channels connected before
        their committed discovery claimed them, admitted as their work is
        (``IntegrationQuerySet.ready_for_work``): a disconnected channel or one
        whose discovery has not succeeded claims nothing. Idempotent, so a rerun
        changes nothing. Returns how many distinct handles their channel's owner
        now controls and how many ``claim_control`` left for review instead.
        """

        controlled: set[int] = set()
        contested: set[int] = set()
        with system_context(reason="messaging.channel.claim_own_addresses"):
            channels = (
                self.filter(owner__isnull=False)
                .exclude(lifecycle=IntegrationLifecycle.DISCONNECTED)
                .ready_for_work()
                .order_by("pk")
            )
            for channel in channels:
                for handle in channel.claim_own_addresses():
                    (controlled if handle.controller_id == channel.owner_id else contested).add(handle.pk)
        return len(controlled), len(contested - controlled)

    def system_channel(self) -> ChannelT:
        """Return the system channel, messaging's install row, read as named system work; its one lookup.

        Elevated, because the ledger loads its target through the actor-scoped
        manager and administrators alone read the row; the row serves system work
        and is never handed to a viewer. Absent, it refuses with
        :class:`SystemChannelMissing` (``SYSTEM_CHANNEL_MISSING``, under ``channel``).
        """

        with system_context(reason="messaging.system_channel"):
            try:
                return apps.get_model("resources", "Resource").objects.resolve(SYSTEM_CHANNEL_XREF, model=self.model)
            except ValueError as error:
                raise SystemChannelMissing from error

    def system_mail_configured(self) -> bool:
        """Whether system mail can be sent, from settings alone: the one answer callers ask.

        The backend the channel's registry binds to the system key
        (``SYSTEM_CHANNEL_BACKEND``, which a host may rebind) decides, through its
        ``system_mail_configured()``; :meth:`MessageManager.compose_as_system` refuses
        exactly when this is false. It reads no row, so a projection may ask it per record.
        """

        try:
            self._require_system_mail()
        except ValidationError:
            return False
        return True

    def _require_system_mail(self) -> None:
        """Refuse unless the registered system backend answers that system mail can be sent.

        The refusal is the sender rule's coded one (under ``channel``) where it is the
        reason, else :class:`OutboundEmailNotConfigured`.
        """

        backend = cast("type[SystemChannelBackend]", self.model.backend_class.field.resolve_class(
            SYSTEM_CHANNEL_BACKEND,
        ))
        if not backend.system_mail_configured():
            backend.default_sender()
            raise OutboundEmailNotConfigured

    def default_vendor(self, backend_class: str, vendor: str | None = None) -> Any:
        """Return the seeded catalogue vendor a channel of ``backend_class`` is connected to.

        ``vendor`` names it; the backend key does when none is given. A protocol
        another vendor's account can serve (IMAP through a Google account) names
        that vendor, whose OAuth client the channel then connects through
        (``OAuthConnectIntent``). A vendor not loaded yet is the catalogue's refusal
        (``VendorManager.seeded``).
        """

        return apps.get_model("integrate", "Vendor").objects.seeded(vendor or backend_class)

    def create_disconnected(
        self,
        user: Any,
        *,
        name: str,
        backend_class: str,
        vendor: str | None = None,
        **extra: Any,
    ) -> Any:
        """Create one vendor-backed channel in its initial disconnected state, connected to :meth:`default_vendor`."""

        return self.create(
            vendor_id=self.default_vendor(backend_class, vendor).pk,
            owner_id=user.pk,
            backend_class=backend_class,
            display_name=self.normalized_name(name),
            lifecycle=IntegrationLifecycle.DISCONNECTED,
            created_by_id=user.pk,
            **extra,
        )

    def resume_or_create_pairing(self, user: Any, *, name: str, backend_class: str) -> Any:
        """Restart the user's newest unfinished pairing channel, or create one.

        A reused channel keeps its display name; ``name`` applies only to creation.
        Reuse resets an existing session store: a released claim can follow a
        duplicate-account rejection while the store still holds that linked
        account. Without a store there is nothing to wipe, so the channel simply
        resumes. A process-local lock backend cannot prove the reset safe, so there
        a channel with a store is left alone and a new one is created. Reset errors
        propagate without creating another channel, so an unproven shutdown leaves
        the store intact and the caller can retry shortly. The owner's row lock,
        taken before any channel row, serializes concurrent attempts so they reuse
        one channel instead of each creating its own.
        """

        field = self.model.live_implementation_field()
        if field is None:
            raise PairingActionError("This action requires a live channel.")
        if not issubclass(field.resolve_class(backend_class), LiveBridgeImpl):
            raise PairingActionError("This action requires a live channel.")
        actor = current_actor() or user
        with system_context(reason="messaging.resume_or_create_channel"), transaction.atomic():
            get_user_model().system_queryset().lock_if_supported(no_key=True).get(pk=user.pk)
            channel = self.unfinished_pairing(user, backend_class).first()
            if channel is not None and session_store_path(channel).exists() and not task_locks_are_cross_process():
                channel = None
            reused = channel is not None
            if channel is None:
                channel = self.create_disconnected(user, name=name, backend_class=backend_class)
        if reused and session_store_path(channel).exists():
            channel.reset_pairing()
        else:
            channel.resume_pairing()
        return channel.with_actor(actor)

    @staticmethod
    def normalized_name(name: str) -> str:
        """Return a channel display name stripped of surrounding space, refusing a blank one."""

        value = str(name or "").strip()
        if not value:
            raise ValueError("A channel name is required.")
        return value

    def named_import_channel(self, user: Any, *, name: str, backend_class: str) -> Any:
        """Return the owner's import channel with this name and backend, creating it once.

        Ordinary channels may share names; only this import factory promises
        reuse. The owner's row lock serializes concurrent first creation.
        """

        name = self.normalized_name(name)
        with system_context(reason="messaging.channel.named_import"), transaction.atomic():
            get_user_model().system_queryset().lock_if_supported(no_key=True).get(pk=user.pk)
            existing = (
                self.model._base_manager.filter(owner_id=user.pk, backend_class=backend_class, display_name=name)
                .order_by("pk")
                .first()
            )
            if existing is not None:
                return existing
            return self.create_disconnected(user, name=name, backend_class=backend_class)

    def inventory(self, channel: Any) -> dict[type[models.Model], int]:
        """Return ``{model: count}`` for every row a purge of ``channel`` would delete.

        Threads and messages are counted through their :meth:`ThreadQuerySet.for_channel` /
        :meth:`MessageQuerySet.for_channel` owner; the ``CASCADE`` children through
        :func:`_channel_cascade_children` — counts only, no materialization, so the preview
        stays a fixed number of queries on a 90k-message channel. Excludes the channel row
        and its ``Integration`` MTI parent: :meth:`DeletePreview.from_counts` derives those
        from ``target``. Runs elevated so the totals are the true purge scope regardless of
        the caller's REBAC row visibility.
        """

        thread_model = apps.get_model("messaging", "Thread")
        message_model = apps.get_model("messaging", "Message")
        with system_context(reason="messaging.channel.purge_inventory"):
            counts: dict[type[models.Model], int] = {
                thread_model: int(thread_model.objects.for_channel(channel).count()),
                message_model: int(message_model.objects.for_channel(channel).count()),
            }
            for model, predicate in _channel_cascade_children(channel):
                counts[model] = int(model._base_manager.filter(predicate).count())
        return {model: count for model, count in counts.items() if count}

    def purge(self, channel: Any) -> None:
        """Preflight ``delete``, tear down the ingested subtree, then delete the channel row.

        The channel's own ``delete`` permission is checked under the caller's actor first
        (the explicit-preflight shape :class:`~angee.messaging.models.ThreadedModelMixin`
        uses), then :meth:`ThreadManager.teardown_for_channel` removes the private
        thread/message subtree and the channel + MTI parent row is deleted under
        ``system_context`` — all in one transaction, so a denied or failing row delete rolls
        the teardown back. Purging first means the channel delete's collector never has to
        ``SET_NULL`` the rows it just removed. A ``ProtectedError``/``RestrictedError`` from
        a consumer addon that ``PROTECT``\\s a reverse FK to ``integrate.Integration``
        propagates (the transaction rolls back); ``_ChannelWriteBackend.delete_preview``
        catches it and surfaces a blocked preview rather than a raw 500. The deleted
        instance keeps its pk so the Hasura delete shape can return it.
        """

        # The manager rechecks delete authority, including callers outside GraphQL.
        if channel.declared_concrete_model() is not self.model:
            raise ValueError("A channel child must be deleted through its own capability.")
        if not channel.has_access("delete"):
            raise PermissionDenied(f"Denied: cannot delete {channel._meta.label}")
        if blockers := channel.purge_blockers():
            raise ProtectedError(
                "Retained source identity evidence protects this channel. Disconnect it to stop sync.", blockers,
            )
        thread_model = apps.get_model("messaging", "Thread")
        deleted_pk = channel.pk
        with transaction.atomic():
            thread_model.objects.teardown_for_channel(channel)
            with system_context(reason="messaging.channel.delete"):
                channel.delete()
        channel.pk = deleted_pk


def _bounded_message_metadata(value: dict[str, Any]) -> dict[str, Any]:
    """Return null-safe metadata or reject an envelope above the 512 KiB bound."""

    metadata = strip_null_bytes(value)
    encoded = STRINGIFIED_JSON.encode(metadata).encode("utf-8")
    if len(encoded) > _MESSAGE_METADATA_MAX_BYTES:
        raise ValidationError({"metadata": f"message metadata exceeds {_MESSAGE_METADATA_MAX_BYTES} UTF-8 JSON bytes"})
    return cast(dict[str, Any], metadata)


def _external_id_q(external_id: str) -> models.Q:
    """Return the indexed lookup predicate for one exact ``external_id``.

    Identity indexes carry ``MD5(external_id)`` — a fixed digest instead of the
    unbounded value — so an exact-value filter alone would seq-scan. Filtering on
    the annotated digest *and* the exact value hits the expression index while the
    exact comparison keeps a (theoretical) digest collision harmless. Callers pair
    this with :func:`_external_id_annotated` and their scope column (channel for
    messages, platform for threads).
    """

    digest = hashlib.md5(external_id.encode("utf-8")).hexdigest()
    return models.Q(_eid_digest=digest, external_id=external_id)


def _external_id_annotated(queryset: Any) -> Any:
    """Annotate the ``MD5(external_id)`` digest the identity indexes are built on."""

    return queryset.annotate(_eid_digest=MD5("external_id"))


def _edit_history_entry(
    *, edited_by_id: Any, prev_fragment_hashes: list[str], previous_original_author_id: Any = None,
) -> dict[str, Any]:
    """Return one newest-first ``edit_history`` entry — the shape both edit paths share.

    The replaced text itself is not copied: content-addressed fragments are
    immutable, so the prior hashes are enough to recover exactly what was replaced.
    """

    entry: dict[str, Any] = {
        "edited_at": timezone.now().isoformat(),
        "prev_fragment_hashes": prev_fragment_hashes,
    }
    if edited_by_id is not None:
        entry["edited_by_id"] = str(edited_by_id)
    if previous_original_author_id is not None:
        entry["previous_original_author_id"] = str(previous_original_author_id)
    return entry


def _subtype_scope_label(value: str) -> str:
    """Preserve subtype boundary whitespace/NUL cleanup before native field validation."""

    return strip_null_bytes(value or "").strip()


def message_subtype_options(model_label: str = "") -> tuple[dict[str, Any], ...]:
    """Return follower-selectable subtype options for ``model_label``.

    The option list is deterministic even before any message has created subtype
    rows. Existing global/model rows override labels and flags for their key.
    """

    subtype_model = apps.get_model("messaging", "MessageSubtype")
    options = subtype_model.builtin_options()
    labels = ["", _subtype_scope_label(model_label)]
    for subtype in subtype_model._base_manager.filter(model_label__in=labels, hidden=False).order_by(
        "sequence",
        "key",
        "sqid",
    ):
        options[str(subtype.key)] = {
            "key": str(subtype.key),
            "name": str(subtype.name),
            "description": str(subtype.description),
            "internal": bool(subtype.internal),
            "default": bool(subtype.default),
            "sequence": int(subtype.sequence),
        }
    return tuple(sorted(options.values(), key=lambda option: (option["sequence"], option["key"])))


def _message_search_query(term: str) -> models.Q:
    """Return the Odoo-style search predicate for one chatter search token.

    Titles need no arm of their own: a ``TITLE`` part's text is fragment text like
    any body paragraph, so ``parts__fragment__text`` covers subjects too. The
    substring arms serve the record-scoped chatter search (bounded by the record
    gate).
    """

    return (
        models.Q(preview__icontains=term)
        | models.Q(subtype__name__icontains=term)
        | models.Q(subtype__description__icontains=term)
        | models.Q(parts__name__icontains=term)
        | models.Q(parts__fragment__text__icontains=term)
        | models.Q(parts__file__filename__icontains=term)
        | models.Q(parts__file__title__icontains=term)
    )


# The `_order_at` annotation mirrors Message.chronological_key so
# the window/cursor filter on the exact `(sent_at, pk)` tuple the feed displays by —
# a backfilled email (older send time, newer pk) cannot skip, duplicate, or misorder
# at a page boundary. These express the keyset comparison against an `(at, pk)` anchor.


MESSAGE_ORDER = KeysetOrder("_order_at")
"""Messages' total chronology, ``_order_at`` then pk: every message page, keyset or offset, pages it."""


class _MessageChronology(TypedDict):
    """The hydrated timestamp used by record transcript windows and cursors."""

    _order_at: datetime


def _preview(body: ParsedPart | None, *, limit: int = 280) -> str:
    """Return a short text preview of a parsed body tree: the first plain body text, else the
    first HTML body stripped of its markup. A preview is user text and never carries tags.

    The one preview rule of every message writer: ingest, ``MessageManager.compose`` and a
    chatter post or edit. A plain body previews as its first ``limit`` characters."""

    plain = _first_body_text(body, html=False)
    if plain:
        return plain[:limit]
    html = _first_body_text(body, html=True)
    return " ".join(strip_tags(html).split())[:limit] if html else ""


def _first_body_text(part: ParsedPart | None, *, html: bool) -> str:
    if part is None:
        return ""
    is_html = (part.type or "").casefold() == "text/html"
    if part.text and part.role not in ("quoted", "signature") and is_html == html:
        return part.text
    for child in part.children:
        found = _first_body_text(child, html=html)
        if found:
            return found
    return ""


# The key under which a message stores the digest of what its last sync wrote, so an
# identical re-sync is recognised as a no-op (see ``MessageManager._ingest_one``).
_SYNC_HASH_KEY = "sync_hash"


class _FragmentContentWrites(models.QuerySet):
    """Preserve the content-addressed identity on both collection paths."""

    def update(self, **kwargs: Any) -> int:
        if {"text", "hash", "kind"}.intersection(kwargs):
            raise ValidationError("Fragment content is immutable.")
        return super().update(**kwargs)

    def bulk_create(self, objs: Iterable[Any], *args: Any, **kwargs: Any) -> list[Any]:
        if kwargs.get("update_conflicts") or (len(args) >= 3 and args[2]):
            raise ValidationError("Fragment content cannot be replaced on conflict.")
        return super().bulk_create(objs, *args, **kwargs)


class FragmentQuerySet[FragmentT: Fragment](_FragmentContentWrites, AngeeQuerySet[FragmentT]):
    """The scoped shared fragment collection."""


class FragmentUnscopedQuerySet[FragmentT: Fragment](_FragmentContentWrites, AngeeUnscopedQuerySet[FragmentT]):
    """The native base collection also preserves shared fragments."""


FragmentUnscopedManager = AngeeUnscopedManager.from_queryset(FragmentUnscopedQuerySet)
_FragmentManagerBase = AngeeManager.from_queryset(FragmentQuerySet)


class FragmentManager[FragmentT: Fragment](_FragmentManagerBase[FragmentT]):
    """Content-addressed text store: one row per distinct (null-stripped) text."""

    def search_query(self, term: str, *, search_type: str = "plain") -> SearchQuery:
        """Build a query with the same configuration as this store's vectors."""

        return SearchQuery(strip_null_bytes(term or "").strip(), search_type=search_type, config=SEARCH_CONFIG)

    def upsert(self, *, text: str, kind: str = "paragraph", created_by_id: Any = None) -> FragmentT:
        """Get-or-create a fragment by the SHA-256 of its cleaned (null-stripped, trimmed) text.

        A new fragment's ``search`` vector is stamped in the same transaction — the
        row is immutable and dedup means each unique text is vectorised exactly
        once, so no trigger or async queue is needed however many messages share it.
        """

        text = strip_null_bytes(text).strip()
        encoded = text.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        with transaction.atomic():
            fragment, created = self.get_or_create(
                hash=digest,
                defaults={"text": text, "kind": kind, "created_by_id": created_by_id},
            )
            if created:
                stamp_search_vector(self.model._base_manager.filter(pk=fragment.pk), text)
        return fragment


def _channel_cascade_children(channel: Any) -> tuple[tuple[Any, models.Q], ...]:
    """Return each ``(model, predicate)`` a channel purge deletes below its threads/messages.

    A fixed, bounded inventory of the real top-level ``CASCADE`` children of a channel's
    messages and threads — the delete removes exactly these (plus the threads and messages
    counted through their :meth:`for_channel` owner). Each predicate reaches the channel
    through the child's own delete root, so a plain ``.count()`` never materializes a row.
    The ``OR`` predicates join two independent to-one FKs (a notification FKs a message
    *or* a thread; an edge FKs a source *or* destination message), so each matching row
    still appears once — no fan-out to dedupe. A recipient's thread is its message's (the
    row takes it on insert, ``Recipient.save``, and
    :meth:`MessageManager.correct_source_thread` moves both), and a message in a channel's
    thread belongs to that channel (threads resolve inside the ingesting channel; a reply
    takes its parent's thread and channel), so counting by the message's channel reaches
    every recipient either cascade deletes. ``ThreadAttachment``
    counts a channel thread's source edges: a chatter thread is never channel-scoped.
    """

    by_message = models.Q(message__channel=channel)
    by_thread = models.Q(thread__channel=channel)
    return (
        (apps.get_model("messaging", "Part"), by_message),
        (apps.get_model("messaging", "Reaction"), by_message),
        (apps.get_model("messaging", "MessageStar"), by_message),
        (
            apps.get_model("messaging", "MessageEdge"),
            models.Q(src__channel=channel) | models.Q(dst__channel=channel),
        ),
        (apps.get_model("messaging", "Recipient"), by_message),
        (apps.get_model("messaging", "ThreadNotification"), by_message | by_thread),
        (apps.get_model("messaging", "ThreadFollower"), by_thread),
        (apps.get_model("messaging", "ThreadAttachment"), by_thread),
    )


if TYPE_CHECKING:

    class _BindingModel[T: models.Model](Protocol):
        def binding_threads(self, rows: Iterable[T], *, using: str) -> Sequence[Thread]: ...


class ThreadBindingWrites[RowT: Thread | ThreadBindingMixin](models.QuerySet[RowT]):
    """Lock all thread targets in deterministic order before validating a batch."""

    def bulk_create(
        self,
        objs: Iterable[RowT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[RowT]:
        rows = list(objs)
        # Let persistence refuse an unchecked update before resolving its proposed targets.
        model = cast("_BindingModel[RowT]", self.model)
        with (
            nullcontext()
            if update_conflicts
            else lock_binding_targets(model.binding_threads(rows, using=self.db), using=self.db)
        ):
            return super().bulk_create(
                rows,
                batch_size,
                ignore_conflicts,
                update_conflicts,
                tuple(update_fields) if update_fields is not None else None,
                tuple(unique_fields) if unique_fields is not None else None,
            )


class ThreadBindingQuerySet[T: Thread | ThreadBindingMixin](ThreadBindingWrites[T], AngeeQuerySet[T]):
    """Actor-scoped family writes."""


class ThreadBindingUnscopedQuerySet[T: Thread | ThreadBindingMixin](ThreadBindingWrites[T], AngeeUnscopedQuerySet[T]):
    """Native relation writes retain the same thread locks."""


class ThreadBindingHistoryQuerySet[T: Thread | ThreadBindingMixin](ThreadBindingWrites[T], AngeeHistoryQuerySet[T]):
    """Captured family writes."""


class ThreadBindingHistoryUnscopedQuerySet[T: Thread | ThreadBindingMixin](
    ThreadBindingWrites[T],
    AngeeHistoryUnscopedQuerySet[T],
):
    """Captured native relation writes."""


_ThreadBindingManagerBase = AngeeManager.from_queryset(ThreadBindingQuerySet)
_ThreadBindingUnscopedManagerBase = AngeeUnscopedManager.from_queryset(ThreadBindingUnscopedQuerySet)


class ThreadBindingManager[T: ThreadBindingMixin](_ThreadBindingManagerBase[T]):
    """Default scoped manager for rows that bind to threads."""


class ThreadBindingUnscopedManager[T: ThreadBindingMixin](_ThreadBindingUnscopedManagerBase[T]):
    """Default relation manager for rows that bind to threads."""


ThreadBindingHistoryManager = AngeeHistoryManager.from_queryset(ThreadBindingHistoryQuerySet)
ThreadBindingHistoryUnscopedManager = AngeeUnscopedManager.from_queryset(ThreadBindingHistoryUnscopedQuerySet)


class ThreadUnscopedQuerySet[T: Thread](MergeableQuerySet[T], ThreadBindingHistoryUnscopedQuerySet[T]):
    """Retained threads also lock thread-valued parents before batch inserts."""


_ThreadUnscopedManagerBase = AngeeUnscopedManager.from_queryset(ThreadUnscopedQuerySet)


class ThreadUnscopedManager[T: Thread](_ThreadUnscopedManagerBase[T]):
    """Unfiltered thread bindings shared by all thread extensions."""


if TYPE_CHECKING:
    from rebac import RebacQuerySet as _GraphQuerySet
else:
    _GraphQuerySet = models.QuerySet


class _MessageGraphDeletes[T: AngeeModel](_GraphQuerySet[T]):
    """Keep actor bulk deletes on Message and Thread's authorized teardown paths."""

    def delete(self) -> tuple[int, dict[str, int]]:
        if (
            self.query.combinator or self.query.is_sliced or self.query.distinct_fields
            or self._fields is not None
        ):
            return super().delete()
        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return super().delete()
        self._for_write = True
        with audit_denials(), transaction.atomic(using=self.db):
            rows = list(row_lock_queryset(self.model).using(self.db).filter(
                pk__in=self.order_by().values("pk"),
            ).order_by("pk"))
            for row in rows:
                with naming_denial(actor, "delete", to_object_ref(row)):
                    row.with_actor(actor).require_access("delete")
            deleted: Counter[str] = Counter()
            for row in rows:
                deleted.update(row.delete(using=self.db)[1])
            self._result_cache = None
            return sum(deleted.values()), dict(deleted)


class ThreadQuerySet[ThreadT: Thread](
    _MessageGraphDeletes[ThreadT],
    ThreadBindingWrites[ThreadT],
    MergeableQuerySet[ThreadT],
    OwnerQuerySet[ThreadT],
    AngeeHistoryQuerySet[ThreadT],
):
    """Chainable read scopes for message threads."""

    def name_untitled(self, names: Mapping[Any, str], *, created_by_id: Any = None) -> int:
        """Title this selection's untitled threads from source names; never rename one.

        ``names`` maps thread pks to names; a pk outside this selection is left
        alone. Each row is re-read under its lock, so a title set concurrently (a
        racing ingest) always wins. Returns the number of threads named.
        """

        fragment_model = apps.get_model("messaging", "Fragment")
        named = 0
        for pk, name in names.items():
            text = str(name or "").strip()
            if not text:
                continue
            with transaction.atomic():
                thread = (
                    self.sudo(reason="messaging.thread.name_untitled")
                    .lock_if_supported()
                    .filter(pk=pk, title__isnull=True)
                    .first()
                )
                if thread is None:
                    continue
                thread.title_id = fragment_model.objects.upsert(text=text, created_by_id=created_by_id).pk
                thread.save(update_fields=["title"])
                named += 1
        return named

    def inbox(self) -> Self:
        """Return channel/inbox threads — those not attached to a record — under ``read``.

        A thread whose ``kind`` is ``chatter`` is
        record chatter; it is reachable only through the record-scoped ``record_thread``
        payload (gated on the parent record's read) and must never surface in the
        owner-scoped generic ``threads`` list, aggregate, or by-pk lookup.
        The action replaces the caller's; a verb that needs another selects it
        after this one.
        """

        return self.filter(self.inbox_q()).with_action("read")

    @staticmethod
    def inbox_q(through: str = "") -> models.Q:
        """Select :meth:`inbox` threads, or rows reaching one through the relation path ``through``.

        A row qualifies while no thread in the redirect group of the thread it
        reaches (itself, for an empty ``through``) is a record's chatter.
        ``MessageQuerySet.inbox_q`` selects through a message's thread; a row without
        a thread has no survivor id, so it matches no group.

        The key arm tests the row's thread key; the redirect arm joins the
        thread (``MergeableQuerySet.redirect_groups_q``). Each is an uncorrelated
        hashed test of the chatter survivor ids, so a statement selecting a few
        rows by key still probes the key. PostgreSQL can hash each while its
        estimated survivor ids fit ``work_mem * hash_mem_multiplier``: roughly 32
        bytes per id, or 260,000 ids at the defaults of 4 MB * 2. Above that
        memory bound, the plan rescans the survivor list for each outer row.
        """

        # The base manager supplies the survivors structurally, without opening
        # a separately audited system read.
        thread_model = apps.get_model("messaging", "Thread")
        chatter = thread_model._base_manager.filter(kind=thread_model.Kind.CHATTER).survivor_ids()
        return ~MergeableQuerySet.redirect_groups_q(chatter, through)

    def of_conversation_kinds(self, kinds: Collection[str]) -> Self:
        """Return the threads of the named conversation kinds (:meth:`of_conversation_kinds_q`)."""

        return self.filter(self.of_conversation_kinds_q(kinds))

    @staticmethod
    def of_conversation_kinds_q(kinds: Collection[str], through: str = "") -> models.Q:
        """Select threads of conversation ``kinds``, or rows reaching one through the relation path ``through``.

        Each kind names a ``modality`` (``Thread.CONVERSATION_KINDS``) and the
        kinds unite. ``other`` is every other modality and, through a relation, a
        row without a thread, as ``MessageQuerySet.of_conversation_kinds`` reads a
        threadless message. No kinds selects every conversation but status feeds:
        one-way ``updates`` are read only when named. An unknown kind raises
        ``ValueError`` rather than widening the selection.
        """

        thread_model = apps.get_model("messaging", "Thread")
        named = thread_model.CONVERSATION_KINDS
        if not kinds:
            return ~models.Q(**{f"{through}modality": thread_model.Modality.STATUS})
        if any(kind not in {*named, "other"} for kind in kinds):
            raise ValueError("Unknown conversation kind.")
        predicate = models.Q(**{f"{through}modality__in": [named[kind] for kind in kinds if kind in named]})
        if "other" in kinds:
            if through:
                predicate |= models.Q(**{f"{through.removesuffix('__')}__isnull": True})
            predicate |= ~models.Q(**{f"{through}modality__in": list(named.values())})
        return predicate

    def for_channel(self, channel: Any) -> Self:
        """Return the threads that belong to ``channel`` — the purge-scope predicate.

        A channel's threads FK the shared ``integrate.Integration`` parent through the
        channel's Integration pk, so ``filter(channel=channel)`` resolves against that
        shared FK. The single owner of the thread channel-scope predicate: the teardown
        delete and the delete-preview count both read it, so they cannot drift.
        """

        return self.filter(channel=channel)

    def conversation_labels(self) -> dict[Any, str]:
        """Label each thread for the actor: its title, else the people in it.

        Status feeds use their category, never a title inferred from authors.
        An untitled direct thread names its counterpart; an untitled group names
        up to two people and counts the rest ("Anna, Tim +4"). People are the
        ``Message.sender`` handles of the actor-readable, untrashed inbound
        messages, other than the actor's own identity, most active first. A
        trashed message names no one, even to a reader who may still read it, so
        every reader sees one label; outbound messages are the account holder's,
        whichever handle sent them. A thread with no known people labels as ``""``
        so clients apply their own translated fallback. Evaluate on a bounded page
        of threads; each call costs a fixed number of queries.
        """

        rows = list(self.order_by().select_related("title").only("pk", "modality", "title__text"))
        labels = {thread.pk: thread.display_title for thread in rows}
        untitled = {thread.pk: thread.modality for thread in rows if not labels[thread.pk]}
        actor = self.actor() or current_actor()
        people: dict[Any, list[str]] = {pk: [] for pk in untitled}
        if untitled and actor is not None:
            handles = (
                apps.get_model("parties", "Handle")
                .objects.with_actor(actor)
                .with_sender_name()
                .excluding_identity_of(actor_user_id(actor))
            )
            message_model = apps.get_model("messaging", "Message")
            activity = (
                message_model.objects.with_actor(actor)
                .scoped_for_aggregate()
                .filter(
                    TrashQuerySet.untrashed_q(),
                    thread_id__in=list(untitled),
                    direction=message_model.Direction.INBOUND,
                    sender_id__in=models.Subquery(handles.values("pk")),
                )
                .order_by()
                .values("thread_id", "sender_id")
                .annotate(_turns=models.Count("pk"))
                .order_by("thread_id", "-_turns", "sender_id")
            )
            ranked = [(row["thread_id"], row["sender_id"]) for row in activity]
            names = dict(handles.filter(pk__in={handle for _, handle in ranked}).values_list("pk", "_sender_name"))
            for thread_id, handle_id in ranked:
                name = str(names.get(handle_id) or "").strip()
                if name and name not in people[thread_id]:
                    people[thread_id].append(name)
        for pk, modality in untitled.items():
            present = people[pk]
            if modality == self.model.Modality.DIRECT and present:
                labels[pk] = present[0]
            elif modality == self.model.Modality.GROUP and present:
                shown = ", ".join(present[:2])
                labels[pk] = f"{shown} +{len(present) - 2}" if len(present) > 2 else shown
        return labels


_ThreadManagerBase = AngeeHistoryManager.from_queryset(ThreadQuerySet)


class ThreadManager[ThreadT: Thread](_ThreadManagerBase[ThreadT]):
    """Owns thread resolution — the 4-step RFC-5322 priority under a row lock."""

    @staticmethod
    def for_record_filter(record: Any, *, role: str = "chatter") -> models.Q:
        """Structural thread membership for a record and its requested transcript role."""

        if role != "chatter":
            edge = apps.get_model("messaging", "ThreadAttachment")
            links = edge._base_manager.filter(edge.objects.for_record_filter(record, role=role))
            return models.Q(pk__in=links.values("thread_id")[:1])
        if record.pk is None:
            return models.Q(pk__in=[])
        content_type, object_id = generic_pointer_target(record)
        return models.Q(parent_content_type=content_type, parent_object_id=object_id, kind="chatter")

    def chatter_for(self, record: Any) -> ThreadT | None:
        """Resolve existing chatter, admitting the surviving record when redirected."""

        thread = self.model._base_manager.filter(self.for_record_filter(record)).first()
        if thread is not None and thread.merged_into_id is not None:
            thread = thread.canonical()
            target = thread.require_threaded_target()
            if isinstance(target, AngeeModel):
                target.require_access(target.thread_read_access)
            elif not target._message_read_allowed():
                raise PermissionDenied("Reading a redirected chatter thread requires record read access.")
        return thread

    def readable_for_record(self, record: Any, *, role: str = "chatter") -> ThreadT | None:
        """An admitted record reveals its chatter; source transcripts require thread read too."""

        if role != "chatter":
            edge = apps.get_model("messaging", "ThreadAttachment").objects.readable_for_record(record, role=role)
            return cast(ThreadT, edge.thread) if edge is not None else None
        actor = current_actor()
        if (thread := _READABLE_THREADS.get(record, role, actor)) is not None:
            return thread
        thread = self.chatter_for(record)
        _READABLE_THREADS.remember(record, role, actor, thread)
        return thread

    def ensure_chatter(self, record: Any, *, title: str = "") -> ThreadT:
        """Create one ownerless, channel-free chatter on the canonical record parent.

        The parent constraint guarantees one chatter; the deterministic external
        identity converges concurrent first posts on that same physical row.
        The record's verb owns admission; these rows are its bookkeeping.
        """

        if record.pk is None:
            raise ValueError("Cannot attach a thread to an unsaved record.")
        content_type, object_id = generic_pointer_target(record)
        _assert_canonical_composes_thread_mixin(record, content_type)
        host_broadcasts = isinstance(record, ThreadedModelMixin) and record.thread_broadcasts_changes
        thread = self.chatter_for(record)
        with system_context(reason="messaging.thread.chatter"), transaction.atomic():
            if thread is None:
                fragment_model = apps.get_model("messaging", "Fragment")
                title_text = strip_null_bytes(title or str(record)).strip()
                title_fragment = fragment_model.objects.upsert(text=title_text) if title_text else None
                thread, _created = self.get_or_create_by_external_id(
                    platform=Handle.Platform.OTHER,
                    external_id=f"record:{content_type.app_label}.{content_type.model}:{object_id}:chatter",
                    ownerless=True,
                    defaults={
                        **generic_target(record).lookups(self.model, "parent"),
                        "kind": self.model.Kind.CHATTER,
                        "title_id": title_fragment.pk if title_fragment is not None else None,
                        "modality": self.model.Modality.GROUP,
                        "visibility": self.model.Visibility.PRIVATE,
                        "host_broadcasts_changes": host_broadcasts,
                    },
                )
            if thread.kind != self.model.Kind.CHATTER:
                raise ValidationError("The record's chatter identity already names a conversation.")
            if thread.host_broadcasts_changes != host_broadcasts:
                self.model._base_manager.filter(pk=thread.pk).update(host_broadcasts_changes=host_broadcasts)
                thread.host_broadcasts_changes = host_broadcasts
            if thread.owner_id is not None:
                self.filter(pk=thread.pk).release(get_user_model()(pk=thread.owner_id))
                thread.owner = None
        return thread

    def teardown_for_target(self, target: Any) -> None:
        """Retire private chatter; merged containers keep messages, follows and receipts.

        Source attachments can keep an otherwise unmerged thread shared, as before.
        Independently retained conversations are never deleted with a record parent.
        The target owns the lock order, including locks preceding its own row.
        """

        _READABLE_THREADS.forget(target)
        if target.pk is None:
            return
        with system_context(reason="messaging.record_thread.teardown"), transaction.atomic():
            if isinstance(target, AngeeModel):
                target.lock_for_delete()
            else:
                content_type, object_id = generic_pointer_target(target)
                target_model = content_type.model_class()
                if target_model is None:
                    return
                row_lock_queryset(target_model).filter(pk=object_id).exists()
            threads = list(self.model._base_manager.all().lock_if_supported().filter(
                self.for_record_filter(target),
            ).order_by("pk"))
            for thread in threads:
                if thread.merged_into_id is not None:
                    survivor = thread.canonical()
                    if survivor.kind != self.model.Kind.CHATTER or survivor.parent is None:
                        raise ValidationError("Retained chatter requires a surviving record thread before deletion.")
                elif not thread.attachments.exclude(
                    apps.get_model("messaging", "ThreadAttachment").objects.source_record_filter(target),
                ).exists():
                    thread.delete()
                    continue
                # The retired record no longer owns chatter. A retained container
                # stays in its redirect group, whose surviving chatter still hides it.
                thread.kind = self.model.Kind.CONVERSATION
                thread.save(update_fields=("kind", "updated_at"))

    @staticmethod
    def chat_key_prefix(channel: Any) -> str:
        """The external-id namespace of one channel's named chat threads."""

        return f"chat:{channel.pk if channel is not None else ''}:"

    def fill_chat_titles(self, channel: Any, titles: Mapping[str, str], *, created_by_id: Any = None) -> int:
        """Name a channel's untitled chat threads from source conversation names.

        ``titles`` maps a source conversation id (the ``ParsedThread.external_id``)
        to its name; see :meth:`name_untitled`.
        """

        prefix = self.chat_key_prefix(channel)
        wanted = {f"{prefix}{key}": name for key, name in titles.items()}
        untitled = (
            self.sudo(reason="messaging.thread.fill_chat_titles")
            .filter(channel_id=channel.pk, title__isnull=True, external_id__in=list(wanted))
            .values_list("pk", "external_id")
        )
        return self.name_untitled(
            {pk: wanted[external_id] for pk, external_id in untitled},
            created_by_id=created_by_id,
        )

    def referenced_thread(self, *, platform: str, channel: Any, in_reply_to: str, references: tuple[str, ...]) -> Any:
        """Read the channel-local reference winner without locking or creating a thread."""

        message_model = apps.get_model("messaging", "Message")
        if in_reply_to:
            reply_to = (
                message_model.objects.with_external_ids([in_reply_to])
                .filter(
                    platform=platform,
                    channel=channel,
                )
                .select_related("thread")
                .first()
            )
            if reply_to is not None and reply_to.thread_id:
                return reply_to.thread
        if references:
            ref_map = {
                row.external_id: row
                for row in message_model.objects.with_external_ids(list(references)).filter(
                    platform=platform, channel=channel,
                ).select_related("thread")
            }
            for external_id in reversed(references):
                row = ref_map.get(external_id)
                if row is not None and row.thread_id:
                    return row.thread
        return None

    def resolve(
        self,
        *,
        platform: str,
        channel: Any,
        subject: str = "",
        in_reply_to: str = "",
        references: tuple[str, ...] = (),
        message_external_id: str = "",
        created_by_id: Any = None,
        modality: Any = None,
        visibility: Any = None,
        thread: ParsedThread | None = None,
    ) -> Any:
        """Resolve the thread a message belongs to, creating one if needed.

        A source that *names* its conversation (a chat adapter's
        :class:`~angee.messaging.backends.ParsedThread`) resolves first and
        directly: the thread keys on ``chat:<channel>:<external_id>`` — this
        manager owns the deterministic-key namespace (``chat:`` beside
        ``subj:``/``msg:``), so adapters pass raw conversation ids and never
        compose prefixes. Every source thread is channel-scoped: two accounts
        retain separate transport and membership occurrences, and ``same_as``
        evidence folds one into the other as a redirect. The hint's ``modality``/
        ``visibility`` land on a newly created thread only — a broadcast source
        names its feed public at the adapter that knows it, instead of every
        public source re-owning the visibility default. Its ``title`` also fills
        an established thread that has none, and never replaces an existing one.

        Otherwise the email priority applies: ``In-Reply-To`` → ``References``
        (newest-first, i.e. right-to-left, resolved in one batch query) →
        normalised subject, matched only on a subject-grouped (``subj:``) thread,
        never on one a composed message started → a new thread. The subject
        match and the create run under ``select_for_update`` on a deterministic external id
        (``subj:<normalized>`` or ``msg:<id>``) so two concurrent batches
        resolving the same subject collide on the unique constraint and converge
        to one thread instead of double-creating.

        A message with no threading hint *and* no subject keys on ``msg:<external_id>``
        — its own one-message thread, never merged with another, because there is no
        key to merge on (collapsing keyless messages would fuse unrelated mail). The
        inbox groups such threads individually; they read as standalone conversations.

        ``modality``/``visibility`` land a *newly created* thread under a non-email
        :class:`~angee.messaging.models.Thread.Modality` /
        :class:`~angee.messaging.models.Thread.Visibility` — a public feed passes
        ``PUBLIC_THREAD``/``PUBLIC`` so the row is born public instead of being
        bulk-updated afterward. Each defaults to the private email-thread shape and is
        ignored when an existing thread is reused (an established thread keeps its own).
        """

        fragment_model = apps.get_model("messaging", "Fragment")
        if thread is not None and thread.external_id:
            title = (
                fragment_model.objects.upsert(text=thread.title, created_by_id=created_by_id) if thread.title else None
            )
            named, _created = self.get_or_create_by_external_id(
                platform=platform,
                external_id=f"{self.chat_key_prefix(channel)}{thread.external_id}",
                defaults={
                    "channel_id": channel.pk if channel is not None else None,
                    "title_id": title.pk if title is not None else None,
                    "modality": thread.modality or modality or self.model.Modality.DIRECT,
                    "visibility": thread.visibility or visibility or self.model.Visibility.PRIVATE,
                    "metadata": thread.metadata,
                    "created_by_id": created_by_id,
                },
            )
            # Sources may learn a conversation's name after its first message (a
            # group subject); fill an untitled thread, never rename one.
            if (
                title is not None
                and named.title_id is None
                and self.name_untitled({named.pk: thread.title}, created_by_id=created_by_id)
            ):
                named.refresh_from_db(fields=["title"])
            return named
        referenced = self.referenced_thread(
            platform=platform, channel=channel, in_reply_to=in_reply_to, references=references,
        )
        if referenced is not None:
            return referenced

        normalized = normalize_subject(subject)
        with transaction.atomic():
            if normalized:
                # Subject grouping is a hash lookup on the content-addressed store:
                # the normalized text's fragment (if any) is the only row a matching
                # thread's title pointer can reference, so the tier costs one unique
                # hash probe plus one indexed FK filter — no normalized-text column.
                title_digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                title_fragment = fragment_model._base_manager.filter(hash=title_digest).first()
                if title_fragment is not None:
                    # Only a subject-grouped thread takes mail by subject: a conversation a
                    # person started (``msg:``) is joined through its threading headers alone.
                    existing = (
                        self.lock_if_supported()
                        .filter(platform=platform, channel=channel, title=title_fragment)
                        .filter(external_id__startswith="subj:")
                        .order_by("-created_at")
                        .first()
                    )
                    if existing is not None:
                        return existing
            return self.open_thread(
                platform=platform,
                channel=channel,
                message_external_id=message_external_id,
                subject=normalized,
                group_by_subject=True,
                created_by_id=created_by_id,
                modality=modality,
                visibility=visibility,
            )

    def open_thread(
        self,
        *,
        platform: str,
        channel: Any,
        message_external_id: str,
        subject: str = "",
        group_by_subject: bool,
        created_by_id: Any = None,
        modality: Any = None,
        visibility: Any = None,
    ) -> ThreadT:
        """Get or create, in one transaction, the thread a message with no threading hint starts.

        ``group_by_subject`` keys a subject-bearing thread on its normalised
        subject (``subj:``), as a received email is grouped; otherwise the thread
        is the message's own, ``msg:<external id>``, titled with the normalised
        subject when there is one, so messages that only share a subject never
        fuse. :meth:`resolve` creates such a thread through it; a source's named
        conversation (``chat:``) is created by :meth:`resolve` itself.
        """

        normalized = normalize_subject(subject)
        with transaction.atomic():
            title = (
                apps.get_model("messaging", "Fragment").objects.upsert(text=normalized, created_by_id=created_by_id)
                if normalized else None
            )
            thread, _created = self.get_or_create_by_external_id(
                platform=platform,
                external_id=f"subj:{normalized}" if normalized and group_by_subject else f"msg:{message_external_id}",
                defaults={
                    "channel_id": channel.pk if channel is not None else None,
                    "title_id": title.pk if title is not None else None,
                    "modality": modality or self.model.Modality.EMAIL_THREAD,
                    "visibility": visibility or self.model.Visibility.PRIVATE,
                    "created_by_id": created_by_id,
                },
            )
        return cast("ThreadT", thread)

    def get_or_create_by_external_id(
        self,
        *,
        platform: str,
        external_id: str,
        defaults: dict[str, Any],
        ownerless: bool = False,
    ) -> tuple[Any, bool]:
        """Get-or-create a thread on its ``(channel, platform, external_id)`` identity, indexed.

        A plain ``get_or_create(external_id=...)`` would seq-scan (the identity index
        carries the MD5 digest, not the value), so the read side filters through
        :func:`_external_id_q`; the create side relies on the expression unique
        constraint to serialise a concurrent first insert, re-reading on conflict —
        the same converge-on-unique contract the old column constraint provided.
        Channel-bound inserts skip personal ownership through the model's save;
        their access follows the channel while creation attribution remains intact.
        ``ownerless`` inserts a thread nobody owns (a record's chatter).
        """

        # Identity resolution is system bookkeeping (the callers gate reads at their
        # own surface), so it runs elevated — a REBAC-scoped read that cannot see
        # the existing row would double-create and then dead-end.
        # Let Django's FK descriptor resolve either channel= or channel_id=,
        # and use that same proposed row for the insert if no occurrence exists.
        thread = self.model(platform=platform, external_id=external_id, **defaults)
        identities = self.system_context(reason="messaging.thread.identity").lock_if_supported()
        queryset = _external_id_annotated(identities).filter(
            _external_id_q(external_id), platform=platform, channel_id=thread.channel_id,
        )
        existing = queryset.first()
        if existing is not None:
            return existing, False
        try:
            with transaction.atomic():
                thread.save(force_insert=True, ownerless=ownerless)
                return thread, True
        except IntegrityError:
            existing = queryset.first()
            if existing is None:
                raise
            return existing, False

    def teardown_for_channel(self, channel: Any) -> None:
        """Purge every thread and message that belongs to ``channel``.

        Deleting a channel is a purge, not an orphan: its threads and messages FK the
        shared ``integrate.Integration`` parent with ``SET_NULL`` (so a bulk integration
        teardown never cascades into unrelated messages), which means deleting the
        channel row alone would leave its conversation rows behind pointing at nothing.
        This deletes messages first (including messages without a thread), then threads,
        so their ``CASCADE`` subtrees (parts, reactions, recipients, followers,
        notifications, attachments) go with them. Only *this*
        channel's ``(channel, external_id)`` message rows are touched, so the same
        logical message reached through another channel — a separate row in that
        channel — survives, and a body ``Fragment`` shared with it is spared (parts FK it
        with ``SET_NULL``). Runs under ``system_context`` like the other messaging
        teardown paths; ``channel`` is a Channel (an MTI child of Integration whose pk is
        the Integration pk), so :meth:`MessageQuerySet.for_channel` /
        :meth:`ThreadQuerySet.for_channel` resolve against the shared FK. Both deletes run
        under :func:`~angee.base.signals.mute_changes`: each Message/Thread declares
        ``changes()``, so without muting the ``post_delete`` publisher would fire once per
        row — an ``exists()`` thread probe plus a buffered ``group_send`` for every purged
        row — turning a 90k-message purge into ~180k queries and 90k broadcasts. The single
        Channel-delete event the console's channel list needs is emitted by the later
        ``channel.delete()``, which runs outside this muted teardown.
        """

        if channel.pk is None:
            return
        message_model = apps.get_model("messaging", "Message")
        # Channel deletion authorizes its thread teardown even when a thread has
        # another owner; the thread's own delete gate remains owner/admin-only.
        with system_context(reason="messaging.channel.teardown"), mute_changes(), transaction.atomic():
            for model in (message_model, self.model):
                # A copy in another channel outlives its purged survivor as a canonical row.
                purged = model.objects.for_channel(channel).order_by().values("pk")
                model._base_manager.filter(merged_into__in=purged).update(merged_into=None)
            message_model.objects.for_channel(channel).delete()
            self.for_channel(channel).delete()


_READABLE_THREADS = ReaderMemo("_messaging_readable_threads")

_READABLE_ATTACHMENTS = ReaderMemo("_messaging_readable_attachments")
"""A record's readable thread attachments per role, for the reader that read them."""


class ThreadAttachmentManager[ThreadAttachmentT: ThreadAttachment](ThreadBindingHistoryManager[ThreadAttachmentT]):
    """Own source-conversation links; the thread manager owns record chatter."""

    def _label(self, value: str) -> str:
        """Bound the edge's display label; the record and title fragment retain full text."""

        return strip_null_bytes(value)[: self.model._meta.get_field("label").max_length]

    @staticmethod
    def for_record_filter(record: Any, *, role: str = "source") -> models.Q:
        """Saved attachment identity, usable on structural or authorized rows."""
        if role != "source":
            raise ValueError("Thread attachments support only source links.")
        if record.pk is None:
            return models.Q(pk__in=[])
        content_type, object_id = generic_pointer_target(record)
        return models.Q(content_type=content_type, object_id=object_id, role=role)

    def for_record(self, record: Any, *, role: str = "source") -> ThreadAttachmentT | None:
        """Return the existing thread attachment for ``record`` and ``role``."""

        if record.pk is None:
            return None
        edges = self.model._base_manager
        attachment = (
            edges.select_related("thread")
            .filter(self.for_record_filter(record, role=role))
            .first()
        )
        return attachment

    def readable_for_record(self, record: Any, *, role: str = "source") -> ThreadAttachmentT | None:
        """Return ``for_record``'s edge once the actor may read the thread it discloses.

        An attached source conversation requires its thread's read in addition
        to the record's admission.
        The edge is remembered on ``record`` per role for the reader (a
        ``ReaderMemo``: never without an actor or under sudo), so the reads of one
        record payload resolve it once. An absent edge is not remembered (a verb
        may create it next), and the verbs that bind or remove a record's edges
        forget the record's remembered ones.
        """

        actor = current_actor()
        if (attachment := _READABLE_ATTACHMENTS.get(record, role, actor)) is not None:
            return attachment
        attachment = self.for_record(record, role=role)
        if attachment is not None and not attachment.thread.has_access("read"):
            raise PermissionDenied("Reading this attachment requires thread read access.")
        _READABLE_ATTACHMENTS.remember(record, role, actor, attachment)
        return attachment

    @staticmethod
    def forget_for_record(record: Any) -> None:
        """Drop the edges :meth:`readable_for_record` remembered on ``record``."""

        _READABLE_ATTACHMENTS.forget(record)

    def source_record_filter(self, record: Any) -> models.Q:
        """All source edges on the target's canonical permission identity."""
        if record.pk is None:
            return models.Q(pk__in=[])
        return models.Q(**generic_target(record).lookups(self.model, "target"), role="source")

    def source_threads_for_record(self, record: Any) -> Any:
        """Return every source-conversation edge attached to ``record``."""

        if record.pk is None:
            return self.model._base_manager.none()
        record.require_access("read")
        visible_threads = apps.get_model("messaging", "Thread").objects.all().scoped().values("pk")
        return (
            self.all()
            .scoped()
            .select_related("thread")
            .filter(
                self.source_record_filter(record),
                thread_id__in=models.Subquery(visible_threads),
            )
        )

    def bind_source_thread(
        self,
        record: Any,
        thread: Any,
        *,
        label: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Attach one existing conversation as retained source evidence for ``record``.

        Source edges do not turn the conversation into record chatter. The edge's
        ``create`` requires write on the record through the relation its type
        declares, so a type no relation names is refused under an actor. An
        edge also names its thread, so the library's backed-edge gate requires
        write on that thread.
        ``ValueError`` names an unsaved or untyped record.
        """

        if thread.pk is None:
            raise ValueError("Source thread attachment requires a saved thread.")
        key = generic_target(record).lookups(self.model, "target")
        values = {
            "label": self._label(label or str(record)),
            "metadata": strip_null_bytes(metadata or {}),
        }
        with transaction.atomic():
            self._lock_ends(key, thread)
            attachment, _created = self.get_or_create(thread_id=thread.pk, role="source", **key, defaults=values)
        self.forget_for_record(record)
        return attachment

    def unbind_source_thread(self, record: Any, thread: Any) -> int:
        """Remove only the selected source edge; its ``delete`` requires write on the record and thread."""

        if thread.pk is None:
            return 0
        key = generic_target(record).lookups(self.model, "target")
        with transaction.atomic():
            self._lock_ends(key, thread)
            deleted, _details = self.filter(thread=thread, role="source", **key).delete()
        self.forget_for_record(record)
        return int(deleted)

    @staticmethod
    def _lock_ends(key: Mapping[str, Any], thread: Any) -> None:
        """Lock the record and the thread before a source edge is written."""

        target_model = key["content_type"].model_class()
        if target_model is None:
            raise ValueError("Source attachment target model is unavailable.")
        target_model.system_queryset(lock=("self",)).get(pk=key["object_id"])
        type(thread).system_queryset(lock=("self",)).get(pk=thread.pk)


class ThreadFollowerQuerySet[ThreadFollowerT: ThreadFollower](
    ThreadBindingWrites[ThreadFollowerT],
    AngeeHistoryQuerySet[ThreadFollowerT],
):
    """Chainable read scopes for record chatter followers."""

    @staticmethod
    def user_q(user: Any) -> models.Q:
        """Select a user's existing person follows without creating or loading the person."""

        user_id = _resolve_user_id(user=user)
        if user_id is None:
            return models.Q(pk__in=[])
        people = apps.get_model("parties", "Person")._base_manager.filter(user_id=user_id)
        return models.Q(party_id__in=people.values("pk"))

    @staticmethod
    def _preference_order(thread_id: Any) -> tuple[models.Case, str]:
        return models.Case(models.When(thread_id=thread_id, then=0), default=1), "pk"

    def for_thread(self, thread: Any) -> Self:
        return self.filter(thread_id__in=thread.member_threads().values("pk"))

    def effective_for_thread(self, thread: Any) -> Self:
        """Current thread preferences win; otherwise retain the earliest physical follow.

        Which physical follow represents a party is a fact of the rows, not an
        access decision: the choice reads the table unscoped, and the caller's
        own scope (an actor, a sudo) applies to the rows it returns.
        """

        members = thread.member_threads().values("pk")
        physical = self.model._base_manager.filter(thread_id__in=members)
        kept = (
            physical.filter(party_id=models.OuterRef("party_id"))
            .order_by(*self._preference_order(thread.canonical().pk))
            .values("pk")[:1]
        )
        return self.filter(thread_id__in=members, pk=models.Subquery(kept))


_ThreadFollowerManagerBase = AngeeHistoryManager.from_queryset(ThreadFollowerQuerySet)


_NEEDACTION = ReaderMemo("_messaging_needaction")
"""A page message's needaction marker, for the reader whose unread scan answered it."""


class ThreadFollowerManager[ThreadFollowerT: ThreadFollower](_ThreadFollowerManagerBase[ThreadFollowerT]):
    """Owns party subscriptions to model-attached chatter threads."""

    def for_message_expression(self, user: Any) -> models.QuerySet[ThreadFollowerT]:
        """Correlate follows to an outer message, ordered by the effective preference."""

        thread_model = self.model.thread.field.related_model
        survivor = thread_model(pk=MergeableQuerySet.survivor_id(
            "thread__", ref=lambda name: models.OuterRef(models.OuterRef(name)),
        ))
        members = thread_model._base_manager.redirect_group(survivor).values("pk")
        current_thread = MergeableQuerySet.survivor_id("thread__", ref=models.OuterRef)
        preference, tie = ThreadFollowerQuerySet._preference_order(current_thread)
        return self.model._base_manager.filter(
            ThreadFollowerQuerySet.user_q(user), thread_id__in=members,
        ).alias(_thread_preference=preference).order_by("_thread_preference", tie)

    def followed_threads(self, user: Any) -> models.QuerySet[Any]:
        """The ``pk`` of every thread in the redirect group of a thread ``user`` follows, uncorrelated.

        A message has a :meth:`for_message_expression` follow exactly when its
        thread is in this set; it is read once per statement.
        """

        thread_model = self.model.thread.field.related_model
        follows = self.model._base_manager.filter(ThreadFollowerQuerySet.user_q(user)).values("thread_id")
        followed = thread_model._base_manager.filter(pk__in=follows).survivor_ids()
        return thread_model._base_manager.redirect_groups(followed).order_by().values("pk")

    def get_party_id(self, *, party: Any = None, user: Any = None, user_id: Any = None, create: bool = False) -> Any:
        """Resolve a follower identity; only a subscribing write creates a person."""

        if party is not None:
            if user is not None or user_id is not None:
                raise ValueError("Pass a party or a user, not both.")
            if not isinstance(party, apps.get_model("parties", "Party")) or party.pk is None:
                raise ValueError("A saved party is required to follow a thread.")
            return party.pk
        resolved_user_id = _resolve_user_id(user=user, user_id=user_id)
        if resolved_user_id is None:
            return None
        if create:
            with system_context(reason="messaging.follower.person"):
                account = user if user is not None else get_user_model()._base_manager.get(pk=resolved_user_id)
                return apps.get_model("parties", "Party").objects.for_user(account).pk
        parties = apps.get_model("parties", "Party").objects.system_context(reason="messaging.follower.person")
        return parties.person_id_for_user(resolved_user_id)

    def _require_follow_access(self, record: Any, party_id: Any) -> None:
        """A person manages their own follow; a record moderator may manage others."""

        if is_sudo():
            return
        actor_id = actor_user_id(current_actor())
        if actor_id is not None and party_id == self.get_party_id(user_id=actor_id):
            return
        if not record.can_moderate():
            raise PermissionDenied("Managing another party's follow requires moderator access to the record.")

    def _person_account(self, party_id: Any) -> Any | None:
        """Return the human account for a party, if this is an account follow."""

        parties = apps.get_model("parties", "Party").objects.system_context(reason="messaging.follower.account")
        return parties.account_for_party(party_id)

    def end_unreadable_for_record(self, record: Any, *, role: str = "chatter") -> int:
        """End person-account follows after an access owner's revoke or seat removal."""

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return 0
        people = list(
            apps.get_model("parties", "Person")
            ._base_manager.filter(
                pk__in=self.model._base_manager.filter(
                    thread_id__in=thread.member_threads().values("pk"),
                ).values("party_id"),
                user__kind="person",
            )
            .select_related("user")
        )
        allowed = thread.require_threaded_target().thread_reader_ids(
            account for person in people if (account := person.user) is not None
        )
        with system_context(reason="messaging.follower.read_revoked"):
            removed, _ = self.model._base_manager.filter(
                thread_id__in=thread.member_threads().values("pk"),
                party_id__in=[person.pk for person in people if person.user_id not in allowed],
            ).delete()
        return removed

    def end_unreadable_for_party(self, party: Any) -> int:
        """Recheck an account's follows against the surviving chatter parent."""

        with system_context(reason="messaging.follower.seat_revoked"):
            threads = apps.get_model("messaging", "Thread")._base_manager.filter(
                pk__in=self.model._base_manager.filter(party_id=party.pk).values("thread_id"),
            )
            return self._end_unreadable_threads(threads, party_id=party.pk)

    def end_unreadable_for_collections(self, collections: Sequence[models.QuerySet[Any]]) -> int:
        """Recheck record follows across changed access collections in batches."""

        selection = models.Q(pk__in=[])
        for rows in collections:
            if not issubclass(rows.model, ThreadedModelMixin):
                continue
            content_type = ContentType.objects.get_for_model(generic_pointer_model(rows.model))
            selection |= models.Q(parent_content_type=content_type, parent_object_id__in=rows.order_by().values("pk"))
        with system_context(reason="messaging.follower.access_revoked"):
            threads = apps.get_model("messaging", "Thread")._base_manager.filter(selection, kind="chatter")
            return self._end_unreadable_threads(threads)

    def _end_unreadable_threads(self, threads: Any, *, party_id: Any | None = None) -> int:
        """Use each surviving parent's account scope and delete revoked follows together."""

        thread_model = apps.get_model("messaging", "Thread")
        members = list(thread_model._base_manager.redirect_groups(threads.survivor_ids()).values_list(
            "pk", "merged_into_id", "parent_content_type_id", "parent_object_id", "kind",
        ))
        targets = {pk: (content_type_id, object_id)
                   for pk, merged_into_id, content_type_id, object_id, kind in members
                   if merged_into_id is None and kind == thread_model.Kind.CHATTER}
        parents = {pk: targets[merged_into_id or pk]
                   for pk, merged_into_id, _content_type_id, _object_id, _kind in members
                   if (merged_into_id or pk) in targets}
        follows = self.model._base_manager.filter(thread_id__in=parents)
        if party_id is not None:
            follows = follows.filter(party_id=party_id)
        follow_rows = list(follows.values_list("pk", "thread_id", "party_id"))
        people = (
            apps.get_model("parties", "Person")
            ._base_manager.filter(
                pk__in={party for _, _, party in follow_rows},
                user__kind="person",
            )
            .select_related("user")
        )
        accounts = {person.pk: person.user for person in people}
        types = ContentType.objects.in_bulk({content_type_id for content_type_id, _ in parents.values()})
        grouped: dict[tuple[Any, Any], set[Any]] = {}
        for _, thread_id, follower_party_id in follow_rows:
            if follower_party_id in accounts:
                content_type_id, object_id = parents[thread_id]
                grouped.setdefault((content_type_id, follower_party_id), set()).add(object_id)
        allowed: dict[tuple[Any, Any], set[Any]] = {}
        for (content_type_id, follower_party_id), record_ids in grouped.items():
            model = types[content_type_id].model_class()
            if model is None or not issubclass(model, ThreadedModelMixin):
                continue
            if not issubclass(model, RebacMixin) or not model_resource_type(model):
                allowed[(content_type_id, follower_party_id)] = record_ids
                continue
            subject = to_subject_ref(accounts[follower_party_id])
            readable = (
                cast(AngeeManager, model._default_manager)
                .including_trashed()
                .with_actor(subject)
                .with_action(model.thread_read_access)
                .filter(pk__in=record_ids)
                .scoped()
            )
            allowed[(content_type_id, follower_party_id)] = set(readable.order_by().values_list("pk", flat=True))
        revoked = []
        for pk, thread_id, follower_party_id in follow_rows:
            content_type_id, record_id = parents[thread_id]
            readable_ids = allowed.get((content_type_id, follower_party_id))
            if readable_ids is not None and record_id not in readable_ids:
                revoked.append(pk)
        removed, _ = self.model._base_manager.filter(pk__in=revoked).delete()
        return removed

    def for_record(self, record: Any, *, role: str = "chatter") -> Any:
        """Return followers for ``record`` and ``role``."""

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return self.none()
        return self.effective_for_thread(thread)

    def is_following(
        self, record: Any, *, party: Any = None, user: Any = None, user_id: Any = None, role: str = "chatter"
    ) -> bool:
        """Return whether ``user`` follows ``record``'s chatter thread."""

        party_id = self.get_party_id(party=party, user=user, user_id=user_id)
        if party_id is None:
            return False
        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return False
        return self.model._base_manager.filter(
            thread_id__in=thread.member_threads().values("pk"), party_id=party_id,
        ).exists()

    def subscribe(
        self,
        record: Any,
        *,
        party: Any = None,
        user: Any = None,
        user_id: Any = None,
        role: str = "chatter",
        notification_policy: str | None = None,
        subtype_keys: tuple[str, ...] | None = None,
        history_before: Any | None = None,
    ) -> Any:
        """Follow a party, reusing its effective subscription across chatter redirects.

        Omitted preferences and an existing read cutoff remain unchanged. A person
        account needs the current record's read permission; managing another party
        needs that record's moderation (``can_moderate``). Only a new follow seeds a receipt.
        """

        threads = apps.get_model("messaging", "Thread").objects
        with transaction.atomic():
            thread = threads.readable_for_record(record, role=role)
            target = thread.require_threaded_target() if thread is not None and role == "chatter" else record
            if target is None:
                raise ValidationError("A chatter follow requires a surviving record thread.")
            if party is None:
                resolved_user_id = _resolve_user_id(user=user, user_id=user_id)
                if resolved_user_id is None:
                    raise ValueError("A party or user is required to follow a thread.")
                account = user if user is not None else get_user_model()._base_manager.get(pk=resolved_user_id)
                if account.kind == "person" and not target.thread_reader_allowed(account):
                    raise PermissionDenied("Only a person with record read access may follow.")
                party_id = self.get_party_id(user=account, create=True)
            else:
                if user is not None or user_id is not None:
                    raise ValueError("Pass a party or a user, not both.")
                party_id = self.get_party_id(party=party)
                account = self._person_account(party_id)
                if account is not None and not target.thread_reader_allowed(account):
                    raise PermissionDenied("Only a person with record read access may follow.")
            self._require_follow_access(target, party_id)
            if thread is None:
                if role != "chatter":
                    raise ValueError("Bind a source conversation before following it.")
                thread = threads.ensure_chatter(record, title=record.message_thread_title())
            source = (
                apps.get_model("messaging", "ThreadAttachment").objects.for_record(record, role=role)
                if role != "chatter" else None
            )
            with system_context(reason="messaging.follower.subscribe"):
                type(thread).system_queryset(lock=("self",)).get(pk=thread.pk)
                follower = self.effective_for_thread(thread).lock_if_supported().filter(
                    party_id=party_id,
                ).first()
                created = False
                if follower is None:
                    follower, created = self.model._base_manager.get_or_create(
                        thread_id=thread.pk,
                        party_id=party_id,
                        defaults={
                            "attachment_id": source.pk if source is not None else None,
                            "notification_policy": self.model.NotificationPolicy.INBOX
                            if notification_policy is None else notification_policy,
                            "subtype_keys": [] if subtype_keys is None else list(subtype_keys),
                            "created_by_id": actor_user_id(current_actor()),
                        },
                    )
                if created:
                    self._seed_receipt(follower, thread, history_before=history_before)
                else:
                    updates: dict[str, Any] = {"attachment_id": source.pk if source is not None else None}
                    if notification_policy is not None:
                        updates["notification_policy"] = notification_policy
                    if subtype_keys is not None:
                        updates["subtype_keys"] = list(subtype_keys)
                    # Each post re-subscribes its followers; only a changed follow is a write (and a version).
                    changed = [name for name, value in updates.items() if getattr(follower, name) != value]
                    for name in changed:
                        setattr(follower, name, updates[name])
                    if changed:
                        follower.save(update_fields=(*changed, "updated_at"))
            return follower

    def _seed_receipt(self, follower: Any, thread: Any, *, history_before: Any | None) -> None:
        """Anchor a fresh follower's receipt at the latest pre-join message."""

        message_model = apps.get_model("messaging", "Message")
        queryset = message_model._base_manager.filter(
            TrashQuerySet.untrashed_q(), thread_id__in=thread.member_threads().values("pk"),
        ).annotate(
            _order_at=MessageQuerySet.chronological_time()
        )
        if history_before is not None:
            queryset = queryset.filter(MESSAGE_ORDER.before(history_before.chronological_key))
        latest = queryset.order_by(*MESSAGE_ORDER.ordering()).first()
        if latest is None:
            return
        follower.last_read_message = latest
        # History tracks the follow, not the receipt: a read records no version.
        follower.save_without_historical_record(update_fields=("last_read_message", "updated_at"))

    def mark_read_up_to(
        self,
        thread: Any,
        *,
        party: Any = None,
        user: Any = None,
        user_id: Any = None,
        message: Any | None = None,
    ) -> int:
        """Advance ``user``'s read receipt on ``thread`` to ``message`` (or the latest).

        The single owner of the receipt write. The advance is guarded on the same
        ``(order_at, pk)`` key the feed displays by, so a stale client acking an old
        message never regresses a receipt that already points past it. Returns 1
        when the receipt moved, 0 when it was already at or past the target (or the
        user does not follow the thread).
        """

        party_id = self.get_party_id(party=party, user=user, user_id=user_id)
        if party_id is None:
            return 0
        message_model = apps.get_model("messaging", "Message")
        target = message
        if target is None:
            target = (
                message_model._base_manager.filter(
                    TrashQuerySet.untrashed_q(), thread_id__in=thread.member_threads().values("pk"),
                )
                .annotate(_order_at=MessageQuerySet.chronological_time())
                .order_by(*MESSAGE_ORDER.ordering())
                .first()
            )
        if target is None:
            return 0
        if message is not None and not thread.member_threads().filter(pk=message.thread_id).exists():
            raise ValueError("Receipt anchor does not belong to this thread.")
        target_key = target.chronological_key
        with transaction.atomic():
            # Lock only the follower row (`of=("self",)`): the receipt FK is
            # nullable, and Postgres refuses FOR UPDATE on the nullable side of
            # the select_related outer join. lock_if_supported keeps the SQLite
            # floor (the repo's greppable row-lock contract).
            follower = (
                self.sudo(reason="messaging.receipt.advance")
                .lock_if_supported()
                .effective_for_thread(thread).filter(party_id=party_id)
                .select_related("last_read_message")
                .first()
            )
            if follower is None:
                return 0
            current = follower.last_read_message
            if current is not None and current.chronological_key >= target_key:
                return 0
            follower.last_read_message = target
            follower.save_without_historical_record(update_fields=("last_read_message", "updated_at"))
        return 1

    def unread_messages(self, thread: Any, *, party: Any = None, user: Any = None, user_id: Any = None) -> Any:
        """Return ``user``'s unread messages on ``thread`` — the receipt-anchored scan.

        Everything strictly after the follower's ``last_read_message`` in feed order
        (the whole thread when no receipt yet), narrowed to the subtypes the follower
        subscribes to (:meth:`NotificationPreference.subscribed_subtype_q`); ``none()`` for a
        non-follower. The scan rides the thread keyset index, so its cost is bounded by
        how far behind the receipt is — never by thread size. A composable queryset the
        badge count and a caller ranging record threads reuse; the per-row callers
        (``needaction_for_message``, ``fanout_for_message``) read the same rule through
        its boolean twin ``is_subscribed_to``, so muting can never drift between the
        badge, the needaction markers, and email delivery.
        """

        party_id = self.get_party_id(party=party, user=user, user_id=user_id)
        if party_id is None:
            return apps.get_model("messaging", "Message")._base_manager.none()
        message_model = apps.get_model("messaging", "Message")
        follower = (
            self.sudo(reason="messaging.follower.effective").effective_for_thread(thread).filter(party_id=party_id)
            .select_related("last_read_message")
            .first()
        )
        if follower is None:
            return message_model._base_manager.none()
        queryset = (
            message_model._base_manager.filter(
                TrashQuerySet.untrashed_q(), thread_id__in=thread.member_threads().values("pk"),
            )
            .annotate(_order_at=MessageQuerySet.chronological_time())
            .filter(follower.notification_preference.subscribed_subtype_q())
        )
        if follower.last_read_message is None:
            return queryset
        anchor = follower.last_read_message.chronological_key
        return queryset.filter(MESSAGE_ORDER.after(anchor))

    def unread_count_for_record(
        self,
        record: Any,
        *,
        party: Any = None,
        user: Any = None,
        user_id: Any = None,
        role: str = "chatter",
    ) -> int:
        """Return ``user``'s unread message count on ``record``'s chatter thread."""

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return 0
        return int(self.unread_messages(thread, party=party, user=user, user_id=user_id).count())

    def mark_read_for_record(
        self,
        record: Any,
        *,
        party: Any = None,
        user: Any = None,
        user_id: Any = None,
        role: str = "chatter",
    ) -> int:
        """Advance ``user``'s receipt on ``record``'s chatter thread to the latest message."""

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return 0
        return self.mark_read_up_to(thread, party=party, user=user, user_id=user_id)

    def needaction_for_messages(self, thread: Any, messages: Sequence[Any], *, user: Any) -> None:
        """Answer :meth:`needaction_for_message` for a page of ``thread``'s messages with one unread scan.

        The answers are remembered for ``user``; another reader asks the per-message rule.
        """

        unread = set(self.unread_messages(thread, user=user).filter(
            pk__in=[message.pk for message in messages],
        ).values_list("pk", flat=True))
        for message in messages:
            _NEEDACTION.remember(message, "needaction", user, message.pk in unread)

    def needaction_for_message(self, message: Any, *, party: Any = None, user: Any = None, user_id: Any = None) -> bool:
        """Return whether ``message`` needs ``user``'s attention: past their read receipt
        AND within their subtype subscription.

        Reads the same muting rule as the unread scan (``NotificationPreference.is_subscribed_to``),
        so a muted or non-subscribed subtype is never needaction even when it sits past the
        receipt — the per-message marker cannot disagree with the badge count. A page
        :meth:`needaction_for_messages` answered for ``user`` answers from that scan.
        """

        if (remembered := _NEEDACTION.get(message, "needaction", user)) is not None:
            return bool(remembered)
        if message.thread_id is None or message.is_trashed:
            return False
        party_id = self.get_party_id(party=party, user=user, user_id=user_id)
        if party_id is None:
            return False
        follower = (
            self.sudo(reason="messaging.follower.effective")
            .effective_for_thread(message.thread)
            .filter(party_id=party_id)
            .select_related("last_read_message")
            .first()
        )
        if follower is None:
            return False
        if not follower.notification_preference.is_subscribed_to(message.subtype):
            return False
        if follower.last_read_message is None:
            return True
        return message.chronological_key > follower.last_read_message.chronological_key

    def unsubscribe(
        self,
        record: Any,
        *,
        party: Any = None,
        user: Any = None,
        user_id: Any = None,
        role: str = "chatter",
    ) -> int:
        """Remove a party's explicit follow without changing access."""

        party_id = self.get_party_id(party=party, user=user, user_id=user_id)
        if party_id is None:
            return 0
        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return 0
        self._require_follow_access(record, party_id)
        with system_context(reason="messaging.follower.unsubscribe"):
            deleted, _details = self.model._base_manager.filter(
                thread_id__in=thread.member_threads().values("pk"), party_id=party_id,
            ).delete()
        return deleted


class MessagePointers(InstancePrefetch):
    """A notification list's narrow message context, read once for the hint's reader.

    Hint it through ``ThreadNotification.message_pointers_prefetch``: each listed
    notification gets its message only while its current parent remains readable.
    """

    def related(
        self, instances: list[Any], queryset: models.QuerySet[Any],
    ) -> tuple[list[Any], Callable[[Any], object], Callable[[Any], object]]:
        pointers = queryset.model._default_manager.message_pointers(instances, self.reader(queryset))
        messages = list({message.pk: message for message in pointers.values()}.values())
        return (
            messages,
            lambda message: message.pk,
            lambda notification: pointers[notification.pk].pk if notification.pk in pointers else None,
        )


class ThreadNotificationQuerySet[ThreadNotificationT: ThreadNotification](
    ThreadBindingWrites[ThreadNotificationT],
    AngeeQuerySet[ThreadNotificationT],
):
    """Chainable read scopes for per-recipient delivery rows."""

    def inbox(self) -> Self:
        """The recipient's receipts whose returned message's current parent is readable.

        Root-type discovery supplies only query branches. Every authorization
        remains an actor-scoped IN subquery in the statement returning the rows;
        neither a notification's thread nor its attachment can authorize content.
        """

        actor, _bypass = self.effective_actor(strict=True)
        user_id = actor_user_id(actor)
        if user_id is None:
            return self.none()
        rows = self.with_actor(actor).with_action("read").filter(
            TrashQuerySet.untrashed_q("message__"),
            user_id=user_id, thread_id=models.F("message__thread_id"),
        )
        type_ids = rows.order_by().values_list("message__parent_content_type_id", flat=True).distinct()
        types = ContentType.objects.db_manager(self.db).in_bulk(type_ids)
        predicate = models.Q(pk__in=[])
        thread_model = apps.get_model("messaging", "Thread")
        for content_type_id, content_type in sorted(types.items()):
            model = content_type.model_class()
            if model is None or not model_resource_type(model):
                continue
            readable = require_rebac_queryset(model, actor=actor).using(self.db).with_action("read")
            if model is thread_model:
                integration_type = ContentType.objects.db_manager(self.db).get_for_model(
                    apps.get_model("integrate", "Integration"),
                )
                channels = apps.get_model("messaging", "Channel")._base_manager.using(self.db).values("pk")
                readable = readable.filter(
                    models.Q(parent_content_type__isnull=True, parent_object_id__isnull=True)
                    | models.Q(parent_content_type=integration_type, parent_object_id__in=channels)
                )
            predicate |= models.Q(
                message__parent_content_type_id=content_type_id,
                message__parent_object_id__in=readable.order_by().values("pk"),
            )
        return rows.filter(predicate)

    def for_thread(self, thread: Any) -> Self:
        """Notifications in a record transcript, including retained containers."""

        return self.filter(thread_id__in=thread.member_threads().values("pk"))


_ThreadNotificationManagerBase = AngeeManager.from_queryset(ThreadNotificationQuerySet)


class ThreadNotificationManager[ThreadNotificationT: ThreadNotification](
    _ThreadNotificationManagerBase[ThreadNotificationT]
):
    """Owns per-item delivery and acknowledgement, independently of follower cursors."""

    def message_pointers(self, rows: Sequence[Any], actor: Any) -> dict[Any, Any]:
        """Render only the notification owner's live message-parent-authorized rows."""

        if not rows or actor is None:
            return {}
        visible = (
            self.with_actor(actor).filter(pk__in=[row.pk for row in rows]).inbox()
            .select_related(
                "message__subtype", "attachment__content_type",
                "message__thread__parent_content_type", "message__thread__title",
                "message__thread__merged_into__parent_content_type", "message__thread__merged_into__title",
            )
        )
        pointers = {}
        for row in visible:
            message = row.message
            attachment = row.attachment
            if attachment is not None and (attachment.content_type_id, attachment.object_id) == (
                message.parent_content_type_id,
                message.parent_object_id,
            ):
                message._inbox_record = attachment.record_ref
                message._inbox_record_label = attachment.label
            elif message.thread is not None:
                thread = message.thread.canonical()
                if thread.kind == thread.Kind.CHATTER and (thread.parent_content_type_id, thread.parent_object_id) == (
                    message.parent_content_type_id, message.parent_object_id,
                ):
                    message._inbox_record = thread.record_ref
                    message._inbox_record_label = thread.display_title
            pointers[row.pk] = message
        senders = {
            sender.pk: sender
            for sender in apps.get_model("parties", "Handle")
            .objects.with_actor(actor)
            .filter(pk__in={message.sender_id for message in pointers.values()})
        }
        for message in pointers.values():
            sender = senders.get(message.sender_id) if message.sender_id is not None else None
            message._meta.get_field("sender").set_cached_value(message, sender)
        return pointers

    @transaction.atomic
    def mark_read(self, notification: Any, actor: Any) -> Any:
        """Acknowledge an actor's inbox item once, without changing any follow.

        Re-resolve the row through the parent-filtered inbox so a caller's cached instance or
        broader record/admin access cannot authorize the acknowledgement. Locking
        preserves the first timestamp when concurrent requests acknowledge it.
        """

        if actor is None or actor.is_authenticated is False:
            raise PermissionDenied("Authentication required.")
        row = self.with_actor(actor).filter(pk=notification.pk).inbox().lock_if_supported().first()
        if row is None or str(row.user_id) != str(actor.pk):
            raise PermissionDenied("Notification inbox access required.")
        if row.read_at is None:
            row.read_at = timezone.now()
            row.save(update_fields=("read_at", "updated_at"))
        return row

    def for_record(
        self,
        record: Any,
        *,
        user: Any = None,
        user_id: Any = None,
        role: str = "chatter",
    ) -> Any:
        """Return delivery rows for ``user`` on ``record`` and ``role``."""

        resolved_user_id = _resolve_user_id(user=user, user_id=user_id)
        if resolved_user_id is None:
            return self.none()
        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return self.none()
        recipient = user or get_user_model()._base_manager.get(pk=resolved_user_id)
        return self.with_actor(recipient).inbox().for_thread(thread)

    def fanout_for_message(
        self,
        message: Any,
        *,
        attachment: Any | None = None,
        created_by_id: Any = None,
        recipient_user_ids: tuple[Any, ...] = (),
    ) -> int:
        """Tell the union of followers, team members and record-named parties once.

        A muted follow excludes its party from the derived audience; direct
        addressing bypasses mute. A matching follow chooses delivery policy,
        otherwise email wins when derived sources disagree. Every told account
        needs record read access and gets one row, including inbox followers.
        No derived audience member is copied into followers.
        Without a threaded record there is no read owner or derived audience;
        only matching explicit followers and directly addressed accounts are told.
        """

        if message.thread_id is None:
            return 0
        follower_model = apps.get_model("messaging", "ThreadFollower")
        followers = {
            row.party_id: row
            for row in follower_model.objects.effective_for_thread(message.thread)
        }
        subtype = message.subtype
        policy_type = follower_model.NotificationPolicy
        # Identity reads grant no access; the record gates each account below.
        audience: dict[Any, tuple[NotificationPolicy, ThreadFollower | None]] = {}
        follower: ThreadFollower | None
        for party_id, follower in followers.items():
            preference = follower.notification_preference
            if preference.is_subscribed_to(subtype):
                audience[party_id] = (preference.notification_policy, follower)

        target = attachment.target if attachment is not None else message.threaded_record()
        record = target if isinstance(target, ThreadedModelMixin) else None
        if record is not None:
            team = record.thread_team()
            sources = (*team.thread_audience(),) if team is not None else ()
            for member in (*sources, *record.thread_audience_members()):
                party_id = member.party_id
                follower = followers.get(party_id)
                if follower is not None and follower.notification_policy == policy_type.MUTED:
                    continue
                if not member.is_subscribed_to(subtype):
                    continue
                policy = member.notification_policy
                follower_matches = follower is not None and follower.notification_preference.is_subscribed_to(subtype)
                if follower is not None and follower_matches:
                    policy = follower.notification_preference.notification_policy
                # Without a matching explicit follow, prefer email when two derived
                # sources match with different delivery policies.
                previous = audience.get(party_id)
                if previous is None or follower_matches or policy == policy_type.EMAIL:
                    audience[party_id] = (policy, follower)

        people = (
            apps.get_model("parties", "Person")
            ._base_manager.filter(pk__in=audience, user__isnull=False)
            .select_related("user")
        )
        deliveries: dict[Any, tuple[NotificationPolicy, ThreadFollower | None]] = {}
        accounts: dict[Any, Any] = {}
        for person in people:
            accounts[person.user_id] = person.user
            deliveries[person.user_id] = audience[person.pk]

        # Direct addressing bypasses audience preferences, including mute. It still
        # shares the author exclusion and record-read gate with every other source.
        for account in get_user_model()._base_manager.filter(pk__in=_normalise_user_ids(recipient_user_ids)):
            accounts[account.pk] = account
            deliveries.setdefault(account.pk, (policy_type.INBOX, None))

        eligible = {
            key: account for key, account in accounts.items() if created_by_id is None or str(key) != str(created_by_id)
        }
        reader_ids = record.thread_reader_ids(eligible.values()) if record is not None else set(eligible)
        existing = {row.user_id: row for row in self.model._base_manager.filter(message=message)}
        new_rows: list[Any] = []
        for user_id, (policy, follower) in deliveries.items():
            if user_id not in reader_ids:
                continue
            values = {
                "thread_id": message.thread_id,
                "attachment_id": attachment.pk
                if attachment is not None
                else (follower.attachment_id if follower is not None else None),
                "follower_id": follower.pk if follower is not None else None,
                "notification_type": self.model.NotificationType(policy),
            }
            existing_row = existing.get(user_id)
            if existing_row is not None:
                # Delivery preferences may change; the original receipt's bindings cannot.
                for field in ("follower_id", "notification_type"):
                    setattr(existing_row, field, values[field])
                existing_row.save(update_fields=("follower", "notification_type", "updated_at"))
            else:
                new_rows.append(
                    self.model(
                        message_id=message.pk,
                        user_id=user_id,
                        **values,
                        created_by_id=created_by_id,
                    )
                )
        self.model._base_manager.bulk_create(new_rows, ignore_conflicts=True)
        return len(new_rows)


def _assert_canonical_composes_thread_mixin(record: Any, canonical_content_type: Any) -> None:
    """Fail fast on a child-composed / parent-uncomposed threaded MTI split.

    ``ThreadedModelMixin`` owns the reverse ``chatter_threads`` GenericRelation while
    the thread parent and target-delete policy key on the *canonical* (topmost REBAC-typed) target
    (:func:`angee.base.refs.generic_pointer_target`). If a child composes the mixin but its canonical ancestor
    does not, the ancestor cannot collect the child's chatter thread on delete and a reused
    primary key would mis-resolve. Guard it where the write keys — the placement
    invariant stated in :mod:`angee.base.refs`.
    """

    if not isinstance(record, ThreadedModelMixin):
        return
    canonical_model = canonical_content_type.model_class()
    if canonical_model is None or canonical_model is type(record):
        return
    if not issubclass(canonical_model, ThreadedModelMixin):
        raise ImproperlyConfigured(
            f"{type(record)._meta.label} composes ThreadedModelMixin but its canonical record "
            f"target {canonical_model._meta.label} does not; compose the mixin on the topmost "
            "REBAC-typed MTI ancestor the chatter thread keys on."
        )


def _resolve_user_id(*, user: Any = None, user_id: Any = None) -> Any | None:
    """Resolve an explicit user/user id, falling back to the ambient actor."""

    if user_id is not None:
        return user_id
    if user is not None:
        if isinstance(user, AnonymousUser):
            return None
        return (user.pk if isinstance(user, models.Model) else user)
    return actor_user_id(current_actor())


def _normalise_user_ids(user_ids: tuple[Any, ...]) -> tuple[Any, ...]:
    """Return unique user ids while preserving caller order."""

    seen: set[str] = set()
    unique: list[Any] = []
    for user_id in user_ids:
        if user_id is None:
            continue
        key = str(user_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(user_id)
    return tuple(unique)


def _humanize_key(value: str) -> str:
    """Return a human label from a subtype key."""

    return value.replace("_", " ").replace("-", " ").strip().capitalize() or "Message"


class MessageSubtypeManager[MessageSubtypeT: MessageSubtype](AngeeManager[MessageSubtypeT]):
    """Resolve chatter subtypes by catalogue identity, creating a missing one once."""

    def resolve(
        self,
        key: str,
        *,
        model_label: str = "",
        name: str | None = None,
        description: str | None = None,
        internal: bool = False,
        created_by_id: Any = None,
    ) -> MessageSubtypeT | None:
        """Return the ``(model_label, key)`` subtype, creating it from the catalogue when missing.

        A built-in key takes its shipped name and description; another key takes
        the supplied labels, else a humanized key. An existing row keeps the
        metadata it was first declared with. A blank key classifies nothing.
        """

        key = strip_null_bytes(key or "").strip()
        if not key:
            return None
        label, detail = self.model.builtin_default(key) or (
            _humanize_key(key) if name is None else name,
            _humanize_key(key) if description is None else description,
        )
        subtype, _created = self.get_or_create(
            model_label=_subtype_scope_label(model_label),
            key=key,
            defaults={"name": label, "description": detail, "internal": internal, "created_by_id": created_by_id},
        )
        return subtype


class MessageStarManager[MessageStarT: MessageStar](AngeeManager[MessageStarT]):
    """Owns per-user Odoo-style starred message state."""

    def is_starred(self, message: Any, *, user: Any | None) -> bool:
        """Return whether ``user`` has starred ``message``."""

        user_id = (user.pk if user is not None else None)
        if user_id is None:
            return False
        stars = prefetched_objects(message, "stars")
        if stars is not None:
            return any(star.user_id == user_id for star in stars)
        return self.model._base_manager.filter(message=message, user_id=user_id).exists()

    def prefetch_for(self, user: Any | None) -> models.Prefetch:
        """Prefetch ``user``'s own stars, so :meth:`is_starred` answers a page of messages in one query."""

        user_id = (user.pk if user is not None else None)
        stars = self.model._base_manager.all()
        return models.Prefetch("stars", queryset=stars.filter(user_id=user_id) if user_id is not None else stars.none())

    def set_starred(self, message: Any, *, user: Any, starred: bool | None = None) -> bool:
        """Set or toggle ``user``'s star on ``message`` and return the new state."""

        user_id = (user.pk if user is not None else None)
        if user_id is None:
            raise ValueError("A user is required to star a message.")
        with transaction.atomic():
            message = type(message)._base_manager.lock_if_supported().get(pk=message.pk)
            star = self.model._base_manager.lock_if_supported().filter(message=message, user_id=user_id).first()
            next_starred = not bool(star) if starred is None else bool(starred)
            if next_starred and star is None:
                self.model._base_manager.create(
                    message_id=message.pk,
                    user_id=user_id,
                    created_by_id=user_id,
                )
            elif not next_starred and star is not None:
                star.delete()
        return next_starred

    def unstar_all(self, *, user: Any) -> int:
        """Remove all stars owned by ``user``."""

        user_id = (user.pk if user is not None else None)
        if user_id is None:
            return 0
        deleted, _details = self.model._base_manager.filter(user_id=user_id).delete()
        return int(deleted)


class ReactionManager[ReactionT: Reaction](ThreadBindingHistoryManager[ReactionT]):
    """Owns the attributed-reaction write — the row shape for a (message, handle, reaction).

    ``MessageManager.set_reaction`` is the user-keyed chatter toggle; this is the
    distinct attributed write the ``posts`` feed overlay lands for each external
    reactor. The row shape (fields + ``created_by`` default) lives here with the table
    owner so a producer batches through this owner instead of hand-rolling its own
    ``get_or_create``.
    """

    def attribute(self, reactions: Any, *, created_by_id: Any = None) -> int:
        """Land attributed reactions in one insert; return how many rows were new.

        ``reactions`` is an iterable of ``(message, handle, reaction)`` triples. One
        ``bulk_create`` inserts the triples the partial unique ``(message, handle,
        reaction)`` constraint does not already hold — so a re-sync re-landing the
        same reactions is a no-op — and every row carries the cleaned reaction
        content and the ``created_by`` attribution. Reactions keep history, whose
        capture needs every inserted row's key, so conflicts are skipped up front;
        the messages' row locks, taken in key order, serialize concurrent landings.
        """

        triples = {
            (message.pk, handle.pk, self.model.clean_reaction(reaction)) for message, handle, reaction in reactions
        }
        message_ids = sorted({message_id for message_id, _, _ in triples})
        if not message_ids:
            return 0
        message_model = self.model._meta.get_field("message").related_model
        with transaction.atomic():
            list(message_model._base_manager.filter(pk__in=message_ids).order_by("pk").only("pk").lock_if_supported(no_key=True))
            held = set(
                self.model._base_manager.filter(message_id__in=message_ids)
                .values_list("message_id", "handle_id", "reaction")
            )
            rows = [
                self.model(message_id=message_id, handle_id=handle_id, reaction=reaction, created_by_id=created_by_id)
                for message_id, handle_id, reaction in sorted(triples - held)
            ]
            if rows:
                self.bulk_create(rows)
        return len(rows)


class MessageUnscopedQuerySet[T: Message](ThreadBindingWrites[T], MergeableUnscopedQuerySet[T]):
    """Message native writes retain merge identity and thread binding locks."""


MessageUnscopedManager = AngeeUnscopedManager.from_queryset(MessageUnscopedQuerySet)


class MessageQuerySet[MessageT: Message](
    _MessageGraphDeletes[MessageT],
    ThreadBindingWrites[MessageT],
    MergeableQuerySet[MessageT],
    TrashQuerySet[MessageT],
    AngeeQuerySet[MessageT],
):
    """Chainable read scopes for chatter/ingest messages."""

    def trash_targets(self) -> Self:
        """Keep record chatter off the shared trash verbs; its record moderates it.

        The caller's ``delete`` scope stays: only the population narrows.
        """

        return self.filter(self.inbox_q())

    def for_delivery_admission(self, key: str, *, subject: models.Model) -> Self:
        """Read this policy's retained mail for a subject under the caller's scope."""
        reference = EvidenceReference.of(subject)
        return self.filter(
            delivery_admission_kind=key,
            delivery_admission__subject__model=reference.model,
            delivery_admission__subject__id=reference.id,
        )

    def due_deliveries(self, *, now: datetime) -> Self:
        """Due unclaimed holds/retries and lost dispatches, never an uncertain effect."""

        due = models.Q(scheduled_at__lte=now, **self.model.held_draft_fields()) | models.Q(
            scheduled_at__lte=now,
            status="queued",
            delivery_lease_until__isnull=False,
        )
        lost = models.Q(status="queued", delivery_lease_until__lte=now)
        return (
            self.untrashed()
            .filter(
                due | lost,
                direction="outbound",
                channel__isnull=False,
                delivery_claim__isnull=True,
            )
            .exclude(external_id="")
            .filter(
                models.Q(metadata__local__isnull=True) | ~models.Q(metadata__local__has_key="delivery_conflict"),
            )
        )

    def expired_delivery_claims(self, *, now: datetime) -> Self:
        """Claims with no settlement before their deadline require acknowledgement."""

        return self.filter(
            direction="outbound",
            status="queued",
            delivery_claim__isnull=False,
            delivery_lease_until__lte=now,
        )

    def published(self) -> Self:
        """Retained messages published by a source or accepted outbound transport."""

        return self.filter(self.published_q())

    @staticmethod
    def published_q(through: str = "") -> models.Q:
        """Select :meth:`published` messages, or rows reaching one through the relation path ``through``."""

        statuses = apps.get_model("messaging", "Message").PUBLISHED_STATUSES
        return TrashQuerySet.untrashed_q(through) & models.Q(**{f"{through}status__in": statuses})

    def counted_in_thread(self) -> Self:
        """Use the model's retained-row predicate for reads and recounts."""

        return self.filter(self.model.counted_in_thread_q())

    @staticmethod
    def chronological_time(prefix: str = "") -> Any:
        """Message chronology as a SQL expression, including through a joined message."""

        return Coalesce(f"{prefix}sent_at", f"{prefix}created_at")

    def unread_for(self, user: Any) -> Self:
        """Filter authorized messages by the user's effective follow and receipt.

        This SQL projection keeps record lists at a fixed query count. The
        caller authorizes the message population; follows are structural read
        state, and the preference and chronological owners supply their rules.
        Whether a message is followed is one uncorrelated thread set
        (``ThreadFollowerManager.followed_threads``); only a followed message
        reads its effective follow.
        """

        follower_model = apps.get_model("messaging", "ThreadFollower")
        follows = follower_model.objects.for_message_expression(user)
        return self.untrashed().alias(
            _order_at=self.chronological_time(),
            _follow_policy=models.Subquery(follows.values("notification_policy")[:1]),
            _follow_subtypes=models.Subquery(follows.values("subtype_keys")[:1]),
            _read_pk=models.Subquery(follows.values("last_read_message_id")[:1]),
            _read_at=models.Subquery(follows.annotate(
                _read_at=self.chronological_time("last_read_message__"),
            ).values("_read_at")[:1]),
        ).filter(
            models.Q(thread_id__in=follower_model.objects.followed_threads(user)),
            NotificationPreference.subscribed_row_q(
                notification_policy="_follow_policy", subtype_keys="_follow_subtypes",
            ),
            models.Q(_read_pk__isnull=True) | MESSAGE_ORDER.after((models.F("_read_at"), models.F("_read_pk"))),
        )

    def explorer(self) -> MessageInbox:
        """Compose personal-inbox reads from this collection's current scope."""

        # The inbox query owner composes these querysets, so it imports this module.
        from angee.messaging.inbox import MessageInbox

        return MessageInbox(self)

    def for_thread(self, thread: Any) -> Self:
        """Return messages belonging to one thread."""

        return self.filter(thread_id__in=thread.member_threads().values("pk"))

    def for_channel(self, channel: Any) -> Self:
        """Return the messages that belong to ``channel`` — the purge-scope predicate.

        Only *this* channel's ``(channel, external_id)`` rows: the same logical message
        reached through another channel is a separate row there and survives. The single
        owner of the message channel-scope predicate, read by both the teardown delete and
        the delete-preview count so they cannot drift.
        """

        return self.filter(channel=channel)

    def inbox(self) -> Self:
        """Return channel/inbox messages — those not attached to a record thread — under ``read``.

        A message whose thread's redirect group contains a ``kind=chatter`` thread is record chatter,
        reachable only through the record-scoped ``record_thread`` payload (gated on
        the parent record's read); it must never surface in the owner-scoped generic
        ``messages`` list, aggregate, or by-pk lookup. A message with no thread (an
        ingested mail whose thread was merged away) is not record-attached and stays
        in the inbox. The action replaces the caller's; a verb that needs another
        selects it after this one.
        """

        return self.filter(self.inbox_q()).with_action("read").annotate(_chatter_absent=models.Value(True))

    @staticmethod
    def inbox_q(through: str = "") -> models.Q:
        """Select :meth:`inbox` messages, or rows reaching one through the relation path ``through``.

        A part filters ``inbox_q("message__")`` on its message's join, so its own
        actor-scoped read is the only authorization of that message. The thread's
        chatter rule decides (``ThreadQuerySet.inbox_q``).
        """

        return ThreadQuerySet.inbox_q(f"{through}thread__")

    def of_conversation_kinds(self, kinds: Collection[str]) -> Self:
        """Return the messages in threads of conversation ``kinds``; a threadless message is ``other``.

        The thread's rule decides (``ThreadQuerySet.of_conversation_kinds_q``).
        """

        return self.filter(ThreadQuerySet.of_conversation_kinds_q(kinds, "thread__"))

    def automated_sender_ids(self) -> models.QuerySet[Any]:
        """Return the senders whose messages here are automated mail, all but at most one in twenty.

        Automated mail carries a list header (RFC 2369 ``List-Unsubscribe``, RFC 2919
        ``List-Id``), an RFC 3834 ``Auto-Submitted`` other than ``no``, or
        ``Precedence: bulk``, ``list`` or ``junk`` (:data:`AUTOMATED_MAIL_HEADERS`).
        Such an address speaks for a list or a system, and its display name names
        whoever triggered the mail; it may send a few messages unmarked
        (:data:`AUTOMATED_MAIL_UNMARKED`), so fewer than twenty must all be marked. A
        person who sends the odd vacation auto-reply still writes the rest by hand.
        A list that keeps its posters' addresses marks their posts too, so a person
        read almost only through lists counts as automated, as one read only
        through them always did. A merged handle's messages count for its survivor.
        """

        part_model = apps.get_model("messaging", "Part")
        automated = part_model._base_manager.filter(
            reduce(or_, (models.Q(name=name) & test for name, test in AUTOMATED_MAIL_HEADERS.items())),
            message=models.OuterRef("pk"),
            role=part_model.PartRole.HEADER,
        )
        return (
            self.filter(sender__isnull=False)
            .annotate(_automated=models.Exists(automated), _sender=MergeableQuerySet.survivor_id("sender__"))
            .order_by()
            .values("_sender")
            .annotate(_sent=models.Count("pk"), _unmarked=models.Count("pk", filter=models.Q(_automated=False)))
            .filter(_unmarked__lte=models.F("_sent") / AUTOMATED_MAIL_UNMARKED)
            .values_list("_sender", flat=True)
        )

    def searching(self, term: str) -> Self:
        """Return messages matching one Odoo-style chatter search token."""

        return self.filter(_message_search_query(term))

    def with_title_text(self) -> Self:
        """Annotate each row's title text (its ``TITLE`` part's fragment) as ``_title_text``.

        The list-scale read: one correlated subquery per row instead of a per-row
        probe from the resolver — :meth:`Message.title` prefers the annotation.
        """

        return self.annotate(_title_text=self.title_text_expression())

    def title_text_expression(self) -> models.Expression:
        """The title part's text, shared by list projections and text filters."""

        part_model = apps.get_model("messaging", "Part")
        title_text = part_model._base_manager.filter(
            message=models.OuterRef("pk"), role=part_model.PartRole.TITLE
        ).values("fragment__text")[:1]
        return Coalesce(
            models.Subquery(title_text),
            models.Value(""),
            output_field=models.TextField(),
        )

    def sender_name_expression(self) -> models.Expression | models.Subquery:
        """Correlate the actor-readable sender identity without multiplying rows."""

        handle_model = apps.get_model("parties", "Handle")
        actor = self.actor() or current_actor()
        handles = reader_queryset(handle_model.objects.all(), actor)
        return (
            handles.with_sender_name()
            .filter(pk=models.OuterRef("sender_id"))
            .readable_scalar_subquery(
                "_sender_name",
                actor=actor,
                default="",
                output_field=models.TextField(),
            )
        )

    def thread_title_expression(self) -> models.Expression | models.Subquery:
        """Correlate the title from the actor-readable thread queryset."""

        thread_model = apps.get_model("messaging", "Thread")
        actor = self.actor() or current_actor()
        return thread_model.objects.filter(pk=models.OuterRef("thread_id")).readable_scalar_subquery(
            "title__text",
            actor=actor,
            default="",
            output_field=models.TextField(),
        )

    def channel_vendor_name_expression(self) -> models.Expression | models.Subquery:
        """Correlate the vendor label through readable Integration and Vendor sets.

        Keep scalar projection inside the scoped subquery: the outer message
        may also materialize its channel through ``rebac_select_related``.
        """

        integration_model = apps.get_model("integrate", "Integration")
        vendor_model = apps.get_model("integrate", "Vendor")
        actor = self.actor() or current_actor()
        vendors = vendor_model.objects.with_actor(actor).scoped() if actor is not None else vendor_model.objects.none()
        return integration_model.objects.filter(
            pk=models.OuterRef("channel_id"), vendor_id__in=vendors.values("pk")
        ).readable_scalar_subquery("vendor__display_name", actor=actor, default="", output_field=models.TextField())

    def with_external_ids(self, external_ids: tuple[str, ...] | list[str]) -> Self:
        """Filter to exact external ids through the ``MD5(external_id)`` identity index.

        The public owner of the indexed external-id read (a plain ``external_id__in``
        would seq-scan past the digest indexes); callers add their own scope column
        (``platform`` for threading, ``channel`` for identity).
        """

        values = [external_id for external_id in external_ids if external_id]
        digests = [hashlib.md5(value.encode("utf-8")).hexdigest() for value in values]
        return _external_id_annotated(self).filter(_eid_digest__in=digests, external_id__in=values)

    @staticmethod
    def ids_involving_handles(
        handle_ids: Any, *, messages: models.QuerySet, recipients: models.QuerySet,
    ) -> models.QuerySet:
        """The ids of the ``messages`` ``handle_ids`` sent (``Message.sender``) or received (a recipient row).

        Two indexed arms joined by ``union(all=True)``, each read inside ``messages``:
        the caller's authorized or structural population, carrying any eligibility the
        caller needs, so each arm applies it. A filter selects ``pk__in`` the result;
        an existence probe tests ``.exists()`` on it, never ``pk IN`` it over the whole
        table with the eligibility outside, which PostgreSQL answers under ``LIMIT 1``
        by scanning messages in order against the whole membership. Keep the arms
        apart: a correlated recipient ``EXISTS`` inside an ``OR`` makes PostgreSQL
        estimate almost every message as a match. Pass the population, never the
        narrowed rows being filtered, or each arm repeats their predicates. A message
        may come from both arms (sent to oneself); ``pk IN`` and ``exists()`` read it
        once.
        """

        sent = messages.filter(sender_id__in=handle_ids).order_by().values("pk")
        received = messages.filter(
            pk__in=recipients.filter(handle_id__in=handle_ids).order_by().values("message_id"),
        ).order_by().values("pk")
        return sent.union(received, all=True)

    @staticmethod
    def involved_handle_ids(messages: models.QuerySet) -> models.QuerySet:
        """The ids of the handles that sent or received ``messages``, for an ``__in`` lookup.

        The sender is ``Message.sender``; the recipients are the messages' recipient
        rows, read structurally, so ``messages`` is the only scope. Repeats are kept
        (``union(all=True)``) and a message without a sender adds a null, which
        matches nothing.
        """

        recipients = apps.get_model("messaging", "Recipient")._base_manager.filter(
            message_id__in=messages.order_by().values("pk"),
        )
        return messages.order_by().values("sender_id").union(recipients.order_by().values("handle_id"), all=True)

    @staticmethod
    def ids_involving_parties(
        parties: Any, *, handles: models.QuerySet, messages: models.QuerySet, recipients: models.QuerySet,
    ) -> models.QuerySet:
        """The ids of the ``messages`` ``parties``' confirmed handles sent or received (:meth:`ids_involving_handles`).

        ``parties`` is a lazy Party queryset or a concrete iterable;
        ``Handle.party`` is the resolution-materialised owner, and a handle counts
        only while that link is confirmed (``Handle.party_link_confirmed``): a
        suggested link does not consolidate identity, and the inbox's party
        selection (``MessageInbox.scoped``) reads this population. A handle merge
        keeps senders and recipients on the retired handle, so each matching
        handle selects its redirect group.
        """
        survivors = handles.filter(
            party__in=parties, party_link_confirmed=True, merged_into__isnull=True,
        ).order_by().values("pk")
        handle_ids = handles.model._base_manager.redirect_groups(models.Subquery(survivors)).values("pk")
        return MessageQuerySet.ids_involving_handles(handle_ids, messages=messages, recipients=recipients)

    def for_feed(self, search: str = "", *, all_copies: bool = False, anchor: str = "") -> Self:
        """Apply read/search scope and tuple order, retaining an explicitly addressed occurrence.

        A message anchor names a physical row, including a retained source copy
        normally collapsed by ``canonical()``. Keep only that occurrence beside
        the canonical rows, under the same current scope and search predicates.
        """

        queryset = self.scoped().annotate(_order_at=MessageQuerySet.chronological_time())
        terms = self._feed_search(search).split()
        for term in terms:
            queryset = queryset.searching(term)
        if terms:
            queryset = queryset.distinct()
        if not all_copies:
            canonical = queryset.canonical()
            kind, _, value = anchor.partition(":")
            if kind == "message":
                canonical |= queryset.untrashed().filter(sqid=value)
            queryset = canonical
        return queryset.chronological()

    def chronological(self, *, oldest_first: bool = False) -> Self:
        """Order by the message feed's total chronology, ``_order_at`` then pk, newest first unless ``oldest_first``.

        Every message page, keyset or offset, pages this one order; the queryset
        carries ``_order_at`` (:meth:`for_feed`).
        """

        return self.order_by(*MESSAGE_ORDER.ordering(oldest_first=oldest_first))

    @staticmethod
    def _feed_search(search: str) -> str:
        return " ".join(strip_null_bytes(search or "").split())

    def feed_page(
        self,
        *,
        scope: tuple[str, str],
        search: str = "",
        all_copies: bool = False,
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        through_cursor: str | None = None,
        anchor: str = "",
        limit: int = 50,
    ) -> KeysetPage[Any]:
        """Read a currently authorized, newest-first fixed or discovery window.

        ``before_cursor`` is an exclusive upper cut; ``through_cursor`` is an
        inclusive lower cut. Advance the former while keeping the latter fixed.
        ``after_cursor`` instead reads the nearest newer page, and cannot combine
        with either bound. Cuts bind actor/root/search and survive anchor changes.
        Existing older/newer flags describe the whole scope; window exhaustion
        and history below the fixed lower cut are separate facts, even if empty.
        """

        search = self._feed_search(search)
        queryset = self.for_feed(search, all_copies=all_copies, anchor=anchor)
        around = None
        if anchor and before_cursor is None and after_cursor is None:
            kind, _, value = anchor.partition(":")
            if kind == "message":
                around = queryset.from_public_id(value)
            elif kind == "date":
                day, _, zone = value.partition("@")
                instant = datetime.combine(
                    datetime.strptime(day, "%Y-%m-%d").date(),
                    time.min,
                    ZoneInfo(zone) if zone else timezone.get_current_timezone(),
                )
                around = (
                    queryset.filter(_order_at__gte=instant).order_by(*MESSAGE_ORDER.ordering(oldest_first=True)).first()
                    or queryset.first()
                )
            else:
                raise ValueError("Unknown transcript anchor.")
            if around is None and kind == "message":
                raise ValueError("Message unavailable in this conversation.")
        try:
            page = queryset.keyset_page(
                order=MESSAGE_ORDER,
                cursor_scope=(scope, search, all_copies),
                cursor_salt="angee.messaging.feed.v1",
                before_cursor=before_cursor,
                after_cursor=after_cursor,
                through_cursor=through_cursor,
                around=around,
                limit=limit,
            )
        except InvalidKeysetCursor as error:
            raise ValueError("Invalid message feed cursor for this scope.") from error
        return page

    def feed_revalidate(
        self, ids: list[str], *, search: str = "", all_copies: bool = False, anchor: str = "",
    ) -> dict[str, Any]:
        """Partition at most 200 submitted IDs into current survivors and absences.

        The caller resolves the same readable root as feed_page. Every survivor
        passes the same current message, membership and search predicates. Absence
        does not distinguish deleted, inaccessible and out-of-scope rows.
        """

        if len(ids) > 200:
            raise ValueError("Message feed revalidation accepts at most 200 IDs.")
        unique = list(dict.fromkeys(ids))
        queryset = self.for_feed(search, all_copies=all_copies, anchor=anchor)
        survivors = {
            str(value) for value in queryset.filter(sqid__in=unique).values_list("sqid", flat=True)
        } if unique else set()
        return {
            "messages": queryset.filter(sqid__in=survivors),
            "absent_ids": [value for value in unique if value not in survivors],
        }

    @staticmethod
    def record_filter(
        record: Any, *, role: str = "chatter", trashed: bool = False, thread: Thread | None = None,
    ) -> models.Q:
        """Messages in the record's attached thread, including its retained redirects.

        Match ``for_record``'s first thread for the role. This is structural
        membership only; ``record_scope`` also authorizes the record and any
        redirected or source thread before exposing the transcript, and pins
        the filter to that authorized thread rather than resolving it again.
        """
        model = apps.get_model("messaging", "Thread")
        threads = model._base_manager.filter(
            model.objects.for_record_filter(record, role=role) if thread is None else models.Q(pk=thread.pk),
        )
        survivors = threads.survivor_ids()
        return models.Q(In(MergeableQuerySet.survivor_id("thread__"), models.Subquery(survivors)), is_trashed=trashed)

    def record_scope(
        self,
        record: Any,
        *,
        role: str = "chatter",
        search: str = "",
        message_types: tuple[str, ...] = (),
        trashed: bool = False,
    ) -> MessageQuerySet[WithAnnotations[MessageT, _MessageChronology]]:
        """The record-gated, hydrated message scope shared by transcript windows."""

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return self.none().annotate(_order_at=self.chronological_time())
        # Chatter reads bypass per-row REBAC: the record-level gate (and, for any other
        # role, the thread's read) already authorised the whole feed, so scope with sudo
        # and compose the chainable read predicates.
        queryset = (
            self.sudo(reason="messaging.message.for_record")
            .filter(self.record_filter(record, role=role, trashed=trashed, thread=thread))
            .select_related("thread", "subtype", "sender", "channel", "reply_to", "reply_to__subtype")
            .prefetch_related(
                models.Prefetch("parts", queryset=apps.get_model("messaging", "Part").objects.all()),
                models.Prefetch(
                    "parts__fragment", queryset=apps.get_model("messaging", "Fragment")._base_manager.all()
                ),
                models.Prefetch(
                    "parts__file",
                    queryset=apps.get_model("storage", "File")._base_manager.select_related("mime_type"),
                ),
                models.Prefetch("reactions", queryset=apps.get_model("messaging", "Reaction").objects.all()),
                models.Prefetch(
                    "reactions__handle",
                    queryset=apps.get_model("parties", "Handle")._base_manager.all(),
                ),
                models.Prefetch("stars", queryset=apps.get_model("messaging", "MessageStar").objects.all()),
            )
            .annotate(_order_at=MessageQuerySet.chronological_time())
        )
        kinds = {
            strip_null_bytes(value or "").strip().lower()
            for value in message_types
            if strip_null_bytes(value or "").strip()
        }
        allowed_kinds = {value for value, _label in self.model.MessageKind.choices}
        if not kinds.issubset(allowed_kinds):
            raise ValueError("Message type filter contains an unsupported value.")
        if kinds:
            queryset = queryset.filter(message_type__in=kinds)
        search = strip_null_bytes(search or "").strip()
        for term in (item for item in _WS_RE.split(search) if item):
            queryset = queryset.searching(term)
        return queryset.distinct()

    def in_record(
        self, record: Any, message_id: str, *, role: str = "chatter", trashed: bool = False,
    ) -> MessageT | None:
        """Return one message of ``record``'s thread by public id, in or out of the trash.

        Elevated structural lookup, like the transcript it serves: the caller has
        gated the record's read and, for a trashed message, its moderation; a role
        other than the record's own chatter also requires the thread's read.
        """

        thread = apps.get_model("messaging", "Thread").objects.readable_for_record(record, role=role)
        if thread is None:
            return None
        return (
            self.sudo(reason="messaging.message.in_record")
            .for_thread(thread)
            .filter(is_trashed=trashed, **self.model.public_id_lookup(str(message_id)))
            .first()
        )

    def for_record(
        self,
        record: Any,
        *,
        role: str = "chatter",
        search: str = "",
        limit: int = 50,
        before: Any | None = None,
        after: Any | None = None,
        around: Any | None = None,
        message_types: tuple[str, ...] = (),
        trashed: bool = False,
    ) -> tuple[list[Any], int]:
        """Return fetched chatter messages for a record, optionally search-filtered.

        Trashed messages never join the transcript; ``trashed=True`` returns only
        them, for a caller that already required the record's moderation.
        """

        limit = max(1, min(int(limit or 50), 200))
        queryset = self.record_scope(
            record, role=role, search=search, message_types=message_types, trashed=trashed,
        )
        count = int(queryset.count())
        # Window and cursor on the same `(sent_at, pk)` key the feed displays by, then
        # return the page chronological ascending so the client renders it verbatim.
        ascending = MESSAGE_ORDER.ordering(oldest_first=True)
        descending = MESSAGE_ORDER.ordering()
        if around not in (None, ""):
            anchor = self._record_message_anchor(queryset, around)
            if anchor is None:
                return [], count
            before_limit = max(1, limit // 2)
            after_limit = max(0, limit - before_limit)
            page = [
                *queryset.filter(MESSAGE_ORDER.before(anchor, inclusive=True)).order_by(*descending)[:before_limit],
                *queryset.filter(MESSAGE_ORDER.after(anchor)).order_by(*ascending)[:after_limit],
            ]
        elif before not in (None, ""):
            anchor = self._record_message_anchor(queryset, before)
            if anchor is None:
                return [], count
            page = list(queryset.filter(MESSAGE_ORDER.before(anchor)).order_by(*descending)[:limit])
        elif after not in (None, ""):
            anchor = self._record_message_anchor(queryset, after)
            if anchor is None:
                return [], count
            page = list(queryset.filter(MESSAGE_ORDER.after(anchor)).order_by(*ascending)[:limit])
        else:
            page = list(queryset.order_by(*descending)[:limit])
        return sorted(page, key=lambda message: message.chronological_key), count

    def record_window_continues(
        self, record: Any, messages: list[Any], *, newer: bool,
        role: str = "chatter", search: str = "", message_types: tuple[str, ...] = (),
    ) -> bool:
        """Whether a record-gated window has matching rows beyond its chronological edge."""

        if not messages:
            return False
        edge = messages[-1] if newer else messages[0]
        scope = self.record_scope(record, role=role, search=search, message_types=message_types)
        boundary = (MESSAGE_ORDER.after(edge.chronological_key) if newer
                    else MESSAGE_ORDER.before(edge.chronological_key))
        return bool(scope.filter(boundary).exists())

    def _record_message_anchor(self, queryset: Any, value: Any) -> tuple[Any, Any] | None:
        """Resolve a public message id to its ``(order_at, pk)`` cursor in the window."""

        return queryset.filter(**self.model.public_id_lookup(str(value))).values_list("_order_at", "pk").first()


class _Addressee(NamedTuple):
    """One recipient of an outgoing message: an address landed by value, or a handle already known.

    ``given`` says the caller handed this address (a compose's own To/Cc/Bcc), so its row records it; a
    recipient a reply inherits from its parent, or one known only as a handle, is not given.
    """

    role: str
    address: str = ""
    name: str = ""
    handle_id: Any = None
    given: bool = False


@dataclass(frozen=True)
class _Outgoing:
    """An outgoing message whose arguments were checked (``MessageManager._validate_outgoing``), ready to write.

    What present state decides of it (an answer's envelope, a new email's sender)
    is read when it is written, after an idempotent replay. ``reply_to`` places an
    answer on its parent's thread and ``record`` a new message on the record's
    chatter; with neither, the message starts a thread of its own. ``recipients``
    and ``subject`` are a new message's; ``sender`` is an explicit handle (an
    answer of a non-email kind).
    """

    channel: Any
    kind: str
    platform: str
    body: ParsedPart
    metadata: Mapping[str, Any]
    reply_to: Any = None
    record: Any = None
    sender: Any = None
    recipients: tuple[_Addressee, ...] = ()
    subject: str = ""
    attachments: tuple[Any, ...] = ()
    queued: bool = False
    scheduled_at: datetime | None = None
    delivery_admission: DeliveryAdmissionRef | None = None


_OUTGOING_ACTOR = SubjectRef.of("messaging/system", "outgoing")
"""Non-user attribution for handles messaging lands on nobody's behalf: a handle it creates there has no creator.

A channel's own sender handle is the channel's, not the first composer's; a recipient a
person types keeps that person as creator, by the handle owner's rule; a recipient of
system mail (:meth:`MessageManager.compose_as_system`) is nobody's.
"""


def _require_at_most(limit: int, what: str, groups: Iterable[tuple[str, Sequence[Any]]]) -> None:
    """Refuse more than ``limit`` entries across ``groups`` together, under the key of the group that crosses it."""

    total = 0
    for key, entries in groups:
        total += len(entries)
        if total > limit:
            raise ValidationError({key: ValidationError(
                "A message takes at most %(limit)s %(what)s.", code="too_many", params={"limit": limit, "what": what},
            )})


def _require_landable(handle_model: Any, addresses: Iterable[tuple[str, str]]) -> None:
    """Refuse, under its key, each ``(key, address)`` whose email address the handle owner cannot land."""

    for key, address in addresses:
        try:
            handle_model.objects.clean_identity(platform=handle_model.Platform.EMAIL, value=address)
        except ValidationError as error:
            raise ValidationError({key: [item for items in error.error_dict.values() for item in items]}) from error


_MessageManagerBase = AngeeManager.from_queryset(MessageQuerySet)


class MessageManager[MessageT: Message](_MessageManagerBase[MessageT]):
    """Owns idempotent ingest, outgoing messages (:meth:`compose`), insert deltas and state-change recounts."""

    @staticmethod
    def recipient_limit() -> int:
        """The most addresses one composed message takes across ``to``, ``cc`` and ``bcc`` together.

        The deployment's ``ANGEE_MESSAGING_MAX_RECIPIENTS``: :meth:`compose`
        refuses more, and the console reads it to state the bound.
        """

        return int(settings.ANGEE_MESSAGING_MAX_RECIPIENTS)

    def compose(
        self,
        *,
        actor: Any,
        authored_user: Any = None,
        reply_to: Message | None = None,
        channel: Channel | None = None,
        record: ThreadedModelMixin | None = None,
        sender: Handle | None = None,
        to: Sequence[str] = (),
        cc: Sequence[str] = (),
        bcc: Sequence[str] = (),
        subject: str = "",
        text: str = "",
        html: str = "",
        attachments: Sequence[Any] = (),
        local: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        queued: bool = False,
        scheduled_at: datetime | None = None,
        admit: Callable[[], None] | None = None,
    ) -> MessageT:
        """Write one outgoing message, returned bound to ``actor``: the one writer of its rows.

        ``reply_to`` answers that message on its thread and channel. Otherwise
        ``channel`` sends a new email, on ``record``'s chatter when given and else
        on a thread of its own (:meth:`ThreadManager.open_thread`).

        It runs as its actor and refuses an elevated call. Its shape is checked
        first, reading nothing: its anchor, and at most
        :meth:`recipient_limit` addresses across ``to``, ``cc`` and
        ``bcc`` and ``ANGEE_MESSAGING_MAX_ATTACHMENTS`` attachments, each refused
        (``too_many``) under the argument that crosses it. Who may write it is
        decided next: :meth:`Message.require_reply` for an answer, else
        ``reply`` on ``channel`` and the record's post gate
        (:meth:`ThreadedModelMixin.require_post`), and read on every attachment.
        Its arguments are checked next (:meth:`_validate_outgoing`), and
        :meth:`_write_outgoing` claims, replays, reads what present state decides,
        admits, writes and hands off. Every refusal comes before any write, with
        one ordered exception: a keyed call refused on present state (the
        answer's envelope, the channel's sender) has inserted its claim first,
        and the refusal rolls the claim back with everything else. ``admit()``
        checks domain eligibility once, on insertion, after replay. ``queued``
        hands the message to delivery when the outermost transaction commits,
        ``scheduled_at`` holds a draft until then (a time without an offset is
        refused, ``naive_datetime``), neither holds it for approval, and both are
        refused. ``local`` is the caller's provenance, never
        messaging's delivery facts. ``idempotency_key`` replays the same intent
        (the hold aside) for the same actor, whatever the channel can do now.
        """

        if is_sudo():
            raise RuntimeError("Compose runs under its actor, outside system_context.")
        if actor is None:
            raise PermissionDenied("Composing a message requires an actor.")
        author_id = (
            authenticated_author_id(authored_user, actor=actor) if authored_user is not None else None
        )
        if reply_to is not None and (channel is not None or record is not None):
            raise ValidationError(
                {
                    "channel" if channel is not None else "record": ValidationError(
                        "An answer is sent on its reply_to's channel and thread.",
                        code="reply_anchored",
                    )
                }
            )
        if reply_to is None and channel is None:
            raise ValidationError({"channel": ValidationError("Choose the channel to send from.", code="required")})
        _require_at_most(self.recipient_limit(), "recipients", (("to", to), ("cc", cc), ("bcc", bcc)))
        _require_at_most(settings.ANGEE_MESSAGING_MAX_ATTACHMENTS, "attachments", (("attachments", attachments),))
        values = dict(local or {})
        # Persisted fingerprint keys survive model/API renames so retries keep their identity.
        intent = {
            "channel": channel,
            "parent": reply_to,
            "record": record,
            "sender": sender,
            "to": list(to),
            "cc": list(cc),
            "bcc": list(bcc),
            "subject": subject,
            "text": text,
            "html": html,
            "attachments": list(attachments),
            "local": values,
        }
        with actor_context(actor):
            if reply_to is not None:
                channel = reply_to.require_reply(actor)
            else:
                assert channel is not None
                channel = apps.get_model("messaging", "Channel").objects.with_actor(actor).filter(pk=channel.pk).first()
                if channel is None:
                    raise PermissionDenied("Sending a message requires reply on its channel.")
                channel.require_reply(actor)
                if record is not None:
                    record.require_post(actor=actor)
            files = tuple(attachments)
            readable = (
                set(
                    apps.get_model("storage", "File")
                    .objects.with_actor(actor)
                    .filter(pk__in=[file.pk for file in files])
                    .through_parent()
                    .values_list("pk", flat=True)
                )
                if files
                else set()
            )
            if any(file.pk not in readable for file in files):
                raise PermissionDenied("Sending an attachment requires reading its file.")
            outgoing = self._validate_outgoing(
                channel=channel,
                reply_to=reply_to,
                record=record,
                sender=sender,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                text=text,
                html=html,
                attachments=files,
                local=values,
                queued=queued,
                scheduled_at=scheduled_at,
            )
            return self._write_outgoing(
                outgoing, actor=actor, fingerprint=intent, idempotency_key=idempotency_key, admit=admit,
                original_author_id=author_id,
            )

    # System mail carries credentials: an error report (Django's filter, with DEBUG off) hides
    # every local of this frame and of every frame below it, down to the ORM's and the SQL's.
    @sensitive_variables()
    def compose_as_system(
        self,
        *,
        reason: str,
        to: Sequence[str] = (),
        cc: Sequence[str] = (),
        bcc: Sequence[str] = (),
        subject: str = "",
        text: str = "",
        html: str = "",
        idempotency_key: str | None = None,
        delivery_admission: DeliveryAdmissionRef | None = None,
    ) -> MessageT:
        """Write one email on the system channel as named system work, queued for delivery; return the row unbound.

        The system channel's one writer, as nobody sends on that channel as a person.
        System mail is named system work (each email Django sends, through the system
        mailer, among it): the caller's own gate authorized it, so a caller whose own
        permission decided the send may be a person's button, and no grant is consulted
        here. Its direct callers are listed, each with that permission, in
        ``tests/test_messaging_system_mail_callers.py``. It runs in the caller's context
        and transaction, through the writer :meth:`compose` uses: the rows record the causing actor as
        ``created_by`` (empty with none), which grants nothing on them, and join
        the caller's changeset; a handle it creates, the system sender's or a
        recipient's, has no creator. It is sent from the system channel's sender,
        the deployment's ``DEFAULT_FROM_EMAIL``.

        Refusals come before any write, in this order: a blank ``reason``
        (``ValueError``); compose's checks of the arguments (more recipients than
        ``ANGEE_MESSAGING_MAX_RECIPIENTS``, and each argument keyed ``to``,
        ``cc``, ``bcc``, ``subject`` or ``text``, a recipient the transport cannot
        carry last, under its role with code ``cannot_carry``, as
        :meth:`clean_sendable_recipient` refuses it, so a mail that could never leave
        is never recorded as sent); system mail not configured,
        from settings (``OUTBOUND_EMAIL_NOT_CONFIGURED``, or the sender under
        ``channel``), none of which writes a permission audit row; then, after
        the lookup's own audit row, :class:`SystemChannelMissing` and a channel
        that is not connected (``OUTBOUND_EMAIL_CHANNEL_MISSING``). An unkeyed call
        creates a new message. A key names one send in this reason's scope;
        an exact replay returns the original Message.
        """

        if not reason.strip():
            raise ValueError("System mail requires a named reason.")

        @sensitive_variables()
        def send() -> MessageT:
            _require_at_most(
                settings.ANGEE_MESSAGING_MAX_RECIPIENTS, "recipients", (("to", to), ("cc", cc), ("bcc", bcc)),
            )
            outgoing = self._validate_outgoing(
                channel=None,
                reply_to=None,
                record=None,
                sender=None,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=subject,
                text=text,
                html=html,
                attachments=(),
                local={},
                queued=True,
                scheduled_at=None,
            )
            if delivery_admission is not None:
                self.model.delivery_admission_kind.field.resolve_class(delivery_admission.key)
                data = delivery_admission.stored()
                try:
                    stored = canonical_json(data)
                except (TypeError, ValueError):
                    raise ValidationError("Delivery admission requires finite JSON arguments.") from None
                if (delivery_admission.key == DeliveryAdmission.key or len(stored.encode()) > 16384
                        or strip_null_bytes(data) != data):
                    raise ValidationError("Delivery admission requires a declared policy and bounded arguments.")
            channel_model = apps.get_model("messaging", "Channel")
            channels = channel_model.objects
            channels._require_system_mail()
            channel = channels.system_channel()
            return self._write_outgoing(
                replace(outgoing, channel=channel, delivery_admission=delivery_admission), actor=None, fingerprint={},
                idempotency_key=None, admit=None, reason=reason,
            )

        if idempotency_key is not None:
            return self.keyed_system_send(
                f"messaging.compose_as_system:{reason}", idempotency_key,
                values={
                    "to": to, "cc": cc, "bcc": bcc, "subject": subject, "text": text, "html": html,
                    "admission": None if delivery_admission is None else {
                        "key": delivery_admission.key, **delivery_admission.stored(),
                    },
                },
                send=send,
            )
        return send()

    @sensitive_variables()
    def keyed_system_send(
        self, scope: str, key: str, *, values: Mapping[str, Any], send: Callable[[], MessageT],
        unavailable: str = "The claimed system send is unavailable.",
    ) -> MessageT:
        """Run an already-authorized send once and replay its retained Message before rendering."""
        with changeset(fresh=True), transaction.atomic():
            original = changeset_model().objects.claim_created(
                scope, key, values=values, model=self.model,
                unavailable=ValidationError({"idempotency_key": ValidationError(unavailable, code="unavailable")}),
            )
            if original is not None:
                return self.replay_claimed(original)
            message = send()
            require_changeset().record_created(message)
            return message

    @staticmethod
    def replay_claimed(original: MessageT) -> MessageT:
        """Return the message a keyed write's claim names, to replay it, or refuse one trashed since.

        The replay rule of a keyed message write: a key whose message has been
        trashed (``is_trashed``) is refused under ``idempotency_key`` with code
        ``discarded``, never answered with the trashed row as success. It reads
        and writes nothing. Today :meth:`compose` (through ``_write_outgoing``)
        and a message template's test send ask it on a replay;
        :meth:`post_to_thread` (a chatter post) is the one keyed writer left with
        its own copy, which refuses a trashed original as a non-field error with
        other words and no code.
        """

        if original.is_trashed:
            raise ValidationError({"idempotency_key": ValidationError(
                "This key belongs to a discarded message.", code="discarded",
            )})
        return original

    def clean_recipient(self, entry: str, *, key: str = "to") -> tuple[str, str]:
        """Return the display name and the address :meth:`compose` sends ``entry`` to, or refuse it under ``key``.

        An entry is one recipient: a bare address, read as itself, or one explicit
        ``Name <address>``, trimmed of ASCII whitespace only
        (``angee.base.email_addresses.ADDRESS_WHITESPACE``): a non-ASCII space is part of
        the entry, which no address is as written. An entry a mail library would read as another address,
        or as several (a comment, a group, a list, trailing text, ``address
        (Name)``), is refused rather than re-read, and so is one whose name or
        address a mail header would not carry as read
        (:func:`~angee.messaging.email.header_text`): a NUL byte, which no messaging
        write stores, a control character, or an encoded-word opener, which a mail
        library decodes into another address or name. The handle owner then decides
        whether the address can be one and can be stored on a handle
        (``Handle.is_email_address``, ``HandleManager.clean_identity``). The
        address is returned as typed: the handle owner lands any letter case or
        domain spelling of a stored address on its handle, and a handle compose
        creates first keeps the typed spelling; the recipient row records the
        address as returned, which the message is mailed at (``Recipient.address``). It reads nothing, so a caller can
        ask it before expensive work, and ``compose`` lands exactly what it
        returns, unless the transport cannot carry it (:meth:`clean_sendable_recipient`
        asks both). The refusal is ``invalid``, naming the entry as typed.
        """

        handle_model = apps.get_model("parties", "Handle")
        text = str(entry or "").strip(ADDRESS_WHITESPACE)
        parsed = getaddresses([text])
        name, address = parsed[0] if len(parsed) == 1 else ("", "")
        name = name.strip()
        explicit = text.endswith(f"<{address}>") and text.count("<") == text.count(">") == 1
        as_written = header_text(name) == name and header_text(address) == address
        landable = as_written and handle_model.is_email_address(address)
        if not address or not (text == address or explicit) or not landable:
            raise ValidationError({key: ValidationError(
                "%(entry)s is not one email address.", code="invalid", params={"entry": str(entry or "") or "An entry"},
            )})
        _require_landable(handle_model, ((key, address),))
        return name, address

    def clean_sendable_recipient(self, entry: str, *, key: str = "to") -> tuple[str, str]:
        """Return the display name and the address a compose sends ``entry`` to, or refuse it under ``key``.

        The rule every compose applies to a typed recipient, a person's
        (:meth:`compose`) and system mail's (:meth:`compose_as_system`), both
        through :meth:`_validate_outgoing`: :meth:`clean_recipient` (``invalid``),
        then what the transport can carry
        (:func:`~angee.messaging.email.require_carried`, ``cannot_carry``). It reads
        and writes nothing, so a caller that wants to know before a send (whether
        an account's address can be mailed, before rendering what it would be
        sent) asks it and is answered as the compose would answer.
        """

        name, address = self.clean_recipient(entry, key=key)
        require_carried(address, key=key)
        return name, address

    def _validate_outgoing(
        self,
        *,
        channel: Any,
        reply_to: Any,
        record: Any,
        sender: Any,
        to: Sequence[str],
        cc: Sequence[str],
        bcc: Sequence[str],
        subject: str,
        text: str,
        html: str,
        attachments: tuple[Any, ...],
        local: Mapping[str, Any],
        queued: bool,
        scheduled_at: datetime | None,
    ) -> _Outgoing:
        """Check an outgoing message's arguments, reading nothing; each refusal is keyed by its argument, with a code.

        An answer takes its parent's kind and platform and names no subject or
        address; one of a non-email kind is plain text from an explicit, saved
        ``sender`` on the parent's platform. A new message is an email to at least
        one recipient, each entry as :meth:`clean_recipient` reads it and refused
        ``cannot_carry`` when the transport cannot carry it
        (``email.require_carried``), with an optional one-line subject. An
        email has ``text``, ``html`` or both and names no sender: its channel's
        default sends it.
        """

        handle_model = apps.get_model("parties", "Handle")
        email_kind = self.model.MessageKind.EMAIL
        if any(key.startswith("delivery_") for key in local):
            raise ValidationError({"local": ValidationError("Delivery facts are owned by messaging.", code="reserved")})
        metadata = _bounded_message_metadata({"local": dict(local)})
        if queued and scheduled_at is not None:
            raise ValidationError({"scheduled_at": ValidationError(
                "A queued message is sent now; schedule a held one instead.", code="queued",
            )})
        if scheduled_at is not None and timezone.is_naive(scheduled_at):
            raise ValidationError({"scheduled_at": ValidationError(
                "A schedule time needs its offset; it is never read in the server's zone.", code="naive_datetime",
            )})
        text, html, subject = (strip_null_bytes(value or "").strip() for value in (text, html, subject))
        if not text and not html:
            raise ValidationError({"text": ValidationError("Write the message.", code="required")})
        if "\r" in subject or "\n" in subject:
            raise ValidationError({"subject": ValidationError("A subject is one line.", code="invalid")})
        subject = header_text(subject)
        recipients: tuple[_Addressee, ...] = ()
        if reply_to is not None:
            kind, platform = reply_to.message_type, reply_to.platform
            if subject:
                raise ValidationError({"subject": ValidationError(
                    "An answer is titled after its conversation.", code="reply_titled",
                )})
            if to or cc or bcc:
                raise ValidationError({"to" if to else "cc" if cc else "bcc": ValidationError(
                    "An answer goes to the message it answers.", code="reply_addressed",
                )})
        else:
            kind, platform = email_kind, handle_model.Platform.EMAIL
            recipients = tuple(
                _Addressee(role, address, name, given=True)
                for role, entries in (("to", to), ("cc", cc), ("bcc", bcc))
                for name, address in (self.clean_recipient(entry, key=role) for entry in entries)
            )
            for addressee in recipients:
                # What the transport cannot carry is refused before anything is written.
                require_carried(addressee.address, key=addressee.role)
            if not recipients:
                raise ValidationError({"to": ValidationError(
                    "Address the message to at least one recipient.", code="required",
                )})
        if kind == email_kind:
            if sender is not None:
                raise ValidationError({"sender": ValidationError(
                    "An email is sent from its channel's sender.", code="channel_sender",
                )})
        elif sender is None or sender.pk is None or sender.platform != platform:
            raise ValidationError({"sender": ValidationError(
                "The answer's sender must use the platform of the message it answers.", code="invalid",
            )})
        elif html or attachments:
            raise ValidationError({"html" if html else "attachments": ValidationError(
                "An answer of this kind is plain text.", code="plain_text",
            )})
        return _Outgoing(
            channel=channel,
            kind=kind,
            platform=platform,
            body=(
                ParsedPart(
                    type="multipart/alternative",
                    children=(
                        ParsedPart(text=text),
                        ParsedPart(type="text/html", text=html),
                    ),
                )
                if text and html
                else ParsedPart(type="text/html", text=html)
                if html
                else ParsedPart(text=text)
            ),
            metadata=metadata,
            reply_to=reply_to,
            record=record,
            sender=sender if kind != email_kind else None,
            recipients=recipients,
            subject=subject,
            attachments=attachments,
            queued=queued,
            scheduled_at=scheduled_at,
        )

    # A mail's text travels below the writer under the ORM's names too (rows, defaults, SQL
    # params), so an error report (DEBUG off) hides every local from here down, for any mail.
    @sensitive_variables()
    def _write_outgoing(
        self,
        outgoing: _Outgoing,
        *,
        actor: Any | None,
        fingerprint: Mapping[str, Any],
        idempotency_key: str | None,
        admit: Callable[[], None] | None,
        reason: str = "messaging.compose",
        original_author_id: Any = None,
    ) -> MessageT:
        """Claim, replay, read what present state decides, admit, write and hand off; it consults no grant.

        One transaction, in a fresh changeset when keyed. A keyed replay returns
        the original before anything else is read; a trashed original is refused
        and changed content raises ``CreationKeyConflict``. An answer's envelope
        (:meth:`Message.reply_envelope`) or a new email's sender is read next and
        its addresses checked; a refusal there rolls the claim back. Then
        ``admit()`` runs, and the rows are written under ``system_context``
        named ``reason``: the thread, the sender handle, the row with its
        Message-ID (minted as Django mints one for an email, a client token
        otherwise) and preview, its title, body and attachment parts, its
        recipients, the thread's counter, and a queued message's hand-off
        (:meth:`Message.deliver`, published when the outermost transaction commits).

        With no ``actor`` it is system work (:meth:`compose_as_system`): its rows
        take the ambient, causing actor as ``created_by``, or none, every handle
        lands under the non-user attribution, and the row is returned unbound.
        """

        actor_ref = to_subject_ref(actor) if actor is not None else None
        created_by_id = actor_user_id(actor_ref)
        handle_model = apps.get_model("parties", "Handle")
        email = outgoing.kind == self.model.MessageKind.EMAIL
        claim_boundary = changeset(fresh=True) if idempotency_key is not None else nullcontext()
        with claim_boundary, transaction.atomic():
            if idempotency_key is not None:
                original = changeset_model().objects.claim_created(
                    f"messaging.compose:{actor_ref}",
                    idempotency_key,
                    values=fingerprint,
                    model=self.model,
                    unavailable=ValidationError({"idempotency_key": ValidationError(
                        "The claimed message is unavailable.", code="unavailable",
                    )}),
                )
                if original is not None:
                    return self.replay_claimed(original).with_actor(actor)
            recipients, subject, sender_address = outgoing.recipients, outgoing.subject, None
            if outgoing.reply_to is not None:
                envelope = outgoing.reply_to.reply_envelope(actor=actor, channel=outgoing.channel)
                recipients = tuple(_Addressee("to", address, name) for address, name in envelope.addresses) or (
                    (_Addressee("to", handle_id=envelope.handle_id),) if envelope.handle_id is not None else ()
                )
                subject, sender_address = envelope.subject, envelope.sender
                _require_landable(handle_model, (("reply_to", addressee.address) for addressee in recipients
                                                 if addressee.handle_id is None))
            elif email:
                sender_address = outgoing.channel.outbound_sender()
            if sender_address is not None:
                _require_landable(handle_model, (("channel", sender_address[1]),))
            if admit is not None:
                admit()
            with system_context(reason=reason), system_context(reason="messaging.message.compose"):
                external_id = make_msgid(domain=DNS_NAME).strip("<>") if email else str(uuid4())
                if outgoing.reply_to is not None:
                    thread_id = outgoing.reply_to.thread_id
                elif outgoing.record is not None:
                    thread_id = outgoing.record.message_thread().pk
                else:
                    thread_id = apps.get_model("messaging", "Thread").objects.open_thread(
                        platform=outgoing.platform, channel=outgoing.channel, message_external_id=external_id,
                        subject=subject, group_by_subject=False, created_by_id=created_by_id,
                    ).pk
                sender = outgoing.sender
                if sender_address is not None:
                    # The channel's configured name is the operator's, so it refreshes the handle;
                    # the handle is the channel's, so no composer becomes its creator.
                    name, address = sender_address
                    with actor_context(_OUTGOING_ACTOR):
                        sender = handle_model.objects.upsert(
                            platform=handle_model.Platform.EMAIL, value=address, display_name=name,
                        )
                admission = outgoing.delivery_admission
                message = self.create(
                    reply_to=outgoing.reply_to,
                    thread_id=thread_id,
                    channel_id=outgoing.channel.pk,
                    sender=sender,
                    platform=outgoing.platform,
                    direction=self.model.Direction.OUTBOUND,
                    status=self.model.MessageStatus.QUEUED if outgoing.queued else self.model.MessageStatus.DRAFT,
                    scheduled_at=outgoing.scheduled_at,
                    message_type=outgoing.kind,
                    external_id=external_id,
                    preview=_preview(outgoing.body),
                    metadata=outgoing.metadata,
                    created_by_id=created_by_id,
                    delivery_admission_kind=admission.key if admission else DeliveryAdmission.key,
                    delivery_admission=admission.stored() if admission else {},
                )
                with _assemble_new_content(message.pk):
                    position = self._write_envelope_parts(message, subject=subject, created_by_id=created_by_id)
                    self._build_parts(
                        message,
                        outgoing.body,
                        parent_part=None,
                        position=position,
                        created_by_id=created_by_id,
                    )
                if outgoing.attachments:
                    apps.get_model("messaging", "Part").objects.attach_files(
                        message, outgoing.attachments, position=position + 1, created_by_id=created_by_id,
                    )
                # A person's recipients keep that person as their creator; system work's have none.
                with actor_context(_OUTGOING_ACTOR) if actor is None else nullcontext():
                    rows = self._land_addressees(recipients, actor=actor, created_by_id=created_by_id)
                self._write_recipients(message, rows, created_by_id=created_by_id)
                if original_author_id is not None:
                    message._record_original_author(original_author_id)
                self.advance_thread(message)
                if outgoing.queued:
                    message.deliver()
            if idempotency_key is not None:
                require_changeset().record_created(message)
        return message if actor is None else message.with_actor(actor)

    @staticmethod
    def _land_addressees(
        recipients: Sequence[_Addressee], *, actor: Any, created_by_id: Any,
    ) -> list[tuple[Any, str, str, Any]]:
        """Return each recipient's ``(handle, role, address, addressed handle)`` in the order given, in one read.

        ``address`` is the address the caller handed for that recipient
        (``_Addressee.given``: a compose's own To/Cc/Bcc, as its recipient rule
        cleaned it), which the row records and the message is mailed at
        (``Recipient.envelope_address``). The transport carries every handed
        address that reaches here: the compose refused any other before anything
        was written (``email.require_carried``). It is empty for a recipient the
        caller did not hand as an address: one a reply inherits from its parent,
        which is answered as its handle stores it, and one known only as a handle.
        Such a recipient whose address the transport cannot carry (an inbound
        sender's part before the ``@`` outside ASCII, or a domain that is no host
        name) is written all the same, and its delivery is refused with that
        reason; so is a person's handed address merged into a handle whose value
        it cannot carry, which the row follows (below).
        ``handle`` is where the address lands, the survivor of any merge; ``addressed
        handle`` is the handle owning the address before that redirect
        (``HandleManager.find_identity_owners``). Both are instances, so the row's
        write and its check read nothing more.

        Who writes decides what a merge does, here and nowhere else. A person's
        compose (an ``actor``: ``compose`` refuses to write without one) records a
        given address only when it spells the handle it landed on: mail a person
        addresses to an address a contact manager merged into another follows
        the merge to the kept handle's value, which is what a merge is for, and why
        only a contact manager may merge two addresses. System work (no
        ``actor``: ``compose_as_system``, the one writer without one, so Django's
        ``send_mail``) records it when it spells the handle the lookup found, merged
        away or not, on the kept handle's row: system mail goes exactly where its
        caller said, so a merge never redirects an account's or a workflow's mail.

        Known handles resolve through the handle owner's batch lookup
        (``HandleManager.find_identity_owners``, each owner resolved to its survivor
        by ``canonical``, a read only for a merged one); an address with no handle, or with a
        name typed beside it, goes through ``upsert``, where a typed name fills
        only a handle that has none and never renames a shared one. Those writes
        take the handles in one order, by their spelling key
        (``Handle.spelling_key_of``), so two composes naming the same addresses in
        different orders or spellings take their row locks in the same order and
        do not deadlock each other; another writer that takes the same handles in
        its own order still can. Spellings of one address keep the order given, so
        a new address is stored as it was first given.
        """

        handle_model = apps.get_model("parties", "Handle")
        email = handle_model.Platform.EMAIL
        owners = handle_model.objects.find_identity_owners(
            (email, addressee.address) for addressee in recipients if addressee.handle_id is None
        )
        found = {identity: owner.canonical() for identity, owner in owners.items()}
        for addressee in sorted(recipients, key=lambda each: handle_model.spelling_key_of(email, each.address)):
            if addressee.handle_id is None and (found.get((email, addressee.address)) is None or addressee.name):
                found[(email, addressee.address)] = handle_model.objects.upsert(
                    platform=email, value=addressee.address, display_name=addressee.name,
                    fill_only=("display_name",), created_by_id=created_by_id,
                )
        rows: list[tuple[Any, str, str, Any]] = []
        for addressee in recipients:
            if addressee.handle_id is not None:
                rows.append((addressee.handle_id, addressee.role, "", None))
                continue
            identity = (email, addressee.address)
            handle, owner = found[identity], owners.get(identity)
            spelled = handle.is_spelling_of(addressee.address) or (
                actor is None and owner is not None and owner.is_spelling_of(addressee.address)
            )
            recorded = addressee.given and spelled
            rows.append((handle, addressee.role, addressee.address if recorded else "", owner))
        return rows

    def cancel_delivery(self, message: Any) -> None:
        """Disarm a removed outbound draft/queue under the native settlement row lock."""
        self._cancel_delivery(message, reason="messaging.delivery.cancel", supersede=False)

    def supersede_delivery(self, message: Any, *, reason: str) -> None:
        """Fence pending guarded mail from future effects while retaining its history."""
        if not reason.strip():
            raise ValueError("Superseding delivery requires a named reason.")
        if not is_sudo():
            raise PermissionDenied("Supersession requires a named system delivery owner.")
        self._cancel_delivery(message, reason=reason, supersede=True)

    def _cancel_delivery(self, message: Any, *, reason: str, supersede: bool) -> None:
        with system_context(reason=reason), transaction.atomic():
            row = self.sudo(reason=reason).lock_if_supported().get(pk=message.pk)
            if supersede and row.delivery_admission_ref is None:
                raise ValidationError("Only a declared delivery owner can supersede a retained Message.")
            self._cancel_delivery_row(row, supersede=supersede)
            message.status = row.status
            message.scheduled_at = row.scheduled_at
            message.delivery_lease_until = row.delivery_lease_until
            message.delivery_possibly_accepted = row.delivery_possibly_accepted
            message.delivery_operator_only = row.delivery_operator_only
            message.delivery_superseded = row.delivery_superseded
            message.metadata = row.metadata

    def _cancel_delivery_row(self, row: Any, *, supersede: bool, known_absent: bool = False) -> None:
        if row.direction != "outbound" or row.status == "sent":
            return
        fields = []
        if supersede and not row.delivery_superseded:
            row.delivery_superseded = True
            fields.append("delivery_superseded")
        unclaimed = (
            row.status in ("draft", "queued") and row.delivery_claim is None and not row.delivery_needs_reconciliation
        )
        if known_absent or unclaimed:
            row.status = self.model.MessageStatus.FAILED
            row.scheduled_at = row.delivery_lease_until = row.delivery_claim = None
            row.delivery_possibly_accepted = False
            row.metadata = {
                **(row.metadata or {}),
                "local": {**row.local_metadata, "delivery_error": (
                    "Delivery superseded." if supersede else "Delivery cancelled."
                )},
            }
            fields.extend((
                "status", "scheduled_at", "delivery_lease_until", "delivery_claim", "delivery_possibly_accepted",
                "metadata",
            ))
        elif row.status != "uncertain" and (
            row.delivery_needs_reconciliation or (row.status in ("draft", "queued") and row.delivery_claim is not None)
        ):
            self._mark_delivery_uncertain(row)
        if fields:
            row.save(update_fields=(*fields, "updated_at"))

    @staticmethod
    @sensitive_variables()
    def _fresh_delivery_admission(message: Any) -> Literal["deferred", "denied"] | None:
        """Let the declared owner take its locks before Messaging locks the Message."""
        if message.delivery_superseded:
            return "denied"
        try:
            admission = message.delivery_admission_ref
            if admission is None:
                return None
            implementation = type(message).delivery_admission_kind.field.resolve_class(admission.key)
            # A delivery system scope must not grant its policy's recipient access.
            # The empty context drops the evaluator scope with it, so the policy's reads share a fresh one.
            # A successful savepoint retains the guard's locks in the claim transaction.
            with transaction.atomic():
                Context().run(evaluator_scope()(implementation.admit), message, admission.context)
        except DeliveryDeferred:
            return "deferred"
        except (ImproperlyConfigured, PermissionDenied, ValidationError, KeyError, TypeError):
            logger.warning("Message %s did not meet its declared delivery admission.", message.pk)
            return "denied"
        return None

    def claim_delivery(self, pk: Any, *, token: str, reconcile: bool = False) -> Any | None:
        """Commit an effect marker under the authoritative row lock before network I/O.

        A live claim cannot be replaced. Expiry becomes uncertain rather than
        permitting another publish. Only a reconcile-capable transport can claim
        an uncertain row; its new marker fences off any late prior settlement.
        """

        with system_context(reason="messaging.delivery.claim"), transaction.atomic():
            eligible = self.including_trashed().sudo(reason="messaging.delivery.claim").filter(
                pk=pk, external_id=token, status__in=("queued", "uncertain"),
            )
            refusal = candidate = None
            if not reconcile:
                candidate = eligible.filter(status="queued", delivery_claim__isnull=True).exclude(
                    delivery_admission_kind=DeliveryAdmission.key,
                ).first()
                if candidate is not None and (candidate.delivery_held or candidate.delivery_blocked):
                    return None
                if candidate is not None:
                    refusal = self._fresh_delivery_admission(candidate)
            row = eligible.lock_if_supported().first()
            if row is None or row.delivery_blocked or row.delivery_held:
                return None
            now = timezone.now()
            if row.status == "queued" and row.delivery_claim is not None:
                if row.delivery_lease_until is not None and row.delivery_lease_until <= now:
                    self._mark_delivery_uncertain(row)
                return None
            if row.status == "queued" and not reconcile:
                if row.delivery_admission_kind != DeliveryAdmission.key and candidate is None:
                    # A guarded row newly queued after our policy read is not admitted by it.
                    return None
                if refusal == "denied":
                    self._cancel_delivery_row(row, supersede=True)
                    return None
                if refusal == "deferred":
                    self.record_delivery(pk, token=token, claim=None, contention=True)
                    return None
            elif row.status == "queued":
                # Reconciliation admission is lookup-only.
                return None
            if row.status == "uncertain" and (
                not reconcile or not row.delivery_possibly_accepted or row.delivery_operator_only
                or (row.scheduled_at is not None and row.scheduled_at > now)
                or (row.scheduled_at is None and row.delivery_lease_until is not None
                    and row.delivery_lease_until > now)
            ):
                return None
            if row.status == "uncertain":
                if self._reconciliation_policy(row)[0]:
                    self.model._base_manager.filter(pk=row.pk).update(
                        delivery_operator_only=True, delivery_lease_until=None, scheduled_at=None,
                    )
                    return None
                row.delivery_reconcile_attempts += 1
                self.model._base_manager.filter(pk=row.pk).update(
                    delivery_reconcile_attempts=row.delivery_reconcile_attempts,
                )
            try:
                row.validate_delivery()
            except ValidationError as error:
                self.record_delivery(pk, token=token, claim=row.delivery_claim, error=error, pre_send_refusal=True)
                return None
            row.delivery_claim = uuid4()
            if not row.delivery_possibly_accepted:
                row.delivery_started_at = now
            row.delivery_lease_until = now + task_claim_lease()
            row.scheduled_at = None
            fields: tuple[str, ...] = ("delivery_claim", "delivery_started_at", "delivery_lease_until", "scheduled_at")
            if row.status == "uncertain":
                self.model._base_manager.filter(pk=row.pk).update(**{field: getattr(row, field) for field in fields})
            else:
                row.save(update_fields=(*fields, "updated_at"))
            return row

    def _reconciliation_policy(self, row: Any) -> tuple[bool, timedelta]:
        """Read operator admission and visibility once, including lost recovery claims."""
        try:
            channel = row.transport_channel(reason="messaging.delivery.capability")
            capable = channel.can_reconcile_delivery()
            visibility_delay = channel.delivery_visibility_delay()
        except Exception:
            capable = False
            visibility_delay = timedelta()
        return not capable or row.delivery_reconcile_attempts >= MAX_RECONCILE_ATTEMPTS, visibility_delay

    def _set_reconciliation_horizon(self, row: Any, *, now: datetime) -> None:
        """Schedule idle recovery after visibility/backoff, with no live lease.

        Read the backend declaration without opening a transport. Claims use
        _reconciliation_policy directly; their live deadline overwrites no
        speculative idle horizon.
        """

        row.delivery_operator_only, visibility_delay = self._reconciliation_policy(row)
        delay = (
            RECONCILE_BACKOFF * 2 ** (row.delivery_reconcile_attempts - 1)
            if row.delivery_reconcile_attempts else timedelta()
        )
        row.delivery_lease_until = None
        row.scheduled_at = (
            None if row.delivery_operator_only else max(
                now + delay,
                row.delivery_started_at + visibility_delay if row.delivery_started_at is not None else now,
            )
        )

    def _mark_delivery_uncertain(self, row: Any, *, now: datetime | None = None) -> None:
        """Retain the effect fence and answer reservation after a lost settlement."""

        if row.delivery_claim is None and not row.delivery_needs_reconciliation:
            raise ValueError("An uncertain delivery requires a committed claim.")
        row.status = self.model.MessageStatus.UNCERTAIN
        row.delivery_possibly_accepted = True
        moment = now or timezone.now()
        if (row.delivery_claim is not None and row.delivery_lease_until is not None
                and row.delivery_lease_until > moment):
            # Trashing cannot supersede a provider call still protected by its lease.
            row.delivery_operator_only = self._reconciliation_policy(row)[0]
            row.scheduled_at = None
        else:
            self._set_reconciliation_horizon(row, now=moment)
        row.metadata = {**(row.metadata or {}), "local": {
            **row.local_metadata,
            "delivery_attempts": row.delivery_attempts + 1,
            "delivery_error": "Delivery may have succeeded; reconcile or acknowledge before retrying.",
        }}
        row.save(update_fields=(
            "status", "scheduled_at", "delivery_lease_until", "delivery_possibly_accepted",
            "delivery_operator_only", "metadata", "updated_at",
        ))

    @sensitive_variables()
    def require_fresh_delivery_effect(self, message: Any) -> None:
        """Revalidate a guarded fresh claim after provider preparation and before sending."""
        if message.delivery_admission_ref is None:
            return
        stopped: str | None = None
        with system_context(reason="messaging.delivery.effect"), transaction.atomic():
            candidate = self.including_trashed().sudo(reason="messaging.delivery.effect").get(pk=message.pk)
            refusal = self._fresh_delivery_admission(candidate)
            row = (
                self.including_trashed().sudo(reason="messaging.delivery.effect")
                .lock_if_supported().get(pk=message.pk)
            )
            if (message.delivery_claim is None or row.delivery_claim != message.delivery_claim
                    or row.external_id != message.external_id):
                stopped = "stale-delivery-token"
            elif row.delivery_superseded or refusal == "denied":
                # This attempt has not called the provider. It proves nothing
                # about an earlier effect an operator explicitly retried.
                self._cancel_delivery_row(
                    row, supersede=True, known_absent=not message.delivery_needs_reconciliation,
                )
                stopped = str(row.status)
            elif row.status != "queued":
                stopped = "stale-delivery-token"
            elif refusal == "deferred":
                stopped = self.record_delivery(
                    row.pk, token=row.external_id, claim=row.delivery_claim, contention=True, fresh_claim=True,
                )
        if stopped is not None:
            raise ConfirmedDeliveryAbsent(stopped)

    def confirm_delivery_absent(self, message: Any) -> None:
        """Fence an authoritative lookup's absence before permitting a fresh POST.

        Only the base reconciling backend calls this after a complete lookup.
        Refusals before that evidence cannot erase an earlier possible effect.
        The fresh attempt is an ordinary claimed send: QUEUED under the same
        claim and lease, so a lost worker expires into uncertainty that covers
        the new POST, and UNCERTAIN always means possibly accepted. It starts
        its own provider visibility window.
        """

        stopped: str | None = None
        with system_context(reason="messaging.delivery.absent"), transaction.atomic():
            refusal = self._fresh_delivery_admission(message)
            row = (
                self.including_trashed().sudo(reason="messaging.delivery.absent")
                .lock_if_supported().get(pk=message.pk)
            )
            if row.delivery_claim != message.delivery_claim or row.external_id != message.external_id:
                raise DeliveryUncertain("The delivery claim changed during reconciliation.")
            if refusal == "denied" or row.delivery_superseded:
                self._cancel_delivery_row(row, supersede=True, known_absent=True)
                stopped = "failed"
            else:
                row.status = self.model.MessageStatus.QUEUED
                row.delivery_possibly_accepted = False
                row.delivery_started_at = timezone.now()
                row.save(update_fields=("status", "delivery_possibly_accepted", "delivery_started_at", "updated_at"))
                if refusal == "deferred":
                    stopped = self.record_delivery(
                        row.pk, token=row.external_id, claim=row.delivery_claim, contention=True,
                    )
            message.status = row.status
            message.delivery_possibly_accepted = row.delivery_possibly_accepted
            message.delivery_started_at = row.delivery_started_at
        if stopped is not None:
            raise ConfirmedDeliveryAbsent(stopped)

    def record_delivery(
        self, pk: Any, *, token: str, claim: UUID | None, outcome: DeliveryOutcome | None = None,
        error: Exception | None = None, contention: bool = False, sent_at: datetime | None = None,
        pre_send_refusal: bool = False, fresh_claim: bool = False,
    ) -> str:
        """Settle acceptance or refusal once; contention does not consume an attempt.

        A collision is a successful publish with evidence, never a resend cue.
        The already ingested provider row owns the visible identity and payload;
        retain the local attempt as a trashed SENT audit row, with delivery_conflict
        pointing to that provider id. Its idempotency key and operator provenance
        remain available, but it contributes no second visible message or count.
        Acceptance racing with trash is still sent: removal cannot undo a publish.
        A settlement must carry its committed claim marker. Native transient
        IntegrationError refusals retry; unclassified post-send failures and
        DeliveryUncertain retain the parent answer reservation for acknowledgement.
        """

        provider_id = outcome.provider_id if outcome is not None else None
        with system_context(reason="messaging.delivery.settle"), transaction.atomic():
            row = self.including_trashed().sudo(reason="messaging.delivery.settle").lock_if_supported().filter(
                pk=pk, external_id=token, delivery_claim=claim, status__in=("queued", "uncertain"),
            ).first()
            if row is None:
                return "stale-delivery-token"
            now = sent_at or timezone.now()
            reconciling = row.delivery_needs_reconciliation
            local = row.local_metadata
            row.delivery_lease_until = None
            fields = [
                "status", "scheduled_at", "delivery_lease_until", "delivery_claim", "metadata", "updated_at",
                "delivery_possibly_accepted", "delivery_reconcile_attempts", "delivery_operator_only",
            ]
            # The SSRF policy refuses before any byte is sent: a definite refusal.
            uncertain_error = error is not None and (
                isinstance(error, DeliveryUncertain)
                or (
                    not pre_send_refusal
                    and not isinstance(error, (IntegrationError, AddressNotAllowedError))
                )
            )
            if reconciling and row.delivery_superseded and fresh_claim and (
                contention or error is not None and not uncertain_error
                or outcome is not None and not outcome.accepted
            ):
                # The same fresh claim has definitely had no effect. Supersession
                # marked uncertainty while the worker still owned that effect fence.
                self._cancel_delivery_row(row, supersede=True, known_absent=True)
                return "failed"
            if reconciling and not (outcome is not None and outcome.accepted):
                status_changed = row.status != "uncertain"
                row.status = self.model.MessageStatus.UNCERTAIN
                self._set_reconciliation_horizon(row, now=now)
                local["delivery_error"] = (
                    safe_integration_failure(error).message if error
                    else "The prior delivery still needs reconciliation."
                )
                row.metadata = {**(row.metadata or {}), "local": local}
                # Recovery bookkeeping does not invalidate an operator's observed revision.
                if status_changed:
                    row.save(update_fields=fields)
                else:
                    self.model._base_manager.filter(pk=row.pk).update(**{
                        field: getattr(row, field) for field in fields if field != "updated_at"
                    })
                return "uncertain"
            if contention:
                row.status = self.model.MessageStatus.QUEUED
                row.delivery_claim = None
                row.scheduled_at = now + timedelta(seconds=30)
                row.delivery_lease_until = row.scheduled_at + timedelta(seconds=DELIVERY_TASK_EXPIRES)
                result = "retry"
            else:
                attempts = row.delivery_attempts + (0 if reconciling else 1)
                local["delivery_attempts"] = attempts
                if error is not None and uncertain_error:
                    if row.delivery_claim is None:
                        raise ValueError("An uncertain delivery requires a committed claim.")
                    row.status = self.model.MessageStatus.UNCERTAIN
                    row.delivery_possibly_accepted = True
                    row.scheduled_at = None
                    self._set_reconciliation_horizon(row, now=now)
                    local["delivery_error"] = safe_integration_failure(error).message
                    result = "uncertain"
                elif (isinstance(error, IntegrationError) and error.transient
                        and attempts < MAX_DELIVERY_ATTEMPTS and not row.delivery_blocked):
                    row.status = self.model.MessageStatus.QUEUED
                    row.delivery_possibly_accepted = False
                    row.delivery_claim = None
                    delay = (error.retry_after if error.retry_after is not None
                             else doubling_backoff(attempts, cap=timedelta(hours=1)))
                    row.scheduled_at = now + max(delay, timedelta(seconds=1))
                    row.delivery_lease_until = row.scheduled_at + timedelta(seconds=DELIVERY_TASK_EXPIRES)
                    local["delivery_error"] = safe_integration_failure(error).message
                    result = "retry"
                else:
                    row.scheduled_at = None
                    accepted = outcome is not None and outcome.accepted
                    row.status = self.model.MessageStatus.SENT if accepted else self.model.MessageStatus.FAILED
                    row.delivery_possibly_accepted = False
                    result = "sent" if accepted else "failed"
                    if accepted:
                        local.pop("delivery_error", None)
                        row.sent_at = now
                        fields.append("sent_at")
                        if provider_id:
                            local["delivery_token"] = token
                            row.external_id = provider_id
                            fields.append("external_id")
                    else:
                        local["delivery_error"] = (
                            safe_integration_failure(error).message if error else "Delivery was declined."
                        )
            row.metadata = {**(row.metadata or {}), "local": local}
            try:
                with transaction.atomic():
                    row.save(update_fields=fields)
            except IntegrityError:
                collision = provider_id is not None and _external_id_annotated(
                    self.including_trashed().sudo(reason="messaging.delivery.collision"),
                ).filter(_external_id_q(provider_id), channel_id=row.channel_id).exclude(pk=pk).exists()
                if not collision:
                    raise
                row.external_id = token
                local["delivery_conflict"] = provider_id
                row.save(update_fields=[field for field in fields if field != "external_id"])
                # An operator may already have trashed the reconciled attempt.
                if not row.is_trashed:
                    row.trash(reason="Delivery settled onto the already ingested provider message.", recount=False)
            if result == "sent" and row.thread_id:
                row._recount_thread()
            return result

    def resolve_uncertain_delivery(
        self, message: Any, *, actor: Any, expected_revision: int, retry: bool,
    ) -> Any:
        """Acknowledge sent or explicitly retry under the same grant as held replies.

        Retry asserts that the operator accepts the repeat-effect risk. It clears
        the old fence and supersedes late settlements, preserving the first claim
        time so a reconcile-capable backend still searches the original attempt.
        FAILED rows can also be retried; retry resets both attempt budgets.
        """

        if actor is None:
            raise PermissionDenied("Authentication required.")
        with transaction.atomic():
            row = (
                self.including_trashed().with_actor(actor).with_action(self.model.delivery_action_permission).scoped().lock_if_supported()
                .get(pk=message.pk)
            )
            row.require_revision(expected_revision)
            if (error := row.delivery_resolution_error(retry=retry)) is not None:
                raise error
            row.require_access("write", actor=actor)
            with system_context(reason="messaging.delivery.acknowledge"):
                row.sudo(reason="messaging.delivery.acknowledge")
                row.acknowledged_by_id = actor_user_id(to_subject_ref(actor))
                if retry:
                    if row.is_trashed:
                        row.restore()
                    row.delivery_reconcile_attempts = 0
                    row.delivery_operator_only = False
                    row.metadata = {**(row.metadata or {}), "local": {**row.local_metadata, "delivery_attempts": 0}}
                    row.status = self.model.MessageStatus.DRAFT
                    row.delivery_claim = None
                    row.scheduled_at = row.delivery_lease_until = None
                    row.save(update_fields=(
                        "status", "delivery_claim", "scheduled_at", "delivery_lease_until", "updated_at",
                        "acknowledged_by", "metadata", "delivery_reconcile_attempts", "delivery_operator_only",
                    ))
                    row.deliver()
                else:
                    row.save(update_fields=("acknowledged_by", "updated_at"))
                    self.record_delivery(
                        row.pk, token=row.external_id, claim=row.delivery_claim, outcome=DeliveryOutcome(accepted=True),
                    )
                    row.refresh_from_db()
        return row.with_actor(actor)

    def send_held_drafts(self, selection: list[ActionSelectionInput], *, actor: Any) -> list[ActionResult]:
        """Send an operator's revision-checked selection through many_actions."""

        return self._act_on_held_drafts(selection, actor=actor, discard=False)

    def discard_held_drafts(self, selection: list[ActionSelectionInput], *, actor: Any) -> list[ActionResult]:
        """Discard an operator's revision-checked selection and recount threads once."""

        return self._act_on_held_drafts(selection, actor=actor, discard=True)

    def _act_on_held_drafts(
        self, selection: list[ActionSelectionInput], *, actor: Any, discard: bool,
    ) -> list[ActionResult]:
        validate_action_selection(selection)
        if actor is None:
            raise PermissionDenied("Authentication required.")
        with transaction.atomic():
            # send_held is precisely channel write, including for discard. The
            # identity owner decodes once and performs one scoped pk__in query.
            scoped = (
                self.with_actor(actor).inbox().with_action(self.model.delivery_action_permission)
                .lock_if_supported().order_by("pk")
            )
            rows = instances_from_public_ids(self.model, [str(item.id) for item in selection], queryset=scoped)
            threads = []
            if discard:
                thread_model = apps.get_model("messaging", "Thread")
                with system_context(reason="messaging.held.recount"):
                    threads = list(thread_model._base_manager.lock_if_supported().filter(
                        pk__in={row.thread_id for row in rows.values() if row.thread_id is not None},
                    ).order_by("pk"))
            def run(item: ActionSelectionInput) -> ActionResult:
                row = rows.get(str(item.id))
                if row is None:
                    raise ValidationError("A selected held draft is unavailable.")
                row.require_revision(item.expected_revision)
                row.validate_held_draft()
                with system_context(reason="messaging.held.discard" if discard else "messaging.held.send"):
                    if discard:
                        row.trash(reason="Discarded held draft.", recount=False)
                    else:
                        row.scheduled_at = None
                        row.save(update_fields=("scheduled_at", "updated_at"))
                        row.deliver()
                return ActionResult(ok=True, message="Held draft discarded." if discard else "Held draft queued.")
            results = many_actions(selection, run)
            with system_context(reason="messaging.held.recount"):
                for thread in threads:
                    self._recount_thread(thread)
            return results

    # A row's str is its preview, so an error report (DEBUG off) hides every local from here down, for any mail.
    @sensitive_variables()
    def release_held_messages(self, *, now: datetime | None = None, limit: int = 200) -> int:
        """SQL-scoped skip-locked release, with a savepoint for every row."""

        moment = now or timezone.now()
        if not 1 <= limit <= 1000:
            raise ValueError("Release limit must be between 1 and 1000.")
        count = 0
        with system_context(reason="messaging.delivery.release"), transaction.atomic():
            expired = self.including_trashed().sudo(reason="messaging.delivery.reap").expired_delivery_claims(
                now=moment,
            ).lock_if_supported(
                skip_locked=True,
            ).order_by("pk")[:limit]
            for row in expired:
                self._mark_delivery_uncertain(row, now=moment)
            uncertain = self.including_trashed().sudo(reason="messaging.delivery.reconcile").filter(
                status="uncertain", delivery_operator_only=False, delivery_possibly_accepted=True,
            ).filter(
                models.Q(delivery_lease_until__isnull=True) | models.Q(delivery_lease_until__lte=moment),
            ).filter(models.Q(scheduled_at__isnull=True) | models.Q(scheduled_at__lte=moment))
            for row in uncertain.lock_if_supported(skip_locked=True).order_by("pk")[:limit]:
                try:
                    with transaction.atomic():
                        count += row.deliver()
                except Exception as error:
                    logger.warning("Delivery reconciliation unavailable (%s).", type(error).__name__)
                if count >= limit:
                    break
            rows = self.sudo(reason="messaging.delivery.release").due_deliveries(now=moment).lock_if_supported(
                skip_locked=True,
            ).order_by("pk")[:limit]
            for row in rows:
                try:
                    with transaction.atomic():
                        count += row.deliver()
                except ValidationError as error:
                    row.status = self.model.MessageStatus.QUEUED
                    row.save(update_fields=("status", "updated_at"))
                    self.record_delivery(
                        row.pk, token=row.external_id, claim=row.delivery_claim, error=error, pre_send_refusal=True,
                    )
        return count

    def post_to_thread(
        self,
        thread: Any,
        *,
        body: str,
        created_by_id: Any = None,
        attachment: Any | None = None,
        record: Any | None = None,
        attachments: tuple[Any, ...] = (),
        message_type: Message.MessageKind | None = None,
        subtype_key: str = "comment",
        subtype_model_label: str = "",
        reply_to: Any | None = None,
        recipient_user_ids: tuple[Any, ...] = (),
        autofollow_author: bool = False,
        autofollow_recipients: bool = False,
        idempotency_key: str | None = None,
        idempotency_actor: SubjectRef | None = None,
    ) -> Any:
        """Create a thread message with attribution only."""
        return self._post_to_thread(
            thread,
            body=body,
            created_by_id=created_by_id,
            attachment=attachment,
            record=record,
            attachments=attachments,
            message_type=message_type,
            subtype_key=subtype_key,
            subtype_model_label=subtype_model_label,
            reply_to=reply_to,
            recipient_user_ids=recipient_user_ids,
            autofollow_author=autofollow_author,
            autofollow_recipients=autofollow_recipients,
            idempotency_key=idempotency_key,
            idempotency_actor=idempotency_actor,
        )

    def _post_to_thread(
        self,
        thread: Any,
        *,
        body: str,
        created_by_id: Any = None,
        original_author_id: Any = None,
        attachment: Any | None = None,
        record: Any | None = None,
        attachments: tuple[Any, ...] = (),
        message_type: Message.MessageKind | None = None,
        subtype_key: str = "comment",
        subtype_model_label: str = "",
        reply_to: Any | None = None,
        recipient_user_ids: tuple[Any, ...] = (),
        autofollow_author: bool = False,
        autofollow_recipients: bool = False,
        idempotency_key: str | None = None,
        idempotency_actor: SubjectRef | None = None,
    ) -> Any:
        """Create an internal user-authored message in ``thread`` and bump thread counters.

        ``message_type`` defaults to :attr:`Message.MessageKind.COMMENT`; the enum is
        the single source of truth for the stored kind, so ``None`` resolves to it here.
        A chatter message carries no title part — the thread's title fragment labels
        the conversation. The poster's own read receipt advances to the new message,
        so an author never sees their own post as unread.

        Idempotency belongs to the initiating REBAC actor, including non-user actors;
        ``created_by_id`` remains attribution. An exact replay returns the original
        message without repeating posting side effects. Changed posting inputs
        raise ``CreationKeyConflict``. Idempotent calls require an explicit or ambient
        non-anonymous actor.
        """

        body = strip_null_bytes(body or "").strip()
        kind = strip_null_bytes(message_type or self.model.MessageKind.COMMENT)
        claim_values: dict[str, object] = {}
        actor = None
        if idempotency_key is not None:
            actor = idempotency_actor or current_actor()
            if actor is None or is_anonymous_actor(actor):
                raise ValueError("An idempotent message requires an actor.")
            claim_values = {
                "thread": str(thread.pk),
                "attachment": str(attachment.pk) if attachment is not None else None,
                "body": body,
                "attachments": [str(file.pk) for file in attachments],
                "message_type": kind,
                "subtype_key": strip_null_bytes(subtype_key or "").strip(),
                "parent": str(reply_to.pk) if reply_to is not None else None,
                "recipient_user_ids": sorted({str(user_id) for user_id in recipient_user_ids}),
                "autofollow_recipients": autofollow_recipients,
            }
        if not body and not attachments:
            raise ValueError("Message body or attachment is required.")
        if reply_to is not None and not thread.member_threads().filter(pk=reply_to.thread_id).exists():
            raise ValueError("Parent message does not belong to this thread.")
        if (autofollow_author or autofollow_recipients) and record is None:
            raise ValueError("Autofollow requires the chatter record.")
        part_model = apps.get_model("messaging", "Part")
        fragment_model = apps.get_model("messaging", "Fragment")
        notification_model = apps.get_model("messaging", "ThreadNotification")
        sent_at = timezone.now()
        claim_boundary = changeset(fresh=True) if idempotency_key is not None else nullcontext()
        with claim_boundary, transaction.atomic():
            if idempotency_key is not None:
                message = changeset_model().objects.claim_created(
                    f"messaging.post:{actor}",
                    idempotency_key,
                    values=claim_values,
                    model=self.model,
                    unavailable=ValidationError(
                        {"idempotency_key": "The claimed message is unavailable."},
                    ),
                )
                if message is not None:
                    if message.is_trashed:
                        raise ValidationError("This idempotency key belongs to a discarded message.")
                    return message
            subtype = apps.get_model("messaging", "MessageSubtype").objects.resolve(
                subtype_key, model_label=subtype_model_label, created_by_id=created_by_id,
            )

            sender = None
            if created_by_id is not None:
                user_model = self.model.created_by.field.related_model
                sender = apps.get_model("parties", "Handle").objects.for_user(
                    user_model._base_manager.get(pk=created_by_id)
                )
            message = self.create(
                thread_id=thread.pk,
                sender=sender,
                platform=thread.platform,
                direction=self.model.Direction.INTERNAL,
                status=self.model.MessageStatus.SENT,
                message_type=kind,
                subtype_id=subtype.pk if subtype is not None else None,
                reply_to_id=reply_to.pk if reply_to is not None else None,
                preview=_preview(ParsedPart(text=body)),
                sent_at=sent_at,
                created_by_id=created_by_id,
            )
            position = 0
            if body:
                fragment = fragment_model.objects.upsert(
                    text=body, kind=fragment_model.FragmentKind.PARAGRAPH, created_by_id=created_by_id
                )
                with _assemble_new_content(message.pk):
                    part_model.objects.create(
                        message_id=message.pk,
                        position=position,
                        type="text/plain",
                        disposition=part_model.Disposition.INLINE,
                        role=part_model.PartRole.BODY,
                        fragment_id=fragment.pk if fragment is not None else None,
                        created_by_id=created_by_id,
                    )
                position += 1
            lock_content_files(using=self.db, file_ids=(file.pk for file in attachments))
            for file in attachments:
                part_model.objects.attach_file(
                    message, file, position=position, name=file.filename or "attachment", created_by_id=created_by_id,
                )
                position += 1
            if original_author_id is not None:
                message._record_original_author(original_author_id)
            notification_model.objects.fanout_for_message(
                message,
                attachment=attachment,
                created_by_id=created_by_id,
                recipient_user_ids=recipient_user_ids,
            )
            follower_model = apps.get_model("messaging", "ThreadFollower")
            if record is not None and (autofollow_author or autofollow_recipients):
                # The record already authorized the post. Keep its follow bookkeeping
                # in the same transaction, after fan-out, and never repeat it on replay.
                with system_context(reason="messaging.autofollow"):
                    candidates = set(recipient_user_ids if autofollow_recipients else ())
                    if autofollow_author and created_by_id is not None:
                        candidates.add(created_by_id)
                    accounts = list(get_user_model()._base_manager.filter(pk__in=candidates))
                    readers = record.thread_reader_ids(account for account in accounts if account.kind == "person")
                    for account in accounts:
                        if account.kind != "person" or account.pk in readers:
                            follower_model.objects.subscribe(
                                record, user=account, role=attachment.role if attachment is not None else "chatter",
                            )
            if created_by_id is not None:
                follower_model.objects.mark_read_up_to(thread, user_id=created_by_id, message=message)
            with system_context(reason="messaging.thread.count"):
                self._advance_thread(thread, message.sent_at)
            type(message).thread.field.set_cached_value(message, thread)
            message_ingested.send(sender=self.model, instance=message)
            if idempotency_key is not None:
                require_changeset().record_created(message)
        return message

    def set_reaction(self, message: Any, *, reaction: str, action: str = "toggle", user: Any) -> Any:
        """Add, remove, or toggle the current user's reaction on ``message``."""

        reaction_model = apps.get_model("messaging", "Reaction")
        reaction = reaction_model.clean_reaction(reaction)
        action = strip_null_bytes(action or "toggle").strip().lower()
        if action not in {"add", "remove", "toggle"}:
            raise ValueError("Reaction action must be add, remove, or toggle.")
        handle = apps.get_model("parties", "Handle").objects.for_user(user)
        with transaction.atomic():
            message = type(message)._base_manager.lock_if_supported().get(pk=message.pk)
            queryset = reaction_model._base_manager.lock_if_supported().filter(
                message=message,
                handle=handle,
                reaction=reaction,
            )
            exists = queryset.exists()
            should_add = action == "add" or (action == "toggle" and not exists)
            if should_add and not exists:
                reaction_model._base_manager.create(
                    message_id=message.pk,
                    handle_id=handle.pk,
                    reaction=reaction,
                    created_by_id=user.pk,
                )
            elif action == "remove" or (action == "toggle" and exists):
                queryset.delete()
        return message

    def update_content(self, message: Any, *, body: str, edited_by_id: Any = None) -> Any:
        """Update a user-authored comment body, preserving Odoo's edit guardrails.

        An edit is data, not a shadow row: the replaced text survives as immutable
        content-addressed fragments, so the ``edit_history`` entry records only the
        prior fragment hashes (newest first) alongside who edited and when.
        """

        body = strip_null_bytes(body or "").strip()
        if not body:
            raise ValueError("Message body is required.")
        with transaction.atomic():
            message = (
                type(message)
                ._base_manager.lock_if_supported()
                .get(pk=message.pk)
            )
            edit_error = message.content_edit_error()
            if edit_error is not None:
                raise ValueError(edit_error)
            record = message.threaded_record()
            if record is None or not message.can_change_comment(
                post_access=record.can_post(),
                moderate_access=record.can_moderate(),
                actor_id=actor_user_id(current_actor()),
            ):
                raise PermissionDenied("Editing requires author or moderator access to the record.")
            with system_context(reason="messaging.comment.edit"):
                part_model = apps.get_model("messaging", "Part")
                fragment_model = apps.get_model("messaging", "Fragment")
                fragment = fragment_model.objects.upsert(
                    text=body, kind=fragment_model.FragmentKind.PARAGRAPH, created_by_id=edited_by_id
                )
                text_parts = list(
                    part_model._base_manager.lock_if_supported()
                    .filter(message=message, role=part_model.PartRole.BODY, fragment__isnull=False)
                    .select_related("fragment")
                    .order_by("position", "pk")
                )
                prior_hashes = [
                    prior_fragment.hash for part in text_parts if (prior_fragment := part.fragment) is not None
                ]
                if text_parts:
                    body_part = text_parts[0]
                    body_part.fragment = fragment
                    body_part.type = "text/plain"
                    body_part.disposition = part_model.Disposition.INLINE
                    body_part.name = ""
                    body_part.save(update_fields=("fragment", "type", "disposition", "name", "updated_at"))
                    part_model._base_manager.filter(pk__in=[part.pk for part in text_parts[1:]]).delete()
                else:
                    part_model._base_manager.filter(message=message).update(position=models.F("position") + 1)
                    part_model._base_manager.create(
                        message_id=message.pk,
                        position=0,
                        type="text/plain",
                        disposition=part_model.Disposition.INLINE,
                        role=part_model.PartRole.BODY,
                        fragment_id=fragment.pk if fragment is not None else None,
                        created_by_id=edited_by_id,
                    )
                message.edit_history = [
                    _edit_history_entry(
                        edited_by_id=edited_by_id,
                        prev_fragment_hashes=prior_hashes,
                        previous_original_author_id=message.original_author_id,
                    ),
                    *(message.edit_history or []),
                ]
                message.preview = _preview(ParsedPart(text=body))
                message.status = self.model.MessageStatus.EDITED
                if message.original_author_id is not None:
                    message._record_original_author(None)
                message.save(update_fields=("preview", "status", "edit_history", "updated_at"))
                return message

    def unlink_from_thread(self, message: Any, *, thread: Any) -> Any:
        """Delete ``message`` from ``thread`` and repair thread denormalisations."""

        with transaction.atomic():
            message = (
                type(message)
                ._base_manager.lock_if_supported()
                .get(pk=message.pk)
            )
            if not thread.member_threads().filter(pk=message.thread_id).exists():
                raise ValueError("Message does not belong to this thread.")
            delete_error = message.delete_error()
            if delete_error is not None:
                raise ValueError(delete_error)
            record = message.threaded_record()
            if record is None or not message.can_change_comment(
                post_access=record.can_post(),
                moderate_access=record.can_moderate(),
                actor_id=actor_user_id(current_actor()),
            ):
                raise PermissionDenied("Deleting requires author or moderator access to the record.")
            with system_context(reason="messaging.comment.delete"):
                thread_model = type(thread)
                physical_thread = thread_model._base_manager.lock_if_supported().get(pk=message.thread_id)
                message.delete()
                self._recount_thread(physical_thread)
        return thread

    def trash_in_thread(self, message: Any, *, thread: Any, reason: str = "") -> Any:
        """Trash a comment of ``thread`` as its record's moderator and recount the thread.

        The moderator, not the elevated write, is stamped as the acting user.
        """

        return self._moderate_in_thread(message, thread=thread, trash=True, reason=reason)

    def restore_in_thread(self, message: Any, *, thread: Any) -> Any:
        """Restore a trashed comment of ``thread`` as its record's moderator and recount."""

        return self._moderate_in_thread(message, thread=thread, trash=False)

    def _moderate_in_thread(self, message: Any, *, thread: Any, trash: bool, reason: str = "") -> Any:
        """Lock, re-authorize and trash or restore one comment, then recount its thread."""

        with transaction.atomic():
            message = (
                type(message)
                ._base_manager.select_for_update()
                .get(pk=message.pk)
            )
            if not thread.member_threads().filter(pk=message.thread_id).exists():
                raise ValueError("Message does not belong to this record thread.")
            if trash and (error := message.trash_error()):
                raise ValidationError(error, code="retained")
            record = message.threaded_record()
            if record is None or not record.can_moderate():
                raise PermissionDenied("Removing or restoring comments requires moderator access to the record.")
            with system_context(reason="messaging.comment.trash" if trash else "messaging.comment.restore"):
                if trash:
                    message.trash(reason=reason)
                else:
                    message.restore()
        return message

    def _recount_thread(self, thread: Any) -> None:
        """Recompute a thread's denormalised counters from its surviving messages.

        Loss, restoration, re-threading and accepted settlement use this owner.
        All retained rows count; insert paths use an F() increment instead.
        Call within a transaction; this owner locks the
        thread before reading the aggregate, including for explicit threads.
        """

        type(thread)._base_manager.select_for_update().values_list("pk", flat=True).get(pk=thread.pk)
        untrashed = self.model.counted_in_thread_q()
        summary = self.model._base_manager.filter(thread=thread).aggregate(
            total=models.Count("pk"),
            count=models.Count("pk", filter=untrashed),
            last_sent_at=models.Max("sent_at", filter=untrashed),
        )
        count = int(summary["count"] or 0)
        if not summary["total"] and not thread.is_record_attached() and not thread.retained():
            # An emptied inbox thread is a husk — every message re-resolved
            # elsewhere. Deleting it keeps the thread list free of zero-message
            # rows; a record chatter thread stays (it exists before its first post),
            # and so does a thread still holding trashed messages.
            thread.delete()
            return
        thread.message_count = count
        thread.last_message_at = summary["last_sent_at"]
        thread.save(update_fields=("message_count", "last_message_at", "updated_at"))

    @staticmethod
    def _thread_advance_values(sent_at: Any) -> dict[str, Any]:
        """Monotonic count/time deltas shared by ingest and streamed chatter."""

        values: dict[str, Any] = {"message_count": models.F("message_count") + 1}
        if sent_at is not None:
            values["last_message_at"] = Greatest(Coalesce(models.F("last_message_at"), sent_at), sent_at)
        return values

    def advance_thread(self, message: Any) -> None:
        """Advance a newly inserted message once, using its retained-row and sent-time policy.

        Producers call this inside the insertion transaction after composing the
        envelope and parts. Settlement/re-threading uses the recount owner instead.
        """

        if message.thread_id is None:
            return
        counted = self.model._base_manager.filter(self.model.counted_in_thread_q(), pk=message.pk)
        apps.get_model("messaging", "Thread")._base_manager.filter(
            pk=message.thread_id,
        ).filter(models.Exists(counted)).update(
            **self._thread_advance_values(message.sent_at), updated_at=timezone.now(),
        )

    def _advance_thread(self, thread: Any, sent_at: Any) -> None:
        """Stream a newly posted record comment through the native thread save hook."""

        values = self._thread_advance_values(sent_at)
        for field, expression in values.items():
            setattr(thread, field, expression)
        with system_context(reason="messaging.thread.bump"):
            thread.save(update_fields=tuple(values))

    def correct_source_thread(
        self, message: MessageT, *, channel: Channel, expected_thread: Thread, thread: Thread,
    ) -> MessageT:
        """Compare and set a source message's thread without rebuilding its content.

        Both saved threads and the non-local envelope must belong to the admitted
        channel. File occurrences are locked before the message, then rebound through
        storage without changing shared originals. Native saves retain changeset/history
        and both thread counters are recomputed in that transaction.
        This source-ingestion command grants no caller authority of its own.
        """
        with transaction.atomic():
            message, files = self._lock_source_message(message)
            return self._correct_source_thread(
                message, channel=channel, expected_thread=expected_thread, thread=thread, locked_files=files,
            )

    def _lock_source_message(self, message: MessageT) -> tuple[MessageT, frozenset[Any]]:
        """Lock existing byte occurrences before their envelope, inside the caller's transaction.

        Storage selects shared content, including existing destination occurrences.
        Recheck the message's file set after waiting; never acquire a new carrier lock
        behind the message lock if a concurrent part writer changed that set.
        """

        parts = apps.get_model("messaging", "Part")._base_manager.filter(message_id=message.pk)
        uses = parts.filter(file_id__isnull=False).order_by().values_list("file_id", flat=True)
        source_files = frozenset(uses)
        locked_files = source_files
        if source_files:
            files = apps.get_model("storage", "File").objects.including_trashed().sudo(
                reason="messaging.message.lock_content",
            )
            locked_files |= frozenset(
                files.with_same_content(files.filter(pk__in=source_files)).values_list("pk", flat=True),
            )
        lock_content_files(using=self.db, file_ids=locked_files)
        message = self.model._base_manager.select_for_update(of=("self",)).select_related("thread").get(pk=message.pk)
        if frozenset(uses.all()) != source_files:
            raise ValueError("Source message files changed while acquiring its lock; retry the source write.")
        return message, locked_files

    def _correct_source_thread(
        self, message: MessageT, *, channel: Channel, expected_thread: Thread, thread: Thread,
        locked_files: frozenset[Any],
    ) -> MessageT:
        """Admit and correct an envelope whose files and message the source writer locked."""

        thread_model = apps.get_model("messaging", "Thread")
        if any(not isinstance(candidate, thread_model) or candidate.pk is None
               for candidate in (expected_thread, thread)):
            raise ValueError("Source thread correction requires saved previous and explicit target threads.")
        with transaction.atomic():
            if message.channel_id != channel.pk or message.thread_id != expected_thread.pk:
                raise ValueError("Source message thread changed after the correction was prepared.")
            if message.is_locally_written:
                raise ValueError("Source correction cannot move a locally authored message.")
            channels = dict(thread_model._base_manager.select_for_update().filter(
                pk__in={expected_thread.pk, thread.pk},
            ).order_by("pk").values_list("pk", "channel_id"))
            if any(channels.get(pk) != channel.pk for pk in (expected_thread.pk, thread.pk)):
                raise ValueError("Source thread correction must stay within its admitted channel.")
            if message.thread_id == thread.pk:
                return message
            # Keep explicitly pinned actors, but discard stale parent/permission inputs.
            expected_thread.refresh_from_db()
            thread.refresh_from_db()
            expected_thread.require_access("share")
            thread.require_access("write")
            self._bind_source_thread(message, thread, locked_files=locked_files)
            reply_to = message.reply_to
            if reply_to is not None and reply_to.thread_id != thread.pk:
                message.reply_to = None
            message.save(update_fields=("reply_to", "updated_at"))
            self._recount_thread(expected_thread)
            self._recount_thread(thread)
            return message

    def _bind_source_thread(self, message: MessageT, thread: Any, *, locked_files: frozenset[Any]) -> None:
        """Move an admitted source envelope and its owned parents in one transaction."""

        if system_write_reason(self.get_queryset()) is None:
            raise PermissionDenied("Source thread binding requires an audited source writer.")
        thread_model = apps.get_model("messaging", "Thread")
        keys = {pk for pk in (message.thread_id, thread.pk if thread is not None else None) if pk is not None}
        if message.thread_id == (thread.pk if thread is not None else None):
            return
        with lock_binding_targets([thread_model(pk=pk) for pk in keys], using=message._state.db) as locked:
            target = (
                next(row for row in locked if row.pk == thread.pk).access_parent()
                if thread
                else message.unthreaded_parent()
            )
            with system_context(reason="messaging.message.correct_source_thread"):
                parent_changed = (message.parent_content_type_id, message.parent_object_id) != (
                    target.content_type.pk, target.object_id,
                )
                message.thread = thread
                message.parent_content_type, message.parent_object_id = target.content_type, target.object_id
                parts = apps.get_model("messaging", "Part")._base_manager.filter(message=message)
                byte_parts = (
                    list(parts.filter(file_id__isnull=False).select_related("file").order_by("file_id", "pk"))
                    if parent_changed
                    else []
                )
                target_parent = message.parent
                if target_parent is None:
                    raise ValidationError({"parent": "The parent must exist."})
                with lock_binding_targets([target_parent], using=message._state.db) as parents:
                    parent = parents[0]
                    if byte_parts:
                        files = apps.get_model("storage", "File").objects.including_trashed()
                        destinations = files.with_same_content(
                            files.filter(pk__in={part.file_id for part in byte_parts}),
                        ).for_parent(parent)
                        if set(destinations.values_list("pk", flat=True)) - locked_files:
                            raise ValueError(
                                "File occurrences changed while acquiring the parent lock; retry the source write.",
                            )
                    message.save(update_fields=("thread", "parent_content_type", "parent_object_id", "updated_at"))
                    if byte_parts:
                        for part in byte_parts:
                            assert part.file is not None  # byte_parts only includes file-backed rows.
                            part.file = part.file.occurrence(parent)
                            part.parent_content_type, part.parent_object_id = target.content_type, target.object_id
                            part.save(update_fields=("file", "parent_content_type", "parent_object_id", "updated_at"))
                        parts = parts.filter(file_id__isnull=True)
                    parts.order_by("pk").update(**target.lookups(parts.model, "parent"))
                for name, relation in (("Reaction", "message"), ("Recipient", "message"),
                                       ("MessageEdge", "src")):
                    child = apps.get_model("messaging", name)
                    values = target.lookups(child, "parent")
                    if name == "Recipient":
                        values["thread"] = thread
                    child._base_manager.filter(**{relation: message}).order_by("pk").update(**values)

    def ingest(
        self,
        parsed_messages: list[ParsedMessage],
        *,
        channel: Any,
        created_by_id: Any = None,
        modality: Any = None,
        visibility: Any = None,
        quote_edges: bool = True,
        explicit_thread: Any = None,
        expected_thread: Any = None,
        historical: bool = False,
        preserve_existing: bool = False,
        after_landing: Callable[[Any], None] | None = None,
    ) -> list[Any]:
        """Upsert each parsed message into a thread with its parts/recipients/edges.

        Returns the landed :class:`~angee.messaging.models.Message` rows (a caller
        wanting the count takes ``len(...)``) so an overlay — a public-feed engagement
        pass — reuses the rows this write already resolved instead of re-querying them
        by external id.

        Idempotent on ``(channel, external_id)``; null bytes stripped; thread
        counters incremented with F() deltas on insertion and recounted on loss. ``in_reply_to`` lands twice,
        each through its owner: thread membership via :meth:`ThreadManager.resolve` and the
        single-parent reply pointer via :meth:`_resolve_reply_parent` onto
        ``Message.reply_to``. ``modality``/``visibility`` land each resolved
        thread under a non-email :class:`~angee.messaging.models.Thread.Modality` /
        :class:`~angee.messaging.models.Thread.Visibility` (a public feed passes
        ``PUBLIC_THREAD``/``PUBLIC``); each defaults to the private email-thread shape.
        The functional :class:`~angee.messaging.models.Message.MessageKind` is decided
        here, from the structural facts, never by the producer: content in a
        ``PUBLIC_THREAD`` is a ``COMMENT``, and so is content in a record-attached
        thread except an email its own threading headers placed there (an answer to
        a mail sent from the record's chatter), which stays an ``EMAIL`` and is
        answered by email; a message whose source names its conversation
        (``ParsedThread`` or ``explicit_thread``) is ``CHAT``, and everything else is
        ``EMAIL``. The kind is decided once, when the message is first stored: a
        re-sync, identical or edited, keeps it. The same act keeps its kind across
        backends. ``quote_edges`` runs the RFC-5322 quotation
        builder — email's shared-fragment graph — and defaults on; a non-email producer
        whose short shared text would otherwise mint spurious ``quote`` edges passes
        ``quote_edges=False``. The externally controlled metadata envelope is rejected
        above 512 KiB of canonical UTF-8 JSON so the lossless column remains
        deterministically bounded.

        ``explicit_thread`` binds source record chatter to an already resolved,
        saved thread, avoiding email subject/reply heuristics. Replaying a channel's
        external ID into a different explicit thread is rejected unless
        ``expected_thread`` names its exact previous source thread. That compare
        and set runs under the message lock, requires both threads to belong to
        this channel, and never moves a locally authored message. ``historical``
        suppresses the live message event and party-suggestion side effects while
        retaining original timestamps, content history and thread counters.
        ``preserve_existing`` refuses to replace an existing envelope with a
        different observation, as an older archive must not overwrite live mail.
        An identical replay still heals late reply parents and thread membership.
        It cannot be combined with explicit source-thread redirection.
        ``after_landing`` writes an addon's overlay and moderation before counters
        and live events; it also runs on unchanged observations without re-emitting.
        """

        created_by_id = created_by_id if created_by_id is not None else channel.owner_id
        thread_model = apps.get_model("messaging", "Thread")
        if preserve_existing and (explicit_thread is not None or expected_thread is not None):
            raise ValueError("Preserving existing messages cannot redirect an explicit source thread.")
        if explicit_thread is not None:
            if not isinstance(explicit_thread, thread_model) or explicit_thread.pk is None:
                raise ValueError("Explicit ingestion requires a saved messaging Thread.")
            if explicit_thread.channel_id not in (None, channel.pk):
                raise ValueError("Explicit thread belongs to a different source channel.")
        if expected_thread is not None and (
            explicit_thread is None or not isinstance(expected_thread, thread_model) or expected_thread.pk is None
        ):
            raise ValueError("Source thread correction requires saved previous and explicit target threads.")
        ingested: list[Any] = []
        unresolved_handles: dict[Any, Any] = {}
        for parsed in parsed_messages:
            if not parsed.external_id:
                continue
            # The sync entrypoint (a stream cycle, a scheduled pull) owns the changeset.
            with transaction.atomic(), (
                system_context(reason="messaging.message.ingest") if is_sudo() else nullcontext()
            ):
                message, handles = self._ingest_one(
                    parsed,
                    channel=channel,
                    created_by_id=created_by_id,
                    thread_model=thread_model,
                    modality=modality,
                    visibility=visibility,
                    explicit_thread=explicit_thread,
                    expected_thread=expected_thread,
                    historical=historical,
                    preserve_existing=preserve_existing,
                    after_landing=after_landing,
                )
                if message.message_type == "email":
                    # Robust: identity evidence never fails a committed envelope or the rest of the batch.
                    transaction.on_commit(partial(observe_email_identity, message), robust=True)
                ingested.append(message)
                for handle in handles:
                    if handle.party_id is None:
                        unresolved_handles[handle.pk] = handle
        # Quotation runs after the whole batch lands, so a message quoting a later
        # one in the same batch still links (an inline pass would miss it). It is the
        # email graph, so a non-email producer skips it via ``quote_edges=False``.
        if quote_edges:
            self.resolve_ingest_edges(ingested)
        # Revisit unresolved envelopes after each committed batch so later directory
        # evidence can resolve an older sender without coupling it to first contact.
        if unresolved_handles and not historical:
            handles = tuple(unresolved_handles.values())

            def suggest_parties() -> None:
                try:
                    parties = apps.get_model("parties", "Party").objects
                except Exception:
                    logger.exception("Could not initialize messaging party suggestions")
                    return
                for handle in handles:
                    try:
                        with (
                            changeset(fresh=True, activity="system", change_reason="messaging.ingest.suggest_party"),
                            system_context(reason="messaging.ingest.suggest_party"),
                        ):
                            parties.suggest_for(handle)
                    except Exception:
                        logger.exception(
                            "Could not suggest a party for messaging handle %s",
                            handle.pk,
                        )

            transaction.on_commit(suggest_parties)
        return ingested

    def resolve_ingest_edges(self, messages: Sequence[Any]) -> None:
        """Resolve quotation edges after every successful message in a page has landed."""

        edges = apps.get_model("messaging", "MessageEdge").objects
        with system_context(reason="messaging.message.ingest") if is_sudo() else nullcontext():
            for message in messages:
                edges.create_for_message(message)

    def _ingest_one(
        self,
        parsed: ParsedMessage,
        *,
        channel: Any,
        created_by_id: Any,
        thread_model: Any,
        modality: Any = None,
        visibility: Any = None,
        explicit_thread: Any = None,
        expected_thread: Any = None,
        historical: bool = False,
        preserve_existing: bool = False,
        after_landing: Callable[[Any], None] | None = None,
    ) -> Any:
        handle_model = apps.get_model("parties", "Handle")
        part_model = apps.get_model("messaging", "Part")
        envelope_metadata = self.model.ingest_metadata(_bounded_message_metadata(parsed.metadata))
        # Resolve identity before provider facts can create a thread or sender:
        # an outbound echo belongs to the locally authored envelope.
        prior = (
            _external_id_annotated(self.model._base_manager)
            .filter(_external_id_q(parsed.external_id), channel=channel)
            .select_related("thread")
            .first()
        )
        received_at = parsed.received_at if parsed.received_at is not None else prior.received_at if prior else None
        content_hash = parsed.sync_hash(channel_id=channel.pk, metadata=envelope_metadata, received_at=received_at)
        unchanged = (
            prior is not None and prior.thread_id is not None
            and (explicit_thread is not None or prior.thread.channel_id == channel.pk)
            and (explicit_thread is None or prior.thread_id == explicit_thread.pk)
            and (prior.metadata or {}).get(_SYNC_HASH_KEY) == content_hash
        )
        if unchanged and not prior.is_locally_written and explicit_thread is None and parsed.thread is None:
            referenced = thread_model.objects.referenced_thread(
                platform=parsed.platform, channel=channel, in_reply_to=parsed.in_reply_to, references=parsed.references,
            )
            unchanged = referenced is None or referenced.pk == prior.thread_id
        if (
            expected_thread is None
            and unchanged
            and (
                prior.is_locally_written
                or not parsed.in_reply_to
                or prior.reply_to_id is not None
                or self._resolve_reply_parent(parsed, channel=channel, explicit_thread=explicit_thread) is None
            )
        ):
            if after_landing is not None:
                after_landing(prior)
            return prior, ()
        # Lock carriers before Message, and Message before any thread resolution.
        locked_files: frozenset[Any] = frozenset()
        if prior is not None:
            prior, locked_files = self._lock_source_message(prior)
        source_thread_changed = (
            expected_thread is not None and prior is not None and prior.thread_id != explicit_thread.pk
        )
        if expected_thread is not None:
            if prior is None:
                raise ValueError("Source message thread changed after the correction was prepared.")
        created = prior is None
        if created:
            try:
                # Reserve the provider identity before resolving/locking Thread.
                # The transaction exposes only the completed envelope, and the
                # reservation must not publish an incomplete change event.
                with transaction.atomic(), mute_changes():
                    message = self.create(
                        external_id=parsed.external_id, channel=channel, created_by_id=created_by_id,
                        platform=parsed.platform, direction=parsed.direction,
                    )
            except IntegrityError:
                prior = _external_id_annotated(self.model._base_manager).filter(
                    _external_id_q(parsed.external_id), channel=channel,
                ).first()
                if prior is None:
                    raise
                prior, locked_files = self._lock_source_message(prior)
                created = False
        # Both a prior row and a raced reservation are locked here. Preserve a
        # different observation before it can resolve threads, handles or parts.
        if preserve_existing and prior is not None and (prior.metadata or {}).get(_SYNC_HASH_KEY) != content_hash:
            if after_landing is not None:
                after_landing(prior)
            return prior, ()
        if expected_thread is not None:
            prior = self._correct_source_thread(
                prior, channel=channel, expected_thread=expected_thread, thread=explicit_thread,
                locked_files=locked_files,
            )
        authored_message = prior if prior is not None and prior.is_locally_written else None
        if authored_message is not None:
            thread = authored_message.thread
        elif explicit_thread is not None:
            thread = explicit_thread
        else:
            thread = thread_model.objects.resolve(
                platform=parsed.platform,
                channel=channel,
                subject=parsed.subject,
                in_reply_to=parsed.in_reply_to,
                references=parsed.references,
                message_external_id=parsed.external_id,
                created_by_id=created_by_id,
                modality=modality,
                visibility=visibility,
                thread=parsed.thread,
            )
        sender = None
        if parsed.sender is not None and authored_message is None:
            sender = handle_model.objects.upsert(
                platform=parsed.sender.platform,
                value=parsed.sender.value,
                created_by_id=created_by_id,
                display_name=parsed.sender.display_name,
                external_id=parsed.sender.external_id,
                metadata=parsed.sender.metadata,
            )
        if (
            prior is not None
            and (expected_thread is not None or prior.thread_id == (thread.pk if thread is not None else None))
            and (prior.metadata or {}).get(_SYNC_HASH_KEY) == content_hash
        ):
            # Idempotent re-sync into the same thread with identical content: nothing
            # to rebuild — skipping the part rebuild avoids churning Part primary keys,
            # re-upserting Fragments, and minting a spurious edit-history entry. One
            # precise exception: a reply that landed before its reply_to keeps NULL, so
            # the re-sync backfills the pointer once its reply_to exists (this is how a
            # resumed backup import heals reply order across batches).
            message = authored_message or self.model._base_manager.select_related("thread").get(pk=prior.pk)
            if authored_message is None and parsed.in_reply_to and prior.reply_to_id is None:
                reply_to = self._resolve_reply_parent(parsed, channel=channel, explicit_thread=explicit_thread)
                if reply_to is not None:
                    message = self.model._base_manager.select_for_update().get(pk=prior.pk)
                    message.reply_to = message.reply_to or reply_to
                    message.save(update_fields=("reply_to", "updated_at"))
            if after_landing is not None:
                after_landing(message)
            if source_thread_changed and not historical and not message.is_trashed:
                message_ingested.send(sender=self.model, instance=message)
            return message, ()
        metadata = {**envelope_metadata, _SYNC_HASH_KEY: content_hash}
        reply_to = self._resolve_reply_parent(parsed, channel=channel, explicit_thread=explicit_thread)
        # An email whose own threading headers placed it: an answer to a mail sent
        # from a record's chatter is still an email, which is answered by email.
        threaded_email = (
            parsed.platform == handle_model.Platform.EMAIL and parsed.thread is None and explicit_thread is None
        )
        defaults = {
            "thread_id": prior.thread_id if expected_thread is not None else thread.pk if thread is not None else None,
            "channel_id": channel.pk if channel is not None else None,
            "sender_id": sender.pk if sender is not None else None,
            "reply_to_id": reply_to.pk if reply_to is not None else None,
            "platform": parsed.platform,
            "direction": parsed.direction,
            "status": self.model.MessageStatus.SYNCED,
            # Public posts and record chatter are COMMENTs, except an email its own threading
            # headers placed on a record's chatter; the kind is decided here once (a re-sync keeps it).
            "message_type": (
                self.model.MessageKind.COMMENT
                if thread is not None
                and (
                    thread.modality == thread_model.Modality.PUBLIC_THREAD
                    or (thread.is_record_attached() and not threaded_email)
                )
                else self.model.MessageKind.CHAT
                if parsed.thread is not None or explicit_thread is not None
                else self.model.MessageKind.EMAIL
            ),
            "preview": strip_null_bytes(_preview(parsed.body))[: self.model.preview.field.max_length],
            "sent_at": parsed.sent_at,
            "received_at": received_at,
            "metadata": metadata,
        }
        if created:
            channel.require_access("write")
            if thread is not None:
                thread.require_access("write")
            self._bind_source_thread(message, thread, locked_files=locked_files)
            for field, value in defaults.items():
                setattr(message, field, value)
            message.sudo(reason="messaging.message.rethread").save()
            message.unsudo()
        prior_hashes: list[str] = []
        retain_authored_parts = False
        if not created:
            message = authored_message or self.model._base_manager.select_for_update().get(pk=prior.pk)
            defaults["metadata"] = _bounded_message_metadata(
                self.model.ingest_metadata(metadata, previous=message.metadata),
            )
            # A stored message keeps the kind it was ingested with: a re-sync never reclassifies it.
            defaults["message_type"] = message.message_type
            if message.is_locally_written:
                # Provider echoes cannot change locally authored envelope identity.
                defaults["direction"] = message.direction
                defaults["sender_id"] = message.sender_id
                defaults["status"] = message.status
                for field in ("thread_id", "reply_to_id", "platform", "preview", "sent_at"):
                    defaults[field] = getattr(message, field)
                thread = message.thread
                retain_authored_parts = True
            if explicit_thread is not None and message.thread_id != explicit_thread.pk and expected_thread is None:
                raise ValueError("Source message already belongs to a different explicit thread.")
            prior_hashes = self._content_fragment_hashes(part_model, message)
            if defaults["thread_id"] != message.thread_id:
                if message.thread_id is not None:
                    source_thread = message.thread
                    if source_thread is None:
                        raise PermissionDenied("Moving a message requires access to its source thread.")
                    source_thread.require_access("share")
                else:
                    channel.require_access("write")
                if thread is not None:
                    thread.require_access("write")
                self._bind_source_thread(message, thread, locked_files=locked_files)
            for field, value in defaults.items():
                setattr(message, field, value)
            if defaults["thread_id"] != prior.thread_id:
                message.sudo(reason="messaging.message.rethread").save()
                message.unsudo()
            else:
                message.save()
        if not retain_authored_parts:
            message.parts.all().delete()
            position = self._write_envelope_parts(
                message, subject=parsed.subject, headers=parsed.headers, created_by_id=created_by_id
            )
            if parsed.body is not None:
                self._build_parts(
                    message, parsed.body, parent_part=None, position=position, created_by_id=created_by_id
                )
            if not created:
                new_hashes = self._content_fragment_hashes(part_model, message)
                if new_hashes != prior_hashes:
                    # A provider edit: the row survives, the parts relinked — record what
                    # was replaced by hash (the old text lives on as shared fragments).
                    message.edit_history = [
                        _edit_history_entry(edited_by_id=None, prev_fragment_hashes=prior_hashes),
                        *(message.edit_history or []),
                    ]
                    message.save(update_fields=("edit_history", "updated_at"))
        handles: list[Any] = []
        if not retain_authored_parts:
            # A re-sync rewrites the envelope's rows; the handles go back to the caller, the sender first.
            apps.get_model("messaging", "Recipient").objects.filter(message=message).delete()
            recipients = [
                (
                    handle_model.objects.upsert(
                        platform=recipient.handle.platform,
                        value=recipient.handle.value,
                        created_by_id=created_by_id,
                        display_name=recipient.handle.display_name,
                        external_id=recipient.handle.external_id,
                        metadata=recipient.handle.metadata,
                    ),
                    recipient.role,
                )
                for recipient in parsed.recipients
            ]
            self._write_recipients(
                message, ((handle, role, "", None) for handle, role in recipients), created_by_id=created_by_id,
            )
            handles = [*([] if sender is None else [sender]), *(handle for handle, _role in recipients)]
        if source_thread_changed:
            # Correction preceded the content edit; include its final sent time in the counter projection.
            self._recount_thread(thread)
        # Reconcile the denormalised thread counters. The winning thread gains the
        # message whenever it is a fresh row or a re-sync re-resolved an existing message
        # onto a *different* thread (e.g. a References reply_to that only just landed). The
        # losing thread is recounted from its survivors — but only when there was one:
        # the prior thread may be NULL (a standalone provider event), in which case
        # the winner still gains the message and there is no
        # loser to recount. Gating the winner's bump on ``created`` alone dropped exactly
        # that NULL-prior re-parent; an idempotent re-sync into the same thread is a no-op.
        thread_changed = expected_thread is None and prior is not None and prior.thread_id != message.thread_id
        if thread_changed and prior.thread_id is not None:
            losing_thread = thread_model._base_manager.select_for_update().get(pk=prior.thread_id)
            self._recount_thread(losing_thread)
        if after_landing is not None:
            after_landing(message)
        if (created or thread_changed) and not message.is_trashed and thread is not None:
            self.advance_thread(message)
        if (created or thread_changed or source_thread_changed) and not historical and not message.is_trashed:
            message_ingested.send(sender=self.model, instance=message)
        return message, handles

    def _resolve_reply_parent(self, parsed: ParsedMessage, *, channel: Any, explicit_thread: Any = None) -> Any:
        """Resolve ``in_reply_to`` onto the parent ``Message`` row, or ``None``.

        The single-parent reply pointer names the ingesting channel's physical
        parent, riding the non-unique ``MD5(external_id)`` index. Display identity
        never selects a different account's reply transport.
        A reply that lands before its parent keeps ``NULL``; the no-op re-sync path
        backfills the pointer once the parent exists, so a re-run of the same
        import heals ordering gaps without rebuilding unchanged rows.
        """

        reply_to = parsed.in_reply_to
        if not reply_to or reply_to == parsed.external_id:
            return None
        queryset = _external_id_annotated(self.model._base_manager).filter(
            _external_id_q(reply_to),
            platform=parsed.platform, channel=channel,
        )
        if explicit_thread is not None:
            queryset = queryset.filter(channel=channel, thread=explicit_thread)
        return queryset.order_by("pk").first()

    @staticmethod
    def _content_fragment_hashes(part_model: Any, message: Any) -> list[str]:
        """Return the message's content fragment hashes, envelope roles excluded.

        The edit-history decision keys on these: a changed retained-header list or
        title is envelope churn, not a provider edit of what was said.
        """

        return list(
            part_model._base_manager.filter(message=message, fragment__isnull=False)
            .exclude(role__in=(part_model.PartRole.TITLE, part_model.PartRole.HEADER))
            .order_by("position", "pk")
            .values_list("fragment__hash", flat=True)
        )

    def _write_envelope_parts(
        self, message: Any, *, subject: str, headers: Sequence[tuple[str, str]] = (), created_by_id: Any
    ) -> int:
        """Write the sparse ``TITLE``/``HEADER`` parts; return the next top-level position.

        Only messages that *have* a subject or retained headers pay for rows — an
        instant message writes nothing here. The values are content-addressed like
        any body text, so a subject repeated across a thread or a ``List-Id`` shared
        by ten thousand messages is one fragment row.
        """

        part_model = apps.get_model("messaging", "Part")
        fragment_model = apps.get_model("messaging", "Fragment")
        position = 0
        subject = strip_null_bytes(subject or "").strip()
        if subject:
            fragment = fragment_model.objects.upsert(text=subject, created_by_id=created_by_id)
            part_model.objects.create(
                message_id=message.pk,
                position=position,
                type="text/plain",
                role=part_model.PartRole.TITLE,
                fragment_id=fragment.pk if fragment is not None else None,
                created_by_id=created_by_id,
            )
            position += 1
        for name, value in headers:
            name = strip_null_bytes(name or "").strip().lower()
            value = strip_null_bytes(value or "").strip()
            if not name or not value:
                continue
            fragment = fragment_model.objects.upsert(
                text=value, kind=fragment_model.FragmentKind.HEADER, created_by_id=created_by_id
            )
            part_model.objects.create(
                message_id=message.pk,
                position=position,
                type="text/plain",
                role=part_model.PartRole.HEADER,
                name=name,
                fragment_id=fragment.pk if fragment is not None else None,
                created_by_id=created_by_id,
            )
            position += 1
        return position

    def _build_parts(
        self,
        message: Any,
        parsed: ParsedPart,
        *,
        parent_part: Any,
        position: int,
        created_by_id: Any,
        nameless: list[int] | None = None,
    ) -> None:
        part_model = apps.get_model("messaging", "Part")
        fragment_model = apps.get_model("messaging", "Fragment")
        if nameless is None:
            # Per-message running count of byte parts that arrived without a name, so a
            # message with several unnamed attachments derives distinct ``-{index}``
            # names. One counter threads through the whole recursive body tree.
            nameless = [0]
        file_ref = None
        fragment = None
        part_name = parsed.name
        if parsed.content is not None:
            if not part_name:
                # The source gave this attachment no name: derive one from the owning
                # message's kind/external-id and this part's mime/Content-ID, so every
                # backend shares one rule and the stored File gets a meaningful name.
                part_name = derived_part_name(
                    mime=parsed.type,
                    cid=parsed.cid,
                    external_id=message.external_id,
                    is_email=message.message_type == self.model.MessageKind.EMAIL,
                    index=nameless[0],
                )
                nameless[0] += 1
            file_ref = self._ingest_file(parsed, filename=part_name, parent=message.parent)
        elif parsed.text and not parsed.children:
            part_role = part_model.PartRole
            fragment_kind = fragment_model.FragmentKind
            fragment = fragment_model.objects.upsert(
                text=parsed.text,
                kind=(
                    fragment_kind.SIGNATURE
                    if parsed.role == part_role.SIGNATURE
                    else fragment_kind.QUOTE
                    if parsed.role == part_role.QUOTED
                    else fragment_kind.PARAGRAPH
                ),
                created_by_id=created_by_id,
            )
        part = part_model.objects.create(
            message_id=message.pk,
            parent_part_id=parent_part.pk if parent_part is not None else None,
            position=position,
            type=parsed.type,
            disposition=parsed.disposition,
            role=parsed.role,
            cid=parsed.cid,
            name=part_name,
            fragment_id=fragment.pk if fragment is not None else None,
            file_id=file_ref.pk if file_ref is not None else None,
            created_by_id=created_by_id,
        )
        for index, child in enumerate(parsed.children):
            self._build_parts(
                message,
                child,
                parent_part=part,
                position=index,
                created_by_id=created_by_id,
                nameless=nameless,
            )

    def _ingest_file(self, parsed: ParsedPart, *, filename: str, parent: Any) -> Any:
        """Persist attachment bytes through the storage File owner; returns the File or None.

        Delegates to ``File.objects.ingest_bytes`` — the storage owner's
        server-side byte intake (draft → write → finalize) — so the attachment
        lands content-addressed and ``Part.file`` resolves. Message files are
        ownerless rows placed directly in the message's canonical parent and
        deduplicated there, so a user's personal file holding the same bytes
        elsewhere on the drive never meets this intake; other parents share only
        the verified blob. ``created_by`` remains actor attribution.
        ``filename`` is the resolved part name (the caller derives one when the
        source gave none); on a content-addressed dedup hit the existing File keeps
        its first name, so the reliable per-message name lives on ``Part.name``.
        """

        if parsed.content is None:
            return None
        file_model = apps.get_model("storage", "File")
        if parent is None:
            raise ValidationError("Message attachments require an initialized message parent.")
        file, _created = file_model.objects.ingest_bytes(
            parsed.content,
            filename=filename or fallback_attachment_name(parsed.type),
            owner_id=None,
            record=parent,
        )
        return file

    def _write_recipients(
        self, message: Any, rows: Iterable[tuple[Any, str, str, Any]], *, created_by_id: Any,
    ) -> None:
        """Create ``message``'s recipient rows from ``(handle or handle id, role, address, addressed handle)``, once per
        mailbox of a handle in a role.

        The write path owns envelope dedup (the unique constraint is the
        backstop on the exact text): any producer may repeat an address within
        one role, and two spellings of one address in one role are one row, by
        the handle owner's key (``Handle.spelling_key_of``). That row records the
        first spelling a caller handed for it, wherever it came in the order: a
        handed address wins over the same handle inherited without one (a reply's
        parent's recipient), since the caller gave it. Two different addresses
        on one handle in one role, which only system mail records (each the
        address of a handle merged into it), are two rows, each mailed at its
        own. Each row takes its thread from ``message`` (``Recipient.save``);
        ``address`` is empty for a row whose recipient no caller handed as an
        address. The addressed handle, the handle owning the address before a
        merge redirect, goes to the row's check (``Recipient.addressed_handle``)
        and is not stored.
        """

        recipient_model = apps.get_model("messaging", "Recipient")
        handle_model = apps.get_model("parties", "Handle")
        written: dict[tuple[Any, str], dict[str, tuple[Any, str, Any]]] = {}
        for handle, role, address, owner in rows:
            mailboxes = written.setdefault((getattr(handle, "pk", handle), str(role)), {})
            spelling = handle_model.spelling_key_of(handle_model.Platform.EMAIL, address) if address else ""
            mailboxes.setdefault(spelling, (handle, address, owner))
        for (_handle_id, role), mailboxes in written.items():
            if len(mailboxes) > 1:
                mailboxes.pop("", None)
            for handle, address, owner in mailboxes.values():
                row = recipient_model(
                    message=message, role=role, address=address, created_by_id=created_by_id,
                    **({"handle": handle} if isinstance(handle, models.Model) else {"handle_id": handle}),
                )
                row.addressed_handle = owner
                row.save(force_insert=True)


class _PartContentWrites[RowT: Part](models.QuerySet[RowT]):
    """Serialize Part collection mutations with native Message authorship."""

    BODY_FIELDS = frozenset({"message", "parent_part", "position", "role", "type", "fragment"})

    def update(self, **kwargs: Any) -> int:
        if self.query.is_sliced or self.query.combinator or PART_CONTENT_FIELDS.isdisjoint(kwargs):
            return super().update(**kwargs)

        def related_key(name: str) -> Any:
            value = kwargs.get(name, kwargs.get(f"{name}_id"))
            if isinstance(value, models.Model):
                value = value.pk
            return value if hasattr(value, "resolve_expression") else models.Value(
                value, output_field=self.model._meta.pk,
            )

        columns = ("pk", "message_id", "parent_part_id", "file_id")
        requested = {
            f"proof_{name}": related_key(name)
            for name in ("message", "parent_part", "file")
            if name in kwargs or f"{name}_id" in kwargs
        }
        projection = self.order_by("pk").values(*columns)
        locks = row_lock_queryset(self.model).using(self.db).order_by("pk")

        with transaction.atomic(using=self.db):
            # Volatile assignments belong to the initial selection. Retry only the stored owners.
            proposals = {row["pk"]: row for row in projection.annotate(**requested)}
            selected = {pk: {name: row[name] for name in columns} for pk, row in proposals.items()}

            def proposed_id(row: dict[str, Any], name: str) -> Any:
                return proposals[row["pk"]].get(f"proof_{name}", row[f"{name}_id"])

            while selected:
                with transaction.atomic(using=self.db):
                    parent_part_ids = {
                        key
                        for row in selected.values()
                        for key in (row["parent_part_id"], proposed_id(row, "parent_part"))
                        if key is not None
                    }
                    parents = part_parent_messages(using=self.db, parent_part_ids=parent_part_ids)
                    if "proof_file" in requested:
                        lock_content_files(
                            using=self.db,
                            file_ids=(
                                proposals[pk]["proof_file"] for pk, row in selected.items()
                                if proposals[pk]["proof_file"] != row["file_id"]
                            ),
                        )
                    message_ids = set(parents.values())
                    message_ids.update(
                        key for row in selected.values() for key in (row["message_id"], proposed_id(row, "message"))
                    )
                    proved = lock_content_messages(using=self.db, message_ids=message_ids)
                    for batch in by_key(locks, sorted(selected.keys() | parent_part_ids)):
                        list(batch.values_list("pk", flat=True))
                    current = {
                        row["pk"]: row for batch in by_key(projection, list(selected)) for row in batch
                    }
                    if (
                        current != selected
                        or part_parent_messages(using=self.db, parent_part_ids=parent_part_ids) != parents
                    ):
                        # Release stale locks before retrying with the refreshed owner set.
                        transaction.set_rollback(True, using=self.db)
                        selected = current
                        continue
                    clear_locked_author_proof(using=self.db, proved=proved)
                    return self._update_locked_content(selected, kwargs, proposals)
        return 0

    def _update_locked_content(
        self, selected: dict[Any, dict[str, Any]], fields: dict[str, Any], proposals: dict[Any, dict[str, Any]],
    ) -> int:
        """Apply verified relation values and publish the affected message bodies once."""

        relations = {}
        for name in ("message", "parent_part", "file"):
            for argument in (name, f"{name}_id"):
                if hasattr(fields.get(argument), "resolve_expression"):
                    relation = self.model._meta.get_field(name)
                    if not isinstance(relation, models.ForeignKey):
                        raise TypeError(f"{self.model._meta.label}.{name} must be a foreign key.")
                    relations[argument] = (f"proof_{name}", relation.target_field)
        publish = self.BODY_FIELDS.intersection(name.removesuffix("_id") for name in fields)
        stored = self.model._base_manager.using(self.db)
        messages: set[int] = set()
        count = 0
        for ids in batched(selected, query_batch_size(self, width=1 + 2 * len(relations))):
            updates = dict(fields)
            for argument, (column, target) in relations.items():
                updates[argument] = models.Case(*(
                    models.When(pk=pk, then=models.Value(proposals[pk][column], output_field=target))
                    for pk in ids
                ), output_field=target)
            rows = self.filter(pk__in=ids)
            changed = super(_PartContentWrites, rows).update(**updates)
            count += changed
            if changed and publish:
                messages.update(selected[pk]["message_id"] for pk in ids)
                messages.update(stored.filter(pk__in=ids).values_list("message_id", flat=True))
        if messages:
            message_model = self.model.message.field.related_model
            assert message_model is not None
            owners = message_model._base_manager.using(self.db).order_by("pk")
            for batch in by_key(owners, sorted(messages)):
                for message in batch:
                    publish_change(message, action="update", update_fields=("parts",), broadcast=False)
        return count

    def delete(self) -> tuple[int, dict[str, int]]:
        with transaction.atomic(using=self.db):
            selected = list(self.order_by().values_list("pk", "message_id"))
            invalidate_author_proof(using=self.db, message_ids=(message_id for _, message_id in selected))
            return super(_PartContentWrites, self.filter(pk__in=[key for key, _ in selected])).delete()

    def bulk_create(
        self,
        objs: Iterable[RowT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[RowT]:
        update_fields = tuple(update_fields) if update_fields is not None else None
        if update_conflicts and not PART_CONTENT_FIELDS.isdisjoint(update_fields or ()):
            raise ValidationError("Replace message parts through their owning message.")
        parts = list(objs)
        with transaction.atomic(using=self.db):
            lock_content_files(using=self.db, file_ids=(part.file_id for part in parts))
            invalidate_author_proof(
                using=self.db,
                message_ids=(part.message_id for part in parts),
                parent_part_ids=(part.parent_part_id for part in parts),
            )
            return super().bulk_create(
                parts,
                batch_size,
                ignore_conflicts,
                update_conflicts,
                update_fields,
                tuple(unique_fields) if unique_fields is not None else None,
            )


class PartUnscopedQuerySet[PartT: Part](
    _PartContentWrites[PartT],
    ThreadBindingWrites[PartT],
    AngeeUnscopedQuerySet[PartT],
):
    """Django's unscoped Part collection uses the same mutation owner."""


PartUnscopedManager = AngeeUnscopedManager.from_queryset(PartUnscopedQuerySet)


class PartQuerySet[PartT: Part](_PartContentWrites[PartT], ThreadBindingWrites[PartT], AngeeQuerySet[PartT]):
    """Chainable read scopes for message body parts."""

    def fragment_use_counts(self, fragment_ids: Collection[Any]) -> dict[Any, tuple[int, int]]:
        """Count each fragment's parts and messages through this actor's readable messages, in one read.

        The readable-message scope is one permission-scoped subquery whose cost does not
        shrink with the filter, so a page counts all its fragments in one grouped read.
        """

        if not fragment_ids:
            return {}
        messages = relation_read_queryset(apps.get_model("messaging", "Message"), self).using(self.db)
        rows = (
            self.filter(fragment_id__in=fragment_ids, message_id__in=messages.order_by().values("pk"))
            .order_by()
            .values("fragment_id")
            .annotate(_parts=models.Count("pk"), _messages=models.Count("message_id", distinct=True))
        )
        return {row["fragment_id"]: (row["_parts"], row["_messages"]) for row in rows}

    def signings(self) -> Iterator[Signing]:
        """Yield each pairing of a signature fragment with a sender who signed it, once.

        The distinct rows stream and carry fragment ids; each fragment's text loads
        once, in batches, rather than riding every row of the DISTINCT. A fragment
        deleted between the two reads took its signature with it and is skipped.
        """

        rows = (
            self.filter(role=self.model.PartRole.SIGNATURE, fragment__isnull=False, message__sender__isnull=False)
            # A merged handle signs as its survivor, as if the merge had moved its messages.
            .annotate(
                _sender=MergeableQuerySet.survivor_id("message__sender__"),
                _party=MergeableQuerySet.survivor_field("message__sender__", "party_id"),
            )
            .order_by("fragment__hash", "_sender")
            .values_list("fragment_id", "fragment__hash", "_sender", "_party", "message__created_by_id")
            .distinct()
        )
        fragment_model = self.model.fragment.field.related_model
        assert fragment_model is not None
        fragments = fragment_model._base_manager
        for batch in batched(rows.iterator(chunk_size=_SIGNING_TEXT_BATCH), _SIGNING_TEXT_BATCH):
            texts = dict(fragments.filter(pk__in={row[0] for row in batch}).values_list("pk", "text"))
            for fragment_id, fragment_hash, sender_id, party_id, owner_id in batch:
                if fragment_id in texts:
                    yield Signing(fragment_hash, texts[fragment_id] or "", sender_id, party_id, owner_id)

    def attachments(self) -> Self:
        """Return parts carrying a stored file readable by this queryset's actor."""

        if self.query.is_empty():
            return self
        files = scoped_relation_read(apps.get_model("storage", "File"), self)
        return self.filter(file_id__in=files.order_by().values("pk"))

    def attached_files(self) -> Self:
        """Return file-bearing attachment Part uses within this queryset's scope.

        Use ``message.parts.attached_files()`` under the usual actor context, or
        ``message.parts.with_actor(actor).attached_files()``. Compose stored-file,
        disposition, role, MIME and byte-size predicates with the existing
        message-bounded, cycle-safe ancestor navigation. Explicit attachment
        disposition is preserved even with a Content-ID. Exclude inline decoration
        (other Content-ID references, inline files without a filename or of a non-document
        type), signature and delivery-report branches, and zero-byte files; an inline
        PDF or XML with a filename is a document and stays selected. Open one
        parsed ``message/rfc822`` level regardless of multipart depth; skip raw
        message wrappers and deeper forwarded content without parsing file bytes.

        Selection stays lazy, preserving actor, filters and ordering.
        Each Part use is retained even when several uses share a File.

        The skip reason is a correlated subquery evaluated per candidate part.
        As a membership subquery (``parts__in=...values("pk")``), bound the
        selection by value on an indexed Part column (``file_id``, ``message_id``
        or ``pk``); inside ``Exists``, correlate it with ``OuterRef`` on one of
        them. Otherwise PostgreSQL may classify every stored part before a join
        narrows them.
        """

        return (
            self.through_parent()
            .attachments()
            .alias(
                _attachment_skip=self._attached_file_reason(),
            )
            .filter(_attachment_skip="")
        )

    def attached_file_skip_counts(self) -> dict[str, int]:
        """Count each skipped file use by the same first matching reason as selection."""

        rows = (
            self.through_parent()
            .attachments()
            .annotate(_attachment_skip=self._attached_file_reason())
            .exclude(
                _attachment_skip="",
            )
            .order_by()
            .values("_attachment_skip")
            .annotate(count=models.Count("pk"))
            .filter(count__gt=0)
        )
        return {row["_attachment_skip"]: row["count"] for row in rows}

    def _attached_file_reason(self) -> AttachedFileSkipReason:
        actor, bypass = self.effective_actor(strict=True)
        # The classifier already correlates each row to its own message; pre-filtering by the parent set
        # only made the planner materialise that set inside every correlated use.
        tree = self.model.objects.all()
        readable = (tree.system_context(reason="messaging attached-file lineage for an elevated queryset")
                    if bypass else tree.with_actor(actor)).scoped_for_aggregate()
        return AttachedFileSkipReason(readable)


_PartManagerBase = AngeeManager.from_queryset(PartQuerySet)


class _PlainMessageBody(models.Func):
    """Depth-first reading order, including orphan components and cycles."""

    output_field = models.TextField()
    arity = 1

    def __init__(self, message_id: models.Expression, parts_table: str, fragments_table: str) -> None:
        super().__init__(message_id)
        self.parts_table = parts_table
        self.fragments_table = fragments_table

    def as_sql(
        self, compiler: SQLCompiler, connection: BaseDatabaseWrapper,
        function: str | None = None, template: str | None = None, arg_joiner: str | None = None,
        **extra_context: Any,
    ) -> _AsSqlType:
        message, params = compiler.compile(self.source_expressions[0])
        quote = connection.ops.quote_name
        parts = quote(self.parts_table)
        fragments = quote(self.fragments_table)
        if connection.vendor == "postgresql":
            rank = "LPAD(CAST(s.rank AS text), 20, '0')"
            unseen = "STRPOS(t.visited, '/' || CAST(s.id AS text) || '/') = 0"
        elif connection.vendor == "sqlite":
            rank = "printf('%%020d', s.rank)"
            unseen = "INSTR(t.visited, '/' || CAST(s.id AS text) || '/') = 0"
        else:
            raise NotSupportedError("The plain message body supports PostgreSQL and SQLite.")
        content = f"""
            SELECT f.text, p.path FROM evidence p
            JOIN siblings s ON s.id = p.id
            JOIN {fragments} f ON f.id = s.fragment_id
            WHERE s.role = %s AND s.type = %s
        """
        aggregate = (
            f"SELECT STRING_AGG(text, %s ORDER BY path) FROM ({content}) body"
            if connection.vendor == "postgresql"
            else f"SELECT GROUP_CONCAT(text, %s) FROM ({content} ORDER BY p.path) body"
        )
        return (
            f"""(
            WITH RECURSIVE siblings AS (
                SELECT id, parent_part_id, fragment_id, role, type,
                    ROW_NUMBER() OVER (ORDER BY COALESCE(parent_part_id, -1), position, id) AS rank
                FROM {parts} WHERE message_id = {message}
            ), rooted(id, path) AS (
                SELECT s.id, {rank} FROM siblings s WHERE s.parent_part_id IS NULL
                UNION ALL
                SELECT s.id, t.path || '/' || {rank}
                FROM siblings s JOIN rooted t ON t.id = s.parent_part_id
            ), remaining AS (
                SELECT s.* FROM siblings s
                WHERE NOT EXISTS (SELECT 1 FROM rooted WHERE rooted.id = s.id)
            ), unrooted(id, path, visited) AS (
                SELECT s.id, {rank}, '/' || CAST(s.id AS text) || '/' FROM remaining s
                UNION ALL
                SELECT s.id, t.path || '/' || {rank}, t.visited || CAST(s.id AS text) || '/'
                FROM remaining s JOIN unrooted t ON t.id = s.parent_part_id
                WHERE {unseen}
            ), evidence AS (
                SELECT id, path FROM rooted
                UNION ALL
                SELECT id, MIN(path) FROM unrooted GROUP BY id
            )
            SELECT COALESCE(({aggregate}), '')
        )""",
            [*params, PartManager.BODY_SEPARATOR, "body", PartManager.PLAIN_BODY_TYPE],
        )


class PartManager[PartT: Part](_PartManagerBase[PartT]):
    """Owns bounded part creation and message-scoped navigation over body-part rows.

    Tree reads falling back to the base manager require callers to authorize
    the parent Message, including record-scoped chatter projections. Each
    operation loads that message's parts once, joining fragments and batching
    files through the explicit, message-bound or ambient reader's file scope.
    Unrestricted reads retain their file/MIME joins. A complete native ``parts``
    prefetch of already authorized rows is reused, including absent unreadable
    files; incomplete caches fall back to the batched read. No separate tree cache is kept.
    Explicit reader-scoped tree reads always load fresh Parts through their read policy.
    """

    def attach_file(
        self,
        message: Message,
        file: Any,
        *,
        position: int | None = None,
        name: str | None = None,
        created_by_id: Any = None,
    ) -> PartT:
        """Return ``file``'s attachment part on ``message``, appending it once under the message lock.

        The caller owns admission and source membership. An explicit ``position``
        or ``name`` preserves a protocol's envelope; otherwise the part appends
        after the last one and takes the file's name. Absent MIME metadata is
        ``application/octet-stream``; attribution defaults to the message's author.
        """

        with transaction.atomic():
            lock_content_files(using=self.db, file_ids=(file.pk,))
            type(message).system_queryset(lock=("self",)).get(pk=message.pk)
            return self._append_file(message, file, position=position, name=name, created_by_id=created_by_id)

    def attach_files(
        self, message: Message, files: Sequence[Any], *, position: int | None = None, created_by_id: Any = None,
    ) -> list[PartT]:
        """Return each file's attachment part on ``message``, as :meth:`attach_file` does, under one message lock.

        The parts a call appends take consecutive positions from ``position``
        (after the last part when it is not given), in the order of ``files``.
        """

        parts: list[PartT] = []
        with transaction.atomic():
            lock_content_files(using=self.db, file_ids=(file.pk for file in files))
            type(message).system_queryset(lock=("self",)).get(pk=message.pk)
            for file in files:
                part = self._append_file(message, file, position=position, name=None, created_by_id=created_by_id)
                if position is not None and part.position >= position:
                    position = part.position + 1
                parts.append(part)
        return parts

    def _append_file(
        self, message: Message, file: Any, *, position: int | None, name: str | None, created_by_id: Any,
    ) -> PartT:
        """Append ``file`` to a message whose row the caller holds locked, once."""

        if message.parent is None:
            raise ValidationError("Message attachments require an initialized message parent.")
        file = file.occurrence(message.parent)
        existing = self.model._base_manager.filter(message=message, file=file).first()
        if existing is not None:
            return existing
        if position is None:
            last = self.model._base_manager.filter(message=message).aggregate(value=models.Max("position"))["value"]
            position = 1 if last is None else last + 1
        file = type(file)._base_manager.select_related("mime_type").get(pk=file.pk)
        mime = file.mime_type
        return self.create(
            message=message,
            file=file,
            position=position,
            type=mime.mime_type if mime is not None else "application/octet-stream",
            name=(file.filename or file.title or "attachment") if name is None else name,
            disposition=self.model.Disposition.ATTACHMENT,
            role=self.model.PartRole.BODY,
            created_by_id=message.created_by_id if created_by_id is None else created_by_id,
        )

    BODY_SEPARATOR = "\n\n"
    PLAIN_BODY_TYPE = "text/plain"

    def unreadable_text_parts(self, messages: models.QuerySet[Any]) -> models.Exists:
        """Whether a complete title and plain body would include unreadable Part text."""
        readable = relation_read_queryset(self.model, messages).using(messages.db).scoped_for_aggregate()
        contributing = self.model._base_manager.using(messages.db).filter(
            models.Q(role=self.model.PartRole.TITLE)
            | models.Q(role=self.model.PartRole.BODY, type=self.PLAIN_BODY_TYPE),
            message_id=models.OuterRef("pk"),
            fragment_id__isnull=False,
        )
        return models.Exists(contributing.exclude(pk__in=readable.order_by().values("pk")))

    def body_text_parts(
        self, message: Message, *, actor: Any = None, html_fallback: bool = False, quoted: bool = False,
    ) -> tuple[Part, ...]:
        """Return an already-authorized message's retained plain body text parts in tree order.

        HTML parts stand in when there is no plain text and ``html_fallback`` is set.
        ``quoted`` adds the parts the message quotes or forwards, in the same order.
        """
        roles = {self.model.PartRole.BODY, self.model.PartRole.QUOTED} if quoted else {self.model.PartRole.BODY}
        plain = []
        html = []
        for part in self.reading_order_for_message(message, actor=actor):
            if part.role not in roles or part.fragment_id is None:
                continue
            if part.type == self.PLAIN_BODY_TYPE:
                plain.append(part)
            elif html_fallback and part.type == "text/html":
                html.append(part)
        return tuple(plain or html)

    def plain_body_text(self, message: Message) -> str:
        """Join plain BODY fragments in the same depth-first order as the tree reader."""

        return self.BODY_SEPARATOR.join(
            fragment.text for part in self.body_text_parts(message)
            if (fragment := part.fragment) is not None
        )

    def plain_body_expression(self, message_id: models.Expression) -> models.Expression:
        """Correlate the canonical plain BODY document with a Message query."""

        fragment = self.model.fragment.field.related_model
        assert fragment is not None
        return _PlainMessageBody(message_id, self.model._meta.db_table, fragment._meta.db_table)

    def create(self, **fields: Any) -> PartT:
        """Bound source text and discard malformed Content-IDs before writing.

        A truncated Content-ID would reference a different part. Keep the part
        but clear that identifier when it cannot fit its declared column.
        """

        if "name" in fields:
            max_name_length = self.model.name.field.max_length
            assert max_name_length is not None
            fields["name"] = truncate_filename(
                strip_null_bytes(fields["name"] or ""),
                max_name_length,
            )
        if "type" in fields:
            fields["type"] = strip_null_bytes(fields["type"] or "")[: self.model.type.field.max_length]
        if "cid" in fields:
            cid = strip_null_bytes(fields["cid"] or "")
            max_cid_length = self.model.cid.field.max_length
            assert max_cid_length is not None
            fields["cid"] = cid if len(cid) <= max_cid_length else ""
        return super().create(**fields)

    def reading_order_for_message(self, message: Message, *, actor: Any = None) -> list[Part]:
        """Return ``message`` parts flattened in depth-first reading order.

        Roots and siblings sort by ``(position, pk)``. Unreachable
        orphan/cycle components follow in ``(parent_part_id, position, pk)``
        order, visiting each row once. See the manager's read/cache contract.
        """

        by_id, siblings = self._parts_for_message(message, actor=actor)
        roots = sorted(
            by_id.values(),
            key=lambda part: (
                -1 if part.parent_part_id is None else part.parent_part_id,
                part.position,
                part.pk,
            ),
        )
        return self._walk_parts(roots, siblings, seen=set())

    def children_for_message(self, message: Message, parent_part_id: Any | None) -> list[Part]:
        """Return direct children in sibling order; ``parent_part_id=None`` selects roots.

        IDs are Part primary keys within ``message``; an unknown or foreign
        parent returns an empty list. See the manager's read/cache contract.
        """

        by_id, siblings = self._parts_for_message(message)
        if parent_part_id is not None and parent_part_id not in by_id:
            return []
        return siblings.get(parent_part_id, [])

    def ancestors_for_message(
        self,
        message: Message,
        part_id: Any,
        *,
        stop_at: Callable[[Part], bool] | None = None,
    ) -> list[Part]:
        """Return strict ancestors of a Part primary key, nearest parent first.

        Stay within ``message``; unknown IDs return an empty list and missing
        parents or cycles end the walk without returning the starting part.
        A row matching ``stop_at`` is included, but its ancestors are skipped.
        Callers apply kind, content, or membership predicates to the returned
        rows. See the manager's read/cache contract.
        """

        by_id, _siblings = self._parts_for_message(message)
        part = by_id.get(part_id)
        ancestors: list[Part] = []
        seen = {part_id}
        while part is not None:
            part = by_id.get(part.parent_part_id)
            if part is None or part.pk in seen:
                break
            seen.add(part.pk)
            ancestors.append(part)
            if stop_at is not None and stop_at(part):
                break
        return ancestors

    def descendants_for_message(
        self,
        message: Message,
        part_id: Any,
        *,
        stop_at: Callable[[Part], bool] | None = None,
    ) -> list[Part]:
        """Return strict descendants of a Part primary key in depth-first reading order.

        Stay within ``message``; unknown IDs return an empty list. Visit each
        row once and exclude the starting part, including in cycles. A row
        matching ``stop_at`` is included, but its descendants are skipped;
        the starting part is not tested. Callers apply content/existence
        predicates to these rows. See the manager's read/cache contract.
        """

        by_id, siblings = self._parts_for_message(message)
        if part_id not in by_id:
            return []
        return self._walk_parts(siblings.get(part_id, []), siblings, seen={part_id}, stop_at=stop_at)

    def _parts_for_message(
        self, message: Message, *, actor: Any = None,
    ) -> tuple[dict[Any, Part], dict[Any | None, list[Part]]]:
        """Index one message read by primary key and ordered siblings.

        Each part's parent inside the message is linked from these same rows, so
        reading it costs no statement and keeps the row's actor stamp. Foreign
        parents remain absent from the index and unlinked, so navigation never
        follows a forward FK descriptor onto another message.
        """

        file_field = self.model.file.field
        parts = prefetched_objects(message, "parts") if actor is None else None
        if parts is not None:
            fragment_field = self.model.fragment.field
            file_model = file_field.related_model
            assert file_model is not None
            mime_field = file_model._meta.get_field("mime_type")
            assert isinstance(mime_field, models.ForeignKey)
            for part in parts:
                fragment = fragment_field.get_cached_value(part, default=None)
                file = file_field.get_cached_value(part, default=None)
                mime_type = mime_field.get_cached_value(file, default=None) if file is not None else None
                if (
                    # Reject incomplete prefetches so the fallback batches all navigation reads.
                    any(row.get_deferred_fields() for row in (part, fragment, file, mime_type) if row is not None)
                    or (part.fragment_id is not None and fragment is None)
                    or (part.file_id is not None and not file_field.is_cached(part))
                    or (file is not None and mime_field.value_from_object(file) is not None and mime_type is None)
                ):
                    parts = None
                    break
        if parts is None:
            rows = self.model._base_manager.all() if actor is None else reader_queryset(self.model, actor)
            rows = (
                rows.filter(message=message)
                .select_related("fragment")
                .order_by("parent_part_id", "position", "sqid")
            )
            reader = actor or relation_actor(message)
            if reader is None:
                rows = rows.select_related("file", "file__mime_type")
            else:
                file_model = file_field.related_model
                assert file_model is not None
                rows = rows.prefetch_related(models.Prefetch(
                    "file", queryset=reader_queryset(file_model, reader).select_related("mime_type"),
                ))
            parts = list(rows)
        by_id: dict[Any, Part] = {}
        siblings: dict[Any | None, list[Part]] = {}
        for part in parts:
            if part.file_id is not None and part.file is None:
                mark_denied_fields(part, {"file"}, mode="redact")
            by_id[part.pk] = part
            siblings.setdefault(part.parent_part_id, []).append(part)
        parent_field = self.model.parent_part.field
        for part in parts:
            parent_part = by_id.get(part.parent_part_id)
            if parent_part is not None:
                parent_field.set_cached_value(part, parent_part)
        for sibling_parts in siblings.values():
            sibling_parts.sort(key=lambda part: (part.position, part.pk))
        return by_id, siblings

    @staticmethod
    def _walk_parts(
        roots: Sequence[Part],
        siblings: dict[Any | None, list[Part]],
        *,
        seen: set[Any],
        stop_at: Callable[[Part], bool] | None = None,
    ) -> list[Part]:
        """Flatten ordered branches once, pruning below caller-selected boundaries."""

        ordered: list[Part] = []
        for root in roots:
            pending = [root]
            while pending:
                part = pending.pop()
                if part.pk in seen:
                    continue
                seen.add(part.pk)
                ordered.append(part)
                if stop_at is None or not stop_at(part):
                    pending.extend(reversed(siblings.get(part.pk, [])))
        return ordered


class MessageEdgeManager[MessageEdgeT: MessageEdge](ThreadBindingManager[MessageEdgeT]):
    """Owns the cross-message graph — derived quote edges from shared fragments."""

    def _edge_fields(self, *, created_by_id: Any, fragment: Any = None, confidence: float = 1.0) -> dict[str, Any]:
        """Return the non-key columns of one edge row — the write shape shared by
        :meth:`relate` and the batched quotation builder, so the edge field set and the
        ``created_by`` default live once here with the table owner rather than in each
        caller. ``fragment`` accepts a row or its id.
        """

        return {
            "fragment_id": (fragment.pk if isinstance(fragment, models.Model) else fragment),
            "confidence": confidence,
            "created_by_id": created_by_id,
        }

    def for_message(self, message: Any) -> list[Any]:
        """Return ``message``'s edges (both directions) whose far endpoint the actor may read.

        Edge rows read through the actor-scoped manager, and an edge is kept only
        when its far endpoint is itself readable: a quote edge links across
        channels by construction (fragments content-address globally), so an
        unscoped read would hand out another account's message content.
        """

        return self.for_messages([message])[message.pk]

    def for_messages(self, messages: Sequence[Any], *, actor: Any = None) -> dict[Any, list[Any]]:
        """Both directions for a page, with each endpoint in the actor's read scope."""

        message_model = apps.get_model("messaging", "Message")
        by_id: dict[Any, list[Any]] = {message.pk: [] for message in messages}
        source = self.with_actor(actor) if actor is not None else self.all()
        readable = relation_read_queryset(message_model, source)
        edges = list(
            source.filter(models.Q(src_id__in=by_id) | models.Q(dst_id__in=by_id))
            .filter(src_id__in=readable.values("pk"), dst_id__in=readable.values("pk"))
            .select_related("fragment")
            .prefetch_related(models.Prefetch("src", queryset=readable), models.Prefetch("dst", queryset=readable))
            .order_by("pk")
        )
        for edge in edges:
            for key in {edge.src_id, edge.dst_id} & by_id.keys():
                by_id[key].append(edge)
        return by_id

    def relate(
        self,
        src: Any,
        dst: Any,
        *,
        kind: Any,
        created_by_id: Any,
        fragment: Any = None,
        confidence: float = 1.0,
    ) -> Any:
        """Write one typed edge from ``src`` to ``dst``, idempotent on the (src, dst, kind) key.

        The single edge-write entry point on the table owner: a posts producer relating
        two messages (mention/crosspost/forward) writes through this one shape instead of
        its own ``get_or_create``, and the batched quotation builder lands the same
        :meth:`_edge_fields` columns. ``src``/``dst``/``fragment`` accept a row or its id;
        returns the edge, creating it only when the (src, dst, kind) triple is new.
        """

        edge, _created = self.get_or_create(
            src_id=(src.pk if isinstance(src, models.Model) else src),
            dst_id=(dst.pk if isinstance(dst, models.Model) else dst),
            kind=kind,
            defaults=self._edge_fields(created_by_id=created_by_id, fragment=fragment, confidence=confidence),
        )
        return edge

    def create_for_message(self, message: Any) -> int:
        """Write quote edges from ``message`` to others sharing a non-boilerplate fragment.

        Skips fragments quoted by more than :data:`_BOILERPLATE_CUTOFF` messages;
        edge direction runs from the earlier message to the later one.
        """

        part_model = apps.get_model("messaging", "Part")
        part_role = part_model.PartRole
        # Titles and headers are envelope facts, not quoted prose: a "Re: X" title
        # fragment shared by a whole thread must not mint quote edges.
        fragment_ids = list(
            part_model.objects.filter(message=message, fragment__isnull=False)
            .exclude(role__in=(part_role.QUOTED, part_role.SIGNATURE, part_role.TITLE, part_role.HEADER))
            .values_list("fragment_id", flat=True)
            .distinct()
        )
        if not fragment_ids:
            return 0
        # One pass over every sharing part: pull each sharer's message id *and*
        # sent_at together, so edge direction needs no per-pair lookup. Excluding
        # this message's own parts leaves only the others to link.
        sharers_by_fragment: dict[Any, dict[Any, Any]] = {}
        for fragment_id, other_id, other_sent_at in (
            part_model.objects.filter(fragment_id__in=fragment_ids)
            .exclude(message_id=message.pk)
            # Envelope roles never witness quoting on the sharer side either: a
            # body paragraph equal to another message's *subject* is not a quote.
            .exclude(role__in=(part_role.TITLE, part_role.HEADER))
            .values_list("fragment_id", "message_id", "message__sent_at")
        ):
            sharers_by_fragment.setdefault(fragment_id, {})[other_id] = other_sent_at
        # Collapse to one directed edge per message pair — the first fragment that
        # links a pair wins, matching the get_or_create this replaces. Boilerplate (a
        # disclaimer/signature quoted by the whole corpus) is skipped past the cutoff
        # so linking it does not join everything.
        fragment_by_pair: dict[tuple[Any, Any], Any] = {}
        for fragment_id, others in sharers_by_fragment.items():
            if len(others) > _BOILERPLATE_CUTOFF:
                continue
            for other_id, other_sent_at in others.items():
                pair = self._direction(message.pk, message.sent_at, other_id, other_sent_at)
                fragment_by_pair.setdefault(pair, fragment_id)
        if not fragment_by_pair:
            return 0
        kind = self.model.EdgeKind.QUOTE
        # One existence read replaces the per-pair get_or_create: every candidate edge
        # touches this message, so read the quote edges on it once, then bulk-insert the
        # missing pairs under one transaction (``ignore_conflicts`` covers a concurrent
        # run, so a re-ingest that re-derives the same edges stays a no-op).
        with transaction.atomic():
            existing_pairs = set(
                self.filter(kind=kind)
                .filter(models.Q(src_id=message.pk) | models.Q(dst_id=message.pk))
                .values_list("src_id", "dst_id")
            )
            new_edges = [
                self.model(
                    src_id=src_id,
                    dst_id=dst_id,
                    kind=kind,
                    **self._edge_fields(created_by_id=message.created_by_id, fragment=fragment_id),
                )
                for (src_id, dst_id), fragment_id in fragment_by_pair.items()
                if (src_id, dst_id) not in existing_pairs
            ]
            self.bulk_create(new_edges, ignore_conflicts=True)
        return len(new_edges)

    def _direction(self, a_id: Any, a_sent_at: Any, b_id: Any, b_sent_at: Any) -> tuple[Any, Any]:
        """Order an edge from the earlier message to the later one (by sent_at, then pk).

        Both sent_at values are already in hand from the single sharers query, so
        direction is a pure comparison — no extra lookup.
        """

        if a_sent_at and b_sent_at and a_sent_at != b_sent_at:
            return (a_id, b_id) if a_sent_at < b_sent_at else (b_id, a_id)
        return (a_id, b_id) if a_id < b_id else (b_id, a_id)
