"""Test helpers for committed Celery task transport."""

from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest


@contextmanager
def capture_task_sends(*, error: Exception | None = None) -> Generator[list[tuple[str, dict[str, Any]]]]:
    """Capture Celery sends after commit; optionally simulate a failed delivery.

    Each send is recorded as ``(name, envelope)``: the envelope holds the send's
    options, with ``args`` and ``kwargs`` when the send gives them. The capture
    takes ``Celery.send_task``'s own signature, so a task's retry, which re-queues
    with its name, args and kwargs given positionally, is captured like
    :func:`angee.jobs.enqueue.enqueue_task`'s keyword send.
    """

    from angee.jobs.enqueue import celery_app

    sent: list[tuple[str, dict[str, Any]]] = []

    def send(
        name: str, args: Sequence[Any] | None = None, kwargs: Mapping[str, Any] | None = None, **options: Any,
    ) -> None:
        envelope = dict(options)
        if args is not None:
            envelope["args"] = args
        if kwargs is not None:
            envelope["kwargs"] = kwargs
        sent.append((name, envelope))
        if error is not None:
            raise error

    with patch.object(celery_app, "send_task", send):
        yield sent


@pytest.fixture
def capture_tasks() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Capture task sends at commit, including callbacks a rollback test executes explicitly."""

    with capture_task_sends() as sent:
        yield sent
