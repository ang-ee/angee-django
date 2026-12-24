"""Channel backend contract — ingest and deliver messages through external sources.

A :class:`~angee.messaging.models.Channel` (an ``integrate.Integration`` child +
``Bridge``) selects one ``ChannelBackend`` by registry key. The backend does the
per-source *transport* + *parse* — ``extract`` returns neutral
:class:`ParsedMessage` rows (a recursive :class:`ParsedPart` body, sender/recipient
:class:`ParsedHandle`\\s, RFC-5322 threading hints). The *map* onto messaging —
thread resolution, the idempotent channel-scoped external-id upsert, the Part /
Fragment tree (including the sparse title/header parts), and the quotation graph —
is owned by ``Message.objects.ingest`` + the managers, so every source shares one
write path. Outbound messages take the symmetric ``ChannelBackend.deliver`` path
through ``angee.jobs``. ``messaging_integrate_imap`` contributes the ``imap``
backend; the ``manual`` null-object keeps the registry non-empty when no source is
installed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, ClassVar

from django.apps import apps
from django.core.exceptions import ValidationError

from angee.base.exceptions import DomainError
from angee.base.serialization import canonical_json_sha256, strip_null_bytes
from angee.integrate.errors import IntegrationError
from angee.integrate.http import HttpClientMixin
from angee.integrate.impl import BridgeImpl, LiveBridgeImpl
from angee.integrate.states import StreamDefinition
from angee.integrate.streams import ApplyResult, SemanticError, StreamPage
from angee.provenance.statements import (
    SourceKind,
)

INLINE_MEDIA_PREFIXES = ("image/", "video/", "audio/")

logger = logging.getLogger(__name__)


class PairingActionError(ValueError):
    """A safe, actionable live-channel pairing precondition failure."""


class OutboundEmailNotConfigured(DomainError, ValidationError):
    """No channel backend, or not the requested one, has outbound email delivery configured.

    A validation refusal keyed to ``channel``, so a sending form shows it beside its
    channel choice; the schema projects its code.
    """

    code = "OUTBOUND_EMAIL_NOT_CONFIGURED"

    def __init__(self) -> None:
        ValidationError.__init__(
            self,
            {"channel": ValidationError("Outbound email delivery is not configured.", code=self.code)},
        )


class OutboundEmailChannelMissing(DomainError, ValidationError):
    """Outbound email is configured, but no selected channel is connected on a backend it is configured for."""

    code = "OUTBOUND_EMAIL_CHANNEL_MISSING"

    def __init__(self) -> None:
        ValidationError.__init__(
            self,
            {"channel": ValidationError("Select a connected email channel.", code=self.code)},
        )


class SystemChannelMissing(DomainError, ValidationError):
    """The system channel's install row is absent: resources never loaded, or the row deleted until the next load."""

    code = "SYSTEM_CHANNEL_MISSING"

    def __init__(self) -> None:
        ValidationError.__init__(self, {"channel": ValidationError(
            "The system channel is not installed. Run `manage.py resources load` (provision runs it).",
            code=self.code,
        )})


class DeliveryUncertain(IntegrationError):
    """A provider may have accepted an effect; retry needs reconciliation or acknowledgement.

    Backends raise this for lost post-send acknowledgements, including an unreadable
    success response. A transient IntegrationError instead promises non-acceptance.
    """


@dataclass(frozen=True, slots=True)
class DeliveryOutcome:
    """Definitive provider acceptance; transient refusals raise instead.

    A nonblank provider_id belongs only to an accepted publish. Messaging
    settles that identity on the original message; no backend writes status.
    """

    accepted: bool
    provider_id: str | None = None

    def __post_init__(self) -> None:
        if self.provider_id is not None and (not self.accepted or not self.provider_id.strip()):
            raise TypeError("Provider identity requires an accepted delivery and a nonblank id.")


@dataclass(frozen=True)
class ParsedHandle:
    """A reachable address parsed from a message (sender or recipient).

    ``external_id`` carries the source's stable identifier for the address when
    it differs from ``value`` (a chat platform's user id behind a display
    number). The map resolves on ``(platform, external_id)`` first, so an
    address whose human-readable ``value`` drifts still converges on one handle.
    """

    platform: str
    value: str
    display_name: str = ""
    external_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    """Source-owned identity evidence used to refresh the resolved Handle."""
    confidence: float | None = None
    """An adapter's typed identification confidence (1.0 identifies the account); ``None``
    lets parties infer it from the platform and external id (``ConnectionHandle``)."""


