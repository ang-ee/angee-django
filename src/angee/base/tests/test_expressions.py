"""Backend SQL bridges retain Django's correlation, JSON values, and parameters."""

from __future__ import annotations

import hashlib

import pytest
from django.db import models
from django.db.models.functions import JSONObject

from angee.base.expressions import JSONArraySubquery, TextSHA256

from .models import ExprContainer, ExprDetail, ExprEntry

pytestmark = pytest.mark.django_db


def test_json_array_subquery_preserves_nested_values_order_and_correlation() -> None:
    first = ExprContainer.objects.create(title="First")
    second = ExprContainer.objects.create(title="Second")
    empty = ExprContainer.objects.create(title="Empty")
    one = ExprEntry.objects.create(container=first, position=1, title="O'Reilly ☃")
    ExprEntry.objects.create(container=first, position=2, title="Newest")
    other = ExprEntry.objects.create(container=second, position=1, title="Other")
    ExprDetail.objects.create(entry=one, title="z")
    ExprDetail.objects.create(entry=one, title="a")
    ExprDetail.objects.create(entry=other, title="separate")
    details = ExprDetail.objects.filter(entry_id=models.OuterRef("pk")).order_by("title").values(
        _item=JSONObject(title=models.F("title")),
    )
    entries = ExprEntry.objects.filter(container_id=models.OuterRef("pk")).order_by("-position").values(
        _item=JSONObject(title=models.F("title"), details=JSONArraySubquery(details)),
    )
    rows = dict(ExprContainer.objects.annotate(items=JSONArraySubquery(entries)).values_list("pk", "items"))
    assert rows[first.pk] == [
        {"title": "Newest", "details": []},
        {"title": "O'Reilly ☃", "details": [{"title": "a"}, {"title": "z"}]},
    ]
    assert rows[second.pk] == [{"title": "Other", "details": [{"title": "separate"}]}]
    assert rows[empty.pk] == []


@pytest.mark.parametrize("value", ("O'Reilly ☃", None))
def test_text_sha256_hashes_the_native_text_and_preserves_null(value: str | None) -> None:
    ExprContainer.objects.create(title="row")
    row = ExprContainer.objects.annotate(
        direct_digest=TextSHA256(models.Value(value, output_field=models.TextField())),
    ).get()
    expected = hashlib.sha256(value.encode("utf8")).hexdigest() if value is not None else None
    assert row.direct_digest == expected
