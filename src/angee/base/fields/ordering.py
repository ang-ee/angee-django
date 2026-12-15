"""Finite sortable positions within a model-declared unique group."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from math import isfinite
from typing import Any

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.utils.hashable import make_hashable


class FractionalRankExhausted(ValidationError, ValueError):
    """There is no representable position in the requested gap."""


class FractionalRankField(models.FloatField):
    """An omitted rank appends to the group identified by its UniqueConstraint.

    Writers serialize on the group owner. The unique constraint arbitrates
    concurrent inserts when an owner cannot provide that lock.
    """

    STEP = 1024.0
    angee_widget = "float"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("db_index", True)
        kwargs.setdefault("default", None)
        super().__init__(*args, **kwargs)

    def validate(self, value: Any, model_instance: models.Model) -> None:
        if value is not None:
            super().validate(value, model_instance)

    def to_python(self, value: Any) -> float | None:
        rank = super().to_python(value)
        if rank is not None and not isfinite(rank):
            raise ValidationError("Ranks must be finite.", code="non_finite_rank")
        return rank

    def get_prep_value(self, value: Any) -> float | None:
        return self.to_python(value)

    @classmethod
    def get_rank_between(cls, previous: float | None, following: float | None) -> float:
        if any(not isfinite(n) for n in (previous, following) if n is not None):
            raise ValueError("Ordering endpoints must be finite.")
        if following is None:
            rank = (previous or 0.0) + cls.STEP
        elif previous is None:
            rank = following - cls.STEP
        elif previous >= following:
            raise ValueError("Ordering endpoints must increase.")
        else:
            rank = previous / 2 + following / 2
        if not isfinite(rank) or rank in (previous, following):
            raise FractionalRankExhausted("Rebalance this group before inserting another position.")
        return rank

    @classmethod
    def get_append_rank(cls, previous: float | None) -> float:
        return cls.get_rank_between(previous, None)

    def _unique_context_fields(self, model: type[models.Model]) -> tuple[models.Field, ...]:
        groups = [
            constraint.fields for constraint in model._meta.constraints
            if isinstance(constraint, models.UniqueConstraint) and self.name in constraint.fields
        ]
        if len(groups) != 1:
            raise ImproperlyConfigured(f"{model._meta.label}.{self.name} needs one unique ordering group.")
        return tuple(model._meta.get_field(name) for name in groups[0] if name != self.name)

    def pre_save(self, model_instance: models.Model, add: bool) -> float:
        if self.value_from_object(model_instance) is None:
            self.allocate_missing_ranks([model_instance])
        return self.value_from_object(model_instance)

    def allocate_missing_ranks(self, instances: Sequence[models.Model]) -> None:
        """Allocate one suffix per group, including groups with an unsaved parent."""
        fields = self._unique_context_fields(self.model)
        groups: dict[tuple[Any, ...], list[models.Model]] = defaultdict(list)
        for row in instances:
            group = []
            for field in fields:
                value = field.value_from_object(row)
                if value is None and isinstance(field, models.ForeignKey):
                    pending = field.get_cached_value(row, default=None)
                    if pending is not None:
                        value = ("unsaved", id(pending))
                group.append(make_hashable(value))
            groups[tuple(group)].append(row)

        for group, members in groups.items():
            pending = [row for row in members if self.value_from_object(row) is None]
            if not pending:
                continue
            context = {field.attname: field.value_from_object(members[0]) for field in fields}
            maximum = None
            if tuple(make_hashable(value) for value in context.values()) == group:
                rows = self.model._base_manager.filter(**context)
                maximum = rows.aggregate(last=models.Max(self.name))["last"]
            for row in members:
                rank = self.to_python(self.value_from_object(row))
                if rank is not None and (maximum is None or rank > maximum):
                    maximum = rank
            for row in pending:
                maximum = self.get_append_rank(maximum)
                setattr(row, self.attname, maximum)

    def get_temporary_ranks(
        self, instances: Sequence[models.Model], requested: Iterable[Any],
    ) -> tuple[float, ...]:
        """Reserve distinct staging values outside every old and requested position."""
        if not instances:
            return ()
        fields = self._unique_context_fields(self.model)
        groups = {
            tuple((field.attname, make_hashable(field.value_from_object(row))) for field in fields)
            for row in instances
        }
        predicate = models.Q()
        for group in groups:
            predicate |= models.Q(**dict(group))
        rows = self.model._base_manager.filter(predicate)
        occupied = set(rows.values_list(self.attname, flat=True))
        occupied.update(self.to_python(rank) for rank in requested)
        return self._vacancies(occupied, len(instances))

    @staticmethod
    def _vacancies(occupied: set[Any], count: int) -> tuple[float, ...]:
        vacancies = []
        rank = 0.0
        while len(vacancies) < count:
            if rank not in occupied:
                vacancies.append(rank)
            rank -= 1.0
        return tuple(vacancies)

    def rebalance(self, rows: models.QuerySet[Any]) -> int:
        """Rewrite a complete group in stable order, keeping uniqueness at each step."""
        rows = rows.select_for_update(of=("self",)).order_by(self.name, "pk")
        with transaction.atomic(using=rows.db):
            members = list(rows)
            final = [self.STEP * index for index in range(1, len(members) + 1)]
            temporary = self._vacancies({self.value_from_object(row) for row in members} | set(final), len(members))
            for ranks in (temporary, final):
                for row, rank in zip(members, ranks, strict=True):
                    setattr(row, self.attname, rank)
                rows.bulk_update(members, [self.name])
        return len(members)
