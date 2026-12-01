from datetime import date, datetime, time, timezone

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from import_export.fields import Field
from import_export.widgets import DateWidget, IntegerWidget
from pydantic import BaseModel

from angee.base.implementations import resolve_impl_class
from angee.integrate.mappings import FieldMapping, MappingProjection


class SampleConfig(BaseModel):
    offset: int = 0


class OffsetWidget(IntegerWidget):
    def clean(self, value, row=None, *, config=None, **kwargs):
        return super().clean(value, row=row, **kwargs) + config.offset


class SampleMapping(FieldMapping):
    key = "sample"
    version = 2
    target_model = "integrate.Integration"
    config_model = SampleConfig
    fields = {
        "total": Field(column_name="amount", widget=OffsetWidget()),
        "date": Field(column_name="expires", widget=DateWidget(), default=date(2026, 12, 1)),
    }
    required_fields = frozenset({"total"})


def test_registered_field_mapping_preserves_source_ids_and_native_conversion(settings):
    settings.ANGEE_FIELD_MAPPING_CLASSES = {"sample": f"{__name__}.SampleMapping"}
    mapping = resolve_impl_class(FieldMapping, "sample")()
    config = mapping.parse_config({"offset": 2})
    bindings = {"total": "Qty%3F", "date": "today"}
    mapping.validate_field_map(bindings)
    row = {"Qty%3F": "40", "today": None, "unbound": "ignore"}
    assert mapping.select(row, bindings) == {"Qty%3F": "40", "today": None}

    cleaned = mapping.clean(row, bindings, config=config)
    assert cleaned == {"total": 42, "date": date(2026, 12, 1)}
    assert mapping.project(cleaned, integration=None, external_key="row", config=config) == MappingProjection(
        {"total": 42, "date": "2026-12-01"}
    )

    assert mapping.clean({"other": "3"}, {"total": "other"}, config=config) == {"total": 5}
    assert mapping.fields["total"].column_name == "amount"
    assert mapping.fields["date"].column_name == "expires"


def test_absent_bound_property_refuses_the_row_even_with_a_native_default():
    mapping = SampleMapping()
    with pytest.raises(ValueError, match="Missing source property for date"):
        mapping.clean({"quantity": "1"}, {"total": "quantity", "date": "today"})


@pytest.mark.parametrize(
    ("bindings", "message"),
    [
        ({"date": "today"}, "Required mapping fields: total"),
        ({"total": "quantity", "typo": "today"}, "Unknown mapping fields: typo"),
        ({"total": ""}, "Each bound field needs a source property ID"),
    ],
)
def test_operator_bindings_are_validated(bindings, message):
    with pytest.raises(ValidationError, match=message):
        SampleMapping.validate_field_map(bindings)


def test_invalid_declaration_fails_before_records_are_read():
    class InvalidMapping(SampleMapping):
        version = True

    with pytest.raises(ImproperlyConfigured, match="positive integer version"):
        InvalidMapping.validate_field_map({"total": "quantity"})


@pytest.mark.parametrize("value", ["many", "Infinity"])
def test_native_numeric_conversion_failures_are_record_refusals(value):
    mapping = SampleMapping()
    with pytest.raises(ValueError, match="A mapped number could not be converted"):
        mapping.clean({"quantity": value}, {"total": "quantity"}, config=SampleConfig())


def test_projection_preserves_distinct_datetimes_and_times_below_one_millisecond():
    mapping = SampleMapping()
    values = [
        mapping.project(
            {"moment": datetime(2026, 12, 1, 1, 2, 3, micros, tzinfo=timezone.utc),
             "clock": time(1, 2, 3, micros)},
            integration=None, external_key="row", config=None,
        ).values
        for micros in (123456, 123457)
    ]
    assert [datetime.fromisoformat(value["moment"]).microsecond for value in values] == [123456, 123457]
    assert [time.fromisoformat(value["clock"]).microsecond for value in values] == [123456, 123457]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_projection_refuses_nonfinite_numbers_in_nested_values(value):
    with pytest.raises(ValueError, match="Out of range float"):
        SampleMapping().project({"nested": [{"number": value}]}, integration=None, external_key="row", config=None)
