"""Slack event-feed partitions: serial, bounded polling over ``slack_sdk``.

Each conversation's ``SyncStream.cursor`` retains a history watermark/page
cursor and a bounded per-thread reply watermark::

    {
        "conversation": {
            "last_ts": "1784700000.000100",
            "history": {
                "cursor": "next-page",
                "oldest": "1784700000.000100",
                "last_ts": "1784700010.000100",
            },
        },
        "threads": {"1784700000.000100": "1784700005.000100"},
    }

``conversations.history`` is newest-first, so a page cursor is persisted before
the conversation watermark advances: a crash may replay an ingested page but can
never skip an older one. ``conversations.replies`` is earliest-first, allowing
each active thread's watermark to advance after every bounded slice. Thread
parents whose parent/latest-reply timestamp falls outside ``backfill_days`` are
pruned, which bounds the independent late-reply rescan.

A conversation discovery lists but Slack refuses to read
(``_UNREADABLE_CONVERSATION_ERRORS``: a DM or channel the token can see but no
longer read) is skipped for the poll and its refusal kept as
``conversation.unreadable``; its watermarks stay, so reading resumes where it
stopped once access returns. A thread whose parent was deleted leaves the reply
rescan. Token-wide refusals (``REFUSED_TOKEN_ERRORS``) still fail the poll as
:class:`SlackTokenRefused`, which only the operator repairs. A rate limit the
SDK's retries did not outlast, a Slack server error and a failed transport (a
read timeout, a reset connection) fail it transiently
(:func:`slack_failure`), so a later sync retries.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic, sleep
from typing import Any, ClassVar
from urllib.parse import urlsplit

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry import (
    HttpRequest,
    HttpResponse,
    RateLimitErrorRetryHandler,
    RetryState,
    default_retry_handlers,
)

from angee.integrate.errors import IntegrationError, is_transient_failure, is_transient_status
from angee.integrate.states import StreamDefinition
from angee.integrate.streams import CursorInvalid, StreamPage
from angee.messaging.backends import LiveChannelBackend, MediaItem, ParsedMessage
from angee.messaging_integrate_slack.identity import current_message, parsed_message, referenced_users, response_data

_CONVERSATION_TYPES = "public_channel,private_channel,mpim,im"
_PAGE_LIMIT = 200
_DEFAULT_BATCH_SIZE = 200
_DEFAULT_BACKFILL_DAYS = 90
_DEFAULT_MAX_MEDIA_BYTES = 50_000_000
_DEFAULT_MAX_BATCH_BYTES = 64_000_000
_MAX_REQUEST_RETRIES = 5
_MAX_RATE_LIMIT_SLEEP_SECONDS = 60.0
_MAX_RETRY_AFTER = timedelta(hours=1)
"""Longest ``Retry-After`` an exhausted rate limit carries forward as its ``retry_after``."""
_UNREADABLE_CONVERSATION_ERRORS = frozenset(
    {"channel_not_found", "not_in_channel", "channel_is_limited_access", "team_access_not_granted"}
)
"""Slack refusals of one conversation's history or replies that leave the token's other conversations readable."""
_UNKNOWN_USER_ERRORS = frozenset({"user_not_found", "user_not_visible"})
"""``users.info`` refusals that leave the user unnamed (the raw id stays) without failing the poll."""
REFUSED_TOKEN_ERRORS = frozenset(
    {
        "access_denied",
        "account_inactive",
        "invalid_auth",
        "missing_scope",
        "no_permission",
        "not_allowed_token_type",
        "not_authed",
        "token_expired",
        "token_revoked",
    }
)
"""Slack refusals of a token itself or its scopes, which only the operator can repair."""
_UNAVAILABLE_ERRORS = frozenset({"fatal_error", "internal_error", "request_timeout", "service_unavailable"})
"""Slack's own failures to serve a call, which it may answer with a 200 status; a later call can succeed."""
SESSION_QUEUE = "slack"
"""Dedicated queue whose threads-pool worker hosts the Slack live sessions."""
APP_TOKEN_KEY = "app_token"
"""Credential material key holding the optional app-level (``xapp-``) Socket Mode token."""
_SLACK_FILE_HOSTS = ("slack.com", "slack-gov.com")
"""Hosts that may receive the user token: Slack serves a file's bytes only from these and their subdomains."""

logger = logging.getLogger(__name__)


