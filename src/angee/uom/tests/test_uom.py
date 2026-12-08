"""Tests for the uom addon — conversion math and the reference-unit invariant.

Rows are created under ``system_context`` because the write surface is admin-only
(strict REBAC). The conversion math is pure Decimal and backend-agnostic, so
nothing here is PostgreSQL-marked.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
import strawberry_django
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from rebac import actor_context, system_context, to_object_ref
from rebac.evaluator import evaluator_scope
from rebac.models import active_relationship_model
from rebac.resources import model_resource_type

from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.uom.models import UomExpressions

# The host's composer emits these; the tests read them from the registry.
Uom = apps.get_model("uom", "Uom")
UomCategory = apps.get_model("uom", "UomCategory")


def _shared_reader_exists(row: Any) -> bool:
    return active_relationship_model().objects.filter(
        resource_type=row._meta.rebac_resource_type,
        resource_id=to_object_ref(row).resource_id,
        relation="shared",
        subject_type="auth/user",
        subject_id="*",
    ).exists()



def test_units_have_the_names_record_pickers_show() -> None:
    """The irregular plurals come from the emitted models' Django metadata."""

    assert (str(Uom._meta.verbose_name), str(Uom._meta.verbose_name_plural)) == (
        "unit of measure",
        "units of measure",
    )
    assert (str(UomCategory._meta.verbose_name), str(UomCategory._meta.verbose_name_plural)) == (
        "unit of measure category",
        "unit of measure categories",
    )

def test_native_categories_and_units_use_authenticated_reads(
    make_category: Callable[..., Any], make_uom: Callable[..., Any],
) -> None:
    """A signed-in user reads native catalogue rows without wildcard tuples."""

    category = make_category(name="Native catalogue")
    unit = make_uom(
        category=category,
        name="Each",
        ratio=Decimal(1),
        rounding=Decimal("0.01"),
        is_reference=True,
    )
    reader = create_user("uom-reader")
    with actor_context(reader):
        assert UomCategory.objects.filter(pk=category.pk).exists()
        assert Uom.objects.filter(pk=unit.pk).exists()
    with actor_context(AnonymousUser()):
        assert not UomCategory.objects.filter(pk=category.pk).exists()
        assert not Uom.objects.filter(pk=unit.pk).exists()
    assert not _shared_reader_exists(category)
    assert not _shared_reader_exists(unit)



def test_reference_rows_follow_the_authenticated_reference_contract(
    make_category: Callable[..., Any],
    make_uom: Callable[..., Any],
) -> None:
    """Every workspace member reads units through scoped querysets; none may write; saves add no wildcard."""

    category = make_category(name="Reference")
    unit = make_uom(category=category, name="Each", ratio=Decimal(1), rounding=Decimal(1), is_reference=True)
    reader = create_user("uom-reference-reader")
    with actor_context(reader), evaluator_scope():
        for row in (category, unit):
            scoped = type(row).objects.with_actor(reader).scoped().filter(pk=row.pk)
            assert list(scoped.values_list("pk", flat=True)) == [row.pk]
            assert not row.with_actor(reader).has_access("write")
    service = create_user("uom-service-reader", kind="service")
    with actor_context(service):
        assert UomCategory.objects.filter(pk=category.pk).exists()
        assert Uom.objects.filter(pk=unit.pk).exists()
    # Fresh rows: with_actor() above bound the reader to those instances.
    with system_context(reason="uom reference inspect"):
        for row in (UomCategory.objects.get(pk=category.pk), Uom.objects.get(pk=unit.pk)):
            row.save()
            assert not active_relationship_model().objects.filter(
                resource_type=model_resource_type(row), resource_id=str(row.pk),
                subject_type="auth/user", subject_id="*",
            ).exists()

def test_dozen_to_unit_is_exactly_twelve(units: SimpleNamespace) -> None:
    """One dozen resolves to twelve single units, exactly."""

    assert units.dozen.convert(Decimal(1), units.each) == Decimal(12)


def test_grams_to_kilograms(units: SimpleNamespace) -> None:
    """1500 grams resolve to 1.5 kilograms."""

    assert units.gram.convert(Decimal(1500), units.kilogram) == Decimal("1.5")


def test_cross_category_conversion_raises(units: SimpleNamespace) -> None:
    """Converting between categories fails fast with a clear error."""

    with pytest.raises(ValueError):
        units.kilogram.convert(Decimal(1), units.litre)


