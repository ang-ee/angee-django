"""Only a complete lineage, or exactly the revisions after a kept one, can discard immutable evidence."""

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models.deletion import ProtectedError

from angee.base.testing.tables import model_tables
from angee.extraction.acquisition import PageCarrier
from angee.extraction.testing.fixtures import evidence as evidence
from angee.iam.testing import create_user
from angee.storage.testing import drive as drive

Extraction = apps.get_model("extraction", "Extraction")
Lineage = apps.get_model("extraction", "ExtractionLineage")


def test_discard_requires_complete_lineage_and_preserves_source_files(evidence):
    retain, values = evidence
    first = retain(pages=(PageCarrier(source_position=0, page_position=0, width=10, height=10, dpi=72),))
    second = retain(base=first, request_key="revision")
    with pytest.raises(ValidationError, match="complete|changed"):
        Extraction.objects.discard_exact([first.pk], actor=values["actor"])
    with pytest.raises(PermissionDenied):
        Extraction.objects.discard_exact([first.pk, second.pk], actor=create_user("discard-reader"))
    assert Extraction.objects.discard_exact([first.pk, second.pk], actor=values["actor"]) == 2
    assert not Lineage._base_manager.filter(pk=first.lineage_id).exists()
    for name in ("ExtractionSource", "ExtractionPage", "ExtractionPart"):
        assert not apps.get_model("extraction", name)._base_manager.filter(extraction_id=first.pk).exists()
    assert type(values["target"])._base_manager.filter(pk=values["target"].pk).exists()


@pytest.mark.django_db(transaction=True)
def test_outside_evidence_reference_rolls_back_every_lineage_row(evidence):
    retain, values = evidence
    first = retain()
    second = retain(base=first, request_key="revision")

    class RetainedReading(models.Model):
        extraction = models.ForeignKey(Extraction, on_delete=models.PROTECT)

        class Meta:
            app_label = "extraction"
            db_table = "test_retained_reading"

    with model_tables((RetainedReading,)):
        RetainedReading.objects.create(extraction=first)
        with pytest.raises(ProtectedError):
            Extraction.objects.discard_exact([first.pk, second.pk], actor=values["actor"])
        assert Lineage._base_manager.get(pk=first.lineage_id).head_id == second.pk
        assert Extraction._base_manager.filter(lineage_id=first.lineage_id).count() == 2
        assert first.sources.model._base_manager.filter(extraction=first).exists()


def test_discard_after_keeps_the_kept_revision_and_lets_its_lineage_continue(evidence):
    retain, values = evidence
    first = retain(pages=(PageCarrier(source_position=0, page_position=0, width=10, height=10, dpi=72),))
    second = retain(base=first, request_key="second")
    third = retain(base=second, request_key="third")
    for wrong in ([third.pk], [first.pk, second.pk, third.pk]):
        with pytest.raises(ValidationError, match="after the kept one"):
            Extraction.objects.discard_after(first.pk, wrong, actor=values["actor"])
    with pytest.raises(PermissionDenied):
        Extraction.objects.discard_after(first.pk, [second.pk, third.pk], actor=create_user("discard-after-reader"))
    with pytest.raises(PermissionDenied):
        Extraction.objects.discard_after(first.pk, [second.pk, third.pk], actor=None)
    assert Lineage._base_manager.get(pk=first.lineage_id).head_id == third.pk

    assert Extraction.objects.discard_after(first.pk, [second.pk, third.pk], actor=values["actor"]) == 2
    assert list(Extraction._base_manager.filter(lineage_id=first.lineage_id).values_list("pk", flat=True)) == [first.pk]
    assert Lineage._base_manager.get(pk=first.lineage_id).head_id == first.pk
    for name in ("ExtractionSource", "ExtractionPage", "ExtractionPart"):
        children = apps.get_model("extraction", name)._base_manager
        assert children.filter(extraction_id=first.pk).exists()
        assert not children.filter(extraction_id__in=(second.pk, third.pk)).exists()
    assert Extraction.objects.discard_after(first.pk, [], actor=values["actor"]) == 0
    again = retain(base=first, request_key="again")
    assert (again.lineage_id, again.revision) == (first.lineage_id, 2)


@pytest.mark.django_db(transaction=True)
def test_discard_after_rolls_back_when_a_newer_revision_is_cited(evidence):
    retain, values = evidence
    first = retain()
    second = retain(base=first, request_key="revision")

    class RetainedReading(models.Model):
        extraction = models.ForeignKey(Extraction, on_delete=models.PROTECT)

        class Meta:
            app_label = "extraction"
            db_table = "test_retained_reading"

    with model_tables((RetainedReading,)):
        RetainedReading.objects.create(extraction=second)
        with pytest.raises(ProtectedError):
            Extraction.objects.discard_after(first.pk, [second.pk], actor=values["actor"])
        assert Lineage._base_manager.get(pk=first.lineage_id).head_id == second.pk
        assert Extraction._base_manager.filter(lineage_id=first.lineage_id).count() == 2