@dataclass(frozen=True)
class ParsedRecipient:
    """One addressed party on a message and its envelope role."""

    handle: ParsedHandle
    role: str = "to"  # to / cc / bcc; the sender is ``ParsedMessage.sender``


@dataclass(frozen=True)
class ParsedPart:
    """One recursive body node — the neutral MIME/JMAP part shape.

    A text part carries ``text`` (content-addressed into a ``Fragment`` by the map);
    a byte part carries ``content`` (ingested into a ``storage.File``). ``role`` is
    the query axis (body / quoted / signature / header); ``disposition`` separates
    inline parts from attachments.
    """

    type: str = "text/plain"
    disposition: str = "inline"  # inline / attachment
    role: str = "body"  # body / quoted / signature / header
    text: str = ""
    name: str = ""
    cid: str = ""
    content: bytes | None = None
    children: tuple[ParsedPart, ...] = ()

    def sync_digest(self) -> dict[str, Any]:
        """Return a JSON-safe digest of this node and its children, as the message sync hash reads it."""

        return {
            "type": self.type,
            "disposition": self.disposition,
            "role": self.role,
            "text": self.text,
            "name": self.name,
            "cid": self.cid,
            # Attachment bytes are hashed, not carried, so a large file does not inflate
            # the digest while a changed byte still flips it.
            "content": hashlib.sha256(self.content).hexdigest() if self.content is not None else None,
            "children": [child.sync_digest() for child in self.children],
        }


@dataclass(frozen=True)
class MediaItem:
    """One resolved media payload; ``content=None`` preserves a failed fetch."""

    mime: str = "application/octet-stream"
    name: str = ""
    content: bytes | None = None


@dataclass(frozen=True)
class ParsedThread:
    """The conversation a chat message belongs to, named by the source.

    Email threads are *resolved* (reply headers, subject); a chat source *names*
    its conversation outright. ``external_id`` is the source's raw conversation
    id, scoped by the adapter exactly like ``ParsedMessage.external_id`` — the
    map namespaces it (the ``chat:`` thread key), so adapters never compose
    prefixes. ``modality``/``visibility`` land on a newly created thread only;
    an established thread keeps its own. ``title`` also fills an established
    thread that has none and never renames one. ``visibility`` is the
    adapter's hint for a source that knows its conversation is not private (a
    broadcast feed passes ``public``); empty means the private default.
    """

    external_id: str
    modality: str = ""
    visibility: str = ""
    title: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    """Source-owned conversation facts written when the thread is first created."""


@dataclass(frozen=True)
class ParsedMessage:
    """One message parsed from a source, neutral of the wire format.

    ``external_id`` is the idempotency key, unique *within the producing channel*
    (e.g. the RFC-5322 Message-ID; a chat adapter embeds its chat scope). The map
    stores ``subject`` as a ``TITLE`` part and each ``headers`` pair as a ``HEADER``
    part — sparse, fragment-backed rows only messages that have them pay for.
    Adapters emit only headers worth keeping standalone (their retained-header
    allow-list); the lossless envelope stays in ``metadata``. ``in_reply_to`` /
    ``references`` carry the threading hints the map resolves; ``body`` is the
    recursive part tree.
    """

    external_id: str
    platform: str
    direction: str = "inbound"
    subject: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    sender: ParsedHandle | None = None
    recipients: tuple[ParsedRecipient, ...] = ()
    sent_at: datetime | None = None
    received_at: datetime | None = None
    """When this copy was received; ``None`` on a re-sync keeps the stored time."""
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    thread: ParsedThread | None = None
    body: ParsedPart | None = None
    metadata: dict = field(default_factory=dict)

    def with_media(self, media: tuple[MediaItem, ...]) -> ParsedMessage:
        """Return this neutral message with resolved media merged into its body."""

        return replace(self, body=body_part(media=media, body=self.body))

    def sync_hash(self, *, channel_id: Any, metadata: dict[str, Any], received_at: datetime | None = None) -> str:
        """Return a stable digest of everything an ingest of this message into ``channel_id`` would write.

        Covers the message columns, its part tree and its recipients, so an
        identical re-sync hashes equal and ingest can skip the rewrite. The thread is
        excluded: a re-thread must still reconcile counters even when nothing else
        changed, so ingest compares it separately. ``metadata`` is the envelope
        ingest stores; ``received_at`` is the effective receipt time ingest writes and
        defaults to this message's own.
        """

        received_at = received_at if received_at is not None else self.received_at
        payload = {
            "channel_id": str(channel_id) if channel_id is not None else None,
            "direction": self.direction,
            "subject": strip_null_bytes(self.subject),
            "headers": [[name, value] for name, value in strip_null_bytes(list(self.headers))],
            "sent_at": self.sent_at.isoformat() if self.sent_at is not None else None,
            "received_at": received_at.isoformat() if received_at is not None else None,
            "metadata": metadata,
            "sender": (
                None
                if self.sender is None
                else {
                    "platform": self.sender.platform,
                    "value": self.sender.value,
                    "display_name": self.sender.display_name,
                }
            ),
            "recipients": [
                {
                    "platform": recipient.handle.platform,
                    "value": recipient.handle.value,
                    "display_name": recipient.handle.display_name,
                    "role": recipient.role,
                }
                for recipient in self.recipients
            ],
            "body": self.body.sync_digest() if self.body is not None else None,
        }
        if self.in_reply_to:
            # Present only when set: non-reply hashes stay stable across the reply-pointer
            # rollout, so a full re-import rewrites exactly the rows that gain a reply_to.
            payload["in_reply_to"] = self.in_reply_to
        # Existing source hashes include native JSON's spaces; preserve that persisted spelling.
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return canonical_json_sha256(chunks=(canonical,))


