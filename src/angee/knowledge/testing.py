"""Actor-scoped test vaults, and the page-trash gate, for any host that installs knowledge."""

from collections.abc import Mapping
from typing import Any

import pytest
from django.apps import apps
from rebac import PermissionDenied, actor_context, to_object_ref, to_subject_ref
from rebac.backends import backend


def vault_for(owner: Any, *, name: str = "Research") -> Any:
    """Create a vault owned by ``owner`` through the actor-scoped factory."""

    with actor_context(owner):
        return apps.get_model("knowledge", "Vault").objects.create_for(owner, name=name)


def assert_page_trash_gates(page: Any, row: Any, seats: Mapping[str, Any], subtests: pytest.Subtests) -> None:
    """Trash ``page``, then restore it: in each state ``row`` admits each seat as the page does.

    ``row`` is the page or a record homed on it. ``seats`` maps ``commenter``,
    ``editor`` and ``manager`` to users holding that relation on the page, an
    ancestor or its vault. A live page admits read and comment to all three and
    write to editors and managers; a trashed one only its managers. Each cell is
    checked natively, on the instance and through the scoped list.
    """

    page_model = apps.get_model("knowledge", "Page")
    for state in ("live", "trashed", "restored"):
        if state == "trashed":
            page.with_actor(seats["manager"]).trash(reason="Superseded")
        elif state == "restored":
            page.with_actor(seats["manager"]).restore()
        for role, actor in seats.items():
            for permission in ("read", "comment", "write"):
                allowed = role == "manager" or (state != "trashed" and (permission != "write" or role == "editor"))
                with subtests.test(state=state, role=role, permission=permission):
                    native = backend().check_access(
                        subject=to_subject_ref(actor),
                        resource=to_object_ref(row),
                        action=permission,
                    )
                    assert native.allowed is allowed
                    assert row.with_actor(actor).has_access(permission) is allowed
                    if allowed:
                        row.require_access(permission, actor)
                    else:
                        with pytest.raises(PermissionDenied):
                            row.require_access(permission, actor)
                    rows = page_model.objects.including_trashed() if row is page else type(row).objects.all()
                    assert rows.with_actor(actor).with_action(permission).filter(pk=row.pk).exists() is allowed