def test_conversion_rounds_half_up(units: SimpleNamespace) -> None:
    """1234.5 g -> 1.2345 kg rounds to the kg step (0.001) half away from zero.

    HALF_UP keeps 1.235 (HALF_EVEN would keep 1.234), so this pins the mode.
    """

    assert units.gram.convert(Decimal("1234.5"), units.kilogram) == Decimal("1.235")


def test_conversion_quantizes_to_destination_rounding(units: SimpleNamespace) -> None:
    """1 unit -> 1/12 dozen = 0.08333…, quantized to the dozen step (0.01)."""

    assert units.each.convert(Decimal(1), units.dozen) == Decimal("0.08")


def _literal_uom(unit: Any) -> UomExpressions:
    decimal_field = models.DecimalField(max_digits=26, decimal_places=10)
    return UomExpressions(
        category_id=models.Value(unit.category_id),
        ratio=models.Value(unit.ratio, output_field=decimal_field),
        offset=models.Value(unit.offset, output_field=decimal_field),
        rounding=models.Value(unit.rounding, output_field=decimal_field),
    )


@pytest.mark.parametrize("field_reference", [False, True])
def test_expression_conversion_uses_affine_half_up_owner(units: SimpleNamespace, field_reference: bool) -> None:
    """ORM consumers get the same conversion and destination precision as scalar callers."""

    quantity_field = models.DecimalField(max_digits=26, decimal_places=10)
    quantity = models.Value(Decimal("1234.5"), output_field=quantity_field)
    expression = Uom.convert_expression(
        models.F("input_quantity") if field_reference else quantity,
        UomExpressions.from_path(""),
        _literal_uom(units.kilogram),
        output_field=quantity_field,
    )
    reader = create_user("uom-expression-reader")
    assert not reader.is_superuser
    with actor_context(reader):
        converted = Uom.objects.with_actor(reader).filter(pk=units.gram.pk).alias(input_quantity=quantity).annotate(
            converted=expression
        ).values_list("converted", flat=True).get()
    assert converted == Decimal("1.235")


def test_expression_conversion_rejects_cross_category_rows(units: SimpleNamespace) -> None:
    """Unlike-category set rows project NULL instead of entering an aggregate."""

    quantity_field = models.DecimalField(max_digits=26, decimal_places=10)
    expression = Uom.convert_expression(
        models.Value(Decimal(1), output_field=quantity_field),
        UomExpressions.from_path(""),
        _literal_uom(units.litre),
        output_field=quantity_field,
    )
    with system_context(reason="uom expression category validation"):
        converted = Uom.objects.filter(pk=units.kilogram.pk).annotate(
            converted=expression
        ).values_list("converted", flat=True).get()
    assert converted is None


@pytest.mark.parametrize("quantity", [Decimal("6"), Decimal("-6"), Decimal("1")])
def test_integral_expression_division_keeps_fractional_units(units: SimpleNamespace, quantity: Decimal) -> None:
    expression = Uom.convert_expression(
        models.Value(quantity), UomExpressions.from_path(""), _literal_uom(units.dozen),
    )
    with system_context(reason="tests.uom.fractional_conversion"):
        result = Uom.objects.filter(pk=units.each.pk).annotate(converted=expression).values_list(
            "converted", flat=True,
        ).get()
    assert result == units.each.convert(quantity, units.dozen)


