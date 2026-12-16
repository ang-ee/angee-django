"""Domain refusals and transport-independent exception text."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from pydantic import ValidationError as PydanticValidationError


@contextmanager
def django_validation_errors(field: str) -> Iterator[None]:
    """Expose Pydantic failures under a Django field, preserving aliases and list indexes."""
    try:
        yield
    except PydanticValidationError as error:
        messages: dict[str, list[str]] = {}
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            path = ".".join((field, *map(str, issue["loc"])))
            messages.setdefault(path, []).append(issue["msg"])
        raise ValidationError(messages) from None


def exception_chain(error: BaseException | None) -> Iterator[BaseException]:
    """Walk an exception chain as Python reports it: each error, then its cause, else its unsuppressed context.

    A raise that suppressed its context (``raise … from None``) ends the chain,
    and a cycle is walked once.
    """

    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (error.__context__ if not error.__suppress_context__ else None)


def exception_text(error: BaseException) -> str:
    """Render one exception, including Django validation messages and field names."""

    if not isinstance(error, ValidationError):
        return str(error)
    if hasattr(error, "error_dict"):
        return "; ".join(
            f"{field}: {' '.join(messages)}" if field != NON_FIELD_ERRORS else " ".join(messages)
            for field, messages in error.message_dict.items()
        )
    return "; ".join(error.messages)


class TransitionNotAllowed(Exception):
    """A declared state transition or direct state assignment was refused."""


class DomainError(Exception):
    """A refusal with a stable domain code.

    Raise concrete subclasses with a nonempty code, never this base directly.
    Subclasses may carry diagnostic detail for internal callers.
    """

    code: str = ""

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        code = cls.code
        if not isinstance(code, str) or not code.strip():
            raise TypeError("DomainError subclasses require a non-empty string code.")

    def __init__(self) -> None:
        super().__init__(self.code)


class RecordAccessSubjectRefused(DomainError, ValidationError):
    """The record's invariant refuses a holder, without exposing subject details."""

    code = "RECORD_ACCESS_SUBJECT_REFUSED"

    def __init__(self) -> None:
        ValidationError.__init__(self, self.code, code=self.code)
