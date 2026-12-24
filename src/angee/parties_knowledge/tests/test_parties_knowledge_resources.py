"""The people vault seed moved from knowledge to this addon; its ledger row moves with a host's copy of the template."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from rebac import system_context

from angee.parties_knowledge.compose_migrations.resources.rehome_people_vault import (
    rehome_people_vault,
    restore_people_vault,
)
from angee.parties_knowledge.models import PEOPLE_VAULT

Resource = apps.get_model("resources", "Resource")
Vault = apps.get_model("knowledge", "Vault")

pytestmark = pytest.mark.django_db

EDITOR = SimpleNamespace(connection=connection)
"""The schema editor a host's migration hands the template: only its connection is read."""


def _load() -> object:
    return Resource.objects.load_addons((apps.get_app_config("parties_knowledge"),), tiers=[Resource.Tier.INSTALL])


def test_the_people_vault_rehome_template_preserves_identity_reverses_and_refuses_a_competing_ledger() -> None:
    values = dict(
        source_path="resources/install/010_knowledge.vault.yaml", tier="install", xref="vault_people",
        content_hash="retained-hash", target_model="knowledge.Vault", target_id="vlt_existing",
    )
    with system_context(reason="test people vault ledger rehome"):
        row = Resource.objects.create(source_addon="angee.knowledge", **values)
        rehome_people_vault(apps, EDITOR)
        row.refresh_from_db()
        assert (row.source_addon, row.content_hash) == ("angee.parties_knowledge", "retained-hash")
        restore_people_vault(apps, EDITOR)
        row.refresh_from_db()
        assert (row.source_addon, row.content_hash) == ("angee.knowledge", "retained-hash")
        rehome_people_vault(apps, EDITOR)

        Resource.objects.create(source_addon="angee.knowledge", **values)
        with pytest.raises(RuntimeError, match="Both angee.knowledge and angee.parties_knowledge"):
            rehome_people_vault(apps, EDITOR)
        row.refresh_from_db()
        assert row.source_addon == "angee.parties_knowledge"


def test_a_load_waits_for_the_rehome_and_then_keeps_the_vault_a_deployment_already_has() -> None:
    """Loading before the template ran would make a second, empty vault; the load refuses instead."""

    _load()
    with system_context(reason="test people vault"):
        kept = Vault.objects.for_resource(PEOPLE_VAULT)
        # A deployment from before the bridge: knowledge ledgers the vault.
        restore_people_vault(apps, EDITOR)
    with pytest.raises(ImproperlyConfigured, match="rehome_people_vault"):
        _load()

    with system_context(reason="test people vault"):
        rehome_people_vault(apps, EDITOR)
    replay = _load()
    assert (replay.created, replay.updated) == (0, 0)
    with system_context(reason="test people vault"):
        assert Vault.objects.for_resource(PEOPLE_VAULT) == kept
        assert Vault.objects.filter(owner=None, name="People").count() == 1
