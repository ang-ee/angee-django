"""Backend SQL bridges retain Django's correlation, JSON values, and parameters."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator

import pytest
from django.db import connection, models
from django.db.models.functions import Cast, JSONObject
from django.test.utils import CaptureQueriesContext, isolate_apps

from angee.base.expressions import LITERAL_KEYS, InArray, JSONArraySubquery, TextSHA256, keys_in
from tests.tables import model_tables


@pytest.fixture
def expression_models(transactional_db: None) -> Iterator[tuple[type[models.Model], ...]]:
    del transactional_db
    with isolate_apps():
        class Container(models.Model):
            title = models.CharField(max_length=80)

            class Meta:
                app_label = "expression_contract"

        class Entry(models.Model):
            container = models.ForeignKey(Container, on_delete=models.CASCADE)
            position = models.IntegerField()
            title = models.CharField(max_length=80)

            class Meta:
                app_label = "expression_contract"

        class Detail(models.Model):
            entry = models.ForeignKey(Entry, on_delete=models.CASCADE)
            title = models.CharField(max_length=80)

            class Meta:
                app_label = "expression_contract"

        with model_tables((Container, Entry, Detail)):
            yield Container, Entry, Detail


def test_json_array_subquery_preserves_nested_values_order_and_correlation(expression_models) -> None:
    Container, Entry, Detail = expression_models
    first = Container._default_manager.create(title="First")
    second = Container._default_manager.create(title="Second")
    empty = Container._default_manager.create(title="Empty")
    one = Entry._default_manager.create(container=first, position=1, title="O'Reilly ☃")
    Entry._default_manager.create(container=first, position=2, title="Newest")
    other = Entry._default_manager.create(container=second, position=1, title="Other")
    Detail._default_manager.create(entry=one, title="z")
    Detail._default_manager.create(entry=one, title="a")
    Detail._default_manager.create(entry=other, title="separate")
    details = Detail._default_manager.filter(entry_id=models.OuterRef("pk")).order_by("title").values(
        _item=JSONObject(title=models.F("title")),
    )
    entries = Entry._default_manager.filter(container_id=models.OuterRef("pk")).order_by("-position").values(
        _item=JSONObject(title=models.F("title"), details=JSONArraySubquery(details)),
    )
    rows = dict(Container._default_manager.annotate(items=JSONArraySubquery(entries)).values_list("pk", "items"))
    assert rows[first.pk] == [
        {"title": "Newest", "details": []},
        {"title": "O'Reilly ☃", "details": [{"title": "a"}, {"title": "z"}]},
    ]
    assert rows[second.pk] == [{"title": "Other", "details": [{"title": "separate"}]}]
    assert rows[empty.pk] == []


@pytest.mark.parametrize("value", ("", "O'Reilly ☃", None))
def test_text_sha256_hashes_the_native_text_and_preserves_null(expression_models, value) -> None:
    Container, _Entry, _Detail = expression_models
    Container._default_manager.create(title="row")
    expression = JSONObject(title=models.Value(value, output_field=models.TextField()))
    row = Container._default_manager.annotate(
        rendered=Cast(expression, output_field=models.TextField()),
        digest=TextSHA256(Cast(expression, output_field=models.TextField())),
        direct_digest=TextSHA256(models.Value(value, output_field=models.TextField())),
    ).get()
    assert row.digest == hashlib.sha256(row.rendered.encode("utf8")).hexdigest()
    expected = hashlib.sha256(value.encode("utf8")).hexdigest() if value is not None else None
    assert row.direct_digest == expected


def test_in_array_matches_in_and_binds_the_values_as_one_parameter(expression_models) -> None:
    Container, Entry, _Detail = expression_models
    first = Container._default_manager.create(title="O'Reilly ☃")
    second = Container._default_manager.create(title="Second")
    Container._default_manager.create(title="Other")
    entries = [Entry._default_manager.create(container=row, position=1, title="e") for row in (first, second)]
    rows = Container._default_manager.all()
    for lhs, values in (
        ("pk", [first.pk, second.pk, second.pk, None, 0]),
        ("title", ["O'Reilly ☃", "Missing", None]),
    ):
        chosen = rows.filter(InArray(models.F(lhs), values))
        assert set(chosen) == set(rows.filter(**{f"{lhs}__in": values}))
        sql, params = chosen.query.sql_with_params()
        assert len(params) == 1
        assert ("= ANY(%s)" in sql) is (connection.vendor == "postgresql")
    assert set(Entry._default_manager.filter(InArray(models.F("container_id"), [first.pk]))) == {entries[0]}
    every = set(rows)
    with CaptureQueriesContext(connection) as read:
        assert not rows.filter(InArray(models.F("pk"), [None])).exists()
        assert set(rows.exclude(InArray(models.F("pk"), []))) == every
    # An empty membership is decided without a query; its negation reads every row.
    assert len(read.captured_queries) == 1


def test_in_array_of_a_queryset_matches_in_and_reads_it_once_as_an_array(expression_models) -> None:
    """A queryset's column becomes the array PostgreSQL reads before the statement; SQLite keeps ``IN``."""

    Container, Entry, _Detail = expression_models
    first, second, empty = (Container._default_manager.create(title=title) for title in ("First", "Second", "Empty"))
    entries = [Entry._default_manager.create(container=row, position=1, title="e") for row in (first, second)]
    chosen = Container._default_manager.exclude(pk=second.pk).values("pk")
    rows = Entry._default_manager.filter(InArray(models.F("container_id"), chosen))
    assert set(rows) == set(Entry._default_manager.filter(container_id__in=chosen)) == {entries[0]}
    assert not Entry._default_manager.filter(InArray(models.F("container_id"), chosen.filter(pk=empty.pk))).exists()
    assert set(Entry._default_manager.exclude(InArray(models.F("container_id"), chosen))) == {entries[1]}
    nothing = Container._default_manager.none().values("pk")
    assert not Entry._default_manager.filter(InArray(models.F("container_id"), nothing)).exists()
    assert set(Entry._default_manager.exclude(InArray(models.F("container_id"), nothing))) == set(entries)
    sql, _params = rows.query.sql_with_params()
    assert ("= ANY(ARRAY(SELECT" in sql) is (connection.vendor == "postgresql")
    with pytest.raises(ValueError, match="exactly one column"):
        InArray(models.F("container_id"), Container._default_manager.all())


def test_keys_in_keeps_a_short_list_for_rebac_and_binds_a_long_one_once() -> None:
    """A list REBAC bounds a scoped read to stays ``__in``; past its bound the list binds once."""

    from rebac.compile import read

    assert read._CANDIDATE_LIMIT == LITERAL_KEYS  # REBAC owns the bound; a change must move both
    short = keys_in("pk", list(range(LITERAL_KEYS)))
    long = keys_in("pk", list(range(LITERAL_KEYS + 1)))
    assert short.children == [("pk__in", list(range(LITERAL_KEYS)))]
    assert [type(child) for child in long.children] == [InArray]
