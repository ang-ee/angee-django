"""IMAP channel backend: incremental mailbox sync over IMAPClient.

Transport + cursor only — parsing is :mod:`.parser`, and the idempotent map onto
threads/messages/parts is ``Message.objects.ingest``. The sync is strictly
read-only against the server: every folder is opened read-only and bodies are
fetched with ``BODY.PEEK``, so no ``\\Seen`` flag is ever set by a sync.

Incremental state lives on one ``SyncStream.cursor`` per mailbox::

    {"uidvalidity": 123456, "last_uid": 4211}

An operator may establish a future-only boundary while the channel is paused.
That operator intent belongs to ``bridge.config``. Epoch resets preserve that
policy; retained bridge cursors are not a live input.

Correctness rests on three facts. UIDVALIDITY is checked every run: a changed
value raises ``CursorInvalid`` and starts a new stream generation. A normal
historical stream refetches in full; the channel-scoped Message identity dedups
the replay. A future-only stream captures a fresh UIDNEXT boundary on epoch
change, preserving its explicit exclusion of history. UIDNEXT pre-screens each
unchanged mailbox so an idle folder costs one round-trip. The backend advances
its cursor in memory; the generic driver commits it with the corresponding
messages. A crash can re-fetch an unfinished batch without skipping mail or
restarting a completed backfill.

``extract`` follows the stream's paging contract (one bounded batch per
call — ``config["batch_size"]``, default 200, with body pulls additionally split
under a ``config["max_batch_bytes"]`` budget). A message over ``config
["max_message_bytes"]`` lands header-only with a truncation marker; a message the
parser fails on, for any reason, lands through its fallback envelope — mail is
never dropped and one poison message never stalls the mailbox — while worker
cancellation propagates with the cursor unchanged. UIDs the server fails to
answer for are logged rather than silently skipped. Authentication draws on the
channel's credential: ``basic_auth`` logs in with username/password, ``oauth``
refreshes then presents the access token over XOAUTH2. An OAuth mailbox connects
through the client its vendor names and needs the IMAP scope that client's
provider declares (``ImapChannelBackend.oauth_scopes_for``). The
operator-supplied host passes the shared outbound address judgement under the
operator-configured-connection policy (``integrate.net``): self-hosted private
hosts work, metadata escapes never do.
"""

from __future__ import annotations

import logging
import ssl
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from functools import partial
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from django.core.exceptions import ValidationError
from django.db import transaction
from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, LoginError
from pydantic import BaseModel, ConfigDict
from rebac import system_context

from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError
from angee.integrate.net import is_unsafe_address, resolved_addresses
from angee.integrate.oauth.providers import ImapAccess
from angee.integrate.states import StreamDefinition
from angee.integrate.streams import CursorInvalid, StreamPage
from angee.integrate.sync import current_progress_bridge
from angee.messaging.backends import ParsedMessage
from angee.messaging.email import AnymailEmailChannelBackend
from angee.messaging_integrate_imap.parser import parse_message_or_fallback
from angee.parties.models import Handle

if TYPE_CHECKING:
    from angee.integrate.models import Credential, OAuthClient

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_TRANSIENT_ERRORS = (OSError, EOFError, IMAPClientAbortError)
_DEFAULT_BATCH_SIZE = 200
_DEFAULT_MAX_MESSAGE_BYTES = 50_000_000
_DEFAULT_MAX_BATCH_BYTES = 64_000_000
_DEFAULT_TIMEOUT_SECONDS = 60
_CREDENTIAL_NAME_MAX_LENGTH = 255
_SEARCH_UID_WINDOW = 50_000
"""UIDs one SEARCH may span. A SEARCH answers in one response line, which imaplib
refuses past 1,000,000 bytes; 50,000 UIDs of at most ten digits each stay under it."""
MAX_SAMPLE_MESSAGES = 50
MAX_SAMPLE_BYTES = 64_000_000
NEW_MAIL_DELIVERY_MODE = "new_only"
# Folders never worth syncing by default; SPECIAL-USE flags are authoritative,
# these casefolded names are the fallback for servers that do not advertise them.
_SKIP_SPECIAL_USE = frozenset({"\\junk", "\\trash", "\\drafts"})
_SKIP_FOLDER_NAMES = frozenset({"junk", "spam", "trash", "drafts", "deleted items", "deleted messages"})


class ImapError(IntegrationError):
    """Raised when the channel's IMAP configuration, transport, or login is unusable.

    An ``IntegrationError``: its message is composed here from facts the
    operator already owns (host and login name), never a vendor exception
    payload, so sync telemetry and the connection test may
    show it verbatim.
    """


class _DeadlineReached(Exception):
    """Unwind an unfinished IMAP page when its extraction budget expires."""


class ImapSampleMessage(BaseModel):
    """Bounded header preview; a UID is meaningful only within its mailbox epoch."""

    model_config = ConfigDict(frozen=True)
    uid: int
    subject: str
    sender: str
    sent_at: str
    size: int
    flags: list[str]


class ImapSamplePreviewRequest(BaseModel):
    """One mailbox scope and its optional explicit snapshot continuation.

    Continuations carry the preceding page's ``total_count``. The backend counts
    the selection once, then only subtracts UIDs confirmed expunged between that
    page's SEARCH and FETCH; it never silently recounts a changing mailbox.
    """

    model_config = ConfigDict(frozen=True)
    mailbox: str
    since: date | None = None
    before: date | None = None
    all_dates: bool = False
    uidvalidity: int | None = None
    upper_uid: int | None = None
    before_uid: int | None = None
    total_count: int | None = None
    limit: int = 20


class ImapSamplePreview(BaseModel):
    """Explicit remote selection; previewing does not move the sync cursor.

    ``total_count`` is the first SEARCH's count less confirmed fetch-time
    expunges encountered so far. Unobserved changes do not rewrite that count.
    """

    model_config = ConfigDict(frozen=True)
    mailbox: str
    uidvalidity: int
    upper_uid: int
    total_count: int
    next_before_uid: int | None
    messages: list[ImapSampleMessage]


