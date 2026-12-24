"""The people vault seed moved from knowledge to this addon; its ledger row moves with a host's copy of the template."""

from __future__ import annotations

from types import ModuleType

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.parties_knowledge.compose_migrations.resources import rehome_people_vault as rehome_template

Resource = apps.get_model("resources", "Resource")

pytestmark = pytest.mark.django_db(transaction=True)


def _apply(template: ModuleType, app_label: str, *, reverse: bool = False) -> None:
    """Run a migration template's ``Migration`` over the installed models' migration state, as a host's copy does."""

    migration = template.Migration(template.__name__.rpartition(".")[2], app_label)
    with connection.schema_editor() as editor:
        state = ProjectState.from_apps(apps)
        if reverse:
            migration.unapply(state, editor)
        else:
            migration.apply(state, editor)


def test_the_people_vault_rehome_template_preserves_identity_reverses_and_refuses_a_competing_ledger() -> None:
    values = dict(
        source_path="resources/install/010_knowledge.vault.yaml", tier="install", xref="vault_people",
        content_hash="retained-hash", target_model="knowledge.Vault", target_id="vlt_existing",
    )
    with system_context(reason="test people vault ledger rehome"):
        row = Resource.objects.create(source_addon="angee.knowledge", **values)
        _apply(rehome_template, "resources")
        row.refresh_from_db()
        assert (row.source_addon, row.content_hash) == ("angee.parties_knowledge", "retained-hash")
        _apply(rehome_template, "resources", reverse=True)
        row.refresh_from_db()
        assert (row.source_addon, row.content_hash) == ("angee.knowledge", "retained-hash")
        _apply(rehome_template, "resources")

        Resource.objects.create(source_addon="angee.knowledge", **values)
        with pytest.raises(RuntimeError, match="Both angee.knowledge and angee.parties_knowledge"):
            _apply(rehome_template, "resources")
        row.refresh_from_db()
        assert row.source_addon == "angee.parties_knowledge"
