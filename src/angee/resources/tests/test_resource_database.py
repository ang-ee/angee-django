"""Resource import keeps the row, ledger, content type and grant together."""

from pathlib import Path

import pytest
import yaml
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from rebac import backend, system_context
from rebac.models import PermissionAuditEvent, SchemaDefinition, SchemaRelation, active_relationship_model
from rebac.models.schema_write import schema_changes

from angee.resources.models import Resource
from angee.resources.tests.models import ContentTypeRow
from angee.resources.tests.support import addon


@pytest.mark.django_db(transaction=True)
def test_resource_import_validates_replays_and_grants(tmp_path: Path) -> None:
    user_model = get_user_model()
    actor = user_model.objects.create_user(username="resource-grantee")
    with schema_changes():
        definition = SchemaDefinition.objects.create(resource_type="resources/probe")
        SchemaRelation.objects.create(
            definition=definition, name="viewer", allowed_subjects=[{"type": "auth/user"}],
        )

    resources = tmp_path / "resources"
    resources.mkdir()
    (resources / "rows.yaml").write_text(yaml.safe_dump({
        "_meta": {"model": ContentTypeRow._meta.label},
        "rows": [{"_xref": "seed", "name": "selected row", "content_type": user_model._meta.label}],
    }))
    (resources / "grants.yaml").write_text(yaml.safe_dump([
        {"resource": "resources/probe:seed", "relation": "viewer", "subject": f"auth/user:{actor.pk}"},
    ]))
    owner = addon(tmp_path, manifest={"master": (
        {"path": "rows.yaml"},
        {"path": "grants.yaml", "kind": "grants", "depends_on": ["rows.yaml"]},
    )})
    ledger_model = apps.get_model("resources", "Resource")
    ledger = ledger_model.objects
    grant_audit = PermissionAuditEvent.objects.filter(kind=PermissionAuditEvent.KIND_RELATIONSHIP_GRANT)

    with system_context(reason="test resource load"):
        ledger.validate_addons((owner,), tiers=[Resource.Tier.MASTER])
        assert not ledger_model._base_manager.filter(source_addon=owner.name).exists()
        assert not ContentTypeRow.objects.exists()
        audits_before_load = grant_audit.count()

        first = ledger.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        assert first.created == 2
        assert ledger.resolve(f"{owner.label}.seed", addon_aliases={owner.label: owner.name})._state.db == "default"

        repeated = ledger.load_addons((owner,), tiers=[Resource.Tier.MASTER])
        assert repeated.created == repeated.updated == 0
        assert repeated.skipped == 2
        assert backend().schema().get_definition("resources/probe") is not None

        row = ContentTypeRow.objects.get()
        assert row.content_type_id == ContentType.objects.get_for_model(user_model).pk
        entry = ledger_model._base_manager.get(source_addon=owner.name)
        assert entry.source_path == "resources/rows.yaml"
        relationships = active_relationship_model().objects.filter(resource_type="resources/probe", relation="viewer")
        assert relationships.count() == 1
        assert grant_audit.count() == audits_before_load + 1
