"""Test capture for change signals published by foundation models."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from angee.base.changes import change_published


@contextmanager
def observe(model: type[Any]) -> Generator[list[Any]]:
    """Collect local owner change publications for one concrete model."""
    published: list[Any] = []

    def collect(sender: type[Any], payload: Any, **kwargs: Any) -> None:
        published.append(payload)

    change_published.connect(collect, sender=model, weak=False)
    try:
        yield published
    finally:
        change_published.disconnect(collect, sender=model)