class ImapSampleImport(BaseModel):
    """Local landing receipt for a bounded, historical import."""

    model_config = ConfigDict(frozen=True)
    message_ids: list[str]
    requested_uids: list[int]
    imported_uids: list[int]
    missing_uids: list[int]
    flags_unchanged: bool


@dataclass(frozen=True)
class ImapDeliveryBoundary:
    """An account binding and one retained future-only cursor per mailbox."""

    source_identity: str
    cursors: dict[str, dict[str, Any]]
    streams: tuple[Any, ...]
    changed: bool


@dataclass
class _MailboxWork:
    """One selected mailbox's remaining fetch plan for the current run."""

    name: str
    uidvalidity: int
    uids: list[int] = field(default_factory=list)

    def take(self, count: int) -> list[int]:
        """Remove and return the next ``count`` UIDs of this mailbox's plan."""

        chunk = self.uids[:count]
        del self.uids[: len(chunk)]
        return chunk


class ImapChannelBackend(AnymailEmailChannelBackend):
    """Sync an IMAP account's mailboxes into messaging, one bounded batch at a time.

    ``config`` keys: ``host`` (required), ``port`` (defaults per security),
    ``security`` (``ssl`` default / ``starttls`` / ``plain``), ``username``
    (defaults to the credential's username or connected account email),
    ``mailboxes`` (explicit include list; default prefers the ``\\All``
    special-use folder, else everything selectable minus junk/trash/drafts),
    ``skip_mailboxes``, ``own_addresses`` (direction detection), ``batch_size``,
    ``max_message_bytes``, ``max_batch_bytes``, ``timeout``.

    A mailbox signed in with a username and password keeps the ``imap`` vendor,
    which names no OAuth client, and reads its typed server. One read with an
    OAuth account carries its provider's vendor (``google``), whose client it
    connects through (``BridgeImpl.oauth_client``), and reads that provider's
    IMAP server with that provider's scope (:meth:`imap_access`); a typed host
    stays in config, unread while the account signs in (:meth:`server`).
    """

    key = "imap"
    label = "IMAP"
    icon = "mail"
    defaults = {"vendor": "imap"}

    client_class = IMAPClient
    """The protocol client factory — a seam so tests substitute an in-memory server."""

    @staticmethod
    def imap_access(oauth_client: OAuthClient | None) -> ImapAccess | None:
        """Return how ``oauth_client``'s provider serves its mailboxes over IMAP, or ``None`` when it does not.

        The one reader of the provider's IMAP facts (``OAuthProviderType.imap_access``):
        the scope (:meth:`oauth_scopes_for`), the server an account signs in to
        (:meth:`server`) and the connect verb (``connect_imap_account``) ask here.
        """

        return None if oauth_client is None else oauth_client.provider.imap_access

    @classmethod
    def oauth_scopes_for(cls, oauth_client: OAuthClient | None) -> tuple[str, ...] | None:
        """Ask ``oauth_client``'s provider what its IMAP server takes a token with; ``None`` when it offers no IMAP.

        The provider owns the scope (:meth:`imap_access`): Gmail's is
        ``https://mail.google.com/``. A token without it logs in nowhere, so a
        client whose provider declares no IMAP access cannot serve a mailbox. A
        password, issued by no client, needs no scope.
        """

        if oauth_client is None:
            return ()
        access = cls.imap_access(oauth_client)
        return None if access is None else access.scopes

    def credential_blocker(self, credential: Credential) -> str | None:
        """Return :meth:`credential_blockers`' answer for one credential."""

        return self.credential_blockers([credential])[0]

    def credential_blockers(self, credentials: Sequence[Credential]) -> list[str | None]:
        """Admit a username/password login, or an OAuth account this mailbox reads with that no other channel reads.

        An OAuth account qualifies only as a grant of the client the channel's
        vendor names that holds its provider's IMAP scope
        (``Integration.readable_credentials``), so a token is never sent to another
        provider's server, nor one the server would refuse. One account is one
        mailbox: an account (by its credential, or any credential of its external
        account) another connected IMAP channel signs in with is "Already
        connected", as a Google calendar's is. One pass answers every credential.
        """

        oauth = [credential for credential in credentials if credential.kind == CredentialKind.OAUTH]
        readable = {id(credential) for credential in self.bridge.readable_credentials(oauth)} if oauth else set()
        taken_credentials, taken_accounts = self._signed_in_elsewhere() if oauth else (set(), set())
        reasons: list[str | None] = []
        for credential in credentials:
            if credential.kind == CredentialKind.BASIC_AUTH:
                reasons.append(None)
            elif credential.kind != CredentialKind.OAUTH:
                reasons.append(f"IMAP cannot sign in with a {CredentialKind(credential.kind).label} credential.")
            elif id(credential) not in readable:
                reasons.append("This account cannot read this mailbox; connect it again with mail access.")
            elif credential.pk in taken_credentials or credential.external_account_id in taken_accounts:
                reasons.append("Already connected")
            else:
                reasons.append(None)
        return reasons

    def admit_credential(self, credential: Credential) -> None:
        """Admit by :meth:`credential_blocker` under the credential's row lock, held to the caller's commit.

        Integrate asks on every attachment, so one account is one mailbox on
        every path: two racing attachments of one account serialize, and the
        second is refused "Already connected".
        """

        with system_context(reason="messaging_integrate_imap.admit_credential"), transaction.atomic():
            if credential.pk is not None:
                type(credential).objects.lock_if_supported().get(pk=credential.pk)
            super().admit_credential(credential)

    def _signed_in_elsewhere(self) -> tuple[set[int], set[int]]:
        """Return the credentials and accounts another connected IMAP channel signs in with, read structurally."""

        channels = (
            type(self.bridge)._base_manager.filter(backend_class=self.key)
            .exclude(lifecycle=type(self.bridge).Lifecycle.DISCONNECTED)
        )
        if self.bridge.pk is not None:
            channels = channels.exclude(pk=self.bridge.pk)
        pairs = list(channels.values_list("credential_id", "account_id"))
        return {pk for pk, _ in pairs if pk is not None}, {pk for _, pk in pairs if pk is not None}

    @staticmethod
    def login_credential_name(display_name: str, channel_id: str) -> str:
        """Return the name of a channel's own username/password credential, unique to the channel."""

        suffix = f" ({channel_id})"
        prefix = f"IMAP - {display_name}"
        return f"{prefix[: _CREDENTIAL_NAME_MAX_LENGTH - len(suffix)]}{suffix}"

    def __init__(self, integration: object) -> None:
        """Bind to the channel row and start with no in-run paging state."""

        super().__init__(integration)
        self._client: IMAPClient | None = None
        self._selected = ""
        self._login_name = ""
        self._work: deque[_MailboxWork] | None = None
        self._own_addresses: frozenset[str] = frozenset()
        self._stream_identity: tuple[str, int] | None = None
        self._cursor: dict[str, Any] = {}
        self._credential: Any = None
        self._external_account: Any = None
        self._deadline: float | None = None

    def _load_credentials(self) -> None:
        """Reload transport authentication for each extraction page or preview."""

        self._credential = self.bridge.fresh_credential()
        self._external_account = self._credential.external_account if self._credential is not None else None

    def extract(self, stream: Any, page_bound: int, *, deadline: float | None = None) -> StreamPage:
        """Fetch one complete page; a budget stop leaves the durable cursor unchanged."""

        self._deadline = deadline
        try:
            self._timeout()
            self._load_credentials()
            identity = (stream.partition, stream.generation)
            if self._stream_identity != identity:
                self._stream_identity = identity
                self._cursor = deepcopy(stream.cursor)
                with _server_step(stream.partition, "listing messages"):
                    self._work = self._discover(stream.partition)
            batch_size = min(max(1, page_bound), self._batch_size())
            while self._work:
                self._timeout()
                work = self._work[0]
                chunk = work.take(batch_size)
                if not chunk:
                    self._work.popleft()
                    continue
                with _server_step(work.name, "fetching messages"):
                    messages = self._fetch_chunk(work, chunk)
                answered = {
                    int(message.metadata["uid"])
                    for message in messages
                    if isinstance(message.metadata, dict) and message.metadata.get("uid") is not None
                }
                self._confirm_expunged(
                    work.name,
                    work.uidvalidity,
                    set(chunk) - answered,
                    retry_hint="Retry the sync before advancing its cursor.",
                )
                self._cursor.update(uidvalidity=work.uidvalidity, last_uid=chunk[-1])
                if messages:
                    return StreamPage(records=messages, cursor=deepcopy(self._cursor), exhausted=not work.uids)
            return StreamPage(records=(), cursor=deepcopy(self._cursor), exhausted=True)
        except _DeadlineReached:
            # Discovery mutates _cursor and take() consumes UIDs before FETCH.
            # Rebuild both from the last committed page, never from an aborted plan.
            self._stream_identity = None
            self._work = None
            self._cursor = deepcopy(stream.cursor)
            self.close()
            return StreamPage(records=(), cursor=deepcopy(stream.cursor), exhausted=False)

    def _sample_mailbox(self, mailbox: str, *, uidvalidity: int | None = None) -> int:
        """Open an explicitly selected configured folder read-only and pin its epoch."""

        client = self._client if self._client is not None else self._connect()
        if not mailbox or mailbox not in self._select_mailboxes(client):
            raise ValidationError("Choose a mailbox included in this channel's configuration.")
        self._select(mailbox)
        current = int(client.folder_status(mailbox, [b"UIDVALIDITY"])[b"UIDVALIDITY"])
        if uidvalidity is not None and current != uidvalidity:
            raise ValidationError("The mailbox UID identity changed. Preview the messages again.")
        return current

    def preview_sample(self, request: ImapSamplePreviewRequest) -> ImapSamplePreview:
        """Read one page from a UID-frozen mailbox selection without moving its cursor."""

        if not 1 <= request.limit <= MAX_SAMPLE_MESSAGES:
            raise ValidationError(f"Choose a sample limit between 1 and {MAX_SAMPLE_MESSAGES}.")
        if request.all_dates:
            if request.since is not None or request.before is not None:
                raise ValidationError("Do not combine all-dates preview with a date window.")
            criteria: list[Any] = []
        else:
            if request.since is None or request.before is None or not 0 < (request.before - request.since).days <= 366:
                raise ValidationError("Choose a positive date window of at most one year.")
            criteria = ["SINCE", request.since, "BEFORE", request.before]
        continuation = any(
            value is not None
            for value in (
                request.uidvalidity,
                request.upper_uid,
                request.before_uid,
                request.total_count,
            )
        )
        if continuation and (
            request.uidvalidity is None
            or request.uidvalidity <= 0
            or request.upper_uid is None
            or request.upper_uid < 0
            or request.before_uid is None
            or not 0 < request.before_uid <= request.upper_uid
            or request.total_count is None
            or request.total_count < 0
        ):
            raise ValidationError("Preview this mailbox scope again before loading its next page.")
        self._deadline = None
        self._load_credentials()
        try:
            current_uidvalidity = self._sample_mailbox(
                request.mailbox,
                uidvalidity=request.uidvalidity,
            )
            client = self._client_or_fail()
            status = client.folder_status(request.mailbox, [b"UIDNEXT"])
            current_upper_uid = self._uidnext(request.mailbox, status) - 1
            snapshot_upper_uid = current_upper_uid if request.upper_uid is None else request.upper_uid
            if snapshot_upper_uid > current_upper_uid:
                raise ValidationError("The mailbox snapshot is no longer available. Preview it again.")
            page_upper_uid = (
                min(snapshot_upper_uid, request.before_uid - 1)
                if request.before_uid is not None
                else snapshot_upper_uid
            )
            found = sorted(self._search_uids(1, page_upper_uid, criteria), reverse=True)
            chosen = found[: request.limit]
            rows = client.fetch(chosen, [b"BODY.PEEK[HEADER]", b"FLAGS", b"RFC822.SIZE"]) if chosen else {}
            answered = {uid: item for uid in chosen if (item := rows.get(uid)) is not None and b"BODY[HEADER]" in item}
            self._report_unanswered(request.mailbox, chosen, answered, phase="sample header fetch")
            confirmed_expunged = self._confirm_expunged(
                request.mailbox,
                current_uidvalidity,
                set(chosen) - set(answered),
                retry_hint="Retry the preview before advancing its page.",
            )
            total_count = len(found) if request.total_count is None else request.total_count
            next_before_uid = chosen[-1] if len(found) > len(chosen) else None
            messages = []
            for uid in chosen:
                item = answered.get(uid)
                if item is None:
                    continue
                raw = bytes(item[b"BODY[HEADER]"])
                if len(raw) > 1_000_000:
                    raise ValidationError("A message header is too large to preview safely.")
                header = BytesHeaderParser(policy=policy.default).parsebytes(raw)
                messages.append(
                    ImapSampleMessage(
                        uid=uid,
                        subject=str(header.get("Subject", "")),
                        sender=str(header.get("From", "")),
                        sent_at=str(header.get("Date", "")),
                        size=int(item.get(b"RFC822.SIZE", 0)),
                        flags=sorted(_text(flag) for flag in item.get(b"FLAGS", ())),
                    )
                )
            self._sample_mailbox(request.mailbox, uidvalidity=current_uidvalidity)
            return ImapSamplePreview(
                mailbox=request.mailbox,
                uidvalidity=current_uidvalidity,
                upper_uid=snapshot_upper_uid,
                total_count=max(total_count - len(confirmed_expunged), 0),
                next_before_uid=next_before_uid,
                messages=messages,
            )
        except CursorInvalid as error:
            raise ValidationError("The mailbox UID identity changed. Preview the messages again.") from error
        finally:
            self.close()

    def fetch_sample(
        self,
        *,
        mailbox: str,
        uidvalidity: int,
        uids: list[int],
    ) -> tuple[list[ParsedMessage], list[int], bool]:
        """Fetch the explicit UID set without touching the regular discovery/cursor path."""

        if type(uidvalidity) is not int or uidvalidity <= 0:
            raise ValidationError("Preview the mailbox before importing its messages.")
        if not uids or len(uids) > MAX_SAMPLE_MESSAGES or any(type(uid) is not int or uid <= 0 for uid in uids):
            raise ValidationError(f"Select between 1 and {MAX_SAMPLE_MESSAGES} positive message UIDs.")
        if len(set(uids)) != len(uids):
            raise ValidationError("Select each message UID once.")
        requested = sorted(uids)
        self._deadline = None
        self._load_credentials()
        try:
            self._sample_mailbox(mailbox, uidvalidity=uidvalidity)
            self._own_addresses = self.own_addresses()
            client = self._client_or_fail()
            prior = client.fetch(requested, [b"FLAGS", b"RFC822.SIZE"])
            if sum(int(item.get(b"RFC822.SIZE", 0)) for item in prior.values()) > MAX_SAMPLE_BYTES:
                raise ValidationError("The selected messages exceed 64 MB. Select a smaller sample.")
            work = _MailboxWork(name=mailbox, uidvalidity=uidvalidity)
            messages = self._fetch_chunk(work, requested)
            self._sample_mailbox(mailbox, uidvalidity=uidvalidity)
            after = self._client_or_fail().fetch(requested, [b"FLAGS"])
            unchanged = set(prior) == set(after) and all(
                set(prior[uid].get(b"FLAGS", ())) == set(after[uid].get(b"FLAGS", ())) for uid in prior
            )
            imported = sorted(int(message.metadata["uid"]) for message in messages)
            return messages, imported, unchanged
        except CursorInvalid as error:
            raise ValidationError("The mailbox UID identity changed. Preview the messages again.") from error
        finally:
            self.close()

    def streams(self, *, deadline: float | None = None) -> tuple[StreamDefinition, ...]:
        """Declare one event-feed partition per mailbox."""

        self._deadline = deadline
        try:
            self._timeout()
            self._load_credentials()
            client = self._connect()
            names = sorted(self._select_mailboxes(client))
            return tuple(self.mailbox_stream(name) for name in names)
        except _DeadlineReached:
            self._report_progress(
                "syncing", "IMAP mailbox discovery unfinished; resuming next run after its time budget",
                budget_exhausted=True,
            )
            self.close()
            return ()

    @staticmethod
    def mailbox_stream(name: str) -> StreamDefinition:
        """Declare one mailbox's event feed."""

        return StreamDefinition(key="messages", partition=name)


    def _report_progress(self, stage: str, message: str, **details: Any) -> None:
        """Publish IMAP-specific progress through the current bridge."""

        bridge = current_progress_bridge()
        if bridge is None:
            return
        bridge.report_progress(stage, message=message, details={"backend": self.key, **details})

    # --- discovery ---

    def prepare_new_mail_boundary(self) -> ImapDeliveryBoundary:
        """Snapshot each selected mailbox's epoch and its last allocated UID.

        The read-only STATUS/SELECT pair pins each mailbox epoch and captures its
        next allocatable UID. All remote IO finishes here; the channel row then
        selects retained intent and installs the boundaries under its own lock.
        """

        self._deadline = None
        self._load_credentials()
        try:
            client = self._connect()
            source_identity = self._source_identity_digest()
            selected = self._select_mailboxes(client)
            if not selected:
                raise ImapError("The IMAP channel has no selectable mailboxes.")
            snapshot: dict[str, dict[str, int]] = {}
            for name in selected:
                status = client.folder_status(name, [b"UIDVALIDITY", b"UIDNEXT"])
                uidvalidity = int(status[b"UIDVALIDITY"])
                uidnext = self._uidnext(name, status)
                selected_status = client.select_folder(name, readonly=True)
                self._selected = name
                selected_uidvalidity = int(selected_status[b"UIDVALIDITY"])
                if selected_uidvalidity != uidvalidity:
                    raise ImapError(
                        f"IMAP mailbox {name!r} changed UIDVALIDITY while setting its new-mail starting point."
                    )
                snapshot[name] = {
                    "uidvalidity": uidvalidity,
                    "last_uid": max(uidnext - 1, 0),
                }
        finally:
            self.close()
        return ImapDeliveryBoundary(source_identity, snapshot, (), True)

    def _discover(self, name: str) -> deque[_MailboxWork]:
        """Plan the selected partition after validating its mailbox epoch."""

        client = self._client if self._client is not None else self._connect()
        self._own_addresses = self.own_addresses()
        boundary = self.bridge.imap_delivery_boundary()
        new_only = bool(boundary)
        if new_only and boundary.get("source_identity") != self._source_identity_digest():
            raise ImapError("The IMAP account changed. Pause the channel and set the starting point again.")
        selection = boundary.get("mailbox_selection", ())
        if new_only and sorted(selection) != sorted(self._select_mailboxes(client)):
            raise ImapError("The selected IMAP mailboxes changed. Pause the channel and set the starting point again.")
        status = self._request(partial(client.folder_status, name, [b"UIDVALIDITY", b"UIDNEXT"]))
        uidvalidity = int(status[b"UIDVALIDITY"])
        uidnext = self._uidnext(name, status)
        retained = self._cursor.get("uidvalidity")
        if retained is not None and int(retained) != uidvalidity:
            self._invalidate_cursor(name, uidvalidity=uidvalidity, uidnext=uidnext)
        last_uid = int(self._cursor.get("last_uid", max(0, uidnext - 1) if new_only else 0))
        self._cursor.update(uidvalidity=uidvalidity, last_uid=last_uid)
        if last_uid and uidnext <= last_uid + 1:
            return deque()
        self._select(name, expected_uidvalidity=uidvalidity)
        # Mail delivered after the STATUS above lies past UIDNEXT; the next run plans it.
        uids = self._search_uids(last_uid + 1, uidnext - 1)
        self._report_progress("discovering", "Planned IMAP mailbox sync", mailbox=name, queued_messages=len(uids))
        return deque([_MailboxWork(name=name, uidvalidity=uidvalidity, uids=uids)])

    def _search_uids(self, lower: int, upper: int, criteria: Sequence[Any] = ()) -> list[int]:
        """Return the ascending UIDs in ``lower..upper`` of the selected mailbox matching ``criteria``.

        A full mailbox answers one SEARCH with more UIDs than imaplib reads in a
        line, so the range is searched in ``_SEARCH_UID_WINDOW`` windows. A
        reversed range is empty rather than sent: IMAP treats ``n:m`` with
        ``m < n`` as inclusive. Each answer is clipped to the window it was asked for.
        """

        client = self._client_or_fail()
        found: list[int] = []
        for start in range(lower, upper + 1, _SEARCH_UID_WINDOW):
            end = min(start + _SEARCH_UID_WINDOW - 1, upper)
            answer = (
                int(uid) for uid in self._request(partial(client.search, ["UID", f"{start}:{end}", *criteria]))
            )
            found.extend(sorted(uid for uid in answer if start <= uid <= end))
        return found

    def _invalidate_cursor(self, name: str, *, uidvalidity: int, uidnext: int | None = None) -> None:
        """Force a new epoch while preserving a future-only exclusion of history."""

        self._selected = ""
        cursor: dict[str, Any] = {}
        if self.bridge.imap_delivery_boundary():
            if uidnext is None:
                uidnext = self._uidnext(
                    name, self._request(partial(self._client_or_fail().folder_status, name, [b"UIDNEXT"])),
                )
            cursor = {"uidvalidity": uidvalidity, "last_uid": max(0, uidnext - 1)}
        raise CursorInvalid(cursor=cursor)

    def _select_mailboxes(self, client: IMAPClient) -> list[str]:
        """Return the mailbox names this channel syncs.

        An explicit ``config["mailboxes"]`` list wins verbatim (a missing name
        fails the run loudly rather than being skipped silently). Otherwise the
        ``\\All`` special-use folder alone when the server advertises one — it
        already contains every non-junk message once — else every selectable
        folder minus junk/trash/drafts. An operator's ``config["skip_mailboxes"]``
        outranks the ``\\All`` preference, so even Gmail's archive can be skipped.
        """

        config = self.bridge.config
        explicit = [str(name) for name in (config.get("mailboxes") or []) if str(name)]
        if explicit:
            return explicit
        skip_names = {str(name).casefold() for name in (config.get("skip_mailboxes") or [])}
        all_folder: str | None = None
        selected: list[str] = []
        for raw_flags, delimiter, name in self._request(client.list_folders):
            flags = {_text(flag).casefold() for flag in raw_flags}
            if "\\noselect" in flags:
                continue
            leaf = name.rsplit(_text(delimiter), 1)[-1] if delimiter else name
            if name.casefold() in skip_names or leaf.casefold() in skip_names:
                continue
            if flags & _SKIP_SPECIAL_USE:
                continue
            if "\\all" in flags:
                all_folder = name
                continue
            if name.casefold() in _SKIP_FOLDER_NAMES or leaf.casefold() in _SKIP_FOLDER_NAMES:
                continue
            selected.append(name)
        return [all_folder] if all_folder is not None else selected

    # --- fetching ---

    def _fetch_chunk(self, work: _MailboxWork, uids: list[int]) -> list[ParsedMessage]:
        """Fetch and parse one chunk: pin the mailbox, size-screen, budgeted body pulls."""

        self._select(work.name, expected_uidvalidity=work.uidvalidity)
        self._report_progress(
            "syncing",
            "Fetching IMAP message batch",
            mailbox=work.name,
            batch_size=len(uids),
            uid_start=uids[0] if uids else None,
            uid_end=uids[-1] if uids else None,
            remaining_in_mailbox=len(work.uids),
        )
        config = self.bridge.config
        max_bytes = int(config.get("max_message_bytes") or _DEFAULT_MAX_MESSAGE_BYTES)
        batch_bytes = int(config.get("max_batch_bytes") or _DEFAULT_MAX_BATCH_BYTES)
        sizes = self._with_retry(
            work.name,
            lambda: self._client_or_fail().fetch(uids, [b"RFC822.SIZE"]),
            expected_uidvalidity=work.uidvalidity,
        )
        self._report_unanswered(work.name, uids, sizes, phase="size screen")
        small = [uid for uid in uids if uid in sizes and int(sizes[uid].get(b"RFC822.SIZE", 0)) <= max_bytes]
        small_set = set(small)
        oversized = [uid for uid in uids if uid in sizes and uid not in small_set]
        messages: list[ParsedMessage] = []
        for run in _byte_budget_runs(small, sizes, batch_bytes):
            data = self._with_retry(
                work.name,
                partial(self._fetch_bodies, run),
                expected_uidvalidity=work.uidvalidity,
            )
            self._report_unanswered(work.name, run, data, phase="body fetch")
            messages.extend(self._parse_fetched(work, data, body_key=b"BODY[]"))
        if oversized:
            data = self._with_retry(
                work.name,
                lambda: self._client_or_fail().fetch(
                    oversized, [b"BODY.PEEK[HEADER]", b"FLAGS", b"INTERNALDATE", b"RFC822.SIZE"]
                ),
                expected_uidvalidity=work.uidvalidity,
            )
            self._report_unanswered(work.name, oversized, data, phase="header fetch")
            messages.extend(self._parse_fetched(work, data, body_key=b"BODY[HEADER]", truncated=True))
        return messages

    @staticmethod
    def _uidnext(mailbox: str, status: dict[bytes, Any]) -> int:
        """Require the server's next allocatable UID for safe mailbox boundaries."""

        try:
            uidnext = int(status[b"UIDNEXT"])
            if uidnext < 1:
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise ImapError(
                f"IMAP mailbox {mailbox!r} did not report a valid UIDNEXT. "
                "Check the server's IMAP STATUS support, then retry."
            ) from error
        return uidnext

    def _confirm_expunged(
        self,
        mailbox: str,
        uidvalidity: int,
        unanswered: set[int],
        *,
        retry_hint: str,
    ) -> set[int]:
        """Permit advancing only when every unanswered UID is confirmed absent."""

        still_present = self._present_uids(mailbox, uidvalidity, sorted(unanswered))
        if still_present:
            raise ImapError(
                f"IMAP mailbox {mailbox!r} still contains UID(s) that its FETCH did not answer: "
                f"{sorted(still_present)[:20]}. {retry_hint}"
            )
        return unanswered

    def _present_uids(self, mailbox: str, uidvalidity: int, uids: list[int]) -> set[int]:
        """Return unanswered UIDs that still exist in the planned mailbox epoch."""

        if not uids:
            return set()

        def search() -> set[int]:
            client = self._client_or_fail()
            current = int(self._request(partial(client.folder_status, mailbox, [b"UIDVALIDITY"]))[b"UIDVALIDITY"])
            if current != uidvalidity:
                self._invalidate_cursor(mailbox, uidvalidity=current)
            sequence = ",".join(str(uid) for uid in uids)
            return {int(uid) for uid in self._request(partial(client.search, ["UID", sequence]))} & set(uids)

        return self._with_retry(mailbox, search)

    def _fetch_bodies(self, run: list[int]) -> dict[int, dict[bytes, Any]]:
        """Pull one byte-budgeted run of full bodies (flags and receipt time ride along)."""

        return self._client_or_fail().fetch(run, [b"BODY.PEEK[]", b"FLAGS", b"INTERNALDATE"])

    def _parse_fetched(
        self,
        work: _MailboxWork,
        data: dict[int, dict[bytes, Any]],
        *,
        body_key: bytes,
        truncated: bool = False,
    ) -> list[ParsedMessage]:
        """Parse one fetch response; any parser failure lands via the fallback envelope.

        Per-message isolation is deliberately broad: an unlisted parser error that
        aborted the page would keep the cursor on that UID and stall the mailbox on
        every later poll. Worker cancellation is not a parser failure and propagates.
        """

        messages: list[ParsedMessage] = []
        for uid in sorted(data):
            self._timeout()
            item = data[uid]
            raw = item.get(body_key)
            if raw is None:
                logger.warning("imap sync %r: UID %s answered without %s.", work.name, uid, body_key.decode())
                continue
            flags = tuple(item.get(b"FLAGS", ()))
            internal_date = item.get(b"INTERNALDATE")
            messages.append(
                parse_message_or_fallback(
                    bytes(raw),
                    mailbox=work.name,
                    uid=int(uid),
                    uidvalidity=work.uidvalidity,
                    flags=flags,
                    internal_date=internal_date,
                    own_addresses=self._own_addresses,
                    truncated_bytes=int(item[b"RFC822.SIZE"]) if truncated else None,
                )
            )
        return messages

    @staticmethod
    def _report_unanswered(mailbox: str, requested: list[int], answered: dict[int, Any], *, phase: str) -> None:
        """Log UIDs a fetch did not answer — usually expunged, but never silent.

        Before advancing, the caller confirms missing UIDs with an exact UID
        search. Confirmed expunges may advance; a UID that still exists fails the
        sync with its cursor unchanged. This stage log identifies which FETCH
        response was incomplete when that failure is investigated.
        """

        missing = [uid for uid in requested if uid not in answered]
        if missing:
            logger.warning(
                "imap sync %r: %d UID(s) unanswered at the %s (expunged or server hiccup): %s",
                mailbox,
                len(missing),
                phase,
                missing[:20],
            )

    def _with_retry(
        self,
        mailbox: str,
        operation: Callable[[], _T],
        *,
        expected_uidvalidity: int | None = None,
    ) -> _T:
        """Run one server operation, reconnecting and retrying once on transport loss."""

        try:
            return self._request(operation)
        except _TRANSIENT_ERRORS:
            self.close()
            self._timeout()
            self._connect()
            self._select(mailbox, expected_uidvalidity=expected_uidvalidity)
            return self._request(operation)

    # --- connection ---

    def _timeout(self) -> float:
        """Bound the native client timeout by the remaining extraction budget."""

        timeout = float(self.bridge.config.get("timeout") or _DEFAULT_TIMEOUT_SECONDS)
        if self._deadline is not None:
            remaining = self._deadline - monotonic()
            if remaining <= 0:
                raise _DeadlineReached
            timeout = min(timeout, remaining)
        return timeout

    def _request(self, operation: Callable[[], _T]) -> _T:
        """Admit one IMAP command and distinguish budget expiry from transport loss."""

        timeout = self._timeout()
        if self._client is not None:
            self._client.socket().settimeout(timeout)
        try:
            return operation()
        except TimeoutError as error:
            if self._deadline is not None and monotonic() >= self._deadline:
                raise _DeadlineReached from error
            raise

    def test_connection(self) -> str:
        """Dial, secure, log in, and log out again — the operator's connection test.

        The same path a sync takes up to its first mailbox, so a wrong host,
        a refused TLS handshake, or a rejected password surfaces here with the
        ``ImapError`` the sync would have recorded, instead of only in the
        worker log after the next poll.
        """

        self._deadline = None
        self._load_credentials()
        client = self._open()
        try:
            username = self._login(client)
        finally:
            self._client = client
            self.close()
        return f"Signed in to {self._host()} as {username}."

    def _connect(self) -> IMAPClient:
        """Open, secure, and authenticate the IMAP session from config + credential."""

        client = self._open()
        try:
            self._login_name = self._login(client)
        except BaseException:
            self.close()
            raise
        self._client = client
        self._selected = ""
        return client

    def server(self, credential: Credential | None) -> tuple[str, int | None, str]:
        """Return the ``(host, port, security)`` a sign-in with ``credential`` reads.

        An OAuth account whose provider declares IMAP access reads the provider's
        server over implicit TLS on IMAP's TLS port (:meth:`imap_access`): the token
        is the provider's, and so is the server it goes to, whatever the channel's
        config holds. Any other sign-in reads the typed ``host``, ``port`` and
        ``security``, and refuses a missing host or an unknown mode.
        """

        if (
            credential is not None
            and credential.kind == CredentialKind.OAUTH
            and (access := self.imap_access(credential.oauth_client)) is not None
        ):
            return access.host, None, "ssl"
        config = self.bridge.config
        host = str(config.get("host") or "").strip()
        if not host:
            raise ImapError("An IMAP host is required.")
        security = str(config.get("security") or "ssl")
        if security not in ("ssl", "starttls", "plain"):
            raise ImapError(f"Unknown IMAP security mode {security!r}.")
        return host, int(config["port"]) if config.get("port") else None, security

    def _host(self) -> str:
        """Return the host the loaded sign-in reads (:meth:`server`), for operator messages."""

        return self.server(self._credential)[0]

    def _open(self) -> IMAPClient:
        """Dial and secure the transport the sign-in reads (:meth:`server`); authentication is :meth:`_login`."""

        host, port, security = self.server(self._credential)
        self._check_host(host, port)
        context = ssl.create_default_context() if security in ("ssl", "starttls") else None
        try:
            client = self._request(partial(
                self.client_class,
                host,
                port=port,
                ssl=security == "ssl",
                ssl_context=context if security == "ssl" else None,
                timeout=self._timeout(),
            ))
            # IMAPClient's default converts INTERNALDATE to *naive local* time; the
            # parser needs the aware server-declared offset, so times stay honest on
            # any host timezone.
            self._client = client
            client.normalise_times = False
            if security == "starttls":
                self._request(partial(client.starttls, context))
        except _TRANSIENT_ERRORS as error:
            self.close()
            logger.exception("IMAP connection to %s failed.", host)
            raise ImapError(
                f"IMAP connection to {host} failed. Check the host, port, and security settings."
            ) from error
        except BaseException:
            self.close()
            raise
        return client

    def _check_host(self, host: str, port: int | None) -> None:
        """Judge the host through the shared outbound-address owner, resolving it within the backend's timeout.

        ``integrate.net`` owns the policy; ``allow_private=True`` is its
        operator-configured-connection mode — self-hosted mail on a private
        network works, metadata/link-local escapes are still refused. The client
        then dials the hostname (TLS verification needs the name), so the
        resolve-then-connect gap stays open here, as it does for any non-HTTP
        transport without an IP-pinning layer; that dial's own lookup is the
        operating system's, unbounded by this timeout.
        """

        try:
            addresses = resolved_addresses(host, port, timeout=self._timeout())
        except ValidationError:
            raise ImapError(f"IMAP host {host!r} could not be resolved.") from None
        for address in addresses:
            if is_unsafe_address(address, allow_private=True):
                raise ImapError(f"IMAP host {host!r} resolves to a forbidden address.")

    def _select(self, name: str, *, expected_uidvalidity: int | None = None) -> None:
        """SELECT ``name`` read-only unless it is already the session's folder.

        IMAP FETCH is stateful — it reads the *currently selected* folder, and
        discovery leaves the last-planned mailbox selected — so every chunk pins
        its own mailbox before fetching.
        """

        if self._selected == name:
            return
        status = self._request(partial(self._client_or_fail().select_folder, name, readonly=True))
        self._selected = name
        if expected_uidvalidity is not None and int(status[b"UIDVALIDITY"]) != expected_uidvalidity:
            self._invalidate_cursor(name, uidvalidity=int(status[b"UIDVALIDITY"]))

    def _login(self, client: IMAPClient) -> str:
        """Authenticate with the channel credential (LOGIN or XOAUTH2); return the login name.

        The server's refusal becomes an ``ImapError`` naming the login and the
        host — the one line an operator needs to fix a rotated or mistyped
        password — while the password itself never leaves this frame.
        """

        credential = self._credential
        if credential is None:
            raise ImapError("An IMAP channel requires a credential.")
        if credential.kind == CredentialKind.BASIC_AUTH:
            username = self.login_name(credential)
            password = str(credential.reveal().get("password", ""))
            self._authenticate(username, partial(client.login, username, password))
            return username
        if credential.kind == CredentialKind.OAUTH:
            credential.ensure_fresh()
            username = self.login_name(credential)
            if not username:
                raise ImapError("An OAuth IMAP login needs a username (config or connected account email).")
            self._authenticate(username, partial(client.oauth2_login, username, credential.secret_value()))
            return username
        raise ImapError(f"IMAP cannot authenticate with a {credential.kind} credential.")

    def login_name(self, credential: Credential) -> str:
        """Return the name ``credential`` signs in as, the one owner of its precedence.

        The configured ``username`` first; for a password, the username stored
        beside it (IMAP login names and mailbox addresses differ on plenty of
        self-hosted servers); then the connected account's email.
        """

        if configured := self._configured_username():
            return configured
        if credential.kind == CredentialKind.BASIC_AUTH and (stored := str(credential.reveal().get("username", ""))):
            return stored
        account = credential.external_account
        return str(account.email or "").strip() if account is not None else ""

    def _authenticate(self, username: str, login: Callable[[], Any]) -> None:
        """Run one login call, translating the server's refusal to the operator message."""

        try:
            self._request(login)
        except LoginError as error:
            logger.exception("IMAP login failed for %r at %s.", username, self._host())
            raise ImapError(
                f"IMAP login failed for {username!r} at {self._host()}. Check the account credentials."
            ) from error

    def _configured_username(self) -> str:
        """Return the operator-configured login username, or ``""``."""

        return str(self.bridge.config.get("username") or "").strip()

    def source_identity(self, credential: Credential) -> str:
        """Return a non-secret binding for the mailbox a sign-in with ``credential`` reads: its server and login name.

        Password and OAuth material do not participate: rotating a credential for
        the same login keeps the boundary. :meth:`login_name` owns the name and
        :meth:`server` the server, so a host, login or transport change asks the
        operator to set the starting point again. A switch between a password and
        an account reads the same mailbox under another binding, and the switch
        rebinds a held boundary to it (``ImapChannelSampling``).
        """

        host, port, security = self.server(credential)
        identity = "\0".join((host.casefold(), str(port or ""), security.casefold(), self.login_name(credential)))
        return sha256(identity.encode("utf-8")).hexdigest()

    def _source_identity_digest(self) -> str:
        """Return :meth:`source_identity` for the loaded sign-in."""

        if self._credential is None:
            raise ImapError("An IMAP channel requires a credential.")
        return self.source_identity(self._credential)

    def _account_email(self) -> str:
        """Return the connected external account's email, or ``""``."""

        account = self._external_account
        if account is None:
            return ""
        return str(account.email or "").strip()

    def own_addresses(self) -> frozenset[str]:
        """Return the account's own addresses by spelling key, as direction compares them (``parse_message``).

        Live sync and the offline mbox import classify direction alike, so this
        loads the credentials itself and never connects. Whether an address is
        the account's own is a same-address question, so any spelling of it
        counts (``Handle.spelling_key_of``); a configured address may carry a
        display name, and a username that is no address counts for nothing.
        """

        self._load_credentials()
        credential = self._credential
        material = credential.reveal() if credential is not None else {}
        candidates = [str(value) for value in (self.bridge.config.get("own_addresses") or [])]
        candidates += (self._configured_username(), self._account_email(), str(material.get("username", "")))
        email = Handle.Platform.EMAIL
        return frozenset(key for value in candidates if (key := Handle.spelling_key_of(email, parseaddr(value)[1])))

    def _batch_size(self) -> int:
        """Return the per-call fetch batch size (bounded below by one)."""

        return max(1, int(self.bridge.config.get("batch_size") or _DEFAULT_BATCH_SIZE))

    def _client_or_fail(self) -> IMAPClient:
        """Return the live session (reconnected by the retry wrapper when lost)."""

        if self._client is None:
            return self._connect()
        return self._client

    def close(self) -> None:
        """Bound LOGOUT by the budget; expired sessions close without another command."""

        if self._client is None:
            return
        client = self._client
        logged_out = False
        try:
            self._request(client.logout)
            logged_out = True
        except (_DeadlineReached, OSError, EOFError, IMAPClientError):
            pass
        finally:
            self._client = None
            self._selected = ""
            self._login_name = ""
            # Successful logout closes the socket. On failure, including worker
            # cancellation, local cleanup runs without suppressing cancellation.
            if not logged_out:
                try:
                    client.shutdown()
                except (OSError, EOFError):
                    pass


