"""Slack bridge tests: identity, paging, media, ingest policy, the live session, and connect."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.message import Message as HttpHeaders
from io import BytesIO
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from urllib.error import HTTPError
from urllib.request import Request

import httpx2
import pytest
from django.apps import apps
from django.db import connection
from rebac import system_context
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry import RetryHandler
from slack_sdk.socket_mode.request import SocketModeRequest

from angee.iam.testing import create_platform_admin as _platform_admin
from angee.integrate import session as integrate_session
from angee.integrate.credentials import CredentialKind
from angee.integrate.live import PairingState
from angee.integrate.models import IntegrationRuntimeStatus
from angee.integrate.session_runner import run_bridge_session_job
from angee.integrate.streams import StreamPage, advance_stream
from angee.integrate.testing.http import mock_transport
from angee.integrate.testing.records import current_stream, make_integration
from angee.integrate.testing.streams import AdapterPages
from angee.messaging.backends import ChannelBackend, ParsedMessage, body_part
from angee.messaging.session import LiveChannelSession
from angee.messaging_integrate_imap.backend import ImapChannelBackend
from angee.messaging_integrate_slack import session as slack_session
from angee.messaging_integrate_slack.backend import (
    SlackChannelBackend,
    SlackRateLimitError,
    SlackTokenRefused,
    SlackUnavailableError,
)
from angee.messaging_integrate_slack.connect import create_slack_channel, set_slack_app_token
from angee.messaging_integrate_slack.identity import parsed_message
from angee.messaging_integrate_slack.session import SOCKET_MODE_REFUSED, SlackSession

Channel = apps.get_model("messaging", "Channel")
Credential = apps.get_model("integrate", "Credential")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
RecordLink = apps.get_model("integrate", "RecordLink")
Thread = apps.get_model("messaging", "Thread")
Vendor = apps.get_model("integrate", "Vendor")


class _CredentialStub:
    def secret_value(self) -> str:
        return "xoxp-user-token"


class _BridgeStub:
    pk = 7

    def __init__(self, *, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.credential = _CredentialStub()
        self._state = SimpleNamespace(adding=False, db="default")
        self.subscription_state = {"team_id": "T1", "own_id": "U0"}
        self.last_sync_started_at: datetime | None = None

    def fresh_credential(self) -> Any:
        """Supply the integration credential contract without a database."""

        return self.credential


class FakeWebClient:
    """Paginated Slack fixture whose history contains parents, never replies."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
        assert token == "xoxp-user-token"

    def users_conversations(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("users.conversations", kwargs))
        if kwargs.get("cursor") == "conversations-2":
            return {
                "ok": True,
                "channels": [{"id": "D1", "is_im": True, "user": "U2"}],
                "response_metadata": {"next_cursor": ""},
            }
        return {
            "ok": True,
            "channels": [{"id": "C1", "name": "general", "is_channel": True}],
            "response_metadata": {"next_cursor": "conversations-2"},
        }

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("conversations.history", kwargs))
        channel = kwargs["channel"]
        if channel == "D1":
            return {
                "ok": True,
                "messages": [{"ts": "200.000001", "user": "U0", "text": "Own DM"}],
                "response_metadata": {"next_cursor": ""},
            }
        if kwargs.get("cursor") == "history-2":
            return {
                "ok": True,
                "messages": [
                    {
                        "ts": "100.000001",
                        "thread_ts": "100.000001",
                        "reply_count": 2,
                        "user": "U1",
                        "text": "Parent",
                    }
                ],
                "response_metadata": {"next_cursor": ""},
            }
        return {
            "ok": True,
            "messages": [
                {"ts": "104.000001", "user": "U1", "subtype": "channel_join", "text": "joined"},
                {"ts": "103.000001", "user": "U1", "text": "After thread"},
            ],
            "response_metadata": {"next_cursor": "history-2"},
        }

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("conversations.replies", kwargs))
        if kwargs.get("cursor") == "replies-2":
            return {
                "ok": True,
                "messages": [{"ts": "102.000001", "thread_ts": "100.000001", "user": "U2", "text": "Reply two"}],
                "response_metadata": {"next_cursor": ""},
            }
        return {
            "ok": True,
            "messages": [
                {
                    "ts": "100.000001",
                    "thread_ts": "100.000001",
                    "reply_count": 2,
                    "user": "U1",
                    "text": "Parent",
                },
                {"ts": "101.000001", "thread_ts": "100.000001", "user": "U2", "text": "Reply one"},
            ],
            "response_metadata": {"next_cursor": "replies-2"},
        }

    def users_list(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("users.list", kwargs))
        if kwargs.get("cursor") == "users-2":
            return {
                "ok": True,
                "members": [{"id": "U2", "name": "grace", "profile": {"display_name": "Grace"}}],
                "response_metadata": {"next_cursor": ""},
            }
        return {
            "ok": True,
            "members": [
                {"id": "U0", "name": "ada", "profile": {"display_name": "Ada"}},
                {"id": "U1", "name": "linus", "profile": {"real_name": "Linus"}},
            ],
            "response_metadata": {"next_cursor": "users-2"},
        }


def _backend(
    monkeypatch: pytest.MonkeyPatch,
    client_class: type[Any] = FakeWebClient,
    *,
    bridge: _BridgeStub | None = None,
    config: dict[str, Any] | None = None,
) -> SlackChannelBackend:
    monkeypatch.setattr(SlackChannelBackend, "client_class", client_class)
    backend = SlackChannelBackend(bridge or _BridgeStub(config=config))
    backend.test_pages = AdapterPages(backend)
    return backend


def test_slack_serial_drain_discovers_and_caches_workspace_lists_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """One serial backend reuses discovery/users while paging history and replies."""

    FakeWebClient.calls = []
    backend = _backend(monkeypatch, config={"batch_size": 2})
    assert backend.sync_parallelism == 1
    assert FakeWebClient.calls == []

    batches: list[list[ParsedMessage]] = []
    while batch := backend.test_pages.next_batch():
        batches.append(batch)

    messages = [message for batch in batches for message in batch]
    assert all(len(batch) <= 2 for batch in batches)
    assert [message.external_id for message in messages] == [
        "C1/103.000001",
        "C1/100.000001",
        "C1/101.000001",
        "C1/102.000001",
        "D1/200.000001",
    ]
    assert {message.thread.external_id for message in messages[:4] if message.thread} == {"C1"}
    assert [message.in_reply_to for message in messages] == ["", "", "C1/100.000001", "C1/100.000001", ""]
    direct = messages[-1]
    assert direct.direction == "outbound"
    assert direct.thread is not None
    assert direct.thread.modality == "direct"
    assert direct.thread.title == "Grace"
    parent = messages[1]
    assert parent.sender is not None
    assert parent.sender.external_id == "T1:U1"
    assert parent.sender.display_name == "Linus"
    assert messages[2].metadata["thread_ts"] == "100.000001"
    assert backend.test_pages.cursors == {
        "C1": {"conversation": {"last_ts": "104.000001"}, "threads": {"100.000001": "102.000001"}},
        "D1": {"conversation": {"last_ts": "200.000001"}},
    }

    names = [name for name, _kwargs in FakeWebClient.calls]
    assert names.count("users.conversations") == 2
    assert names.count("conversations.history") == 3
    assert names.count("conversations.replies") == 2
    assert names.count("users.list") == 2  # one paginated cache, reused by D1
    for name, kwargs in FakeWebClient.calls:
        if name in {"users.conversations", "conversations.history", "conversations.replies", "users.list"}:
            assert int(kwargs["limit"]) <= 200
        if name == "conversations.history":
            assert kwargs["oldest"]


