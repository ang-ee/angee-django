"""Worker-only Slack live session: the timed stream sync, plus Socket Mode events when configured.

A connected Slack channel is live-desired, so the scheduler no longer polls it:
this session owns reading. It runs the backend's cursor-based stream sync when
it starts and then every ``poll_interval`` seconds. With an app-level token in
the channel's credential (``app_token``), it also opens a Socket Mode
connection; Slack then pushes each ``message`` event, which lands within
seconds. An event is acknowledged on receipt: one that fails to land is read
again by the next timed sync, which also fills whatever a disconnect missed.

Database work stays on the session's task thread. The connection thread and the
Socket Mode listener threads only queue events (``poll`` and ``slack_message``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

from django.utils import timezone
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.builtin import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from angee.integrate.errors import IntegrationError, is_transient_failure
from angee.integrate.live import STOP_JOIN_SECONDS, WAKE_SECONDS
from angee.messaging.session import LiveChannelSession

logger = logging.getLogger(__name__)

_MIN_POLL_SECONDS = 60
"""Floor on the timed sync's interval, whatever the channel's ``poll_interval`` says."""
_REFUSED_AUTH_ERRORS = frozenset({"invalid_auth", "not_authed", "token_revoked", "account_inactive"})
"""Slack refusals of the app-level token that only the operator can repair."""


class SlackAppTokenRefused(IntegrationError):
    """Slack refused the channel's app-level token when opening Socket Mode."""

    def __init__(self) -> None:
        super().__init__(
            "Slack refused the app-level token; generate a new one with connections:write and set it again.",
        )


class SlackSyncFailed(IntegrationError):
    """The session's timed sync failed in a way a retry will not repair."""

    def __init__(self) -> None:
        super().__init__("Slack refused the channel's sync; check its User OAuth token and scopes.")


class SlackSession(LiveChannelSession):
    """One Slack channel's live session."""

    socket_client_class: ClassVar[type[Any]] = SocketModeClient
    """Socket Mode client factory; tests substitute an in-memory client."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._poll_pending = threading.Event()

    def _build_client(self, store: Path) -> Any:
        """Return the Socket Mode client when the channel has an app-level token, else ``None``."""

        del store
        app_token = self.live_impl.app_token()
        if not app_token:
            return None
        return self.socket_client_class(app_token=app_token, auto_reconnect_enabled=True)

    def _connect(self) -> None:
        """Open Socket Mode when configured, then request a sync on start and every interval."""

        try:
            if self.client is not None:
                self.client.socket_mode_request_listeners.append(self._on_request)
                self.client.connect()
            self.events.put(("paired", self.own_id))
            while not self._vendor_stopping():
                if not self._poll_pending.is_set():
                    self._poll_pending.set()
                    self.events.put(("poll", None))
                self._sleep(self._poll_seconds())
        except SlackApiError as error:
            code = str((error.response.data or {}).get("error") or "") if error.response is not None else ""
            refused = SlackAppTokenRefused() if code in _REFUSED_AUTH_ERRORS else error
            self.events.put(("error", refused))
            if refused is not error:
                logger.warning("Slack refused channel %s's app-level token (%s).", self.bridge.sqid, code)
        except Exception as error:  # noqa: BLE001 — the runner classifies the queued failure.
            self.events.put(("error", error))
            logger.exception("Slack connection for channel %s crashed.", self.bridge.sqid)
        finally:
            self.events.put(("disconnected", None))

    def _sleep(self, seconds: float) -> None:
        """Wait ``seconds``, waking each ``WAKE_SECONDS`` to notice a stop."""

        deadline = time.monotonic() + seconds
        while not self._vendor_stopping() and (remaining := deadline - time.monotonic()) > 0:
            self._stopping.wait(min(WAKE_SECONDS, remaining))

    def _poll_seconds(self) -> float:
        return float(max(_MIN_POLL_SECONDS, int(self.bridge.poll_interval or 0)))

    def _on_request(self, client: Any, request: SocketModeRequest) -> None:
        """Acknowledge one Socket Mode envelope and queue its message event (a listener thread)."""

        client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        if request.type != "events_api" or not isinstance(request.payload, Mapping):
            return
        event = request.payload.get("event")
        if isinstance(event, Mapping) and event.get("type") == "message":
            self.events.put(("slack_message", dict(event)))

    def _handle(self, kind: str, payload: Any) -> bool:
        """Run a requested sync, or land one pushed message; delegate the rest."""

        if kind == "poll":
            self._poll()
            return self._still_wanted()
        if kind == "slack_message":
            return self._land_event(payload)
        return super()._handle(kind, payload)

    def _poll(self) -> None:
        """Run the stream sync this session holds the lock for, then restore the pairing report.

        ``run_sync`` records its own outcome on the channel. A transient failure
        (a rate limit, a dropped connection) waits for the next interval; any
        other ends the session with a permanent error the operator repairs.
        """

        try:
            self.bridge.run_sync(now=timezone.now())
        except Exception as error:
            if not is_transient_failure(error):
                raise SlackSyncFailed() from error
            logger.warning("Slack sync for channel %s failed; retrying next interval.", self.bridge.sqid, exc_info=True)
        finally:
            self.live_impl.forget_directory()
            self._poll_pending.clear()
            self._report(self.pairing)

    def _land_event(self, event: Mapping[str, Any]) -> bool:
        """Land one pushed message; one that cannot be read is left to the next timed sync."""

        try:
            message = self.live_impl.live_message(event)
        except Exception:  # noqa: BLE001 — the timed sync reads the message again.
            logger.warning(
                "A Slack event for channel %s could not be read; the next sync reads it.",
                self.bridge.sqid,
                exc_info=True,
            )
            return self._still_wanted()
        if message is None:
            return self._still_wanted()
        return self._ingest([(message, None)])

    def _shutdown(self, connection: threading.Thread) -> bool:
        """Close Socket Mode and join the connection thread within one bound."""

        deadline = time.monotonic() + STOP_JOIN_SECONDS
        if self.client is not None:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001 — closing is best effort; the join decides.
                logger.info("Slack Socket Mode for channel %s did not close cleanly.", self.bridge.sqid)
        connection.join(timeout=max(0.0, deadline - time.monotonic()))
        return not connection.is_alive()

    def _download(self, payload: Any, fact: Any) -> bytes | None:
        """Never called: :meth:`SlackChannelBackend.live_message` downloads files itself."""

        del payload, fact
        return None
