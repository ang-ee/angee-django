"""Management commands for parties maintenance."""

from __future__ import annotations

from django.core.management.base import CommandError


class KeyRepairIncomplete(CommandError):
    """A key repair saved every row it could but not all: the command exits non-zero after its report.

    Raised by ``renormalize_handles`` and ``renormalize_organization_domains`` when a row met an error of its own
    data; a provision catches it and goes on to its other repairs (``PartiesConfig.compose_provision``).
    """