def test_extract_persists_page_resume_before_history_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bounded newest-first page resumes after a fresh backend without skipping older history."""

    FakeWebClient.calls = []
    bridge = _BridgeStub(config={"batch_size": 2})
    first_backend = _backend(monkeypatch, bridge=bridge)

    first = first_backend.test_pages.next_batch()

    assert [message.external_id for message in first] == ["C1/103.000001"]
    stream = first_backend.test_pages.rows["C1"]
    history_cursor = stream.cursor["conversation"]["history"]
    assert history_cursor["cursor"] == "history-2"
    assert history_cursor["oldest"]
    assert history_cursor["last_ts"] == "104.000001"

    resumed_backend = _backend(monkeypatch, bridge=bridge)
    page = resumed_backend.extract(stream, 200)
    second = page.records

    assert [message.external_id for message in second] == ["C1/100.000001"]
    assert page.cursor["conversation"] == {"last_ts": "104.000001"}
    c1_history = [
        kwargs for name, kwargs in FakeWebClient.calls if name == "conversations.history" and kwargs["channel"] == "C1"
    ]
    assert c1_history[-1]["cursor"] == "history-2"


@pytest.mark.django_db(transaction=True)
def test_invalid_history_cursor_retains_watermarks_across_generation(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """One expired page resumes at its committed history and thread watermarks."""

    class ExpiredHistoryClient(FakeWebClient):
        calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []

        def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("conversations.history", kwargs))
            if kwargs.get("cursor") == "expired-page":
                response = SimpleNamespace(status_code=200, data={"ok": False, "error": "invalid_cursor"})
                raise SlackApiError("History page expired", response)
            return {"messages": []}

        def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("conversations.replies", kwargs))
            return {"messages": []}

    monkeypatch.setattr(SlackChannelBackend, "client_class", ExpiredHistoryClient)
    channel = _slack_channel("slack-invalid-history-cursor")
    cursor = {
        "conversation": {
            "last_ts": "100.000001",
            "history": {"cursor": "expired-page", "oldest": "100.000001", "last_ts": "104.000001"},
        },
        "threads": {"99.000001": "101.000001"},
    }
    with system_context(reason="test slack invalid page cursor"):
        channel.config = {**channel.config, "backfill_days": 100_000}  # a floor before the 1970 watermarks
        channel.save(update_fields=["config"])
        stream = current_stream(channel, "messages", "C1", cursor=cursor)
        other = current_stream(
            channel,
            "messages",
            "D1",
            cursor={"conversation": {"last_ts": "200.000001"}, "threads": {"199.000001": "201.000001"}},
        )
        other_cursor = other.cursor
        backend = SlackChannelBackend(channel)
        try:
            reset = advance_stream(stream, backend)
            assert reset.stream.generation == stream.generation + 1
            assert reset.stream.cursor == {
                "conversation": {"last_ts": "100.000001"},
                "threads": {"99.000001": "101.000001"},
            }
            resumed = advance_stream(reset.stream, backend)
            assert resumed.exhausted is True
            assert resumed.stream.cursor == reset.stream.cursor
        finally:
            backend.close()
        other.refresh_from_db()
        assert other.cursor == other_cursor
        assert other.generation == stream.generation
        stream.refresh_from_db()
        assert stream.cursor == cursor
    history = [kwargs for name, kwargs in ExpiredHistoryClient.calls if name == "conversations.history"]
    replies = [kwargs for name, kwargs in ExpiredHistoryClient.calls if name == "conversations.replies"]
    assert history[-1]["cursor"] is None
    assert history[-1]["oldest"] == "100.000001"
    assert replies[-1]["oldest"] == "101.000001"


FILE = "https://files.slack.com/page-file.bin"


def test_media_bounded_history_slice_resumes_on_a_fresh_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """An interrupted partial history page retains a stable within-page boundary."""

    class MediaPageClient(FakeWebClient):
        def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "messages": [
                    {"ts": "101.000001", "user": "U1", "text": "First", "files": [{"size": 4, "url_private": FILE}]},
                    {"ts": "102.000001", "user": "U1", "text": "Second", "files": [{"size": 4, "url_private": FILE}]},
                ]
            }

    backend = _backend(monkeypatch, MediaPageClient, config={"max_batch_bytes": 4})
    with mock_transport(lambda request: httpx2.Response(200, content=b"four")):  # each file fills the batch budget
        first = backend.test_pages.next_batch()
        stream = backend.test_pages.rows["C1"]
        assert [message.external_id for message in first] == ["C1/101.000001"]
        assert stream.cursor["conversation"]["history"]["after_ts"] == "101.000001"
        resumed = _backend(monkeypatch, MediaPageClient, bridge=backend.bridge)
        page = resumed.extract(stream, 200)
    assert [message.external_id for message in page.records] == ["C1/102.000001"]


def test_initial_backfill_uses_bounded_configured_window() -> None:
    """A new workspace starts at 90 days, while an explicit zero starts now."""

    now = datetime.now(tz=UTC).timestamp()
    default_backend = SlackChannelBackend(_BridgeStub())
    current_only_backend = SlackChannelBackend(_BridgeStub(config={"backfill_days": 0}))

    assert now - float(default_backend._oldest()) == pytest.approx(90 * 86_400, abs=2)
    assert now - float(current_only_backend._oldest()) == pytest.approx(0, abs=2)


@pytest.mark.parametrize(
    "subtype",
    ["channel_join", "channel_leave", "channel_topic", "channel_purpose", "channel_name"],
)
def test_channel_noise_subtypes_are_skipped(subtype: str) -> None:
    """Membership and channel-metadata noise never becomes a chat message."""

    assert (
        parsed_message(
            {"ts": "1.1", "user": "U1", "subtype": subtype, "text": "noise"},
            conversation={"id": "C1", "name": "general"},
            team_id="T1",
            own_id="U0",
            users={},
        )
        is None
    )


@pytest.mark.parametrize("subtype", ["", "me_message", "thread_broadcast", "file_share", "bot_message"])
def test_supported_message_subtypes_ingest(subtype: str) -> None:
    """Normal and the four Slack message-bearing subtypes cross the identity boundary."""

    raw = {"ts": "1.1", "user": "U1", "text": "message"}
    if subtype:
        raw["subtype"] = subtype
    message = parsed_message(
        raw,
        conversation={"id": "C1", "name": "general"},
        team_id="T1",
        own_id="U0",
        users={},
    )
    assert message is not None
    assert message.external_id == "C1/1.1"


def test_a_bot_message_is_sent_by_its_bot() -> None:
    """An integration's post (``bot_message``) lands, sent by the bot under its own name."""

    message = parsed_message(
        {
            "ts": "1.1",
            "subtype": "bot_message",
            "bot_id": "B1",
            "username": "Deploy Bot",
            "text": "Deployed <https://example.test|v2>",
        },
        conversation={"id": "C1", "name": "general"},
        team_id="T1",
        own_id="U0",
        users={},
    )
    assert message is not None
    assert message.sender is not None
    assert (message.sender.external_id, message.sender.display_name) == ("T1:B1", "Deploy Bot")
    assert message.direction == "inbound"
    assert message.metadata["subtype"] == "bot_message"


def test_edited_message_uses_current_text() -> None:
    """A message_changed wrapper lands the nested current revision, not old copy."""

    message = parsed_message(
        {
            "subtype": "message_changed",
            "ts": "2.0",
            "message": {
                "ts": "1.1",
                "user": "U1",
                "text": "current text",
                "edited": {"user": "U1", "ts": "2.0"},
            },
            "previous_message": {"ts": "1.1", "user": "U1", "text": "old text"},
        },
        conversation={"id": "C1", "name": "general"},
        team_id="T1",
        own_id="U0",
        users={},
    )
    assert message is not None
    assert message.body is not None
    assert message.body.text == "current text"
    assert message.metadata["subtype"] == "message_changed"
    assert message.metadata["edited"] == {"user": "U1", "ts": "2.0"}


