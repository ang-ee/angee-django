from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Self

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from rebac import PermissionDenied, RebacMixin, is_sudo, system_context

from angee.base.fields import FractionalRankField
from angee.base.models.identity import public_id_of
from angee.base.models.locks import RowLockMixin


class _ModelInput:
    """Bind columns before persistence and apply collections and extensions to the saved row."""

    def __init__(self, row: models.Model, values: Mapping[str, Any]) -> None:
        fields: set[str] = set()
        relations: dict[str, tuple[Any, type[models.Model], dict[str, bool]]] = {}
        extensions: dict[str, Any] = {}
        for name, value in values.items():
            try:
                field = row._meta.get_field(name)
            except FieldDoesNotExist:
                extensions[name] = value
                continue

            if field.many_to_many:
                relation = field if field.auto_created else field.remote_field
                accessor = field.get_accessor_name() if field.auto_created else name
                relations[accessor] = value, relation.through, {}
            elif isinstance(field, models.ManyToOneRel) and field.one_to_many and field.field.null:
                # Preserve child save guards when changing a nullable reverse FK.
                relations[field.get_accessor_name()] = value, field.related_model, {"bulk": False}
            elif (
                field.concrete and field.editable and not field.generated
                and (row._state.adding or not field.primary_key)
            ):
                if field.name in fields:
                    raise ValidationError({name: "Supply either the field or its ID, not both."})
                if name == field.attname != field.name:
                    setattr(row, name, value)
                else:
                    field.save_form_data(row, value)
                fields.add(field.name)
            else:
                raise ValidationError({name: "This field cannot be written through input."})

        self.fields = fields
        self.relations = relations
        self.extensions = extensions

    def finish(self, row: models.Model, using: str) -> None:
        for name, (members, target, options) in self.relations.items():
            if router.db_for_write(target, instance=row) != using:
                raise ValidationError({name: "Related writes must use the instance's database."})
            getattr(row, name).set(members, **options)
        if self.extensions:
            if not isinstance(row, InputExtensionsMixin):
                raise ImproperlyConfigured(f"{row._meta.label} does not accept input extensions.")
            row.apply_input_extensions(**self.extensions)


class InputExtensionsMixin(models.Model):
    """Save a row and its addon-owned inputs as a single write."""

    class Meta:
        abstract = True

    def save_input(self, values: Mapping[str, Any], *, using: str | None = None) -> Self:
        """Insert a new instance or patch a loaded one, replacing only supplied collections."""

        using = using or router.db_for_write(type(self), instance=self)
        if self._state.db is not None and self._state.db != using:
            raise ValidationError("Input writes must use the instance's database.")

        bound = _ModelInput(self, values)
        with transaction.atomic(using=using):
            if self._state.adding:
                self.save(using=using, force_insert=True)
            elif bound.fields:
                self.save(using=using, update_fields=bound.fields)
            bound.finish(self, using)
        return self

    def apply_input_extensions(self, **values: Any) -> None:
        """Consume named keyword inputs in each mixin and delegate the remainder once via super()."""

        if values:
            raise ImproperlyConfigured(
                f"{self._meta.label} has no owner for input extension values: {', '.join(sorted(values))}."
            )


class NestedLinesMixin(models.Model):
    """Authorize and serialize owned reverse foreign key writes on their parent."""

    class Meta:
        abstract = True

    @classmethod
    def line_relation(cls, field: str, names: Iterable[str] = ()) -> models.ManyToOneRel:
        """Admit child columns, forward many-to-many sets and cooperative extension inputs."""

        relation = cls._meta.get_field(field)
        if not isinstance(relation, models.ManyToOneRel) or not relation.one_to_many:
            raise ImproperlyConfigured(f"{cls._meta.label}.{field} is not a to-many line relation.")
        model = relation.related_model
        for name in names:
            try:
                column = model._meta.get_field(name)
            except FieldDoesNotExist:
                if issubclass(model, InputExtensionsMixin) and name != "pk":
                    continue
                raise ImproperlyConfigured(f"Unknown line field {model._meta.label}.{name}.") from None
            if isinstance(column, models.ManyToManyField):
                continue
            if (
                not column.concrete
                or column.generated
                or column in model._meta.pk_fields
                or column == relation.field
            ):
                raise ImproperlyConfigured(f"{model._meta.label}.{name} is not a writable line column.")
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
        """Update by public ID and add unnamed lines. Omitted lines survive in append mode."""

        if self._state.adding or self.pk is None:
            raise ValueError("Line writes require a saved parent.")
        desired = [(pid, dict(values)) for pid, values in rows]
        relation = self.line_relation(field, {key for _, values in desired for key in values})
        model = relation.related_model
        using = router.db_for_write(type(self), instance=self)
        if self._state.db != using or router.db_for_write(model, instance=self) != using:
            raise ValidationError("Lines must be written on the parent's database.")
        with transaction.atomic(using=using):
            if isinstance(self, RebacMixin):
                actor, bypass = self.effective_actor()
                if actor is None and not (bypass and (self.is_sudo() or is_sudo())):
                    raise PermissionDenied("Writing lines requires an actor.")
            if not self.has_access(permission):
                raise PermissionDenied(f"Writing lines requires {permission!r} on the parent.")
            with system_context(reason="base.replace_lines"):
                parent = type(self)._default_manager.using(using).select_for_update(of=("self",)).get(pk=self.pk)
                lines = model._base_manager.using(using).filter(**{relation.field.name: parent})
                existing = {
                    public_id_of(row): row
                    for row in lines.select_for_update().order_by("pk")
                }
                ids = [pid for pid, _ in desired if pid is not None]
                kept = set(ids)
                if len(ids) != len(kept) or not kept.issubset(existing):
                    raise ValidationError("Each line ID must belong to this parent and appear only once.")
                removed = [row for pid, row in existing.items() if pid not in kept] if replace else []
                for row in removed:
                    if isinstance(row, RowLockMixin):
                        row.validate_row_delete()
                if removed:
                    try:
                        lines.filter(pk__in=[row.pk for row in removed]).delete()
                    except (models.ProtectedError, models.RestrictedError) as error:
                        raise ValidationError("Other records still use the removed lines.") from error

                try:
                    position = model._meta.get_field(position_field)
                except FieldDoesNotExist:
                    position = None
                if isinstance(position, FractionalRankField):
                    moves = [
                        existing[pid]
                        for pid, values in desired
                        if pid is not None
                        and position.name in values
                        and position.to_python(values[position.name]) != getattr(existing[pid], position.attname)
                    ]
                    position.stage_moves(lines, moves, (values.get(position.name) for _, values in desired))
                    # Let pre_save append after every explicit destination, in input order within each group.
                    desired.sort(key=lambda item: item[1].get(position.name) is None)

                for pid, values in desired:
                    row = existing[pid] if pid is not None else model(**{relation.field.name: parent})
                    previous = row.row_lock() if pid is not None and isinstance(row, RowLockMixin) else None
                    bound = _ModelInput(row, values)
                    row.full_clean()
                    if isinstance(row, RowLockMixin):
                        row.validate_row_lock(previous)
                    if pid is None:
                        columns = {
                            key: value for key, value in values.items()
                            if key not in bound.extensions and key not in bound.relations
                        }
                        columns[relation.field.attname] = getattr(row, relation.field.attname)
                        row = model._default_manager.db_manager(using).create(**columns)
                    else:
                        row.save(using=using)
                    bound.finish(row, using)
