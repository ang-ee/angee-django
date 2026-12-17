"""Settings the model foundation contributes to every composed project."""

from __future__ import annotations

SETTINGS = {
    "USE_TZ": True,
    "DEFAULT_AUTO_FIELD": "django.db.models.BigAutoField",
    # A queryset with no actor raises instead of returning every row.
    "REBAC_STRICT_MODE": True,
    # Administrator reach is a relation in the schema, never a flag on the user.
    "REBAC_SUPERUSER_BYPASS": False,
}