def test_media_download_uses_bearer_and_failed_files_get_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only accepted messages resolve files; missing files remain visible markers."""

    class MediaWebClient:
        def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
            assert token == "xoxp-user-token"

        def users_conversations(self, **_kwargs: Any) -> dict[str, Any]:
            return {"channels": [{"id": "C1", "name": "files"}]}

        def conversations_history(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "messages": [
                    {
                        "ts": "1.0",
                        "user": "U1",
                        "subtype": "channel_join",
                        "text": "joined",
                        "files": [
                            {
                                "name": "noise.bin",
                                "size": 3,
                                "url_private": "https://files.slack.com/noise.bin",
                            }
                        ],
                    },
                    {
                        "ts": "1.1",
                        "user": "U1",
                        "subtype": "file_share",
                        "files": [
                            {
                                "name": "report.pdf",
                                "mimetype": "application/pdf",
                                "size": 3,
                                "url_private": "https://files.slack.com/report.pdf",
                            },
                            {"name": "missing.png", "mimetype": "image/png", "size": 4},
                        ],
                    },
                ]
            }

        def users_list(self, **_kwargs: Any) -> dict[str, Any]:
            return {"members": [{"id": "U1", "name": "linus"}]}

    backend = _backend(monkeypatch, MediaWebClient)

    def serve(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"PDF") if request.url.path.endswith("report.pdf") else httpx2.Response(404)

    with mock_transport(serve) as requests:
        messages = backend.test_pages.next_batch()

    assert len(messages) == 1
    assert [str(request.url) for request in requests] == ["https://files.slack.com/report.pdf"]  # noise.bin skipped
    assert requests[0].headers["authorization"] == "Bearer xoxp-user-token"
    body = messages[0].body
    assert body is not None and body.type == "multipart/mixed"
    assert [part.content for part in body.children] == [b"PDF", None]
    assert body.children[1].text == "[media unavailable: missing.png]"
    assert "_media_facts" not in messages[0].metadata


def test_download_file_stops_streaming_after_the_byte_cap() -> None:
    """An unknown-length response is closed after the cap, without reading its tail."""

    reads = 0

    class CountingStream(httpx2.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            nonlocal reads
            for _index in range(20):
                reads += 1
                yield b"abcd"

    backend = SlackChannelBackend(_BridgeStub(config={"max_media_bytes": 5}))
    backend._credential = backend.bridge.credential

    with mock_transport(lambda request: httpx2.Response(200, stream=CountingStream())) as requests:
        assert backend._download_file({"url_private": "https://files.slack.com/file.bin"}) is None
    assert requests[0].headers["authorization"] == "Bearer xoxp-user-token"
    assert 0 < reads < 20


@pytest.fixture
def slack_http(monkeypatch: pytest.MonkeyPatch) -> tuple[deque[Exception], list[Request]]:
    """Serve raw HTTP responses through the real SDK's retry machinery."""

    responses: deque[Exception] = deque()
    requests: list[Request] = []

    def urlopen(request: Request, **_kwargs: Any) -> HTTPError:
        requests.append(request)
        response = responses.popleft()
        if not isinstance(response, HTTPError) or response.code >= 400:
            raise response
        return response

    for variable in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr("slack_sdk.web.base_client.urlopen", urlopen)
    return responses, requests


def _slack_http_response(status: int, *, retry_after: str = "60") -> HTTPError:
    headers = HttpHeaders()
    headers["Content-Type"] = "application/json"
    headers["Retry-After"] = retry_after
    body = b'{"ok": true, "channels": []}' if status == 200 else b'{"ok": false, "error": "ratelimited"}'
    return HTTPError("https://slack.com/api/users.conversations", status, "Slack response", headers, BytesIO(body))


@pytest.mark.parametrize(("retry_after", "delay"), [("700", 60.0), ("invalid", 1.0), ("-1", 0.0)])
def test_rate_limit_honors_retry_after_then_retries(
    monkeypatch: pytest.MonkeyPatch,
    slack_http: tuple[deque[Exception], list[Request]],
    retry_after: str,
    delay: float,
) -> None:
    """The SDK retries 429 responses with the poll's bounded Retry-After delay."""

    responses, requests = slack_http
    responses.extend([_slack_http_response(429, retry_after=retry_after), _slack_http_response(200)])
    delays: list[float] = []
    monkeypatch.setattr("angee.messaging_integrate_slack.backend.sleep", delays.append)
    backend = _backend(monkeypatch, WebClient)

    assert backend.test_pages.next_batch() == []
    assert len(requests) == 2
    assert requests[0].get_header("Authorization") == "Bearer xoxp-user-token"
    assert delays == [delay]


@pytest.mark.parametrize("discovery", [True, False])
def test_rate_limit_stops_before_the_sync_deadline(
    monkeypatch: pytest.MonkeyPatch,
    slack_http: tuple[deque[Exception], list[Request]],
    discovery: bool,
) -> None:
    """A retry that cannot fit before the drain deadline becomes a transient error."""

    responses, requests = slack_http
    responses.append(_slack_http_response(429))
    delays: list[float] = []
    monkeypatch.setattr("angee.messaging_integrate_slack.backend.sleep", delays.append)
    backend = _backend(monkeypatch, WebClient)
    stream = SimpleNamespace(partition="C1", generation=1, cursor={})

    with pytest.raises(SlackRateLimitError, match="time budget exhausted") as raised:
        if discovery:
            backend.test_pages.next_batch(deadline=monotonic() + 1)
        else:
            backend.extract(stream, 200, deadline=monotonic() + 1)
    assert len(requests) == 1
    assert delays == []
    # Slack's Retry-After carries forward, so the next attempt waits at least that long.
    assert raised.value.retry_after == timedelta(seconds=60)


def test_rate_limit_stops_after_retry_budget(
    monkeypatch: pytest.MonkeyPatch, slack_http: tuple[deque[Exception], list[Request]]
) -> None:
    responses, requests = slack_http
    responses.extend(_slack_http_response(429) for _ in range(6))
    delays: list[float] = []
    monkeypatch.setattr("angee.messaging_integrate_slack.backend.sleep", delays.append)
    backend = _backend(monkeypatch, WebClient)

    with pytest.raises(SlackRateLimitError, match="retry budget exhausted") as raised:
        backend.test_pages.next_batch()
    assert len(requests) == 6
    assert delays == [60.0] * 5
    assert raised.value.retry_after == timedelta(seconds=60)


@pytest.mark.parametrize("connection_first", [True, False])
def test_rate_limit_and_connection_retries_share_the_sdk_budget(
    monkeypatch: pytest.MonkeyPatch,
    slack_http: tuple[deque[Exception], list[Request]],
    connection_first: bool,
) -> None:
    """Mixed failures consume one native attempt count, reset for each request."""

    responses, requests = slack_http
    connection_error = ConnectionResetError("Connection reset")
    if connection_first:
        responses.append(connection_error)
        responses.extend(_slack_http_response(429) for _ in range(5))
    else:
        responses.extend([_slack_http_response(429), connection_error])
    delays: list[float] = []
    connection_delays: list[float] = []
    monkeypatch.setattr("angee.messaging_integrate_slack.backend.sleep", delays.append)
    monkeypatch.setattr("slack_sdk.http_retry.handler.time.sleep", connection_delays.append)
    backend = _backend(monkeypatch, WebClient)

    with pytest.raises(SlackRateLimitError if connection_first else SlackUnavailableError) as raised:
        backend.streams()
    assert raised.value.transient
    assert len(requests) == (6 if connection_first else 2)
    assert delays == [60.0] * (4 if connection_first else 1)
    assert len(connection_delays) == (1 if connection_first else 0)

    responses.extend([_slack_http_response(429), _slack_http_response(200)])
    assert backend.streams() == ()
    assert delays[-1] == 60.0


def test_retry_deadline_survives_client_access_and_is_restored(
    monkeypatch: pytest.MonkeyPatch, slack_http: tuple[deque[Exception], list[Request]]
) -> None:
    """Reading the client preserves an explicit deadline, which ends with the scope."""

    responses, requests = slack_http
    responses.append(_slack_http_response(429))
    delays: list[float] = []
    monkeypatch.setattr("angee.messaging_integrate_slack.backend.sleep", delays.append)
    backend = _backend(monkeypatch, WebClient)
    backend._load_credentials()

    with pytest.raises(SlackRateLimitError, match="time budget exhausted"):
        with backend._rate_limit_retry.deadline(monotonic() + 1):
            backend._client_or_create().users_conversations()
    assert len(requests) == 1
    assert delays == []

    responses.extend([_slack_http_response(429), _slack_http_response(200)])
    assert backend._client_or_create().users_conversations()["ok"] is True
    assert len(requests) == 3
    assert delays == [60.0]


