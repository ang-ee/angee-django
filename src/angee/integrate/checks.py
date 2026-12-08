"""Integrate's sealed credential replacement permission."""

from __future__ import annotations

from functools import partial

from angee.base.checks import check_sealed_permissions

REPLACE_SECRET = {"integrate/credential": ("manage",)}
"""Credential management remains with its owner and platform administrators."""

check_replace_secret_permissions = partial(
    check_sealed_permissions, "integrate", REPLACE_SECRET, "integrate.E001",
    "Drop the fragment's arm: replacing a secret stays with the credential's owner "
    "and platform administrators through manage.",
)
