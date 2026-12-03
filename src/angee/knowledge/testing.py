"""Actor-scoped test vaults for any host that installs knowledge."""

from typing import Any

from django.apps import apps
from rebac import actor_context


def vault_for(owner: Any, *, name: str = "Research") -> Any:
    """Create a vault owned by ``owner`` through the actor-scoped factory."""

    with actor_context(owner):
        return apps.get_model("knowledge", "Vault").objects.create_for(owner, name=name)