def test_poll_and_live_paths_read_backend_ingest_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Poll drain and live ingest read backend quote policy; the kind stays owner-derived.

    ``quote_edges`` is the one per-backend ingest declaration left; the functional
    kind is decided inside ``Message.objects.ingest`` from structural facts, so
    neither path may pass a kind.
    """

    calls: list[dict[str, Any]] = []
    edge_batches: list[list[Any]] = []

    class IngestManager:
        def ingest(self, batch: list[ParsedMessage], **kwargs: Any) -> list[ParsedMessage]:
            calls.append(kwargs)
            return batch

        def resolve_ingest_edges(self, messages: list[Any]) -> None:
            edge_batches.append(messages)

    message_model = SimpleNamespace(objects=IngestManager())
    monkeypatch.setattr("angee.messaging.backends.apps.get_model", lambda *_args: message_model)

    def drain(backend_class: type[ChannelBackend]) -> None:
        backend = backend_class(_BridgeStub())
        page = StreamPage(records=[ParsedMessage(external_id="one", platform="test", body=body_part("one"))], cursor={})
        outcomes = tuple(backend.apply_record(None, record) for record in page.records)
        assert len(outcomes) == 1
        backend.finish_page(None, page, outcomes)

    drain(SlackChannelBackend)
    drain(ImapChannelBackend)

    assert calls[0]["quote_edges"] is False
    assert calls[1]["quote_edges"] is False
    assert len(edge_batches) == 1
    assert all("message_kind" not in call for call in calls)

    calls.clear()
    monkeypatch.setattr("angee.messaging.session.apps.get_model", lambda *_args: message_model)

    class TestLiveSession(LiveChannelSession):
        def _with_media(self, message: Any, _payload: Any) -> Any:
            return message

        def _after_ingest(self, _batch: list[tuple[Any, Any]], _landed: list[Any]) -> None:
            pass

        def _report(self, state: PairingState, **pairing: Any) -> None:
            del state, pairing

        def _still_wanted(self) -> bool:
            return True

    session = TestLiveSession.__new__(TestLiveSession)
    session.live_impl = cast(
        Any,
        SimpleNamespace(
            quote_edges=True,
            parse_live_message=lambda message: message,
        ),
    )
    session.bridge = object()
    session.landed = 0
    session.pairing = PairingState.PAIRED

    assert session._ingest([(ParsedMessage(external_id="live", platform="test"), None)]) is True
    assert calls[0]["quote_edges"] is True
    assert "message_kind" not in calls[0]


class IncrementalWebClient:
    """Real-shaped Slack fake: history has roots; replies come only from replies."""

    history_calls: ClassVar[list[dict[str, Any]]] = []
    history_responses: ClassVar[list[list[dict[str, Any]]]] = []
    reply_calls: ClassVar[list[dict[str, Any]]] = []
    top_level_messages: ClassVar[list[dict[str, Any]]] = [
        {"ts": "1784700000.000001", "user": "U1", "text": "Parent"},
        {"ts": "1784700002.000001", "user": "U1", "text": "Newer root"},
    ]
    replies: ClassVar[list[dict[str, Any]]] = [
        {
            "ts": "1784700001.000001",
            "thread_ts": "1784700000.000001",
            "user": "U2",
            "text": "Reply",
        },
    ]

    def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
        assert token == "xoxp-user-token"

    def users_conversations(self, **_kwargs: Any) -> dict[str, Any]:
        return {"channels": [{"id": "C1", "name": "general", "is_channel": True}]}

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.history_calls.append(kwargs)
        oldest = Decimal(str(kwargs["oldest"]))
        messages: list[dict[str, Any]] = []
        for raw in self.top_level_messages:
            if Decimal(raw["ts"]) <= oldest:
                continue
            item = dict(raw)
            if item["ts"] == "1784700000.000001":
                item.update(thread_ts=item["ts"], reply_count=len(self.replies))
            messages.append(item)
        messages.sort(key=lambda item: Decimal(item["ts"]), reverse=True)
        self.history_responses.append(messages)
        return {"messages": messages}

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.reply_calls.append(kwargs)
        oldest = Decimal(str(kwargs["oldest"]))
        parent = {
            "ts": "1784700000.000001",
            "thread_ts": "1784700000.000001",
            "reply_count": len(self.replies),
            "user": "U1",
            "text": "Parent",
        }
        replies = [item for item in self.replies if Decimal(item["ts"]) > oldest]
        return {"messages": [parent, *replies]}

    def users_list(self, **_kwargs: Any) -> dict[str, Any]:
        return {
            "members": [
                {"id": "U1", "name": "linus", "profile": {"display_name": "Linus"}},
                {"id": "U2", "name": "grace", "profile": {"display_name": "Grace"}},
            ]
        }


def _slack_channel(slug: str = "slack") -> Any:
    return make_integration(
        slug,
        kind=CredentialKind.STATIC_TOKEN,
        material={"api_key": "xoxp-user-token"},
        model=Channel,
        backend_class="slack",
        subscription_state={"team_id": "T1", "own_id": "U0"},
    )


@pytest.mark.parametrize("change", ["rotate", "repoint"])
def test_extract_reloads_credential_and_reused_client_between_pages(db: None, change: str) -> None:
    """Secret rotation and credential replacement both update the retained client."""

    with system_context(reason="tests.slack.credential_freshness"):
        channel = _slack_channel("slack-freshness")
        backend = SlackChannelBackend(channel)
        stream = SimpleNamespace(partition="C1", generation=1)
        backend._stream_identity = (stream.partition, stream.generation)
        backend._work = deque()
        assert backend.extract(stream, 1).exhausted
        cached = backend.bridge.credential
        client = backend._client_or_create()
        assert client.token == "xoxp-user-token"

        if change == "rotate":
            current = Credential.objects.get(pk=cached.pk)
            current.replace_material({"api_key": "xoxp-rotated-token"})
        else:
            current = Credential.objects.create_local_credential(
                channel.owner,
                kind=CredentialKind.STATIC_TOKEN,
                name="Replacement Slack credential",
                material={"api_key": "xoxp-rotated-token"},
            )
            Channel._base_manager.filter(pk=channel.pk).update(credential=current)
        assert backend.bridge.credential is cached
        assert cached.secret_value() == "xoxp-user-token"
        assert client.token == "xoxp-user-token"

        assert backend.extract(stream, 1).exhausted
        assert backend._credential.pk == current.pk
        assert backend._credential.secret_value() == "xoxp-rotated-token"
        assert backend._client_or_create() is client
        assert client.token == "xoxp-rotated-token"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("last_ts,expected", [("1784700000.000001", 1), ("1784700002.000001", 0)])
def test_retained_slack_position_continues_without_reimport(
    monkeypatch: pytest.MonkeyPatch, last_ts: str, expected: int,
) -> None:
    """The conversation's native stream retains its watermark across syncs."""

    monkeypatch.setattr(SlackChannelBackend, "client_class", IncrementalWebClient)
    channel = _slack_channel("slack-retained")
    with system_context(reason="test slack retained stream position"):
        current_stream(channel, "messages", "C1", cursor={"conversation": {"last_ts": last_ts}, "threads": {}})
        assert channel.run_sync(now=datetime(2026, 7, 22, 10, 0, tzinfo=UTC)) == expected
        assert channel.run_sync(now=datetime(2026, 7, 22, 10, 0, tzinfo=UTC)) == 0
    assert Message._base_manager.count() == expected


