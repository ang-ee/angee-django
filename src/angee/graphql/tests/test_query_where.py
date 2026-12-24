"""A resource query translates a canonical filter into its own Hasura ``where``."""

from __future__ import annotations

import pytest

from angee.graphql.data.contracts import (
    QUERY_OPERATORS,
    DataQueryField,
    DataQueryFilter,
    DataQueryIdentity,
    DataQueryValueMap,
    DataResourceEnumValueMetadata,
    DataResourceQuery,
    hasura_comparison_operator,
)

STATUS = DataQueryFilter(
    "status", ("exact", "inList", "isNull", "iContains"), "String",
    value_map=(DataQueryValueMap("OPEN", "open"), DataQueryValueMap("DONE", "done")),
)
QUERY = DataResourceQuery(
    identity=DataQueryIdentity("id"),
    fields={
        "status": DataQueryField(
            kind="enum", filter=STATUS,
            values=(DataResourceEnumValueMetadata("OPEN"), DataResourceEnumValueMetadata("DONE")),
        ),
        "due_date": DataQueryField(kind="scalar", scalar="Date", filter=DataQueryFilter(
            "due_date", ("gt", "gte", "lt", "lte"), "Date",
        )),
        "project": DataQueryField(
            kind="relation", scalar="ID", filter=DataQueryFilter("project_id", ("exact",), "String"),
        ),
        "body": DataQueryField(kind="scalar", scalar="String"),
    },
)


def test_comparison_maps_symbols_into_the_filter_domain() -> None:
    assert STATUS.comparison("exact", "OPEN") == {"_eq": "open"}
    assert STATUS.comparison("inList", ["OPEN", "DONE"]) == {"_in": ["open", "done"]}
    assert STATUS.comparison("isNull", True) == {"_is_null": True}


@pytest.mark.parametrize(
    ("operator", "operand", "message"),
    [
        ("gte", "OPEN", "accepts exact, inList, isNull, iContains, not 'gte'"),
        ("isNull", "true", "isNull takes true or false"),
        ("inList", "OPEN", "inList takes a list"),
        ("exact", ["OPEN"], "exact takes a single value"),
        # A text pattern needs the browser's escaping owner; it never translates as a bare operand.
        ("iContains", "op", "is a text pattern"),
    ],
)
def test_comparison_refuses_what_the_field_does_not_execute(operator: str, operand: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        STATUS.comparison(operator, operand)


def test_where_joins_fields_at_their_final_bool_exp_names() -> None:
    where = QUERY.where({
        "status": {"inList": ["OPEN"]},
        "due_date": {"gte": "2026-03-01", "lt": "2026-04-01"},
        "project": {"exact": "prj_1"},
    })

    assert where == {
        "status": {"_in": ["open"]},
        "due_date": {"_gte": "2026-03-01", "_lt": "2026-04-01"},
        "project_id": {"_eq": "prj_1"},
    }
    assert QUERY.filter_names() == ("status", "due_date", "project")


def test_where_refuses_unfiltered_fields_and_empty_conditions() -> None:
    with pytest.raises(ValueError, match="Cannot filter by 'body'. Filterable fields: status, due_date, project"):
        QUERY.where({"body": {"exact": "x"}})
    with pytest.raises(ValueError, match="filter 'status' needs one or more of"):
        QUERY.where({"status": {}})


@pytest.mark.parametrize(
    "conditions",
    [{"exact": "open"}, {"inList": ["OPEN", "DONE", "other"]}],
)
def test_where_refuses_operands_outside_a_closed_domain(conditions: dict[str, object]) -> None:
    """A field with enum values takes only its symbols, never a raw or unknown value passed through."""

    with pytest.raises(ValueError, match="filter 'status' takes one of: OPEN, DONE"):
        QUERY.where({"status": conditions})
    assert QUERY.where({"status": {"isNull": True}}) == {"status": {"_is_null": True}}


def test_every_canonical_operator_has_one_hasura_spelling() -> None:
    assert {canonical for canonical, _wire, _lookup in QUERY_OPERATORS} >= {
        "exact", "inList", "gt", "gte", "lt", "lte", "isNull",
    }
    assert hasura_comparison_operator("notInList") == "_nin"
    with pytest.raises(KeyError):
        hasura_comparison_operator("between")
