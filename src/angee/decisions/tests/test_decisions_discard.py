"""Exact question teardown composes contributions and preserves outside protection."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models.deletion import ProtectedError
from rebac import system_context

from angee.base.testing.tables import model_tables
from angee.decisions.tests.test_decisions_lifecycle import Decision, request_for
from angee.decisions.tests.test_decisions_lifecycle import people as people
from angee.iam.testing import create_platform_admin


def test_exact_decision_discard_owns_concern_cascades_and_requires_manage(people):
    requester, _, _, outsider, subject = people
    decision = Decision.objects.ask(request_for(people), actor=requester)
    with pytest.raises(PermissionDenied):
        Decision.objects.discard_exact([decision.pk], actor=outsider)
    with pytest.raises(ValidationError):
        Decision.objects.discard_exact([decision.pk, decision.pk + 1000], actor=requester)
    assert Decision.objects.discard_exact([decision.pk], actor=create_platform_admin("discard-admin")) == 1
    assert not decision.records.model._base_manager.filter(decision_id=decision.pk).exists()
    assert type(subject)._base_manager.filter(pk=subject.pk).exists()


def test_discard_requires_both_sides_of_supersession_and_keeps_their_order(people):
    requester, *_ = people
    original = Decision.objects.ask(request_for(people), actor=requester)
    with system_context(reason="tests.decisions.replace"):
        replacement = Decision.objects.supersede(
            original, request_for(people), actor=requester, reason="Reconsidered",
        )
    admin = create_platform_admin("discard-admin")
    for selected in ([original.pk], [replacement.pk]):
        with pytest.raises(ValidationError, match="outside"):
            Decision.objects.discard_exact(selected, actor=admin)
    assert Decision.objects.discard_exact([replacement.pk, original.pk], actor=admin) == 2


@pytest.mark.django_db(transaction=True)
def test_contributed_teardown_is_atomic_with_outside_protection(people, monkeypatch):
    requester, *_ = people
    decision = Decision.objects.ask(request_for(people), actor=requester)
    admin = create_platform_admin("discard-admin")

    class Assignment(models.Model):
        decision = models.ForeignKey(Decision, on_delete=models.PROTECT, related_name="+")

        class Meta:
            app_label = "decisions"
            db_table = "test_discard_assignment"

    class Receipt(models.Model):
        decision = models.ForeignKey(Decision, on_delete=models.PROTECT, related_name="+")

        class Meta:
            app_label = "decisions"
            db_table = "test_discard_receipt"

    with model_tables((Assignment, Receipt)):
        Assignment.objects.create(decision=decision)
        receipt = Receipt.objects.create(decision=decision)
        native = Decision.discard_dependents

        def contributed(self, *, actor):
            Assignment.objects.filter(decision=self).delete()
            native(self, actor=actor)

        monkeypatch.setattr(Decision, "discard_dependents", contributed)
        with pytest.raises(ProtectedError):
            Decision.objects.discard_exact([decision.pk], actor=admin)
        assert Assignment.objects.filter(decision=decision).exists()
        with system_context(reason="tests.decision.discard"):
            decision.refresh_from_db()
        assert decision.is_open
        receipt.delete()
        assert Decision.objects.discard_exact([decision.pk], actor=admin) == 1
        assert not Assignment.objects.exists()
