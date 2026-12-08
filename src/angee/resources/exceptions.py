"""Exceptions raised while validating or loading addon resources."""

from __future__ import annotations

from django.core import checks


class ResourceLoadError(RuntimeError):
    """Raised when resource declarations or rows cannot be loaded."""


class DatabaseRequired(RuntimeError):
    """Raised when a declaration check reaches for the database, which it runs without."""

    def warning(self, where: str) -> checks.Warning:
        """Say that ``where`` is left to the load, which has the database."""

        return checks.Warning(
            f"{where} could not be checked without the database ({self}); the load checks it.",
            id="resources.W001",
        )
