"""Worker-only Slack live session: the timed stream sync, plus Socket Mode events when configured.

A connected Slack channel is live-desired, so the scheduler no longer polls it:
this session owns reading. It runs the backend's cursor-based stream sync when
it starts and then every ``poll_interval`` seconds. With an app-level token in
the channel's credential (``app_token``), it also opens a Socket Mode
connection; Slack then pushes each ``message`` event, which lands within
seconds. An event is acknowledged on receipt: one that fails to land is read
again by the next timed sync, which also fills whatever a disconnect missed.

The session reports itself paired only once its first sync succeeds, so a
failure before then keeps the restart backoff doubling. A failed sync ends the
session; the live-session runner's policy owner
(``Bridge.record_live_session_failure``) decides whether it restarts. Slack
refusing the optional app-level token does not end it: the session keeps
syncing on its interval and says so on its pairing report. A changed app-level
token ends the session cleanly at its next wake, and the reconciler starts it
again with the new one.

Database work stays on the session's task thread. The connection thread and the
Socket Mode listener threads only queue events (``poll``, ``slack_message`` and
``socket_mode_refused``).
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

from angee.integrate.errors import is_transient_failure
from angee.integrate.live import STOP_JOIN_SECONDS, WAKE_SECONDS, PairingState
from angee.messaging.session import LiveChannelSession
from angee.messaging_integrate_slack.backend import REFUSED_TOKEN_ERRORS, slack_error_code, slack_failure

logger = logging.getLogger(__name__)

_MIN_POLL_SECONDS = 60
"""Floor on the timed sync's interval, whatever the channel's ``poll_interval`` says."""


SOCKET_MODE_REFUSED = (
    "Slack refused the app-level token, so messages arrive on the sync interval only; "
    "generate a new one with connections:write and set it again."
)
"""Pairing message while Slack refuses the channel's app-level token."""


class SlackSession(LiveChannelSession):
    """One Slack channel's live session."""

    socket_client_class: ClassVar[type[Any]] = SocketModeClient
    """Socket Mode client factory; tests substitute an in-memory client."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._poll_pending = threading.Event()
        self._app_token = ""
        self._socket_mode_refused = False

    def _build_client(self, store: Path) -> Any:
        """Return the Socket Mode client when the channel has an app-level token, else ``None``."""

        del store
        self._app_token = self.live_impl.app_token()
        if not self._app_token:
            return None
        return self.socket_client_class(app_token=self._app_token, auto_reconnect_enabled=True)

    def _connect(self) -> None:
        """Open Socket Mode when configured, then request a sync on start and every interval."""

        try:
            self._open_socket_mode()
            while not self._vendor_stopping():
                if not self._poll_pending.is_set():
                    self._poll_pending.set()
                    self.events.put(("poll", None))
                self._sleep(self._poll_seconds())
        except Exception as error:  # noqa: BLE001 — the runner classifies the queued failure.
            self.events.put(("error", slack_failure(error)))
            logger.warning("Slack connection for channel %s failed.", self.bridge.sqid, exc_info=True)
        finally:
            self.events.put(("disconnected", None))

    def _open_socket_mode(self) -> None:
        """Connect Socket Mode when configured; a refused app token leaves the session syncing on its interval."""

        if self.client is None:
            return
        self.client.socket_mode_request_listeners.append(self._on_request)
        try:
            self.client.connect()
        except SlackApiError as error:
            code = slack_error_code(error)
            if code not in REFUSED_TOKEN_ERRORS:
                raise
            logger.warning(
                "Slack refused channel %s's app-level token (%s): %s", self.bridge.sqid, code, SOCKET_MODE_REFUSED
            )
            self.client.close()
            self.events.put(("socket_mode_refused", None))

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
        """Run a requested sync, land one pushed message, or note a refused app token; delegate the rest."""

        if kind == "poll":
            return self._poll()
        if kind == "slack_message":
            return self._land_event(payload)
        if kind == "socket_mode_refused":
            self._socket_mode_refused = True
            self._report(self.pairing)
            return self._still_wanted()
        return super()._handle(kind, payload)

    def _still_wanted(self) -> bool:
        """End the session cleanly once the channel's app-level token changed, so it restarts with the new one."""

        if not super()._still_wanted():
            return False
        if self.live_impl.app_token() == self._app_token:
            return True
        logger.info("Channel %s's Slack app-level token changed; restarting its session.", self.bridge.sqid)
        return False

    def _poll(self) -> bool:
        """Run the stream sync this session holds the lock for; the first success pairs the session.

        ``run_sync`` records its own outcome on the channel, and its failure
        ends the session as the backend classified it: a transient one (a
        timeout, a Slack server error, an exhausted rate limit) restarts on the
        runner's backoff; a token or scope refusal waits for the operator.
        Pairing only after a sync succeeded is what lets that backoff double:
        pairing ends the retry streak (``Bridge.clear_sync_error``).
        """

        try:
            self.bridge.run_sync(now=timezone.now())
        finally:
            self.live_impl.forget_directory()
            self._poll_pending.clear()
        if self.pairing is not PairingState.PAIRED:
            return self._mark_paired(self.own_id)
        self._report(self.pairing)
        return self._still_wanted()

    def _report(self, state: PairingState, **pairing: Any) -> None:
        """Keep a refused app token on every pairing report while the session syncs without Socket Mode."""

        if self._socket_mode_refused:
            pairing.setdefault("message", SOCKET_MODE_REFUSED)
        super()._report(state, **pairing)

    def _land_event(self, event: Mapping[str, Any]) -> bool:
        """Land one pushed message; one that cannot be read is left to the next timed sync.

        A transient failure (Slack not answering, a dropped database
        connection) still ends the session, as it does for a parsed message
        (``_ingest``), so it restarts on the runner's backoff.
        """

        try:
            message = self.live_impl.live_message(event)
        except Exception as error:  # noqa: BLE001 — the timed sync reads the message again.
            if is_transient_failure(error):
                raise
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
