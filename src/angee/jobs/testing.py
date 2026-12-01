"""Test helpers for committed Celery task transport."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest


@contextmanager
def capture_task_sends(*, error: Exception | None = None) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Capture Celery sends after commit; optionally simulate a failed delivery."""

    from angee.jobs.enqueue import celery_app

    sent: list[tuple[str, dict[str, Any]]] = []

    def send(name: str, **kwargs: Any) -> None:
        sent.append((name, kwargs))
        if error is not None:
            raise error

    with patch.object(celery_app, "send_task", send):
        yield sent


@pytest.fixture
def capture_tasks() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Capture task sends at commit, including callbacks a rollback test executes explicitly."""

    with capture_task_sends() as sent:
        yield sent