class SlackRateLimitError(IntegrationError):
    """Slack kept this poll rate-limited beyond its bounded retry/time budget.

    Slack's last ``Retry-After`` becomes :attr:`retry_after` (at most
    :data:`_MAX_RETRY_AFTER`), so the next attempt waits at least that long.
    """

    transient = True

    def __init__(self, public_message: str, *, retry_after_seconds: float | None = None) -> None:
        hint = None
        if retry_after_seconds is not None and retry_after_seconds > 0:
            hint = timedelta(seconds=min(retry_after_seconds, _MAX_RETRY_AFTER.total_seconds()))
        super().__init__(public_message, retry_after=hint)


class SlackUnavailableError(IntegrationError):
    """Slack failed to answer one Web API call: a server error, a timeout or a dropped connection."""

    transient = True

    def __init__(self) -> None:
        super().__init__("Slack did not answer in time or failed to answer; a later sync retries.")


class SlackTokenRefused(IntegrationError):
    """Slack refused the channel's User OAuth token or one of its scopes (``REFUSED_TOKEN_ERRORS``)."""

    def __init__(self) -> None:
        super().__init__("Slack refused the channel's sync; check its User OAuth token and scopes.")


class _ConversationUnreadable(Exception):
    """Slack refused one conversation's history or replies with a conversation-scoped error."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def slack_error_code(error: SlackApiError) -> str:
    """Return the ``error`` code of Slack's refusal, or ``""``."""

    return str(response_data(error.response).get("error") or "")


def _retry_after_seconds(headers: Mapping[str, Any]) -> float | None:
    """Return the ``Retry-After`` seconds Slack sent, or ``None`` when it is absent or unreadable."""

    value = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
    if isinstance(value, list | tuple):
        value = value[0] if value else None
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) else None


def slack_failure(error: Exception) -> Exception:
    """Return the integration failure one Slack Web API call's ``error`` means, else ``error`` itself.

    A rate limit the retries did not outlast, a Slack server error and a failed
    transport (a read timeout, a refused or reset connection) are transient
    (:func:`~angee.integrate.errors.is_transient_failure`); a token or scope refusal is
    :class:`SlackTokenRefused`. Any other refusal is its caller's to decide.
    """

    if isinstance(error, SlackApiError):
        status = error.response.status_code
        if status == 429:
            return SlackRateLimitError(
                "Slack rate-limit retry budget exhausted; resume on the next poll.",
                retry_after_seconds=_retry_after_seconds(error.response.headers),
            )
        code = slack_error_code(error)
        if is_transient_status(status) or code in _UNAVAILABLE_ERRORS:
            return SlackUnavailableError()
        return SlackTokenRefused() if code in REFUSED_TOKEN_ERRORS else error
    if isinstance(error, IntegrationError):
        return error
    return SlackUnavailableError() if is_transient_failure(error) else error


@contextmanager
def _conversation_scope() -> Iterator[None]:
    """Translate a conversation-scoped Slack refusal; every other API error propagates unchanged."""

    try:
        yield
    except SlackApiError as error:
        code = slack_error_code(error)
        if code in _UNREADABLE_CONVERSATION_ERRORS:
            raise _ConversationUnreadable(code) from error
        raise


