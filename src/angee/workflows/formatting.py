"""Plain format-text rendering shared by workflow step adapters.

Authored text names values with ``{input[key]}`` replacement fields and nothing
else: a field reads items (``[key]``, ``[0]``), never an attribute, and takes no
conversion (``!r``) and no format spec (``:>10``), so a template can neither read
Python object internals nor ask for an unbounded padding.
"""

import _string  # CPython's own field-name parser, which string.Formatter uses
from collections.abc import Callable, Mapping
from string import Formatter
from typing import Any

from django.core.exceptions import ValidationError

_FAILURES = (KeyError, AttributeError, IndexError, ValueError, TypeError)


class TemplateFormatter(Formatter):
    """``str.format`` limited to item lookups, optionally escaping each inserted value (a URL's)."""

    def __init__(self, escape: Callable[[str], str] | None = None) -> None:
        super().__init__()
        self.escape = escape

    def get_field(self, field_name: str, args: Any, kwargs: Any) -> tuple[Any, str]:
        """Follow ``[key]`` lookups only; ``.name`` would read a Python attribute."""
        first, rest = _string.formatter_field_name_split(field_name)
        value = self.get_value(first, args, kwargs)
        for is_attribute, key in rest:
            if is_attribute:
                raise ValueError(f"{{{field_name}}} reads an attribute; read a field with [{key}] instead.")
            value = value[key]
        return value, first

    def convert_field(self, value: Any, conversion: str | None) -> Any:
        """Refuse ``!s``, ``!r`` and ``!a``."""
        if conversion is not None:
            raise ValueError(f"A replacement field takes no conversion (!{conversion}).")
        return value

    def format_field(self, value: Any, format_spec: str) -> str:
        """Refuse a format spec; escape the plain text when an escape is set."""
        if format_spec:
            raise ValueError(f"A replacement field takes no format spec (:{format_spec}).")
        text = format(value, "")
        return self.escape(text) if self.escape is not None else text


_FORMATTER = TemplateFormatter()


def render_format_text(
    template: str, *, values: Mapping[str, Any], label: str = "format text", escape: Callable[[str], str] | None = None,
) -> str:
    """Render authored format text and translate its finite lookup failures.

    ``escape`` encodes each inserted value (a URL quotes it), never the authored text around it.
    """

    formatter = _FORMATTER if escape is None else TemplateFormatter(escape)
    try:
        return formatter.vformat(template, (), values)
    except _FAILURES as error:
        raise ValidationError(f"Invalid {label}: {error}") from error


def render_format_value(template: str, *, values: Mapping[str, Any], label: str = "format text") -> Any:
    """Render format text, keeping the JSON value when the text is exactly one replacement field.

    ``{input[path]}`` alone gives the value it reads (a list stays a list); any other
    text renders to a string as :func:`render_format_text` does.
    """

    try:
        fields = list(_FORMATTER.parse(template))
    except ValueError as error:
        raise ValidationError(f"Invalid {label}: {error}") from error
    if len(fields) == 1 and fields[0][0] == "" and fields[0][1] and not fields[0][2] and not fields[0][3]:
        try:
            return _FORMATTER.get_field(fields[0][1], (), values)[0]
        except _FAILURES as error:
            raise ValidationError(f"Invalid {label}: {error}") from error
    return render_format_text(template, values=values, label=label)
