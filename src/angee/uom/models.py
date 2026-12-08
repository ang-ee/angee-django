"""Units of measure: a category tree of convertible units.

A :class:`UomCategory` groups the units that measure one physical quantity
(weight, volume, time, temperature, …); a :class:`Uom` is one unit within a
category. Each unit records its size as an affine map onto the category's
*reference* unit: ``value_in_reference = qty * ratio + offset``. ``ratio`` is
the number of reference units contained in one of this unit (``12`` for a
dozen when the reference is a single unit, ``0.001`` for a gram when the
reference is a kilogram); ``offset`` is zero for ordinary multiplicative
units and carries the zero-point shift for interval scales (``273.15`` for
Celsius against a Kelvin reference). Exactly one unit per category is the
reference (``is_reference`` with ``ratio == 1`` and ``offset == 0``),
enforced by a partial unique constraint plus a check constraint.

Conversion is reference-neutral:
``(qty * self.ratio + self.offset - to_uom.offset) / to_uom.ratio``
re-expresses ``qty`` of this unit in the other unit of the same category (the
plain ratio quotient when both offsets are zero). The result is quantized to
the destination unit's ``rounding`` step with ``ROUND_HALF_UP`` — half rounds
away from zero. That mode is **this addon's stated policy** for quantity
rounding, deliberately fixed here rather than caller-supplied (unlike the
money/tax owners, whose amount rounding takes an explicit mode from company
policy). ``rounding`` is a decimal step and, because unit steps are powers of ten,
is read as a signed decimal-place position by :meth:`decimal.Decimal.quantize`.
"""

from __future__ import annotations

import decimal
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Abs, Cast, Coalesce, Floor, Log, Power, Round, Sign
from django.db.models.lookups import Exact

from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeDataModel
from angee.base.models.trash import ArchiveMixin, ArchiveQuerySet
from angee.base.querysets import AngeeQuerySet
from angee.resources.mixins import ResourceLoadMixin

_ROUNDING_STEPS = tuple(Decimal(10) ** exponent for exponent in range(-6, 6))


@dataclass(frozen=True, slots=True)
class UomExpressions:
    """ORM expressions describing one unit in an annotated query."""

    category_id: Any
    ratio: Any
    offset: Any
    rounding: Any

    @classmethod
    def from_path(cls, path: str, *, fallback: str | None = None) -> UomExpressions:
        """Build unit expressions from a relation path, optionally falling back to another unit."""

        def field(name: str) -> models.expressions.BaseExpression | models.F:
            primary = models.F(f"{path}__{name}" if path else name)
            if fallback is None:
                return primary
            alternate = models.F(f"{fallback}__{name}" if fallback else name)
            return Coalesce(primary, alternate)

        return cls(
            category_id=field("category_id"),
            ratio=field("ratio"),
            offset=field("offset"),
            rounding=field("rounding"),
        )


class UomCategory(ResourceLoadMixin, AngeeDataModel, concrete=True):
    """A family of units that measure the same quantity (weight, volume, time)."""

    catalogue = True
    catalogue_tier = "master"
    sqid_prefix = "uoc_"

    name = models.CharField(max_length=128)

    class Meta:
        """Django model options for a unit-of-measure category."""

        abstract = True
        ordering = ("name",)
        verbose_name = "unit of measure category"
        verbose_name_plural = "unit of measure categories"
        rebac_resource_type = "uom/category"
        rebac_display_fields = ('id',)

    def __str__(self) -> str:
        """Return the category name for Django displays."""

        return self.name


class UomQuerySet(
    ArchiveQuerySet[Any],
    AngeeQuerySet[Any],
):
    """Archive read scopes layered over the REBAC-scoped unit queryset."""


UomManager = AngeeManager.from_queryset(UomQuerySet)


