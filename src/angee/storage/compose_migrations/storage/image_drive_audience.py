"""R1 drive audience: a pre-R1 viewer grant to every user becomes signed-in visibility.

Before R1, storage's image drive let every signed-in user read images through
one stored ``viewer`` grant to every user (``auth/user:*``). R1 states that
audience as the drive's ``signed_in`` visibility and admits no wildcard grant,
so ``DriveManager.image_drive`` refuses a drive still holding it (it "holds
grants") and every image ingest fails. For a host that provisioned its image
drive before R1, copy this module to
``runtime/storage/migrations/<next>_image_drive_audience.py`` after the storage
templates it copies for R1 (``parent_link`` last), replacing
``0000_storage_leaf`` with the host's explicit previous storage migration.
Quiesce web and workers first. A host whose drives hold no wildcard grant
changes nothing by applying it. Retain this template until pre-R1 hosts have
crossed R1. This data step cannot be reversed: restore the archive.

What it carries over, in one transaction: each drive holding a ``viewer`` grant
to every user takes ``signed_in`` visibility, the same audience, and loses the
grant.

What it refuses, before changing anything, because R1 has no equivalent the
migration could choose for the operator: any other wildcard grant on a drive
(another relation or subject type, a userset, a caveat or an expiry).
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from rebac import user_subject_type
from rebac.models import active_relationship_model

_DRIVE = "storage/drive"


def carry_audience(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse wildcard drive grants R1 cannot carry, then turn the viewer ones into signed-in visibility."""

    alias = schema_editor.connection.alias
    active_storage = active_relationship_model()
    if active_storage.objects.db != alias:
        raise RuntimeError("The storage and active REBAC relationship tables must use the same database.")
    relationships = apps.get_model("rebac", active_storage.__name__)._base_manager.using(alias).order_by()
    if active_storage.__name__ == "RelationshipRegistry":
        relationships = relationships.annotate(
            resource_type=models.F("resource_fk__resource_type"),
            resource_id=models.F("resource_fk__resource_id"),
            subject_type=models.F("subject_fk__resource_type"),
            subject_id=models.F("subject_fk__resource_id"),
        )
    wildcards = relationships.filter(resource_type=_DRIVE, subject_id="*")
    carried = wildcards.filter(
        relation="viewer", subject_type=user_subject_type(), optional_subject_relation="", caveat_name="",
        expires_at__isnull=True,
    )
    if refused := sorted(wildcards.exclude(pk__in=carried.values("pk")).values_list("resource_id", "relation")):
        raise RuntimeError(
            "storage image_drive_audience refused: R1 has no equivalent for these wildcard drive grants "
            + "; ".join(f"drive {drive} {relation}" for drive, relation in refused)
        )
    grants = dict(carried.values_list("pk", "resource_id"))
    apps.get_model("storage", "Drive")._base_manager.using(alias).filter(pk__in=set(grants.values())).update(
        visibility="signed_in",
    )
    relationships.model._base_manager.using(alias).filter(pk__in=grants).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("storage", "0000_storage_leaf"),
        ("rebac", "0010_caveat_key_database_default"),
    ]

    operations = [
        migrations.RunPython(carry_audience),
    ]
