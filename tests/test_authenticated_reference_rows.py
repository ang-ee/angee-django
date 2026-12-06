"""Reference reads and parent arrows use actor-scoped querysets without wildcard grants."""

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import SubjectRef, actor_context, system_context
from rebac.evaluator import evaluator_scope
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type

from angee.iam.testing import create_user

BrandKit = apps.get_model("brandkit", "BrandKit")
MessageTemplate = apps.get_model("messaging_templates", "MessageTemplate")
Initiative = apps.get_model("portfolio", "Initiative")
InitiativeProject = apps.get_model("portfolio", "InitiativeProject")
Product = apps.get_model("portfolio", "Product")
Release = apps.get_model("portfolio", "Release")
Update = apps.get_model("portfolio", "Update")
Project = apps.get_model("projects", "Project")
Tag = apps.get_model("tags", "Tag")


@pytest.fixture
def reference_rows(db):
    with system_context(reason="fixtures.load"):
        tag = Tag.objects.create(name="Reference")
        product = Product.objects.create(name="Reference")
        initiative = Initiative.objects.create(name="Reference")
        project = Project.objects.create(title="Reference")
        placement = InitiativeProject.objects.create(initiative=initiative, project=project)
        update = Update.objects.create(target=initiative, health="on_track", body="Reference")
        release = Release.objects.create(product=product, name="Reference")
        kit = BrandKit.objects.create(
            name="Reference", brand="#e7b008", accent="#6366f1", neutral="#71717a", canvas="#fafaf9",
            surface="#ffffff", rail="#09090b", success="#22c55e", warning="#eab308", danger="#dc2626",
            info="#4f46e5", font_heading="system-ui", font_body="system-ui",
        )
        layout = MessageTemplate.objects.create(
            kind="layout", key="reference", language="en", name="Reference", format="html",
            source="<p>Reference</p>", text_source="Reference", is_baseline=True,
        )
    # A tag assignment is not reference data: its record authorizes it (tests/test_tags.py).
    return [tag, product, initiative, placement, update, release, kit, layout]


def test_member_reads_include_every_reference_and_the_dependent_arrow(reference_rows):
    reader = create_user("reference-reader")
    with actor_context(reader), evaluator_scope():
        for row in reference_rows:
            scoped = type(row).objects.with_actor(reader).scoped().filter(pk=row.pk)
            assert list(scoped.values_list("pk", flat=True)) == [row.pk]
            assert list(type(row).objects.filter(pk=row.pk).values_list("pk", flat=True)) == [row.pk]
            assert not row.with_actor(reader).has_access("write")
    with actor_context(AnonymousUser()):
        for row in reference_rows:
            assert not type(row).objects.filter(pk=row.pk).exists()


def test_non_user_principals_read_only_authenticated_reference_rows(reference_rows):
    with actor_context(SubjectRef.of("service/principal", "reference-reader")):
        for row in reference_rows:
            assert type(row).objects.filter(pk=row.pk).exists() == isinstance(row, BrandKit)


def test_member_service_principals_also_read_reference_rows(reference_rows):
    with actor_context(create_user("reference-service", kind="service")):
        for row in reference_rows:
            assert type(row).objects.filter(pk=row.pk).exists()


def test_reference_inserts_and_updates_never_write_wildcard_readers(reference_rows):
    with system_context(reason="fixtures.load"):
        for row in reference_rows:
            row.save()
            assert not active_relationship_model().objects.filter(
                resource_type=model_resource_type(row), resource_id=str(row.pk),
                subject_type="auth/user", subject_id="*",
            ).exists()
