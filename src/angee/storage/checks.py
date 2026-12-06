"""Storage's sealed file permissions, checked by the base sealed-permission check."""

from __future__ import annotations

from functools import partial

from angee.base.checks import check_sealed_permissions

DERIVED_PERMISSIONS = {"storage/file": ("delete", "share")}
"""File permissions whose expressions storage seals against fragment extensions.

Fragments extend the closed ladder through a file's home. Deletion and sharing
remain derived from ``manage`` on the owning definition.
"""

check_derived_permissions = partial(
    check_sealed_permissions, "storage", DERIVED_PERMISSIONS, "storage.E001",
    "Union the fragment's arm into an extension point the sealed expression composes, "
    "or grant the need through the fragment's own record's read.",
)