def test_expression_conversion_matches_scalar_for_reader(units, temperatures):
    """Pin the old conversion results across factors, offsets and reference units."""

    reader = create_user("conversion-matrix-reader")
    cases = (
        (units.each, units.dozen, "1", "0.08"),
        (units.each, units.dozen, "6", "0.50"),
        (units.each, units.dozen, "-6", "-0.50"),
        (units.dozen, units.each, "2.5", "30"),
        (units.gram, units.kilogram, "1234.5", "1.235"),
        (units.gram, units.kilogram, "-1234.5", "-1.235"),
        (units.kilogram, units.gram, "1.234", "1234"),
        (units.each, units.each, "2.345", "2.35"),
        (units.each, units.each, "123456789.125", "123456789.13"),
        (units.each, units.each, "0", "0"),
        (temperatures.celsius, temperatures.kelvin, "0", "273.15"),
        (temperatures.celsius, temperatures.fahrenheit, "37", "98.6"),
        (temperatures.fahrenheit, temperatures.celsius, "98.6", "37.0"),
    )
    for source, destination, quantity, expected in cases:
        expression = Uom.convert_expression(
            models.Value(Decimal(quantity)), UomExpressions.from_path(""), _literal_uom(destination),
        )
        actual = Uom.objects.with_actor(reader).filter(pk=source.pk).annotate(
            converted=expression,
        ).values_list("converted", flat=True).get()
        assert actual == Decimal(expected) == source.convert(Decimal(quantity), destination)

    # Every admitted decimal step, including tens and finer than cents. Keep a
    # caller's explicit precision on the final SQL cast as well as the Python type.
    output_field = models.DecimalField(max_digits=32, decimal_places=8)
    for exponent in range(-6, 6):
        units.each.rounding = Decimal(10) ** exponent
        for sign in (-1, 1):
            quantity = sign * Decimal("2.5") * units.each.rounding
            expression = Uom.convert_expression(
                models.Value(quantity), UomExpressions.from_path(""), _literal_uom(units.each),
                output_field=output_field,
            )
            actual = Uom.objects.with_actor(reader).filter(pk=units.each.pk).annotate(
                converted=expression,
            ).values_list("converted", flat=True).get()
            assert expression.output_field is output_field
            assert actual == units.each.convert(quantity, units.each) == sign * 3 * units.each.rounding


@pytest.mark.parametrize("sign", [-1, 1])
def test_expression_conversion_preserves_backend_half_boundary(units, sign):
    """Removing opaque SQL preserves even the existing tie imprecision on both backends."""

    reader = create_user("half-boundary-reader")
    units.each.rounding = Decimal("0.0001")
    expression = Uom.convert_expression(
        models.Value(sign * Decimal("0.00015")), UomExpressions.from_path(""), _literal_uom(units.each),
    )
    actual = Uom.objects.with_actor(reader).filter(pk=units.each.pk).annotate(converted=expression).values_list(
        "converted", flat=True,
    ).get()
    # The previous template produced 0.0001 here on SQLite and on PostgreSQL
    # alike (compared side by side), while the scalar ``convert`` gives 0.0002.
    # Changing that numeric policy is separate from making the expression
    # actor-readable.
    expected = Decimal("0.0001")
    assert actual == sign * expected


@pytest.mark.parametrize("missing", [
    "quantity", "source.category_id", "source.ratio", "source.offset",
    "destination.category_id", "destination.ratio", "destination.offset", "destination.rounding",
])
def test_expression_conversion_preserves_nulls_for_reader(units, missing):
    reader = create_user("null-conversion-reader")
    field = models.DecimalField(max_digits=26, decimal_places=10)
    quantity = models.Value(Decimal(1), output_field=field)
    source, destination = _literal_uom(units.each), _literal_uom(units.dozen)
    if missing == "quantity":
        quantity = models.Value(None, output_field=field)
    else:
        side, name = missing.split(".")
        null = models.Value(None, output_field=models.BigIntegerField() if name == "category_id" else field)
        if side == "source":
            source = replace(source, **{name: null})
        else:
            destination = replace(destination, **{name: null})
    expression = Uom.convert_expression(quantity, source, destination)
    assert Uom.objects.with_actor(reader).filter(pk=units.each.pk).annotate(converted=expression).values_list(
        "converted", flat=True,
    ).get() is None


def test_conversion_annotation_list_queries_are_flat(make_category, make_uom, record_property):
    reader = create_user("unit-list-reader")
    category = make_category(name="Count")
    destination = Uom(category=category, ratio=Decimal(12), offset=Decimal(0), rounding=Decimal("0.01"))

    @strawberry_django.type(Uom)
    class ConvertedUnit(AngeeNode):
        converted: Decimal = strawberry_django.field(annotate=Uom.convert_expression(
            models.Value(Decimal(6)), UomExpressions.from_path(""), _literal_uom(destination),
        ))

    resource = hasura_model_resource(
        ConvertedUnit, model=Uom, name="uoms", id_column="sqid",
        filterable=["id"], sortable=["id"], aggregatable=["id"],
    )
    schema = addon_schema({"console": {"query": [resource.query], "types": resource.types}}, "console")
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="uoms", selection="id converted", actor=reader,
        make_rows=lambda size: [make_uom(category=category, name=f"Each {i}", ratio=Decimal(1)) for i in range(size)],
    )
    for read in reads:
        assert all(Decimal(row["converted"]) == Decimal("0.5") for row in read.data["uoms"])
    record_property("queries_2_and_12", [read.statements for read in reads])


