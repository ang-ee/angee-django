"""Transport-independent domain refusals."""

from dataclasses import dataclass

from django.core.exceptions import NON_FIELD_ERRORS, BadRequest, ObjectDoesNotExist, PermissionDenied, ValidationError
from rebac import MissingActorError

INTERNAL_ERROR_MESSAGE = "An unexpected error occurred."


@dataclass(frozen=True)
class ErrorClassification:
    """Public refusal classification; internal exception values never leave it."""

    code: str
    message: str

    @property
    def expected(self) -> bool:
        return self.code != "INTERNAL"


def validation_error(error: BaseException | None) -> ValidationError | None:
    """Find an authored validation refusal in an exception chain.

    The chain is Python's own: an explicit cause, else the context, unless the
    raise suppressed it (``raise … from None``), as :func:`exception_text` reads it.
    """

    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ValidationError):
            return error
        seen.add(id(error))
        error = error.__cause__ or (error.__context__ if not error.__suppress_context__ else None)
    return None


def classify_error(error: BaseException | None) -> ErrorClassification:
    """Share domain, authentication, permission and validation wire policy."""

    if isinstance(error, DomainError):
        return ErrorClassification(error.code, error.code)
    if isinstance(error, MissingActorError):
        return ErrorClassification("UNAUTHENTICATED", "Authentication required.")
    if isinstance(error, PermissionDenied):
        return ErrorClassification("PERMISSION_DENIED", "Permission denied.")
    validation = validation_error(error)
    if validation is not None:
        return ErrorClassification("VALIDATION", " ".join(validation.messages))
    if isinstance(error, TransitionNotAllowed | ObjectDoesNotExist):
        return ErrorClassification("BAD_USER_INPUT", "The requested operation was refused.")
    if isinstance(error, BadRequest):
        # Django's client-error type: its authored message names the argument the client fixes.
        return ErrorClassification("BAD_USER_INPUT", str(error))
    return ErrorClassification("INTERNAL", INTERNAL_ERROR_MESSAGE)


def exception_text(error: BaseException, *, diagnostic: bool = False) -> str:
    """Render resolved messages, optionally retaining exception types and causes."""
    seen: set[int] = set()
    details: list[str] = []
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if not isinstance(current, ValidationError):
            message = str(current)
        # Django ValidationError has error_dict only for field-keyed errors.
        elif hasattr(current, "error_dict"):
            message = "; ".join(
                f"{field}: {' '.join(messages)}" if field != NON_FIELD_ERRORS else " ".join(messages)
                for field, messages in current.message_dict.items()
            )
        else:
            message = "; ".join(current.messages)
        if not diagnostic:
            return message
        details.append(f"{type(current).__name__}: {message}")
        current = current.__cause__ or (current.__context__ if not current.__suppress_context__ else None)
    return "; caused by ".join(details)


class TransitionNotAllowed(Exception):
    """A declared state transition or direct state assignment was refused."""


class DomainError(Exception):
    """A refusal with a stable wire code.

    Raise concrete subclasses with a nonempty code, never this base directly.
    Subclasses may carry detail for logs; detail is never projected to the wire.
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
