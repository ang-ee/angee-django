"""Refusals a caller can recognise by code, and readable text for any error."""

from __future__ import annotations

from django.core.exceptions import NON_FIELD_ERRORS, ValidationError


class DomainError(Exception):
    """A refusal with a stable code that clients can match on.

    Raise a subclass that sets ``code``, never this class itself::

        class QuotaExceeded(DomainError):
            code = "QUOTA_EXCEEDED"
    """

    code: str = ""

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        if not isinstance(cls.code, str) or not cls.code.strip():
            raise TypeError("DomainError subclasses require a non-empty string code.")

    def __init__(self) -> None:
        super().__init__(self.code)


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
