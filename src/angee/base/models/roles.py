from __future__ import annotations

import sys

from django.db import models

from angee.base.models.base import AngeeModel


def role_anchor(resource_type: str, *, name: str, module: str | None = None) -> type[AngeeModel]:
    """Return the table-less model that stands for a role namespace such as ``"storage/role"``.

    ``permissions.zed`` may name a role as a constant subject
    (``relation admin: storage/role // rebac:const=admin``). REBAC needs a model
    carrying that resource type, though a role has no rows. An addon declares
    one beside its models, binding it to the same ``name``::

        StorageRole = role_anchor("storage/role", name="StorageRole")

    ``module`` defaults to the calling module, where the composer looks the
    model up. Pass ``module=__name__`` when calling through a helper.
    """

    meta = type("Meta", (), {"abstract": True, "managed": False, "rebac_resource_type": resource_type})
    namespace = {
        "__module__": module or sys._getframe(1).f_globals["__name__"],
        "__qualname__": name,
        "__doc__": f"Table-less anchor for the ``{resource_type}`` roles.",
        "id": models.CharField(max_length=64, primary_key=True),
        "Meta": meta,
    }
    return type(name, (AngeeModel,), namespace, concrete=True)
