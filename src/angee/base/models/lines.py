"""Edit a declared collection of child records under one parent lock."""

from collections.abc import Iterable, Mapping
from typing import Any

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from rebac import RebacQuerySet, system_context

from angee.base.fields.ordering import FractionalRankField
from angee.base.models.base import AngeeModel
from angee.base.models.identity import public_id_of
from angee.base.models.inputs import InputExtensionsMixin
from angee.base.models.locks import RowLockMixin
from angee.base.querysets import row_lock_paths
from angee.base.writes import copy_bound_row


class OwnedLinesMixin(AngeeModel):
    """A parent may edit only the reverse foreign keys named by owned_relations."""

    class Meta(AngeeModel.Meta):
        abstract = True

    @classmethod
    def line_relation(cls, field: str, names: Iterable[str] = ()) -> models.ManyToOneRel:
        relation = cls._meta.get_field(field)
        if field not in cls.owned_relations or not isinstance(relation, models.ManyToOneRel) or relation.one_to_one:
            raise ImproperlyConfigured(f"{cls._meta.label}.{field} must be an owned reverse foreign key.")
        model, link = relation.related_model, relation.field
        for name in dict.fromkeys(names):
            if name in {"pk", link.name, link.attname}:
                raise ValidationError({name: "The parent assigns line identity and ownership."})
            try:
                column = model._meta.get_field(name)
            except FieldDoesNotExist:
                if issubclass(model, InputExtensionsMixin):
                    continue
                raise ValidationError({name: "Unknown input."}) from None
            if (
                not isinstance(column, models.Field)
                or column in model._meta.pk_fields or column.primary_key or column.generated
                or not (column.concrete or isinstance(column, models.ManyToManyField))
            ):
                raise ValidationError({name: "This line field cannot be edited."})
        return relation

    def replace_lines(
        self,
        field: str,
        rows: Iterable[tuple[str | None, Mapping[str, Any]]],
        *,
        position_field: str = "position",
        replace: bool = True,
        permission: str = "write",
    ) -> None:
        """A public ID edits an existing child. A missing ID inserts a new child."""
        actor = self.require_access(permission)
        using = router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            parent = self.lock_subject()
            if not self.effective_actor(strict=True)[1]:
                parent.require_access(permission, actor)
            edits = [(key, dict(values)) for key, values in rows]
            relation = self.line_relation(field, (name for _, values in edits for name in values))
            model, link = relation.related_model, relation.field
            (parent_id,) = link.get_foreign_related_value(parent)
            with system_context(reason="base.replace_lines"):
                children = model._base_manager.using(using).filter(**{link.attname: parent_id})
                locked = children.select_for_update(of=row_lock_paths(model)).order_by("pk")
                current = {public_id_of(row): row for row in locked}
                supplied = [key for key, _ in edits if key is not None]
                selected = set(supplied)
                if len(supplied) != len(selected) or selected - current.keys():
                    raise ValidationError("Each supplied ID must name a different line of this record.")
                if replace:
                    removed = [row for key, row in current.items() if key not in selected]
                    for row in removed:
                        if isinstance(row, RowLockMixin):
                            row.validate_row_delete()
                    if removed:
                        children.filter(pk__in=[row.pk for row in removed]).delete()
                if any(position_field in values for _, values in edits):
                    position = model._meta.get_field(position_field)
                    if isinstance(position, FractionalRankField):
                        _stage_positions(children, position, current, edits)
                for key, values in edits:
                    line = current[key] if key is not None else model(**{link.attname: parent_id})
                    _save_line(line, values, using)
        if hasattr(self, "_prefetched_objects_cache"):
            self._prefetched_objects_cache.pop(field, None)


def _stage_positions(
    children: models.QuerySet, position: FractionalRankField,
    current: dict[str, models.Model], edits: list[tuple[str | None, dict[str, Any]]],
) -> None:
    """Free positions for swaps while retaining the original values for validation."""
    moves = [
        copy_bound_row(current[key]) for key, values in edits
        if key is not None and position.name in values
        and position.to_python(values[position.name]) != position.value_from_object(current[key])
    ]
    if moves:
        ranks = position.get_temporary_ranks(moves, (values.get(position.name) for _, values in edits))
        for row, rank in zip(moves, ranks, strict=True):
            setattr(row, position.attname, rank)
        children.bulk_update(moves, [position.name])


def _save_line(line: models.Model, values: dict[str, Any], using: str) -> None:
    previous = line.row_lock() if isinstance(line, RowLockMixin) and not line._state.adding else None
    extensions = line.pop_input_extensions(values) if isinstance(line, InputExtensionsMixin) else {}
    related = []
    for name, value in values.items():
        field = line._meta.get_field(name)
        if isinstance(field, models.ManyToManyField):
            if value is not None:
                related.append((field, value))
        elif name == field.attname:
            setattr(line, name, value)
        else:
            field.save_form_data(line, value)
    if isinstance(line, RowLockMixin):
        line.validate_row_lock(previous)
    line.full_clean()
    if line._state.adding and isinstance(rows := type(line)._default_manager.using(using), RebacQuerySet):
        line = rows.insert(line)
    else:
        line.save(using=using, force_insert=line._state.adding)
    for field, value in related:
        field.save_form_data(line, value)
    if extensions and isinstance(line, InputExtensionsMixin):
        line.apply_input_extensions(**extensions)