@pytest.mark.django_db(transaction=True)
def test_late_reply_below_history_watermark_lands_on_the_next_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active thread is rescanned even after its parent falls below history oldest."""

    IncrementalWebClient.history_calls = []
    IncrementalWebClient.history_responses = []
    IncrementalWebClient.reply_calls = []
    IncrementalWebClient.replies = [
        {
            "ts": "1784700001.000001",
            "thread_ts": "1784700000.000001",
            "user": "U2",
            "text": "Reply",
        }
    ]
    monkeypatch.setattr(SlackChannelBackend, "client_class", IncrementalWebClient)
    channel = _slack_channel("slack-incremental")

    with system_context(reason="test slack incremental sync"):
        assert channel.run_sync(now=datetime(2026, 7, 22, 10, 0, tzinfo=UTC)) == 3
        IncrementalWebClient.replies.append(
            {
                "ts": "1784700003.000001",
                "thread_ts": "1784700000.000001",
                "user": "U2",
                "text": "Late reply",
            }
        )
        assert channel.run_sync(now=datetime(2026, 7, 22, 10, 5, tzinfo=UTC)) == 1

    assert Message._base_manager.count() == 4
    assert Thread._base_manager.count() == 1
    thread = Thread._base_manager.get()
    assert thread.external_id == f"chat:{channel.pk}:C1"
    assert thread.modality == Thread.Modality.GROUP
    assert set(Message._base_manager.values_list("message_type", flat=True)) == {Message.MessageKind.CHAT}
    assert Part._base_manager.filter(role=Part.PartRole.BODY).count() == 4
    parent = Message._base_manager.get(external_id="C1/1784700000.000001")
    assert set(
        Message._base_manager.filter(external_id__in=["C1/1784700001.000001", "C1/1784700003.000001"])
        .values_list("reply_to", flat=True)
    ) == {parent.pk}
    assert Message._base_manager.get(external_id="C1/1784700002.000001").reply_to is None
    channel.refresh_from_db()
    assert current_stream(channel, "messages", "C1").cursor == {
        "conversation": {"last_ts": "1784700002.000001"},
        "threads": {"1784700000.000001": "1784700003.000001"},
    }
    assert RecordLink._base_manager.count() == 0
    assert IncrementalWebClient.history_calls[-1]["oldest"] == "1784700002.000001"
    assert IncrementalWebClient.history_responses[-1] == []
    assert IncrementalWebClient.reply_calls[-1]["oldest"] == "1784700001.000001"


@pytest.mark.parametrize(
    ("code", "raised", "message"),
    [
        ("invalid_auth", SlackTokenRefused, "Slack refused the channel's sync; check its User OAuth token and scopes."),
        ("method_deprecated", SlackApiError, "Integration operation failed."),
    ],
)
def test_a_refused_sync_reports_a_token_refusal_and_keeps_others_generic(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    raised: type[Exception],
    message: str,
) -> None:
    """Slack API failures mark runtime telemetry without changing poll lifecycle; only a token refusal names it."""

    del db

    class FailingWebClient:
        def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
            assert token == "xoxp-user-token"

        def users_conversations(self, **_kwargs: Any) -> dict[str, Any]:
            response = SimpleNamespace(status_code=403, headers={}, data={"ok": False, "error": code})
            raise SlackApiError("Slack API failed", response)

    monkeypatch.setattr(SlackChannelBackend, "client_class", FailingWebClient)
    channel = _slack_channel(f"slack-failure-{code}")

    with system_context(reason="test slack api failure"), pytest.raises(raised):
        channel.run_sync(now=datetime(2026, 7, 22, 11, 0, tzinfo=UTC))

    channel.refresh_from_db()
    assert channel.lifecycle == "connected"
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.sync_error == message


@pytest.mark.django_db(transaction=True)
def test_connect_probes_before_transaction_and_failed_auth_creates_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """auth.test failure runs outside atomic and leaves no credential or channel."""

    admin = _platform_admin("msg-slack-probe-admin")
    with system_context(reason="test slack vendor seed"):
        Vendor.objects.create(slug="slack", display_name="Slack")
    before_credentials = Credential._base_manager.count()

    class FailingProbeClient:
        def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
            assert token == "xoxp-invalid"

        def auth_test(self) -> dict[str, Any]:
            assert connection.in_atomic_block is False
            raise _slack_error(401)

    monkeypatch.setattr(SlackChannelBackend, "client_class", FailingProbeClient)

    with pytest.raises(ValueError, match="rejected the token or it lacks the required scopes"):
        create_slack_channel(admin, name="Acme", token="xoxp-invalid")

    assert Credential._base_manager.count() == before_credentials
    assert Channel._base_manager.filter(backend_class="slack").count() == 0


@pytest.mark.django_db(transaction=True)
def test_connect_persists_verified_workspace_in_one_write_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful auth.test facts become one connected workspace channel."""

    admin = _platform_admin("msg-slack-connect-admin")
    with system_context(reason="test slack vendor seed"):
        Vendor.objects.create(slug="slack", display_name="Slack")

    class ProbeClient:
        def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
            assert token == "xoxp-valid"

        def auth_test(self) -> dict[str, Any]:
            assert connection.in_atomic_block is False
            return {"ok": True, "team_id": "T123", "user_id": "U123", "team": "Verified Workspace"}

    monkeypatch.setattr(SlackChannelBackend, "client_class", ProbeClient)
    channel = create_slack_channel(admin, name="Requested label", token="xoxp-valid")

    channel.refresh_from_db()
    assert channel.display_name == "Verified Workspace"
    assert channel.subscription_state == {"team_id": "T123", "own_id": "U123"}
    assert channel.lifecycle == "connected"
    assert channel.credential.kind == CredentialKind.STATIC_TOKEN
    assert channel.credential.secret_value() == "xoxp-valid"


def _slack_error(status: int, headers: Mapping[str, str] | None = None) -> SlackApiError:
    response = SimpleNamespace(
        status_code=status,
        headers=dict(headers or {}),
        data={"ok": False, "error": "ratelimited" if status == 429 else "invalid_auth"},
    )
    return SlackApiError("Slack API failed", response)


def _slack_refusal(code: str) -> SlackApiError:
    response = SimpleNamespace(status_code=200, headers={}, data={"ok": False, "error": code})
    return SlackApiError("Slack API failed", response)


class UnreadableDirectClient(FakeWebClient):
    """The workspace lists D1, but its history is refused with ``refusal`` until that is cleared."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []
    refusal: ClassVar[str] = "channel_not_found"

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs["channel"] == "D1" and self.refusal:
            self.calls.append(("conversations.history", kwargs))
            raise _slack_refusal(self.refusal)
        return super().conversations_history(**kwargs)


@pytest.mark.parametrize(
    "code", ["channel_not_found", "not_in_channel", "channel_is_limited_access", "team_access_not_granted"]
)
def test_unreadable_conversation_is_skipped_while_the_others_land(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: str
) -> None:
    """A conversation Slack refuses to read is recorded and skipped; it resumes when access returns."""

    monkeypatch.setattr(UnreadableDirectClient, "refusal", code)
    bridge = _BridgeStub()
    backend = _backend(monkeypatch, UnreadableDirectClient, bridge=bridge)
    with caplog.at_level("WARNING", logger="angee.messaging_integrate_slack.backend"):
        landed = [message.external_id for batch in iter(backend.test_pages.next_batch, []) for message in batch]
        cursors = backend.test_pages.cursors
        again = _backend(monkeypatch, UnreadableDirectClient, bridge=bridge)
        again.test_pages = AdapterPages(again, cursors=cursors)
        assert again.test_pages.next_batch() != []  # C1 again from its own (empty) watermark
        while again.test_pages.next_batch():
            pass

    assert "D1/200.000001" not in landed
    assert "C1/103.000001" in landed
    assert cursors["D1"] == {"conversation": {"unreadable": code}}
    assert again.test_pages.cursors["D1"] == {"conversation": {"unreadable": code}}
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 1  # a conversation that stays unreadable is not reported every poll
    assert "D1" in warnings[0] and code in warnings[0]

    monkeypatch.setattr(UnreadableDirectClient, "refusal", "")
    restored = _backend(monkeypatch, UnreadableDirectClient, bridge=bridge)
    restored.test_pages = AdapterPages(restored, cursors=again.test_pages.cursors)
    resumed = [message.external_id for batch in iter(restored.test_pages.next_batch, []) for message in batch]
    assert "D1/200.000001" in resumed
    assert restored.test_pages.cursors["D1"] == {"conversation": {"last_ts": "200.000001"}}


@pytest.mark.parametrize(
    "code", ["invalid_auth", "token_revoked", "account_inactive", "missing_scope", "access_denied"]
)
def test_token_wide_refusal_still_fails_the_poll(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """Only conversation-scoped refusals are skipped; authentication and scope refusals stay permanent failures."""

    monkeypatch.setattr(UnreadableDirectClient, "refusal", code)
    backend = _backend(monkeypatch, UnreadableDirectClient)
    with pytest.raises(SlackTokenRefused):
        while backend.test_pages.next_batch():
            pass


@pytest.mark.django_db(transaction=True)
def test_sync_succeeds_when_one_listed_conversation_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """One unreadable DM no longer fails the channel's whole sync."""

    class Client(IncrementalWebClient):
        def users_conversations(self, **_kwargs: Any) -> dict[str, Any]:
            return {"channels": [{"id": "C1", "name": "general", "is_channel": True}, {"id": "D9", "is_im": True}]}

        def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["channel"] == "D9":
                raise _slack_refusal("channel_not_found")
            return super().conversations_history(**kwargs)

    IncrementalWebClient.history_calls = []
    IncrementalWebClient.history_responses = []
    IncrementalWebClient.reply_calls = []
    IncrementalWebClient.replies = [
        {"ts": "1784700001.000001", "thread_ts": "1784700000.000001", "user": "U2", "text": "Reply"}
    ]
    monkeypatch.setattr(SlackChannelBackend, "client_class", Client)
    channel = _slack_channel("slack-unreadable")

    with system_context(reason="test slack unreadable conversation"):
        assert channel.run_sync(now=datetime(2026, 7, 22, 10, 0, tzinfo=UTC)) == 3
        channel.refresh_from_db()
        assert channel.sync_stage != channel.SyncStage.FAILED
        assert channel.sync_error == ""
        assert current_stream(channel, "messages", "D9").cursor == {"conversation": {"unreadable": "channel_not_found"}}


