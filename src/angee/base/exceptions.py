"""Application refusals and their shared public classification."""

from collections.abc import Iterator
from dataclasses import dataclass

from django.core.exceptions import NON_FIELD_ERRORS, BadRequest, ObjectDoesNotExist, PermissionDenied, ValidationError
from rebac import MissingActorError

INTERNAL_ERROR_MESSAGE = "An unexpected error occurred."


class TransitionNotAllowed(Exception):
    """The model refused a state transition or direct state assignment."""


class DomainError(Exception):
    """An authored refusal with a stable wire code."""

    code: str = ""

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        if not isinstance(cls.code, str) or not cls.code.strip():
            raise TypeError("DomainError subclasses require a non-empty string code.")

    def __init__(self) -> None:
        super().__init__(self.code)


class RecordAccessSubjectRefused(DomainError, ValidationError):
    """A record invariant refused the specified holder."""

    code = "RECORD_ACCESS_SUBJECT_REFUSED"

    def __init__(self) -> None:
        ValidationError.__init__(self, self.code, code=self.code)


@dataclass(frozen=True)
class ErrorClassification:
    """A code and message suitable for an API response."""

    code: str
    message: str

    @property
    def expected(self) -> bool:
        return self.code != "INTERNAL"


def _causes(error: BaseException | None) -> Iterator[BaseException]:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        if error.__cause__ is not None:
            error = error.__cause__
        elif error.__suppress_context__:
            return
        else:
            error = error.__context__


def validation_error(error: BaseException | None) -> ValidationError | None:
    """Return the nearest Django validation refusal visible in the chain."""
    for cause in _causes(error):
        if isinstance(cause, ValidationError):
            return cause
    return None


def classify_error(error: BaseException | None) -> ErrorClassification:
    """Classify an exception for the public API while keeping internal detail private."""
    if isinstance(error, DomainError):
        return ErrorClassification(error.code, error.code)
    if isinstance(error, MissingActorError):
        return ErrorClassification("UNAUTHENTICATED", "Authentication required.")
    if isinstance(error, PermissionDenied):
        return ErrorClassification("PERMISSION_DENIED", "Permission denied.")
    validation = validation_error(error)
    if validation is not None:
        return ErrorClassification("VALIDATION", " ".join(validation.messages))
    if isinstance(error, (TransitionNotAllowed, ObjectDoesNotExist)):
        return ErrorClassification("BAD_USER_INPUT", "The requested operation was refused.")
    if isinstance(error, BadRequest):
        return ErrorClassification("BAD_USER_INPUT", str(error))
    return ErrorClassification("INTERNAL", INTERNAL_ERROR_MESSAGE)


def _message(error: BaseException) -> str:
    if not isinstance(error, ValidationError):
        return str(error)
    error_dict = getattr(error, "error_dict", None)
    if error_dict is None:
        return "; ".join(error.messages)
    messages = []
    for field, issues in error.message_dict.items():
        message = " ".join(issues)
        messages.append(message if field == NON_FIELD_ERRORS else f"{field}: {message}")
    return "; ".join(messages)


def exception_text(error: BaseException, *, diagnostic: bool = False) -> str:
    """Resolve a human message, with underlying types and causes for diagnostics."""
    if not diagnostic:
        return _message(error)
    return "; caused by ".join(f"{type(cause).__name__}: {_message(cause)}" for cause in _causes(error))
