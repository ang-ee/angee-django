"""Settings fragments required by the Microsoft OAuth addon."""

from __future__ import annotations

SETTINGS = {
    # Dotted key so it merges into integrate's provider registry, not replaces it.
    "ANGEE_OAUTH_PROVIDER_TYPE_CLASSES.microsoft": "angee.integrate_microsoft.providers.MicrosoftType",
}
"""Django settings contributed when the Microsoft OAuth addon is installed."""
