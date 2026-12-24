"""Refusals a caller can recognise by code, and readable text for any error."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Literal

from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from pydantic import ValidationError as PydanticValidationError


@contextmanager
def django_validation_errors(field: str) -> Generator[None]:
    """Expose Pydantic failures under a Django field, preserving aliases and list indexes."""
    try:
        yield
    except PydanticValidationError as error:
        messages: dict[str, list[str]] = {}
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            path = ".".join((field, *map(str, issue["loc"])))
            messages.setdefault(path, []).append(issue["msg"])
        raise ValidationError(messages) from None


class TransitionNotAllowed(Exception):
    """A declared transition or direct state assignment was refused."""


class DomainError(Exception):
    """A refusal with a stable code that clients can match on.

    Raise a subclass that sets ``code``, never this class itself::

        class QuotaExceeded(DomainError):
            code = "QUOTA_EXCEEDED"

    ``message`` is the sentence clients show; it defaults to the code. ``kind`` is
    ``"refusal"``, or ``"denial"`` for a refusal of who may act.
    """

    code: str = ""
    message: str = ""
    kind: Literal["refusal", "denial"] = "refusal"

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        if not isinstance(cls.code, str) or not cls.code.strip():
            raise TypeError("DomainError subclasses require a non-empty string code.")
        if cls.kind not in ("refusal", "denial"):
            raise TypeError('DomainError kind is "refusal" or "denial".')

    def __init__(self, message: str = "") -> None:
        self.message = message
        super().__init__(message or self.code)


class StaleRevisionError(DomainError):
    """A save expected a revision that is no longer the stored one.

    ``current`` is ``None`` when the row no longer exists.
    """

    code = "STALE_REVISION"

    def __init__(self, expected: int | None, current: int | None) -> None:
        self.expected = expected
        self.current = current
        Exception.__init__(self, f"Expected revision {expected}; current revision is {current}.")


def exception_chain(error: BaseException | None) -> Iterator[BaseException]:
    """Walk an error and its causes the way a Python traceback shows them.

    ``raise ... from None`` ends the chain; a cycle is walked once.
    """

    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def exception_text(error: BaseException) -> str:
    """Render an error as one line, naming the fields of a Django validation error."""

    if not isinstance(error, ValidationError):
        return str(error)
    if hasattr(error, "error_dict"):
        return "; ".join(
            " ".join(messages) if field == NON_FIELD_ERRORS else f"{field}: {' '.join(messages)}"
            for field, messages in error.message_dict.items()
        )
    return "; ".join(error.messages)
