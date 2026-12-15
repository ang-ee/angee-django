"""Filesystem settings."""

from os import PathLike
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured


def resolve_path(value: str | PathLike[str]) -> Path:
    """Resolve a nonempty filesystem setting relative to the working directory."""
    try:
        if not value:
            raise ValueError
        return Path(value).expanduser().resolve()
    except (OSError, TypeError, ValueError) as exc:
        raise ImproperlyConfigured(f"Expected a path, got {value!r}") from exc
