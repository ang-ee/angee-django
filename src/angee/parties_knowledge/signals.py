"""The bridge's guard on resources' ``pre_load``: no load makes a second people vault."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ImproperlyConfigured

from angee.resources.signals import pre_load

PEOPLE_VAULT_XREF = "vault_people"
PREVIOUS_ADDON = "angee.knowledge"
ADDON = "angee.parties_knowledge"


def connect() -> None:
    """Check every resource load before it writes anything."""

    pre_load.connect(refuse_unmoved_people_vault, dispatch_uid="parties_knowledge.refuse_unmoved_people_vault")


def refuse_unmoved_people_vault(sender: Any, **kwargs: Any) -> None:
    """Refuse a load while knowledge still ledgers the people vault and this addon does not.

    A deployment that kept the vault before this bridge existed ledgers its seed
    under knowledge. Loading this addon's seed then would make a second, empty
    people vault, and every note written after would land in it, away from the
    old ones. The host first copies ``compose_migrations/resources/rehome_people_vault.py``
    into its resources history and migrates, which hands the row over.
    ``sender`` is the ledger model.
    """

    del kwargs
    owners = set(
        sender._base_manager.filter(xref=PEOPLE_VAULT_XREF, source_addon__in=(PREVIOUS_ADDON, ADDON))
        .values_list("source_addon", flat=True)
    )
    if PREVIOUS_ADDON in owners and ADDON not in owners:
        raise ImproperlyConfigured(
            "The people vault's seed is still knowledge's: copy angee/parties_knowledge/compose_migrations/"
            "resources/rehome_people_vault.py into runtime/resources/migrations/, pin its dependency and migrate "
            "before loading resources, or a second people vault is made."
        )
