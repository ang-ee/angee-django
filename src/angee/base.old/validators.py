"""Translate Pydantic validation errors into Django field errors."""

from functools import cache
from typing import Any

from django.core.exceptions import ValidationError
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError


@cache
def get_type_adapter(type_: Any) -> TypeAdapter[Any]:
    """Reuse native parsing, schema and serialization for each declared type."""

    return TypeAdapter(Any if type_ is None else type_)


def validate_value(type_: Any, value: Any, *, field: str, context: dict[str, Any] | None = None) -> Any:
    """Validate a typed value with error paths rooted at the owning field."""
    try:
        return get_type_adapter(type_).validate_python(value, context=context)
    except PydanticValidationError as error:
        messages: dict[str, list[str]] = {}
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            path = ".".join((field, *map(str, issue["loc"])))
            messages.setdefault(path, []).append(issue["msg"])
        raise ValidationError(messages) from None
