"""Each public-row predicate is live for non-user subjects and compound filters."""

from datetime import date
from decimal import Decimal

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import Count
from rebac import SubjectRef, system_context, to_object_ref, to_subject_ref

from angee.iam.testing import create_user
from tests.money_models import Currency, CurrencyRate
from tests.t3_campaign import relationship_snapshot
from tests.test_public_row_backing import candidates as candidates
from tests.test_public_row_backing import public_policy as public_policy


@pytest.mark.parametrize("subject_type", ("service/principal", "auth/group", "member", "guest", "member_service"))
def test_member_reference_scopes_filter_aggregates_without_enumeration(
    public_policy,
    candidates,
    subject_type,
    monkeypatch,
):
    member = subject_type in {"member", "member_service"}
    subject = (
        to_subject_ref(create_user(
            "t3-filtered-reader", audience="member" if member else "guest",
            kind="service" if subject_type == "member_service" else "person",
        ))
        if subject_type in {"member", "guest", "member_service"}
        else SubjectRef.of(subject_type, "t3-filtered-reader")
    )
    with system_context(reason="fixtures.load"):
        for candidate in candidates:
            candidate.save()
    matching, hidden = candidates
    before = relationship_snapshot()
    monkeypatch.setattr(public_policy, "accessible", lambda **kwargs: pytest.fail("Read scope enumerated IDs"))
    model = type(matching)
    rows = model.objects.with_actor(subject).filter(pk__in=(matching.pk, hidden.pk))
    assert rows.aggregate(total=Count("pk")) == {"total": int(member)}
    assert list(rows.values("pk").annotate(total=Count("pk"))) == (
        [{"pk": matching.pk, "total": 1}] if member else []
    )
    for row, allowed in ((matching, member), (hidden, False)):
        assert (
            public_policy.check_access(subject=subject, action="read", resource=to_object_ref(row)).allowed is allowed
        )
    assert relationship_snapshot() == before


@pytest.mark.parametrize("private_column", ("context_content_type_id", "context_object_id", "reference_currency_id"))
def test_partial_currency_context_is_refused_and_complete_context_is_private(public_policy, private_column):
    with system_context(reason="tests.t3.currency_columns"):
        currency = Currency.objects.create(code="USD", name="Dollar")
        reference = Currency.objects.create(code="EUR", name="Euro")
        row = CurrencyRate.objects.create(currency=currency, date=date(2026, 9, 1), rate=Decimal("1.2"))
    subject = to_subject_ref(create_user("t3-currency-reader", kind="service", audience="member"))
    assert CurrencyRate.objects.with_actor(subject).filter(pk=row.pk).exists()
    before = relationship_snapshot()
    values = {
        "context_content_type_id": ContentType.objects.get_for_model(Currency).pk,
        "context_object_id": str(reference.pk),
        "reference_currency_id": reference.pk,
    }
    # Rate identity is immutable. Exercise the database constraint on a new
    # candidate, then create a separate complete contextual identity.
    partial = CurrencyRate(
        currency=currency, date=date(2026, 9, 2), rate=Decimal("1.2"),
        **{private_column: values[private_column]},
    )
    with (
        system_context(reason="tests.t3.currency_partial_constraint"),
        pytest.raises(IntegrityError, match="money_rate_context_complete"),
        transaction.atomic(),
    ):
        CurrencyRate._base_manager.bulk_create([partial])
    with system_context(reason="tests.t3.currency_context"):
        contextual = CurrencyRate.objects.create(
            currency=currency, date=row.date, rate=row.rate, **values,
        )
    assert CurrencyRate.objects.with_actor(subject).filter(pk=row.pk).exists()
    assert not CurrencyRate.objects.with_actor(subject).filter(pk=contextual.pk).exists()
    assert relationship_snapshot() == before