class _RateLimitRetryHandler(RateLimitErrorRetryHandler):
    """Extend SDK retries with a request-scoped deadline for this serial poll.

    The SDK's shared ``RetryState`` intentionally counts connection and rate-limit
    retries together. A connection retry consumes one of the five retries allowed
    here; any retry exhausts the default connection handler's one-retry budget.
    Every new Web API request starts with a fresh SDK state.
    """

    _deadline: float | None = None

    @contextmanager
    def deadline(self, deadline: float | None) -> Iterator[None]:
        """Scope one SDK request's deadline and translate its failure (:func:`slack_failure`)."""

        previous = self._deadline
        self._deadline = deadline
        try:
            yield
        except Exception as error:
            failure = slack_failure(error)
            if failure is error:
                raise
            raise failure from error
        finally:
            self._deadline = previous

    def prepare_for_next_attempt(
        self,
        *,
        state: RetryState,
        request: HttpRequest,
        response: HttpResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        """Respect Retry-After within the poll's sleep cap and deadline.

        slack-sdk 3.43's rate-limit handler ignores ``interval_calculator``, so
        this native hook owns the bounded delay; ``can_retry`` remains inherited.
        The SDK invokes this hook from its HTTPError handler, where deadline
        exceptions abort the request without entering connection-error retries.
        """

        if response is None:
            raise ValueError("A rate-limit retry requires a Slack response.")
        retry_after = _retry_after_seconds(response.headers)
        delay = 1.0 if retry_after is None else min(_MAX_RATE_LIMIT_SLEEP_SECONDS, max(0.0, retry_after))
        exhausted = "Slack sync time budget exhausted while rate limited; resume next poll."
        if self._deadline is not None and delay >= self._deadline - monotonic():
            raise SlackRateLimitError(exhausted, retry_after_seconds=retry_after) from error
        sleep(delay)
        if self._deadline is not None and monotonic() >= self._deadline:
            # The capped sleep already waited ``delay`` of Slack's horizon.
            rest = None if retry_after is None else retry_after - delay
            raise SlackRateLimitError(exhausted, retry_after_seconds=rest) from error
        state.next_attempt_requested = True
        state.increment_current_attempt()


@dataclass
class _HistoryPage:
    """One fetched history page retained until every raw item is consumed."""

    messages: deque[dict[str, Any]]
    next_cursor: str
    last_ts: str
    oldest: str = ""
    cursor: str = ""
    after_ts: str = ""


@dataclass
class _ReplyWork:
    """One active thread's earliest-first reply pagination state."""

    parent_ts: str
    oldest: str
    cursor: str = ""
    page: _HistoryPage | None = None


@dataclass
class _ConversationWork:
    """One conversation's history scan followed by its active-thread rescans."""

    conversation: dict[str, Any]
    history_done: bool = False
    history_page: _HistoryPage | None = None
    replies: deque[_ReplyWork] = field(default_factory=deque)
    reply_ids: set[str] = field(default_factory=set)


class SlackChannelBackend(LiveChannelBackend):
    """Read one Slack workspace through a user-scoped internal app token.

    A connected channel runs one live session (:class:`~angee.messaging_integrate_slack.session.SlackSession`).
    It runs this backend's stream sync on the channel's ``poll_interval``, the
    only reader while the channel has no app-level token. With one
    (:data:`APP_TOKEN_KEY` in the credential), Slack also pushes message events
    over Socket Mode, which land within seconds (:meth:`live_message`); the
    timed sync then fills what a disconnect missed.

    Slack deliberately opts out of the generic partition pool. Discovering one
    Slack conversation is not an independent cheap operation like listing IMAP
    mailboxes: every fresh partition backend would paginate the whole workspace
    conversation list and user list again, turning N conversations into O(N²)
    API work. Slack also applies one shared HTTP-429 budget to the installation,
    so parallel callers do not buy throughput. One serial backend discovers once
    and reuses its conversation plan, user cache, and retry policy.

    ``config`` accepts ``backfill_days``, ``batch_size``, ``max_batch_bytes``,
    ``max_media_bytes``, and ``media_timeout_seconds``.
    """

    key = "slack"
    label = "Slack"
    icon = "message-square"
    defaults = {"vendor": "slack"}
    quote_edges: ClassVar[bool] = False
    sync_parallelism = 1
    session_queue = SESSION_QUEUE
    session_class = "angee.messaging_integrate_slack.session.SlackSession"

    client_class: ClassVar[type[WebClient]] = WebClient
    """Official protocol client factory; tests substitute an in-memory client."""

    def __init__(self, integration: object) -> None:
        """Bind the channel and initialize this run's paging/user caches."""

        super().__init__(integration)
        self._client: WebClient | None = None
        self._rate_limit_retry = _RateLimitRetryHandler(max_retry_count=_MAX_REQUEST_RETRIES)
        self._work: deque[_ConversationWork] | None = None
        self._users: dict[str, dict[str, Any]] | None = None
        self._conversations: dict[str, dict[str, Any]] = {}
        self._stream_identity: tuple[str, int] | None = None
        self._cursor: dict[str, Any] = {}
        self._page_bound = _PAGE_LIMIT
        self._credential: Any = None

    def streams(self, *, deadline: float | None = None) -> tuple[StreamDefinition, ...]:
        """Discover conversations once for this serial backend."""

        self._conversations = self._discover_conversations(deadline=deadline)
        return tuple(StreamDefinition(key="messages", partition=key) for key in sorted(self._conversations))

    def extract(self, stream: Any, page_bound: int, *, deadline: float | None = None) -> StreamPage:
        """Read one conversation page; its cursor commits with the ingested messages."""

        self._load_credentials()
        identity = (stream.partition, stream.generation)
        if self._stream_identity != identity:
            if stream.partition not in self._conversations:
                self._conversations = self._discover_conversations(deadline=deadline)
            self._stream_identity = identity
            self._cursor = deepcopy(stream.cursor)
            self._work = deque([self._conversation_work(self._conversations[stream.partition])])
        self._page_bound = max(1, page_bound)
        while self._work:
            work = self._work[0]
            try:
                if not work.history_done:
                    batch = self._history_batch(work, deadline=deadline)
                    if batch:
                        return StreamPage(records=batch, cursor=deepcopy(self._cursor), exhausted=False)
                    if not work.history_done:
                        continue
                batch = self._reply_batch(work, deadline=deadline)
                if batch:
                    return StreamPage(records=batch, cursor=deepcopy(self._cursor), exhausted=False)
                if work.replies:
                    continue
            except _ConversationUnreadable as refusal:
                self._skip_unreadable(stream.partition, refusal.code)
            self._work.popleft()
        return StreamPage(records=(), cursor=deepcopy(self._cursor), exhausted=True)

    def parse_live_message(self, message: ParsedMessage) -> ParsedMessage:
        """Pass a live event's already-parsed message through (:meth:`live_message`)."""

        return message

    def account_label(self, own_id: str) -> str:
        """Label the paired account as its workspace and Slack user id."""

        team_id = self._team_id()
        return f"{team_id}:{own_id}" if team_id else own_id

    def app_token(self) -> str:
        """Return the channel's app-level Socket Mode token, or ``""`` when it polls only."""

        credential = self.bridge.fresh_credential()
        if credential is None:
            return ""
        return str(credential.reveal().get(APP_TOKEN_KEY) or "").strip()

    def forget_directory(self) -> None:
        """Drop the cached users and conversations, so the next event reads current names."""

        self._users = None
        self._conversations = {}

    def live_message(self, event: Mapping[str, Any]) -> ParsedMessage | None:
        """Parse one Socket Mode ``message`` event, its files downloaded, or ``None`` for noise.

        The event names its conversation by id; one this backend has not
        discovered (a DM opened since) is discovered again once. A conversation
        still unknown afterwards is not the token owner's, and is skipped.
        """

        self._load_credentials()
        channel_id = str(event.get("channel") or "")
        if not channel_id:
            return None
        if channel_id not in self._conversations:
            self._conversations = self._discover_conversations()
        conversation = self._conversations.get(channel_id)
        if conversation is None:
            return None
        message = self._parse_without_media(event, conversation, deadline=None)
        if message is None:
            return None
        media, _downloaded = self._media(event, byte_budget=self._max_batch_bytes())
        return message.with_media(media)

    def _skip_unreadable(self, partition: str, code: str) -> None:
        """Record why this conversation was skipped, warning once per change of refusal."""

        entry = self._conversation_cursor()
        if entry.get("unreadable") != code:
            logger.warning(
                "Slack channel %s cannot read conversation %s (%s); it is skipped until access returns.",
                self.bridge.pk,
                partition,
                code,
            )
        entry["unreadable"] = code

    def _conversation_work(self, conversation: dict[str, Any]) -> _ConversationWork:
        """Build one conversation plan, including its bounded active-thread set."""

        work = _ConversationWork(conversation=conversation)
        threads = self._active_threads()
        for parent_ts in sorted(threads, key=_timestamp_text_key):
            self._queue_reply(work, parent_ts, threads[parent_ts])
        return work

    def _discover_conversations(self, *, deadline: float | None = None) -> dict[str, dict[str, Any]]:
        """List all visible conversations once for this serial backend instance."""

        self._load_credentials()
        conversations: dict[str, dict[str, Any]] = {}
        cursor = ""
        while True:
            with self._rate_limit_retry.deadline(deadline):
                response = self._client_or_create().users_conversations(
                    user=self._own_id(),
                    types=_CONVERSATION_TYPES,
                    exclude_archived=True,
                    limit=_PAGE_LIMIT,
                    cursor=cursor or None,
                )
            data = response_data(response)
            for raw in data.get("channels") or ():
                if isinstance(raw, Mapping) and raw.get("id"):
                    conversations[str(raw["id"])] = dict(raw)
            cursor = _next_cursor(data)
            if not cursor:
                break
        return conversations

    def _history_batch(self, work: _ConversationWork, *, deadline: float | None) -> list[ParsedMessage]:
        """Consume at most one configured slice from the current history page."""

        if work.history_page is None:
            work.history_page = self._history_page(work, deadline=deadline)
            if not work.history_page.messages:
                self._finish_history_page(work)
                return []
        page = work.history_page
        batch: list[ParsedMessage] = []
        used_bytes = 0
        while page.messages and len(batch) < self._batch_size():
            raw = page.messages[0]
            message = self._parse_without_media(raw, work.conversation, deadline=deadline)
            if (
                message is not None
                and batch
                and self._estimated_media_bytes(raw) > self._max_batch_bytes() - used_bytes
            ):
                break
            page.messages.popleft()
            page.after_ts = _timestamp(raw)
            self._remember_thread(work, raw)
            if message is None:
                continue
            media, downloaded = self._media(raw, byte_budget=max(0, self._max_batch_bytes() - used_bytes))
            batch.append(message.with_media(media))
            used_bytes += downloaded
        if not page.messages:
            self._finish_history_page(work)
        else:
            self._conversation_cursor()["history"] = {
                "cursor": page.cursor,
                "after_ts": page.after_ts,
                "oldest": page.oldest,
                "last_ts": page.last_ts,
            }
        return batch

    def _history_page(self, work: _ConversationWork, *, deadline: float | None) -> _HistoryPage:
        """Fetch one newest-first history page from its durable resume point."""

        channel_id = str(work.conversation["id"])
        entry = self._conversation_cursor()
        scan = entry.get("history")
        scan_values: Mapping[str, Any] = scan if isinstance(scan, Mapping) else {}
        cursor = str(scan_values.get("cursor") or "")
        last_ts = str(scan_values.get("last_ts") or "")
        oldest = str(scan_values.get("oldest") or self._oldest())
        after_ts = str(scan_values.get("after_ts") or "")
        try:
            data = self._history_response(
                channel_id, oldest=oldest, cursor=cursor, latest=last_ts if after_ts else "", deadline=deadline
            )
        except SlackApiError as error:
            if not cursor or slack_error_code(error) != "invalid_cursor":
                raise
            # Only the history pagination state expired; conversation and
            # thread watermarks remain valid in the successor generation.
            retained = deepcopy(self._cursor)
            retained["conversation"].pop("history", None)
            raise CursorInvalid(cursor=retained) from error
        entry.pop("unreadable", None)
        messages = [dict(raw) for raw in data.get("messages") or () if isinstance(raw, Mapping)]
        target = _latest_timestamp(messages, floor=last_ts)
        return _HistoryPage(
            messages=deque(
                raw
                for raw in sorted(messages, key=_timestamp_key)
                if not after_ts or _timestamp_key(raw) > _timestamp_text_key(after_ts)
            ),
            next_cursor=_next_cursor(data),
            last_ts=target,
            oldest=oldest,
            cursor=cursor,
            after_ts=after_ts,
        )

    def _history_response(
        self, channel_id: str, *, oldest: str, cursor: str, latest: str = "", deadline: float | None
    ) -> Mapping[str, Any]:
        """Call one bounded Slack history page."""

        with _conversation_scope(), self._rate_limit_retry.deadline(deadline):
            response = self._client_or_create().conversations_history(
                channel=channel_id,
                oldest=oldest,
                inclusive=bool(latest),
                latest=latest or None,
                limit=min(_PAGE_LIMIT, self._batch_size()),
                cursor=cursor or None,
            )
        return response_data(response)

    def _finish_history_page(self, work: _ConversationWork) -> None:
        """Persist the next page cursor, or commit the completed snapshot watermark."""

        page = work.history_page
        if page is None:
            return
        entry = self._conversation_cursor()
        if page.next_cursor:
            entry["history"] = {"cursor": page.next_cursor, "oldest": page.oldest, "last_ts": page.last_ts}
        else:
            if page.last_ts:
                entry["last_ts"] = page.last_ts
            entry.pop("history", None)
            work.history_done = True
        work.history_page = None

    def _reply_batch(self, conversation: _ConversationWork, *, deadline: float | None) -> list[ParsedMessage]:
        """Return one earliest-first slice from an active thread reply rescan."""

        channel_id = str(conversation.conversation["id"])
        while conversation.replies:
            work = conversation.replies[0]
            if work.page is None:
                try:
                    with _conversation_scope(), self._rate_limit_retry.deadline(deadline):
                        response = self._client_or_create().conversations_replies(
                            channel=channel_id,
                            ts=work.parent_ts,
                            oldest=work.oldest,
                            inclusive=False,
                            limit=min(_PAGE_LIMIT, self._batch_size() + 1),
                            cursor=work.cursor or None,
                        )
                except SlackApiError as error:
                    if slack_error_code(error) != "thread_not_found":
                        raise
                    # The parent was deleted: its replies are gone with it, so the rescan forgets it.
                    self._cursor_threads().pop(work.parent_ts, None)
                    conversation.replies.popleft()
                    continue
                data = response_data(response)
                messages = [dict(raw) for raw in data.get("messages") or () if isinstance(raw, Mapping)]
                work.page = _HistoryPage(
                    messages=deque(sorted(messages, key=_timestamp_key)),
                    next_cursor=_next_cursor(data),
                    last_ts="",
                )
            page = work.page
            batch: list[ParsedMessage] = []
            used_bytes = 0
            while page.messages and len(batch) < self._batch_size():
                raw = page.messages[0]
                timestamp = _timestamp(raw)
                if (
                    timestamp == work.parent_ts
                    or _timestamp_text_key(timestamp) <= _timestamp_text_key(work.oldest)
                    or not _reply_to(raw, work.parent_ts)
                ):
                    page.messages.popleft()
                    continue
                message = self._parse_without_media(raw, conversation.conversation, deadline=deadline)
                if (
                    message is not None
                    and batch
                    and self._estimated_media_bytes(raw) > self._max_batch_bytes() - used_bytes
                ):
                    break
                page.messages.popleft()
                self._advance_thread_cursor(work.parent_ts, timestamp)
                if message is None:
                    continue
                media, downloaded = self._media(raw, byte_budget=max(0, self._max_batch_bytes() - used_bytes))
                batch.append(message.with_media(media))
                used_bytes += downloaded
            if not page.messages:
                work.cursor = page.next_cursor
                work.page = None
                if not work.cursor:
                    conversation.replies.popleft()
            if batch:
                return batch
        return []

    def _remember_thread(self, work: _ConversationWork, raw: Mapping[str, Any]) -> None:
        """Retain a newly observed active parent for independent future rescans."""

        if not _thread_parent(raw):
            return
        parent_ts = _timestamp(raw)
        threads = self._cursor_threads()
        oldest = _thread_watermark(threads.get(parent_ts), parent_ts)
        threads[parent_ts] = oldest
        self._queue_reply(work, parent_ts, oldest)

    @staticmethod
    def _queue_reply(work: _ConversationWork, parent_ts: str, oldest: str) -> None:
        """Queue one thread once for this poll instance."""

        if parent_ts in work.reply_ids:
            return
        work.reply_ids.add(parent_ts)
        work.replies.append(_ReplyWork(parent_ts=parent_ts, oldest=oldest))

    def _active_threads(self) -> dict[str, str]:
        """Prune and return thread parents active inside the configured backfill window."""

        threads = self._cursor.get("threads")
        if not isinstance(threads, dict):
            return {}
        floor = self._backfill_floor()
        for parent_ts, raw_watermark in tuple(threads.items()):
            watermark = _thread_watermark(raw_watermark, parent_ts)
            if max(_timestamp_text_key(parent_ts), _timestamp_text_key(watermark)) < _timestamp_text_key(floor):
                del threads[parent_ts]
            else:
                threads[parent_ts] = watermark
        return threads

    def _advance_thread_cursor(self, parent_ts: str, timestamp: str) -> None:
        """Advance one earliest-first thread reply watermark."""

        threads = self._cursor_threads()
        current = _thread_watermark(threads.get(parent_ts), parent_ts)
        if _timestamp_text_key(timestamp) > _timestamp_text_key(current):
            threads[parent_ts] = timestamp

    def _parse_without_media(
        self,
        raw: Mapping[str, Any],
        conversation: dict[str, Any],
        *,
        deadline: float | None,
    ) -> ParsedMessage | None:
        """Reject transport noise before resolving any attachment bytes."""

        self._read_members(conversation, deadline=deadline)
        return parsed_message(
            raw,
            conversation=conversation,
            team_id=self._team_id(),
            own_id=self._own_id(),
            users=self._user_cache(referenced_users(raw, conversation), deadline=deadline),
            channels=self._conversations,
        )

    def _read_members(self, conversation: dict[str, Any], *, deadline: float | None) -> None:
        """Read a group DM's members once per discovery, so its title can name them."""

        if not conversation.get("is_mpim") or "members" in conversation:
            return
        members: list[str] = []
        cursor = ""
        while True:
            with _conversation_scope(), self._rate_limit_retry.deadline(deadline):
                response = self._client_or_create().conversations_members(
                    channel=str(conversation["id"]), limit=_PAGE_LIMIT, cursor=cursor or None
                )
            data = response_data(response)
            members.extend(str(item) for item in data.get("members") or () if item)
            cursor = _next_cursor(data)
            if not cursor:
                break
        conversation["members"] = members

    def _user_cache(self, ids: set[str], *, deadline: float | None) -> dict[str, dict[str, Any]]:
        """Return the ``users.list`` cache, completed by ``users.info`` for ``ids`` it lacks.

        ``users.list`` holds only the workspace's own members; a Slack Connect
        member of a shared channel or DM is read one at a time. A user Slack will
        not show is cached as unknown, so it is asked for once per backend.
        """

        users = self._workspace_users(deadline=deadline)
        for user_id in sorted(ids - users.keys()):
            try:
                with self._rate_limit_retry.deadline(deadline):
                    response = self._client_or_create().users_info(user=user_id)
            except SlackApiError as error:
                if slack_error_code(error) not in _UNKNOWN_USER_ERRORS:
                    raise
                users[user_id] = {}
                continue
            user = response_data(response).get("user")
            users[user_id] = dict(user) if isinstance(user, Mapping) else {}
        return users

    def _workspace_users(self, *, deadline: float | None) -> dict[str, dict[str, Any]]:
        """Return this serial backend instance's paginated ``users.list`` cache."""

        if self._users is not None:
            return self._users
        users: dict[str, dict[str, Any]] = {}
        cursor = ""
        while True:
            with self._rate_limit_retry.deadline(deadline):
                response = self._client_or_create().users_list(
                    limit=_PAGE_LIMIT,
                    cursor=cursor or None,
                )
            data = response_data(response)
            for raw in data.get("members") or ():
                if isinstance(raw, Mapping) and raw.get("id"):
                    users[str(raw["id"])] = dict(raw)
            cursor = _next_cursor(data)
            if not cursor:
                break
        self._users = users
        return users

    def _estimated_media_bytes(self, raw_message: Mapping[str, Any]) -> int:
        """Estimate downloadable bytes so a later message can move to the next slice."""

        total = 0
        for raw in _files(raw_message):
            try:
                declared = int(raw.get("size") or 0)
            except TypeError, ValueError:
                declared = 0
            total += declared if declared > 0 else self._max_media_bytes()
        return total

    def _media(self, raw_message: Mapping[str, Any], *, byte_budget: int) -> tuple[tuple[MediaItem, ...], int]:
        """Resolve surviving-message files within the per-file and batch byte caps."""

        items: list[MediaItem] = []
        downloaded = 0
        for raw in _files(raw_message):
            remaining = max(0, byte_budget - downloaded)
            content = self._download_file(raw, cap=min(self._max_media_bytes(), remaining)) if remaining else None
            items.append(
                MediaItem(
                    mime=str(raw.get("mimetype") or "application/octet-stream"),
                    name=str(raw.get("name") or raw.get("title") or ""),
                    content=content,
                )
            )
            downloaded += len(content) if content is not None else 0
        return tuple(items), downloaded

    def _download_file(self, file: Mapping[str, Any], *, cap: int | None = None) -> bytes | None:
        """Stream one private Slack file, reading no more than the configured cap plus one chunk."""

        url = _slack_file_url(file)
        limit = self._max_media_bytes() if cap is None else max(0, min(self._max_media_bytes(), cap))
        try:
            declared_size = int(file.get("size") or 0)
        except TypeError, ValueError:
            declared_size = 0
        if not url or limit <= 0 or declared_size > limit:
            return None
        try:
            timeout = max(1, int(self._config().get("media_timeout_seconds") or 10))
            return self.http.download_capped(
                url,
                cap=limit,
                headers={"Authorization": f"Bearer {self._token()}"},
                follow_redirects=True,
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001 — a failed attachment stays visible as a marker.
            return None

    def _oldest(self) -> str:
        """Return the saved watermark, or the configured bounded-backfill floor."""

        entry = self._cursor.get("conversation")
        if isinstance(entry, Mapping) and entry.get("last_ts"):
            return str(entry["last_ts"])
        return self._backfill_floor()

    def _backfill_floor(self) -> str:
        """Return the configured time floor shared by initial history and thread retention.

        The floor is measured from the sync's own clock (the start the bridge recorded for this
        attempt), so a poll is deterministic for the moment it was asked for; outside a sync the
        wall clock serves.
        """

        configured_days = self._config().get("backfill_days")
        days = max(0, int(_DEFAULT_BACKFILL_DAYS if configured_days is None else configured_days))
        clock = self.bridge.last_sync_started_at or datetime.now(tz=UTC)
        return f"{(clock - timedelta(days=days)).timestamp():.6f}"

    def _batch_size(self) -> int:
        """Return the bounded number of parsed messages emitted per call."""

        return max(1, min(self._page_bound, _PAGE_LIMIT, int(self._config().get("batch_size") or _DEFAULT_BATCH_SIZE)))

    def _max_media_bytes(self) -> int:
        """Return the per-file download cap."""

        return max(1, int(self._config().get("max_media_bytes") or _DEFAULT_MAX_MEDIA_BYTES))

    def _max_batch_bytes(self) -> int:
        """Return the aggregate downloaded-media cap for one returned slice."""

        return max(1, int(self._config().get("max_batch_bytes") or _DEFAULT_MAX_BATCH_BYTES))

    def _conversation_cursor(self) -> dict[str, Any]:
        """Return one mutable conversation cursor entry."""

        entry = self._cursor.get("conversation")
        if not isinstance(entry, dict):
            entry = {}
            self._cursor["conversation"] = entry
        return entry

    def _cursor_threads(self) -> dict[str, Any]:
        """Return one conversation's mutable thread-reply watermark map."""

        threads = self._cursor.get("threads")
        if not isinstance(threads, dict):
            threads = {}
            self._cursor["threads"] = threads
        return threads

    def _load_credentials(self) -> None:
        """Reload authentication and update the reused client before each page."""

        self._credential = self.bridge.fresh_credential()
        if self._client is not None:
            self._client.token = self._token()

    def _client_or_create(self) -> WebClient:
        """Return the reused token-authenticated SDK client without changing policy."""

        if self._client is None:
            self._client = self.client_class(
                token=self._token(), retry_handlers=[*default_retry_handlers(), self._rate_limit_retry]
            )
        return self._client

    def _token(self) -> str:
        """Return the channel's static user OAuth token."""

        credential = self._credential
        if credential is None:
            raise ValueError("A Slack channel requires a credential.")
        token = str(credential.secret_value()).strip()
        if not token:
            raise ValueError("A Slack channel requires a user OAuth token.")
        return token

    def _team_id(self) -> str:
        """Return the workspace id persisted by the successful connect probe."""

        return str(self._subscription_state().get("team_id") or "")

    def _own_id(self) -> str:
        """Return the authenticated Slack user id persisted by the connect probe."""

        return str(self._subscription_state().get("own_id") or "")

    def _subscription_state(self) -> dict[str, Any]:
        state = self.bridge.subscription_state
        return state if isinstance(state, dict) else {}

    def _config(self) -> dict[str, Any]:
        config = self.bridge.config
        return config if isinstance(config, dict) else {}


def _next_cursor(data: Mapping[str, Any]) -> str:
    metadata = data.get("response_metadata")
    return str(metadata.get("next_cursor") or "") if isinstance(metadata, Mapping) else ""


def _slack_file_url(file: Mapping[str, Any]) -> str:
    """Return a file's ``url_private`` only when Slack itself hosts the bytes.

    An external or remote file's ``url_private`` is its third-party location, which
    must never receive the user token, so it stays an unavailable-media marker.
    """

    url = str(file.get("url_private") or "").strip()
    if file.get("is_external") or not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == item or host.endswith(f".{item}") for item in _SLACK_FILE_HOSTS):
        return ""
    return url


def _files(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """Return the current message's file mappings, unwrapping a live ``message_changed`` event."""

    current = current_message(raw)[0]
    return tuple(item for item in current.get("files") or () if isinstance(item, Mapping))


def _timestamp(raw: Mapping[str, Any]) -> str:
    return str(current_message(raw)[0].get("ts") or raw.get("ts") or "")


def _timestamp_text_key(timestamp: str) -> tuple[int, int, str]:
    seconds, separator, fraction = timestamp.partition(".")
    try:
        return int(seconds), int(fraction if separator else 0), timestamp
    except ValueError:
        return 0, 0, timestamp


def _timestamp_key(raw: Mapping[str, Any]) -> tuple[int, int, str]:
    return _timestamp_text_key(_timestamp(raw))


def _latest_timestamp(messages: list[dict[str, Any]], *, floor: str = "") -> str:
    """Return the greatest message timestamp without moving below ``floor``."""

    timestamps = [timestamp for message in messages if (timestamp := _timestamp(message))]
    return max((floor, *timestamps), key=_timestamp_text_key) if floor or timestamps else ""


def _thread_parent(raw: Mapping[str, Any]) -> bool:
    timestamp = _timestamp(raw)
    try:
        reply_count = int(raw.get("reply_count") or 0)
    except TypeError, ValueError:
        reply_count = 0
    thread_ts = str(raw.get("thread_ts") or "")
    return bool(timestamp and (not thread_ts or thread_ts == timestamp) and reply_count > 0)


def _reply_to(raw: Mapping[str, Any], parent_ts: str) -> bool:
    return str(current_message(raw)[0].get("thread_ts") or "") == parent_ts


def _thread_watermark(raw: Any, parent_ts: str) -> str:
    """Read the public string cursor shape, accepting the abandoned draft mapping shape."""

    if isinstance(raw, Mapping):
        raw = raw.get("last_reply_ts")
    value = str(raw or "")
    return value if value else parent_ts