def test_one_reference_per_category_is_rejected(
    make_category: Callable[..., Any],
    make_uom: Callable[..., Any],
) -> None:
    """A second is_reference unit in the same category violates the constraint."""

    weight = make_category(name="Weight")
    make_uom(
        category=weight,
        name="Kilogram",
        ratio=Decimal(1),
        rounding=Decimal("0.001"),
        is_reference=True,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        make_uom(
            category=weight,
            name="Second reference",
            ratio=Decimal(1),
            rounding=Decimal("0.001"),
            is_reference=True,
        )


def test_multiple_non_reference_units_coexist(make_category: Callable[..., Any], make_uom: Callable[..., Any]) -> None:
    """The partial constraint leaves non-reference units unconstrained."""

    weight = make_category(name="Weight")
    gram = make_uom(
        category=weight,
        name="Gram",
        ratio=Decimal("0.001"),
        rounding=Decimal("0.001"),
    )
    tonne = make_uom(
        category=weight,
        name="Tonne",
        ratio=Decimal(1000),
        rounding=Decimal("0.001"),
    )
    assert gram.pk is not None
    assert tonne.pk is not None


def test_same_reference_flag_across_categories_is_allowed(
    make_category: Callable[..., Any],
    make_uom: Callable[..., Any],
) -> None:
    """The constraint is per category — each category keeps its own reference."""

    weight = make_category(name="Weight")
    volume = make_category(name="Volume")
    kilogram = make_uom(
        category=weight,
        name="Kilogram",
        ratio=Decimal(1),
        rounding=Decimal("0.001"),
        is_reference=True,
    )
    litre = make_uom(
        category=volume,
        name="Litre",
        ratio=Decimal(1),
        rounding=Decimal("0.001"),
        is_reference=True,
    )
    assert kilogram.pk is not None
    assert litre.pk is not None


def test_celsius_to_kelvin_applies_offset(temperatures: SimpleNamespace) -> None:
    """0 °C is 273.15 K: the offset carries the zero-point shift."""

    assert temperatures.celsius.convert(Decimal(0), temperatures.kelvin) == Decimal("273.15")


def test_celsius_to_fahrenheit_round_trip(temperatures: SimpleNamespace) -> None:
    """The affine map recovers the textbook anchor points both ways."""

    assert temperatures.celsius.convert(Decimal(0), temperatures.fahrenheit) == Decimal("32.0")
    assert temperatures.celsius.convert(Decimal(100), temperatures.fahrenheit) == Decimal("212.0")
    assert temperatures.celsius.convert(Decimal(37), temperatures.fahrenheit) == Decimal("98.6")
    assert temperatures.fahrenheit.convert(Decimal("98.6"), temperatures.celsius) == Decimal("37.0")


def test_multiplicative_units_keep_zero_offset_math(units: SimpleNamespace) -> None:
    """Offset defaults to 0, so ordinary units convert exactly as before."""

    assert units.gram.offset == Decimal(0)
    assert units.gram.convert(Decimal(500), units.kilogram) == Decimal("0.5")


def test_reference_with_offset_is_rejected(make_category: Callable[..., Any], make_uom: Callable[..., Any]) -> None:
    """A reference unit must be the identity map: ratio 1, offset 0."""

    temperature = make_category(name="Temperature (constraint)")
    with pytest.raises(IntegrityError), transaction.atomic():
        make_uom(
            category=temperature,
            name="Bad reference",
            ratio=Decimal(1),
            offset=Decimal("273.15"),
            rounding=Decimal("0.01"),
            is_reference=True,
        )


@pytest.mark.django_db
@pytest.mark.parametrize("field,value", [
    ("ratio", "0"), ("ratio", "-1"), ("rounding", "0"), ("rounding", "-0.1"), ("rounding", "0.5"),
])
def test_invalid_conversion_units_fail_validation_and_database_admission(
    field: str, value: str, make_category: Callable[..., Any],
) -> None:
    category = make_category(name="Validity")
    unit = Uom(name="Invalid", category=category, **{field: Decimal(value)})
    with system_context(reason="uom invalid validation"), pytest.raises(ValidationError):
        unit.full_clean()
    with pytest.raises(IntegrityError), transaction.atomic(), system_context(reason="uom invalid admission"):
        unit.save()