@contextmanager
def _server_step(mailbox: str, action: str) -> Iterator[None]:
    """Name the mailbox and step of a sync that the server failed, as an operator-safe ``ImapError``.

    The server's own reply stays in the worker log with the traceback: it is
    vendor text, which sync telemetry never shows.
    """

    try:
        yield
    except _TRANSIENT_ERRORS as error:
        raise ImapError(
            f"The connection to the IMAP server dropped while {action} in mailbox {mailbox!r}. "
            "The next sync retries."
        ) from error
    except IMAPClientError as error:
        raise ImapError(
            f"The IMAP server refused a command, or sent a reply that could not be read, while {action} "
            f"in mailbox {mailbox!r}. The worker log has the server's reply."
        ) from error


def _byte_budget_runs(uids: list[int], sizes: dict[int, dict[bytes, Any]], budget: int) -> list[list[int]]:
    """Split UIDs into runs whose cumulative RFC822.SIZE stays inside one fetch budget.

    ``batch_size`` bounds the count; this bounds the bytes, so two hundred
    near-cap messages cannot buffer gigabytes inside a single FETCH response. A
    single message larger than the budget still fetches alone — the per-message
    cap is ``max_message_bytes``, screened before this.
    """

    runs: list[list[int]] = []
    current: list[int] = []
    total = 0
    for uid in uids:
        size = int(sizes[uid].get(b"RFC822.SIZE", 0))
        if current and total + size > budget:
            runs.append(current)
            current = []
            total = 0
        current.append(uid)
        total += size
    if current:
        runs.append(current)
    return runs


def _text(value: object) -> str:
    """Return an IMAP token (bytes on the wire, str from some servers) as text."""

    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)
