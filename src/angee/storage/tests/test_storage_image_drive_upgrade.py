"""A pre-R1 image drive's everyone-viewer grant becomes signed-in visibility, and images land again."""

from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.db import connection, transaction
from rebac import system_context, to_object_ref
from rebac.models import active_relationship_model

from angee.storage import exceptions
from angee.storage.compose_migrations.storage.image_drive_audience import carry_audience
from angee.storage.testing import PNG_BYTES
from angee.storage.testing import drive as drive

Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")


def _pre_r1_image_drive(relation: str = "viewer") -> Any:
    """The image drive as pre-R1 storage provisioned it: private, with a grant to every user."""

    images = Drive.objects.create_on_default_backend(slug="images", name="Images", owns_items=True)
    active_relationship_model().objects.create(
        resource_type=to_object_ref(images).resource_type, resource_id=to_object_ref(images).resource_id,
        relation=relation, subject_type="auth/user", subject_id="*",
    )
    return images


def test_the_pre_r1_everyone_grant_becomes_signed_in_visibility(drive: Any) -> None:
    with system_context(reason="test storage image drive audience"):
        images = _pre_r1_image_drive()
        drive.system_grant_record_access("viewer", drive.alice)
        assert Drive.objects.image_drive() is None
        with pytest.raises(exceptions.UploadTargetNotFound):
            File.objects.ingest_image(PNG_BYTES)

        carry_audience(apps, SimpleNamespace(connection=connection))

        images.refresh_from_db()
        assert images.visibility == Drive.DriveVisibility.SIGNED_IN
        assert images.system_direct_record_access() == ()
        assert Drive.objects.image_drive().pk == images.pk
        assert File.objects.ingest_image(PNG_BYTES).drive_id == images.pk
        drive.refresh_from_db()
        assert drive.visibility == Drive.DriveVisibility.PRIVATE
        assert [grant.relation for grant in drive.system_direct_record_access()] == ["viewer"]
        carry_audience(apps, SimpleNamespace(connection=connection))
        assert Drive.objects.image_drive().pk == images.pk


def test_a_wildcard_drive_grant_r1_cannot_carry_is_refused_before_anything_changes(drive: Any) -> None:
    with system_context(reason="test storage image drive audience refusal"):
        images = _pre_r1_image_drive()
        editors = Drive.objects.create_on_default_backend(slug="shared", name="Shared")
        active_relationship_model().objects.create(
            resource_type=to_object_ref(editors).resource_type, resource_id=to_object_ref(editors).resource_id,
            relation="editor", subject_type="auth/user", subject_id="*",
        )
        with pytest.raises(RuntimeError, match=f"drive {editors.pk} editor"), transaction.atomic():
            carry_audience(apps, SimpleNamespace(connection=connection))
        images.refresh_from_db()
        assert images.visibility == Drive.DriveVisibility.PRIVATE
        assert Drive.objects.image_drive() is None