def test_deleted_thread_parent_leaves_the_reply_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    """``thread_not_found`` forgets that thread's watermark instead of failing the conversation."""

    class Client(FakeWebClient):
        def conversations_history(self, **_kwargs: Any) -> dict[str, Any]:
            return {"messages": []}

        def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["ts"] == "99.000001":
                raise _slack_refusal("thread_not_found")
            return {"messages": [{"ts": "98.000002", "thread_ts": "98.000001", "user": "U1", "text": "Kept"}]}

    backend = _backend(monkeypatch, Client, config={"backfill_days": 100_000})
    backend.test_pages = AdapterPages(
        backend, cursors={"C1": {"conversation": {}, "threads": {"98.000001": "98.000001", "99.000001": "99.000001"}}}
    )
    landed = [message.external_id for batch in iter(backend.test_pages.next_batch, []) for message in batch]

    assert landed == ["C1/98.000002"]
    assert backend.test_pages.cursors["C1"]["threads"] == {"98.000001": "98.000002"}


@pytest.mark.parametrize(
    "file",
    [
        {"is_external": True, "external_type": "gdrive", "url_private": "https://docs.google.com/document/d/1"},
        {"url_private": "https://example.com/files/report.pdf"},
        {"url_private": "http://files.slack.com/insecure.pdf"},
        {"url_private": "https://files.slack.com.example.com/report.pdf"},
    ],
)
def test_user_token_is_sent_only_to_slack_file_hosts(file: dict[str, Any]) -> None:
    """An external or foreign-host file stays a marker; the user token never leaves Slack."""

    backend = SlackChannelBackend(_BridgeStub())
    backend._credential = backend.bridge.credential
    with mock_transport(lambda request: httpx2.Response(200, content=b"bytes")) as requests:
        assert backend._download_file({"size": 5, **file}) is None
    assert requests == []


def test_enterprise_file_host_receives_the_token() -> None:
    backend = SlackChannelBackend(_BridgeStub())
    backend._credential = backend.bridge.credential
    with mock_transport(lambda request: httpx2.Response(200, content=b"bytes")) as requests:
        assert backend._download_file({"url_private": "https://files.acme.enterprise.slack.com/f.pdf"}) == b"bytes"
    assert requests[0].headers["authorization"] == "Bearer xoxp-user-token"


class ConnectWorkspaceClient(FakeWebClient):
    """A workspace whose DM peer and group-DM member are Slack Connect users missing from ``users.list``."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    def users_conversations(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "channels": [
                {"id": "C1", "name": "general", "is_channel": True},
                {"id": "D2", "is_im": True, "user": "UX1"},
                {"id": "G3", "name": "mpdm-ada--grace--ext-1", "is_mpim": True},
            ]
        }

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        texts = {
            "C1": "Hi <@UX1> and <@U2|grace>, see <#C1|> &amp; <https://example.com/a?b=1&amp;c=2|the doc>; <!here>",
            "D2": "ping <@UGONE> about <mailto:ada@example.com|ada@example.com>",
            "G3": "<http://ap.example.com|ap.example.com>",
        }
        return {"messages": [{"ts": "300.000001", "user": "UX1", "text": texts[kwargs["channel"]]}]}

    def conversations_members(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("conversations.members", kwargs))
        return {"members": ["U0", "U2", "UX1"]}

    def users_info(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("users.info", kwargs))
        if kwargs["user"] == "UX1":
            return {"user": {"id": "UX1", "name": "martin", "profile": {"real_name": "Martin K", "display_name": ""}}}
        raise _slack_refusal("user_not_found")


def test_slack_connect_names_titles_and_mentions_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Senders, mentions and conversation titles carry names, reading users ``users.list`` lacks once."""

    ConnectWorkspaceClient.calls = []
    backend = _backend(monkeypatch, ConnectWorkspaceClient)
    messages = {
        message.thread.external_id: message
        for batch in iter(backend.test_pages.next_batch, [])
        for message in batch
        if message.thread is not None
    }

    general, direct, group = messages["C1"], messages["D2"], messages["G3"]
    assert general.sender is not None
    assert (general.sender.display_name, general.sender.value) == ("Martin K", "@martin")
    assert general.body is not None and general.body.text == (
        "Hi @Martin K and @Grace, see #general & the doc (https://example.com/a?b=1&c=2); @here"
    )
    assert direct.body is not None and direct.body.text == "ping @UGONE about ada@example.com"
    assert group.body is not None and group.body.text == "ap.example.com"
    assert general.thread is not None and general.thread.title == "#general"
    assert direct.thread is not None and direct.thread.title == "Martin K"
    assert group.thread is not None and group.thread.title == "Grace, Martin K"
    looked_up = [kwargs["user"] for name, kwargs in ConnectWorkspaceClient.calls if name == "users.info"]
    assert sorted(looked_up) == ["UGONE", "UX1"]  # each unknown user is read once
    assert [name for name, _ in ConnectWorkspaceClient.calls].count("conversations.members") == 1


def test_mpim_title_falls_back_to_slack_handle_without_named_members() -> None:
    message = parsed_message(
        {"ts": "1.1", "user": "U1", "text": "hi"},
        conversation={"id": "G1", "name": "mpdm-a--b-1", "is_mpim": True, "members": ["U0"]},
        team_id="T1",
        own_id="U0",
        users={},
    )
    assert message is not None and message.thread is not None
    assert message.thread.title == "mpdm-a--b-1"


def test_a_sender_email_is_kept_on_their_handle() -> None:
    """``users:read.email`` puts the profile address on the sender handle's evidence."""

    message = parsed_message(
        {"ts": "1.000001", "user": "U1", "text": "Hi"},
        conversation={"id": "C1", "name": "general", "is_channel": True},
        team_id="T1",
        own_id="U0",
        users={"U1": {"id": "U1", "name": "linus", "profile": {"display_name": "Linus", "email": "linus@example.com"}}},
    )
    assert message is not None and message.sender is not None
    assert message.sender.metadata == {"email": "linus@example.com"}
    unlisted = parsed_message(
        {"ts": "1.000002", "user": "U2", "text": "Hi"},
        conversation={"id": "C1", "name": "general", "is_channel": True},
        team_id="T1",
        own_id="U0",
        users={},
    )
    assert unlisted is not None and unlisted.sender is not None and unlisted.sender.metadata == {}


def test_slack_channels_are_live_capable() -> None:
    """The reconciler hosts a session for every connected Slack channel."""

    assert "slack" in Channel.live_implementation_keys()


class FakeSocketModeClient:
    """In-memory Socket Mode connection: ``connect`` delivers the scripted envelopes."""

    instances: ClassVar[list[FakeSocketModeClient]] = []
    envelopes: ClassVar[list[dict[str, Any]]] = []
    refused_tokens: ClassVar[set[str]] = set()
    on_connect: ClassVar[Any] = None

    def __init__(self, *, app_token: str, auto_reconnect_enabled: bool) -> None:
        assert auto_reconnect_enabled is True
        self.app_token = app_token
        self.socket_mode_request_listeners: list[Any] = []
        self.acknowledged: list[str] = []
        self.closed = False
        self.instances.append(self)

    def connect(self) -> None:
        if self.app_token in self.refused_tokens:
            raise _slack_refusal("invalid_auth")
        for envelope in self.envelopes:
            request = SocketModeRequest(**envelope)
            for listener in self.socket_mode_request_listeners:
                listener(self, request)
        if self.on_connect is not None:
            self.on_connect()

    def send_socket_mode_response(self, response: Any) -> None:
        self.acknowledged.append(response.envelope_id)

    def close(self) -> None:
        self.closed = True


