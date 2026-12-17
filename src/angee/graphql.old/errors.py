"""Classify domain and framework exceptions for API responses."""

from dataclasses import dataclass

from django.core.exceptions import BadRequest, ObjectDoesNotExist, PermissionDenied, ValidationError
from rebac import MissingActorError

from angee.base.exceptions import DomainError, TransitionNotAllowed, exception_chain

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
    """Find an authored validation refusal in the exception chain."""

    return next((link for link in exception_chain(error) if isinstance(link, ValidationError)), None)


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