def media_part(item: MediaItem) -> ParsedPart:
    """Return one media part, preserving failed downloads as visible marker text.

    A media item with ``content=None`` is never dropped: it becomes a
    ``[media unavailable: ...]`` body marker so the message remains loss-aware.
    """

    mime = str(item.mime or "application/octet-stream")
    name = str(item.name or "")
    content = item.content
    if content is None:
        label = name or mime
        return ParsedPart(type="text/plain", role="body", text=f"[media unavailable: {label}]")
    inline = mime.startswith(INLINE_MEDIA_PREFIXES)
    return ParsedPart(
        type=mime,
        disposition="inline" if inline else "attachment",
        name=name,
        content=content,
    )


def body_part(
    text: str = "",
    media: Any = (),
    *,
    body: ParsedPart | None = None,
) -> ParsedPart | None:
    """Build or extend a recursive body tree with text and resolved media."""

    parts: list[ParsedPart] = [body] if body is not None else []
    if text:
        parts.append(ParsedPart(type="text/plain", role="body", text=text))
    parts.extend(media_part(item) for item in media)
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return ParsedPart(type="multipart/mixed", children=tuple(parts))


class ChannelBackend(BridgeImpl, HttpClientMixin):
    """Abstract backend that fetches, parses, and optionally delivers messages.

    ``self.bridge`` is the ``Channel`` row — its ``config`` carries the source
    settings and ``self.bridge.credential`` authenticates — and ``self.http`` is the
    shared SSRF-pinned client. Incremental state lives on each ``SyncStream``.
    """

    registry_setting = "ANGEE_CHANNEL_BACKEND_CLASSES"
    system_only: ClassVar[bool] = False
    """Whether this protocol serves the system channel alone, so people never choose it to send from or to watch.

    A channel on a system-only backend is never selected for outbound email
    (``ChannelQuerySet.outbound_email``) and never accepted as a workflow trigger's
    source (``Channel.system_only``).
    """
    delivery_visibility_delay: ClassVar[timedelta] = timedelta()
    """Minimum age of a possibly accepted claim before reconciliation; feeds extend it."""
    source_kind: ClassVar[SourceKind | None] = None
    """How a channel on this protocol is classified when it asserts statements.

    A takeout, export or content-feed backend whose channel asserts facts as an
    identified integration declares ``SourceKind.IMPORT``. A transport that only lands
    messages keeps ``None``: its channel asserts nothing and is refused as a source.
    """

    @classmethod
    def outbound_email_configured(cls) -> bool:
        """Whether outbound email delivery is currently configured for this backend.

        Read without constructing a transport, so a channel selection can admit
        every backend that declares it.
        """

        return False

    def outbound_sender(self) -> tuple[str, str]:
        """Return this channel's validated default ``(name, address)`` email sender.

        A backend without outbound email refuses with
        :class:`OutboundEmailChannelMissing`. Whatever a backend returns,
        ``MessageManager.compose`` lands the address in the handle owner's stored form
        and refuses, under ``channel``, one the handle owner cannot land; the email
        backend writes From as this returns it, whatever spelling the handle keeps.
        """

        raise OutboundEmailChannelMissing

    def account_handles(self) -> tuple[ParsedHandle, ...]:
        """Return the handles the connected account signs in as and is configured to send as; ``()`` for none.

        The base's answer is none. A backend answers only for the account it is
        configured with (a login, a signed-in account, configured aliases), never
        for whoever sends through it, so a shared inbox claims no one's address.
        Each names its own platform. ``Channel.claim_own_addresses`` claims each as
        the channel owner's own (``HandleManager.claim_control``). Read from the
        stored configuration and credential alone; it never connects.
        """

        return ()

    @classmethod
    def reconciles_delivery(cls) -> bool:
        """Whether deliver() can resolve a possibly accepted attempt before repeating it.

        Read this capability without constructing a transport. Opt in only when
        reconciliation uses the persisted claim horizon and message identity.
        """

        return False

    category = "channel"
    label = "Channel"
    icon = "inbox"

    quote_edges: ClassVar[bool] = True
    """Whether ingest should build the email shared-fragment quotation graph."""

    def streams(self, *, deadline: float | None = None) -> tuple[StreamDefinition, ...]:
        """Declare pull streams; manual, live and outbound-only channels have none."""

        return ()

    def record_key(self, record: ParsedMessage) -> str:
        """Identify a failed message without exposing its body or metadata."""

        return record.external_id

    def apply_record(self, stream: Any, record: ParsedMessage) -> ApplyResult:
        """Compose messaging's idempotent ingest inside the driver's page transaction."""

        if not record.external_id:
            raise SemanticError("missing_external_id")
        (message,) = apps.get_model("messaging", "Message").objects.ingest(
            [record], channel=self.bridge, quote_edges=False
        )
        return ApplyResult(target=message)

    def finish_page(self, stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult]) -> None:
        """Resolve email quotation links after the whole applied page is visible."""

        if self.quote_edges:
            apps.get_model("messaging", "Message").objects.resolve_ingest_edges(
                [outcome.bound_target for outcome in outcomes if outcome.bound_target is not None],
            )

    def test_connection(self) -> str:
        """Prove this backend can reach its source; return the operator message.

        The console's "Test connection" verb lands here through
        ``Channel.test_connection``. A transport backend overrides this with a
        real handshake (IMAP logs in and out); the default proves only the
        channel's credential through the row's own probe. Failures raise
        ``IntegrationError`` with the operator-safe reason.
        """

        return self.bridge.probe_credential()

    def delivery_lock(self) -> AbstractContextManager[bool]:
        """Optional transport serialization, held through provider-id settlement."""

        return nullcontext(True)

    def deliver(self, message: Any) -> DeliveryOutcome:
        """Deliver one outbound message and return its transport settlement.

        Inbound-only backends inherit this safe, explicit decline so adding the
        outbound seam does not turn an existing source into a crashing worker.
        The message manager records the declined result as ``failed``.
        """

        logger.warning(
            "Channel backend %s does not support outbound delivery for message %s.",
            type(self).__name__,
            message.pk,
        )
        return DeliveryOutcome(accepted=False)

    def deliver_guarded(self, message: Any, *, before_send: Callable[[], None]) -> DeliveryOutcome:
        """Admit the effect after or inside the transport's publish preparation."""
        before_send()
        return self.deliver(message)

    def start_live(self) -> None:
        """Dispatch this source's live ingest (start a session, renew a subscription).

        ``Channel.start_live`` owns the persisted desired-state and calls this
        hook for the vendor action only — a live backend enqueues or renews its
        long-lived worker here. The default is a no-op: a poll-only backend has
        no live mode, and the channel is simply marked live-desired with nothing
        to dispatch.
        """

    def stop_live(self) -> None:
        """Dispatch this source's live-ingest stop.

        The counterpart of :meth:`start_live`; ``Channel.stop_live`` persists the
        desired-state and a live backend's session notices it cooperatively, so
        most backends need nothing here. The default is a no-op.
        """


class LiveChannelBackend(LiveBridgeImpl, ChannelBackend):
    """Channel backend whose messages arrive through a long-lived live session."""

    category = "channel"
    label = "Live Channel"
    icon = "inbox"

    quote_edges: ClassVar[bool] = False

    media_item_class: ClassVar[type[MediaItem]] = MediaItem
    """DTO class used to attach downloaded media to a queued live message."""

    def parse_live_message(self, message: Any) -> ParsedMessage:
        """Map one queued live message DTO onto the neutral messaging seam."""

        raise NotImplementedError("LiveChannelBackend subclasses must implement parse_live_message().")


class ManualChannelBackend(ChannelBackend):
    """The null-object default: a channel with no source backend ingests nothing.

    Keeps ``ANGEE_CHANNEL_BACKEND_CLASSES`` non-empty when no source addon is
    installed (``ImplClassField`` requires a non-empty registry), so the GraphQL
    enum is never empty and a new channel always has a selectable backend.
    """

    key = "manual"
    label = "Manual"