class Uom(ResourceLoadMixin, ArchiveMixin, AngeeDataModel, concrete=True):
    """One unit within a category, mapped affinely onto the reference unit.

    ``value_in_reference = qty * ratio + offset``: ``ratio`` is the number of
    reference units in one of this unit, ``offset`` the zero-point shift for
    interval scales (temperature) and ``0`` everywhere else. The reference
    unit itself carries ``ratio == 1``, ``offset == 0`` and
    ``is_reference == True``; at most one reference exists per category (the
    partial unique constraint below) and its identity map is check-enforced.
    ``ratio`` must be positive. ``rounding`` is a positive power-of-ten decimal
    step conversions *into* this unit are quantized to; other increments are refused.
    """

    catalogue = True
    catalogue_tier = "master"
    sqid_prefix = "uom_"

    name = models.CharField(max_length=128)
    category = models.ForeignKey(
        "uom.UomCategory",
        on_delete=models.PROTECT,
        related_name="units",
    )
    ratio = models.DecimalField(
        max_digits=20, decimal_places=10, default=Decimal(1),
        validators=(MinValueValidator(Decimal("0.0000000001")),),
    )
    offset = models.DecimalField(max_digits=20, decimal_places=10, default=Decimal(0))
    rounding = models.DecimalField(max_digits=12, decimal_places=6, default=Decimal("0.01"))
    is_reference = models.BooleanField(default=False)

    objects = UomManager()

    class Meta:
        """Django model options for a unit of measure."""

        abstract = True
        ordering = ("category", "name")
        verbose_name = "unit of measure"
        verbose_name_plural = "units of measure"
        rebac_resource_type = "uom/uom"
        rebac_display_fields = ('id',)
        constraints = (
            models.CheckConstraint(condition=models.Q(ratio__gt=0), name="%(app_label)s_uom_ratio_positive"),
            models.CheckConstraint(
                condition=models.Q(rounding__in=_ROUNDING_STEPS),
                name="%(app_label)s_uom_rounding_power_of_ten",
            ),
            models.UniqueConstraint(
                fields=("category",),
                condition=models.Q(is_reference=True),
                name="%(app_label)s_uom_one_reference_per_category",
            ),
            models.CheckConstraint(
                condition=(models.Q(is_reference=False) | (models.Q(ratio=Decimal(1)) & models.Q(offset=Decimal(0)))),
                name="%(app_label)s_uom_reference_is_identity",
            ),
        )

    def clean(self) -> None:
        """Admit only the decimal steps represented by the scalar and SQL contracts."""

        super().clean()
        if self.rounding not in _ROUNDING_STEPS:
            raise ValidationError({"rounding": "Choose a positive power-of-ten rounding step."})

    def __str__(self) -> str:
        """Return the unit name for Django displays."""

        return self.name

    @property
    def rounding_places(self) -> int:
        """Return the signed decimal-place position of this unit's ``rounding`` step.

        ``rounding`` is a decimal step (``0.001`` rounds to a milligram, ``1`` to a
        whole unit, and ``10`` rounds to tens). Decimal exponents accept signed
        places, so the step is the inverse of its normalized
        exponent — exact because unit steps are powers of ten. A non-power-of-ten
        step such as ``0.5`` is not representable this way; see the module docstring.
        """

        exponent = self.rounding.normalize().as_tuple().exponent
        return -exponent if isinstance(exponent, int) else 0

    def quantize(self, qty: Decimal) -> Decimal:
        """Return ``qty`` quantized to this unit's ``rounding`` step (``ROUND_HALF_UP``).

        The one place a quantity meets this unit's precision: :meth:`convert`
        quantizes its result through it, and a consumer comparing a remaining
        quantity against zero quantizes here first so sub-step dust (a converted
        counter that landed a hair off the entered quantity) never reads as a real
        remainder.
        """

        return qty.quantize(Decimal(1).scaleb(-self.rounding_places), rounding=decimal.ROUND_HALF_UP)

    @staticmethod
    def quantize_expression(
        qty: models.expressions.BaseExpression | models.F,
        unit: UomExpressions,
        *,
        output_field: models.Field | None = None,
    ) -> models.Expression:
        """Quantize an ORM quantity expression to ``unit`` with the scalar policy.

        Unit rounding steps are powers of ten, so their inverse base-ten
        logarithm gives a scale for the explicit half-away-from-zero formula.
        Spelling the policy as ``sign(qty) * floor(abs(qty) * scale + .5) /
        scale`` supports negative decimal positions (steps such as ``10``),
        which SQLite's two-argument ``ROUND`` does not. SQLite's binary-float
        arithmetic can still put an exact decimal half just below the boundary.
        """

        result_field = output_field or models.DecimalField(max_digits=26, decimal_places=10)
        places = Cast(
            Round(-Log(models.Value(Decimal(10)), unit.rounding)),
            models.IntegerField(),
        )
        scale = Power(models.Value(Decimal(10)), places)
        rounded = models.ExpressionWrapper(
            Sign(qty) * Floor(Abs(qty) * scale + models.Value(Decimal("0.5"))) / scale,
            output_field=result_field,
        )
        # ExpressionWrapper declares the Python type but does not emit a SQL
        # cast. PostgreSQL can otherwise select a floating POWER overload and
        # return binary residue (for example 0.920000...39968) from an exactly
        # quantized value. Materialize the declared decimal scale at the owner.
        return Cast(rounded, output_field=result_field)

    @staticmethod
    def convert_expression(
        qty: models.expressions.BaseExpression | models.F,
        source: UomExpressions,
        destination: UomExpressions,
        *,
        output_field: models.Field | None = None,
    ) -> models.Expression:
        """Convert an ORM quantity through the shared affine and rounding owner.

        Scalar conversion raises for unlike categories. A set expression cannot
        portably raise per row, so an incompatible row projects ``NULL``; an
        aggregate then rejects it exactly as an explicit compatibility filter
        would. Callers no longer reproduce either the affine formula or category
        comparison locally.
        """

        result_field = output_field or models.DecimalField(max_digits=26, decimal_places=10)
        # SQLite keeps a bound float as REAL through a NUMERIC cast, promoting
        # integral storage to real division. PostgreSQL casts this exact 1.0 to
        # NUMERIC before multiplication, preserving decimal quantity precision.
        numerator = (qty * source.ratio + source.offset - destination.offset) * Cast(
            models.Value(1.0), output_field=models.DecimalField(max_digits=2, decimal_places=1),
        )
        converted = models.ExpressionWrapper(
            numerator / destination.ratio,
            output_field=result_field,
        )
        rounded = Uom.quantize_expression(converted, destination, output_field=result_field)
        return models.Case(
            models.When(Exact(source.category_id, destination.category_id), then=rounded),
            default=models.Value(None, output_field=result_field),
            output_field=result_field,
        )

    def convert(self, qty: Decimal, to_uom: Uom) -> Decimal:
        """Return ``qty`` of this unit expressed in ``to_uom`` (same category only).

        Both units map affinely onto their category's reference
        (``value_in_reference = qty * ratio + offset``), so the conversion goes
        through the reference and back:
        ``(qty * self.ratio + self.offset - to_uom.offset) / to_uom.ratio`` —
        the plain ratio quotient when both offsets are zero. The result is
        quantized to ``to_uom``'s ``rounding`` step via :meth:`quantize` (half
        away from zero) — quantity rounding is this addon's fixed policy, not a
        caller-supplied mode. Raises :class:`ValueError` across categories.
        """

        if self.category_id != to_uom.category_id:
            raise ValueError(f"cannot convert {self.name!r} to {to_uom.name!r}: units belong to different categories")
        return to_uom.quantize((qty * self.ratio + self.offset - to_uom.offset) / to_uom.ratio)