class LiveWebClient(IncrementalWebClient):
    """The incremental Web API fake, also answering the app-level token probe."""

    def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
        assert token == "xoxp-user-token" or token.startswith("xapp-")
        self.token = token

    def apps_connections_open(self, *, app_token: str) -> dict[str, Any]:
        assert self.token == app_token
        return {"ok": True, "url": "wss://wss-primary.slack.com/link"}


def _live_slack_channel(slug: str, *, app_token: str = "xapp-app-token") -> Any:
    material = {"api_key": "xoxp-user-token", **({"app_token": app_token} if app_token else {})}
    channel = make_integration(
        slug,
        kind=CredentialKind.STATIC_TOKEN,
        material=material,
        model=Channel,
        backend_class="slack",
        lifecycle="connected",
        subscription_state={"team_id": "T1", "own_id": "U0", "desired": Channel.LiveState.LIVE},
        # The fixture's messages are from July 2026; the session syncs at the wall clock.
        config={"backfill_days": 36500},
    )
    return channel


@pytest.fixture
def slack_live(
    settings: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[type[FakeSocketModeClient]]:
    """Run Slack sessions against in-memory Web API and Socket Mode clients, waking often."""

    settings.ANGEE_DATA_DIR = str(tmp_path / "data")
    FakeSocketModeClient.instances = []
    FakeSocketModeClient.envelopes = []
    FakeSocketModeClient.refused_tokens = set()
    FakeSocketModeClient.on_connect = None
    IncrementalWebClient.replies = []
    monkeypatch.setattr(SlackChannelBackend, "client_class", LiveWebClient)
    monkeypatch.setattr(SlackSession, "socket_client_class", FakeSocketModeClient)
    monkeypatch.setattr(integrate_session, "WAKE_SECONDS", 0.05)
    monkeypatch.setattr(slack_session, "WAKE_SECONDS", 0.05)
    yield FakeSocketModeClient


class _SessionHost:
    """Run one channel's live session on its own thread, as the session task does."""

    def __init__(self, channel: Any) -> None:
        self.stop_event = threading.Event()
        self.outcome: dict[str, Any] = {}
        self._thread = threading.Thread(target=self._run, args=(channel,), daemon=True)
        self._thread.start()

    def _run(self, channel: Any) -> None:
        try:
            self.outcome.update(
                run_bridge_session_job(channel._meta.label_lower, channel.pk, stop_event=self.stop_event)
            )
        finally:
            connection.close()

    def wait_for(self, condition: Callable[[], bool], *, timeout: float = 30.0) -> None:
        """Wait until ``condition()`` holds while the session runs."""

        deadline = monotonic() + timeout
        while not condition():
            assert self._thread.is_alive(), f"The session ended first: {self.outcome}"
            assert monotonic() < deadline, "The session did not reach the expected state in time."
            sleep(0.02)

    def ended(self, *, timeout: float = 30.0) -> dict[str, Any]:
        """Wait for the session to end on its own and return the task's outcome."""

        self._thread.join(timeout=timeout)
        assert not self._thread.is_alive(), "The session did not end on its own."
        return self.outcome

    def stop(self) -> dict[str, Any]:
        """Stop the session as a shutting-down worker does and return the task's outcome."""

        self.stop_event.set()
        return self.ended()


def _pairing(channel: Any) -> dict[str, Any]:
    progress = Channel._base_manager.values_list("sync_progress", flat=True).get(pk=channel.pk) or {}
    return dict((progress.get("details") or {}).get("pairing") or {})


def _paired_after_sync(channel: Any, since: datetime) -> Callable[[], bool]:
    """Whether a sync completed after ``since`` and its session then reported itself paired."""

    def paired() -> bool:
        completed = Channel._base_manager.values_list("last_sync_completed_at", flat=True).get(pk=channel.pk)
        return completed is not None and completed > since and _pairing(channel).get("state") == PairingState.PAIRED

    return paired


def _message_event(ts: str, text: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "events_api",
        "envelope_id": f"envelope-{ts}",
        "payload": {"event": {"type": "message", "channel": "C1", "user": "U1", "ts": ts, "text": text, **extra}},
    }


@pytest.mark.django_db(transaction=True)
def test_a_pushed_message_is_acknowledged_and_lands(slack_live: type[FakeSocketModeClient]) -> None:
    """Socket Mode delivers a message: the envelope is acknowledged and the message lands at once."""

    channel = _live_slack_channel("slack-live-push")
    stop_event = threading.Event()
    slack_live.envelopes = [
        _message_event("1784700005.000001", "Pushed <@U2>"),
        {"type": "hello", "envelope_id": "hello-1", "payload": {}},
    ]
    # The first drained event after the push ends the session, before any timed sync runs.
    slack_live.on_connect = stop_event.set
    session = SlackSession(channel, stop_event=stop_event)
    with system_context(reason="test slack live push"), channel.sync_lock() as acquired:
        assert acquired
        session.run()

    (client,) = slack_live.instances
    assert client.app_token == "xapp-app-token"
    assert client.acknowledged == ["envelope-1784700005.000001", "hello-1"]
    assert client.closed is True
    pushed = Message._base_manager.get(external_id="C1/1784700005.000001")
    assert pushed.thread.external_id == f"chat:{channel.pk}:C1"
    assert Part._base_manager.get(message=pushed, role=Part.PartRole.BODY).fragment.text == "Pushed @Grace"
    assert session.landed == 1


@pytest.mark.django_db(transaction=True)
def test_the_timed_sync_runs_inside_the_session_and_its_success_pairs_it(
    slack_live: type[FakeSocketModeClient],
) -> None:
    """Without an app token the session only runs the stream sync; once it succeeds, the session is paired."""

    channel = _live_slack_channel("slack-live-poll", app_token="")
    started = datetime.now(UTC)
    host = _SessionHost(channel)
    host.wait_for(_paired_after_sync(channel, started))
    outcome = host.stop()

    assert outcome["ok"] is True and outcome["state"] == PairingState.PAIRED
    assert slack_live.instances == []
    assert set(Message._base_manager.values_list("external_id", flat=True)) == {
        "C1/1784700000.000001",
        "C1/1784700002.000001",
    }
    channel.refresh_from_db()
    assert channel.next_sync_at is None
    assert channel.last_sync_completed_at is not None


_TOKEN_REFUSED = "Slack refused the channel's sync; check its User OAuth token and scopes."
_UNAVAILABLE = "Slack did not answer in time or failed to answer; a later sync retries."


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("method", "failure", "transient", "message"),
    [
        ("conversations_history", TimeoutError("The read operation timed out"), True, f"messages (C1): {_UNAVAILABLE}"),
        ("users_conversations", _slack_error(503), True, _UNAVAILABLE),
        (
            "users_conversations",
            SlackRateLimitError("Slack rate-limit retry budget exhausted; resume on the next poll."),
            True,
            "Slack rate-limit retry budget exhausted; resume on the next poll.",
        ),
        ("users_conversations", _slack_refusal("invalid_auth"), False, _TOKEN_REFUSED),
        ("conversations_history", _slack_refusal("missing_scope"), False, f"messages (C1): {_TOKEN_REFUSED}"),
    ],
    ids=["history-timeout", "server-error", "rate-limited", "auth-refused", "scope-refused"],
)
def test_a_failed_timed_sync_ends_the_session_and_only_a_token_refusal_waits_for_the_operator(
    slack_live: type[FakeSocketModeClient],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    failure: Exception,
    transient: bool,
    message: str,
) -> None:
    """The live-session runner owns the outcome of a failed timed sync.

    A timeout, a Slack server error or an exhausted rate limit is transient: the
    channel stays healthy and the reconciler restarts the session after
    ``live_retry_at``. A token or scope refusal latches the channel's runtime
    health with the message that names the token.
    """

    def fail(_self: Any, **_kwargs: Any) -> dict[str, Any]:
        raise failure

    monkeypatch.setattr(IncrementalWebClient, method, fail)
    channel = _live_slack_channel(f"slack-live-failed-{method}-{type(failure).__name__}", app_token="")

    outcome = run_bridge_session_job(channel._meta.label_lower, channel.pk, stop_event=threading.Event())

    assert outcome["ok"] is False and outcome["session_error"] is True
    channel.refresh_from_db()
    assert channel.sync_stage == channel.SyncStage.FAILED
    assert channel.sync_error == message
    if transient:
        assert channel.runtime_status == IntegrationRuntimeStatus.OK
        assert channel.live_retry_at is not None and channel.live_retry_attempts == 1
        with system_context(reason="test slack live retry"):
            candidates = type(channel).objects.live_session_candidates(now=channel.live_retry_at)
            assert candidates.filter(pk=channel.pk).exists()
    else:
        assert channel.runtime_status == IntegrationRuntimeStatus.ERROR
        assert channel.live_retry_at is None


