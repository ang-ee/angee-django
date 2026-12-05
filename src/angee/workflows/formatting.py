"""Plain format-text rendering shared by workflow step adapters."""

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ValidationError


def render_format_text(template: str, *, values: Mapping[str, Any], label: str = "format text") -> str:
    """Render authored ``str.format_map`` text and translate its finite lookup failures."""

    try:
        return template.format_map(values)
    except (KeyError, AttributeError, IndexError, ValueError, TypeError) as error:
        raise ValidationError(f"Invalid {label}: {error}") from error
