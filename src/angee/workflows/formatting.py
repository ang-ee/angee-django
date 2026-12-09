"""Plain format-text rendering shared by workflow step adapters."""

from collections.abc import Mapping
from string import Formatter
from typing import Any

from django.core.exceptions import ValidationError


def render_format_text(template: str, *, values: Mapping[str, Any], label: str = "format text") -> str:
    """Render authored ``str.format_map`` text and translate its finite lookup failures."""

    try:
        return template.format_map(values)
    except (KeyError, AttributeError, IndexError, ValueError, TypeError) as error:
        raise ValidationError(f"Invalid {label}: {error}") from error


_FORMATTER = Formatter()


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
        except (KeyError, AttributeError, IndexError, ValueError, TypeError) as error:
            raise ValidationError(f"Invalid {label}: {error}") from error
    return render_format_text(template, values=values, label=label)