@pytest.mark.django_db(transaction=True)
def test_a_session_that_keeps_failing_before_its_first_sync_backs_off_longer_each_time(
    slack_live: type[FakeSocketModeClient], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each restart that fails before a sync succeeds doubles the wait; the first successful sync ends the streak."""

    def unavailable(_self: Any, **_kwargs: Any) -> dict[str, Any]:
        raise _slack_error(503)

    channel = _live_slack_channel("slack-live-backoff")
    with monkeypatch.context() as outage:
        outage.setattr(IncrementalWebClient, "users_conversations", unavailable)
        for attempts in (1, 2):
            started = datetime.now(UTC)
            outcome = run_bridge_session_job(channel._meta.label_lower, channel.pk, stop_event=threading.Event())
            assert outcome["ok"] is False and outcome["session_error"] is True
            channel.refresh_from_db()
            assert channel.runtime_status == IntegrationRuntimeStatus.OK
            assert channel.live_retry_attempts == attempts
            assert channel.live_retry_at is not None
            assert channel.live_retry_at - started >= timedelta(minutes=2 ** (attempts - 1))
            assert _pairing(channel).get("state") != PairingState.PAIRED

    recovered = datetime.now(UTC)
    host = _SessionHost(channel)
    host.wait_for(_paired_after_sync(channel, recovered))
    assert host.stop()["ok"] is True
    channel.refresh_from_db()
    assert channel.live_retry_attempts == 0 and channel.live_retry_at is None
    assert channel.sync_error == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("directory_failure", "transient"),
    [(OSError("Slack is unreachable."), False), (TimeoutError("The read operation timed out"), True)],
    ids=["permanent", "transient"],
)
def test_a_pushed_event_that_cannot_land_is_left_to_the_timed_sync_unless_the_failure_is_transient(
    slack_live: type[FakeSocketModeClient],
    monkeypatch: pytest.MonkeyPatch,
    directory_failure: Exception,
    transient: bool,
) -> None:
    """A pushed message Slack will not list, or cannot name, is skipped and the session goes on.

    A transient failure (here a timed-out directory read) ends the session on
    the runner's backoff instead, as it does for a message that fails to land.
    """

    failures = [directory_failure]
    users_list = IncrementalWebClient.users_list

    def directory(self: Any, **kwargs: Any) -> dict[str, Any]:
        if failures:
            raise failures.pop()
        return users_list(self, **kwargs)

    monkeypatch.setattr(IncrementalWebClient, "users_list", directory)
    slack_live.envelopes = [
        _message_event("1784700008.000001", "Elsewhere", channel="C404"),
        _message_event("1784700009.000001", "Unnamed"),
    ]
    channel = _live_slack_channel(f"slack-live-unlandable-{transient}")

    started = datetime.now(UTC)
    host = _SessionHost(channel)
    if transient:
        outcome = host.ended()
        assert outcome["ok"] is False and outcome["session_error"] is True
        channel.refresh_from_db()
        assert channel.runtime_status == IntegrationRuntimeStatus.OK
        assert channel.live_retry_attempts == 1
    else:
        host.wait_for(_paired_after_sync(channel, started))
        assert host.stop()["ok"] is True
    (client,) = slack_live.instances
    assert client.acknowledged == ["envelope-1784700008.000001", "envelope-1784700009.000001"]
    assert not Message._base_manager.filter(external_id__in=["C404/1784700008.000001", "C1/1784700009.000001"]).exists()


@pytest.mark.django_db(transaction=True)
def test_a_refused_app_token_keeps_the_channel_syncing_until_a_new_token_takes_effect(
    slack_live: type[FakeSocketModeClient],
) -> None:
    """Slack refusing the optional app token leaves the timed sync running and says so.

    Setting a new token reaches the running session: it ends cleanly, and the
    session started after it opens Socket Mode with the new token. Clearing the
    token ends that one in turn.
    """

    slack_live.refused_tokens = {"xapp-revoked"}
    channel = _live_slack_channel("slack-live-refused-app-token", app_token="xapp-revoked")

    started = datetime.now(UTC)
    refused = _SessionHost(channel)
    refused.wait_for(_paired_after_sync(channel, started))
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK
    assert _pairing(channel)["message"] == SOCKET_MODE_REFUSED
    assert Message._base_manager.filter(external_id="C1/1784700002.000001").exists()
    (revoked,) = slack_live.instances
    assert revoked.closed is True

    set_slack_app_token(channel, app_token="xapp-app-token")
    outcome = refused.ended()
    assert outcome["ok"] is True and outcome["state"] == PairingState.PAIRED
    channel.refresh_from_db()
    assert channel.runtime_status == IntegrationRuntimeStatus.OK

    restarted = datetime.now(UTC)
    live = _SessionHost(channel)  # as the reconciler starts it
    live.wait_for(_paired_after_sync(channel, restarted))
    assert [client.app_token for client in slack_live.instances] == ["xapp-revoked", "xapp-app-token"]
    assert slack_live.instances[1].closed is False
    assert "message" not in _pairing(channel)

    set_slack_app_token(channel, app_token="")
    assert live.ended()["ok"] is True
    assert "app_token" not in channel.fresh_credential().reveal()
    channel.refresh_from_db()
    assert channel.subscription_state["desired"] == Channel.LiveState.LIVE


class AppTokenProbeClient:
    """Web API fake answering ``auth.test`` for the user token and ``apps.connections.open`` for the app token."""

    refused: ClassVar[bool] = False

    def __init__(self, *, token: str, retry_handlers: list[RetryHandler] | None = None) -> None:
        self.token = token

    def auth_test(self) -> dict[str, Any]:
        assert self.token == "xoxp-valid"
        return {"ok": True, "team_id": "T123", "user_id": "U123", "team": "Verified Workspace"}

    def apps_connections_open(self, *, app_token: str) -> dict[str, Any]:
        assert self.token == app_token
        if self.refused:
            raise _slack_refusal("invalid_auth")
        return {"ok": True, "url": "wss://wss-primary.slack.com/link"}


@pytest.mark.django_db(transaction=True)
def test_connect_keeps_a_verified_app_token_and_refuses_a_bad_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The optional app token is probed before anything is stored."""

    admin = _platform_admin("msg-slack-app-token-admin")
    with system_context(reason="test slack vendor seed"):
        Vendor.objects.create(slug="slack", display_name="Slack")
    monkeypatch.setattr(SlackChannelBackend, "client_class", AppTokenProbeClient)
    monkeypatch.setattr(SlackChannelBackend, "start_live", lambda _self: None)
    before = Credential._base_manager.count()

    with pytest.raises(ValueError, match="starts with xapp-"):
        create_slack_channel(admin, name="Acme", token="xoxp-valid", app_token="xoxb-wrong-kind")
    AppTokenProbeClient.refused = True
    try:
        with pytest.raises(ValueError, match="rejected the app-level token"):
            create_slack_channel(admin, name="Acme", token="xoxp-valid", app_token="xapp-refused")
    finally:
        AppTokenProbeClient.refused = False
    assert Credential._base_manager.count() == before

    channel = create_slack_channel(admin, name="Acme", token="xoxp-valid", app_token=" xapp-good ")
    channel.refresh_from_db()
    assert channel.credential.secret_value() == "xoxp-valid"
    assert channel.credential.reveal()["app_token"] == "xapp-good"
