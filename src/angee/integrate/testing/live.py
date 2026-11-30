"""Deterministic session and channel implementations for native host tests."""

import threading
from pathlib import Path
from typing import Any, ClassVar

from angee.integrate.session import LiveSession
from angee.messaging.backends import LiveChannelBackend, ParsedMessage


class FakeLiveSession(LiveSession):
    """Worker-only fake selected through a real dotted session-class path."""

    def _build_client(self, store: Path) -> Any:
        return object()

    def _connect(self) -> None:
        return None

    def _shutdown(self, connection: threading.Thread) -> bool:
        return True

    def _download(self, payload: Any, fact: Any) -> bytes | None:
        return None

    def _handle(self, kind: str, payload: Any) -> bool:
        return self._still_wanted()


class FakeLiveChannelBackend(LiveChannelBackend):
    """Live backend with no vendor dependency, used by generic integrate tests."""

    key = "fake_live"
    label = "Fake Live"
    session_queue = "fake-live"
    session_class: ClassVar[Any] = "angee.integrate.testing.live.FakeLiveSession"

    def parse_live_message(self, message: ParsedMessage) -> ParsedMessage:
        """Pass already-neutral fake messages through unchanged."""

        return message
