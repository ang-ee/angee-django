"""Django model anchors for const-backed REBAC roles."""

from __future__ import annotations

import re
import sys
from typing import cast

from django.core.exceptions import ImproperlyConfigured
from django.db import models

from angee.base.models.base import AngeeModel


def role_anchor(
    resource_type: str,
    *,
    name: str | None = None,
    module: str | None = None,
    doc: str | None = None,
) -> type[AngeeModel]:
    """Declare a table-less role model with a text identity for the named REBAC type.

    Bind the return value under its class name in the adopting models module.
    By default the name comes from the resource type and the module from the
    immediate caller. Wrappers must pass the adopter's module explicitly.
    """

    if not name:
        parts = re.findall(r"[0-9A-Za-z]+", resource_type)
        if not parts:
            raise ImproperlyConfigured(f"role_anchor: invalid resource_type {resource_type!r}")
        name = "".join(part[0].upper() + part[1:] for part in parts)

    class Meta:
        abstract = True
        managed = False
        rebac_resource_type = resource_type

    anchor = type(
        name,
        (AngeeModel,),
        {
            "__module__": module or sys._getframe(1).f_globals.get("__name__", __name__),
            "__qualname__": name,
            "__doc__": doc or f"Table-less REBAC type anchor for the ``{resource_type}`` namespace.",
            "id": models.CharField(max_length=64, primary_key=True),
            "Meta": Meta,
        },
        concrete=True,
    )
    return cast("type[AngeeModel]", anchor)
