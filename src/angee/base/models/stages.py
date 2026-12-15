"""Reusable ordered pipelines whose vocabulary is stored in Django rows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Self, cast

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.db.models.expressions import Combinable
from django.utils import timezone
from rebac.actors import is_sudo

from angee.base.fields.ordering import FractionalRankField
from angee.base.fields.state import ToneField
from angee.base.querysets import row_lock_queryset


def _foreign_key(model: type[models.Model], setting: str) -> models.ForeignKey:
    name = getattr(model, setting)
    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist as error:
        raise ImproperlyConfigured(f"{model._meta.label}.{setting} must name a foreign key, got {name!r}.") from error
    if not isinstance(field, models.ForeignKey):
        raise ImproperlyConfigured(f"{model._meta.label}.{setting} must name a foreign key, got {name!r}.")
    return field


class StageTone(models.TextChoices):
    """The semantic colors available to a pipeline."""

    NEUTRAL = "neutral", "Neutral"
    BRAND = "brand", "Brand"
    ACCENT = "accent", "Accent"
    INFO = "info", "Info"
    SUCCESS = "success", "Success"
    WARNING = "warning", "Warning"
    DANGER = "danger", "Danger"
    PURPLE = "purple", "Purple"
    PINK = "pink", "Pink"


class Stage(models.Model):
    """One ordered, user-named stage. Concrete models supply the container relation."""

    container_field_name: ClassVar[str] = ""
    default_stage_field_name: ClassVar[str] = "default_stage"

    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    tone = ToneField(choices_enum=StageTone, default=StageTone.NEUTRAL)
    position = FractionalRankField()
    fold = models.BooleanField(default=False)
    rotting_days = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        abstract = True
        ordering = ("position", "name")

    def __str__(self) -> str:
        return self.name

    @classmethod
    def container_field(cls) -> models.ForeignKey:
        """Return the concrete model's declared container field."""
        return _foreign_key(cls, "container_field_name")

    @classmethod
    def for_container(cls, container: models.Model | Combinable) -> models.QuerySet[Self]:
        """Return the container's stages in pipeline order."""
        return cls._base_manager.filter(**{cls.container_field().name: container}).order_by("position", "pk")

    @classmethod
    def for_record(cls, record: StagedModelMixin[Any]) -> models.QuerySet[Self]:
        """Return the stages applicable to a record. Narrow this hook to express restrictions."""
        container = record.stage_container()
        return cls.for_container(container) if container is not None else cls._base_manager.none()

    @classmethod
    def resolve_default(
        cls, container: models.Model, *, stages: models.QuerySet[Self] | None = None,
    ) -> Self | None:
        """Prefer the container's own default among the applicable stages."""
        candidates = cls.for_container(container) if stages is None else stages
        id_name = f"{cls.default_stage_field_name}_id"
        if (default := getattr(container, id_name, None)) is not None:
            if (stage := candidates.filter(pk=default).first()) is not None:
                return stage
        return cls.resolve_default_fallback(candidates)

    @classmethod
    def resolve_default_fallback(cls, stages: models.QuerySet[Self]) -> Self | None:
        """Choose the first applicable stage when there is no configured default."""
        return stages.first()

    @classmethod
    def validate_transition(
        cls, previous: Self | None, following: Self | None, *, manual: bool, admitted: bool, adding: bool,
    ) -> None:
        """An extension hook for rules governing a move between different stages."""

    @classmethod
    def provision(
        cls, container: models.Model, rows: Iterable[Mapping[str, Any]], *, key: str = "name",
    ) -> dict[Any, Self]:
        """Supply missing stages without overwriting their existing values."""
        container_name = cls.container_field().name
        provisioned: dict[Any, Self] = {}
        for row in rows:
            defaults = dict(row)
            value = defaults.pop(key)
            stage, _ = cls._default_manager.get_or_create(
                defaults=defaults, **{container_name: container, key: value},
            )
            provisioned[value] = stage
        return provisioned


class StagedModelMixin[StageT: Stage = Stage](models.Model):
    """Scope, admit and project a move against the recorded row under its lock."""

    stage_field_name: ClassVar[str] = "stage"
    stage_container_field_name: ClassVar[str] = ""
    stage_scope_fields: ClassVar[tuple[str, ...]] = ()
    """Fields the stage's applicability hook reads in addition to its container and stage."""

    stage_entered_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        abstract = True

    @classmethod
    def _stage_field(cls) -> models.ForeignKey:
        return _foreign_key(cls, "stage_field_name")

    @classmethod
    def stage_model(cls) -> type[StageT]:
        """Return the target of this record's declared stage foreign key."""
        field = cls._stage_field()
        target = field.related_model
        if not isinstance(target, type) or not issubclass(target, Stage):
            raise ImproperlyConfigured(f"{cls._meta.label}.{field.name} must relate to a Stage subclass.")
        return cast(type[StageT], target)

    def stage_container(self) -> models.Model | None:
        """Return the container for the current values on this record."""
        return getattr(self, _foreign_key(type(self), "stage_container_field_name").name)

    def resolve_default_stage(self) -> StageT | None:
        """Resolve the container default among this record's applicable stages."""
        container = self.stage_container()
        if container is None:
            return None
        model = self.stage_model()
        return model.resolve_default(container, stages=model.for_record(self))

    def validate_stage_scope(self) -> None:
        """Require a stage to belong to this record and apply to it."""
        field = self._stage_field()
        value = getattr(self, field.attname)
        if value is None:
            return
        model = self.stage_model()
        if model.for_record(self).filter(**{field.target_field.name: value}).exists():
            return
        target = model._base_manager.filter(**{field.target_field.name: value}).first()
        self._validate_container(target)
        raise ValidationError({field.name: f"Stage does not apply to this {self._meta.verbose_name}."})

    def writes_stage(self, update_fields: Iterable[str] | None) -> bool:
        """Whether the specified write includes the stage foreign key."""
        field = self._stage_field()
        return self._state.adding or update_fields is None or bool({field.name, field.attname}.intersection(update_fields))

    def stage_transition(
        self, *, target: StageT | None = None, manual: bool = False, admitted: bool = False, lock: bool = False,
    ) -> tuple[StageT | None, StageT | None]:
        """Resolve and admit a pending move. Call inside an atomic block when locking."""
        field = self._stage_field()
        value = field.target_field.value_from_object(target) if target is not None else getattr(self, field.attname)
        return self._admit(self._read_row(lock=lock), value, manual=manual, admitted=admitted)

    def project_stage(self, previous: StageT | None, following: StageT | None) -> set[str]:
        """Stamp a move and return the fields it changes. Extend cooperatively."""
        if previous == following:
            return set()
        self.stage_entered_at = timezone.now() if following is not None else None
        return {"stage_entered_at"}

    def carry_instance_facts(self, stored: Self) -> None:
        """Copy extra instance data needed by validation to a partial write snapshot."""

    def validate_stored_row(self, persisted: Self | None, stored: Self) -> None:
        """Validate the effective row inside the write transaction. Extend cooperatively."""

    def clean(self) -> None:
        field = self._stage_field()
        persisted = self._read_row(lock=False)
        previous, following = self._admit(persisted, getattr(self, field.attname))
        self.project_stage(previous, following)
        super().clean()
        self._validate_binding(persisted, following)

    def save(self, *args: Any, admitted_stage: StageT | None = None, **kwargs: Any) -> None:
        """Save only a valid pipeline binding and write its projections atomically."""
        field = self._stage_field()
        requested = kwargs.get("update_fields")
        fields = None if requested is None else set(requested)
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        if fields is None and not kwargs.get("force_insert") and not self._state.adding and using == self._state.db:
            fields = self._loaded_write_fields()
        if fields is not None:
            kwargs["update_fields"] = fields
        if fields == set():
            if admitted_stage is not None:
                raise ValidationError({field.name: "Save must write the stage admitted by its owning verb."})
            super().save(*args, **kwargs)
            return

        with transaction.atomic(using=using):
            persisted = self._read_row(lock=True, using=using)
            stored = self._snapshot(persisted, fields)
            target = getattr(stored, field.attname)
            if admitted_stage is not None and (
                admitted_stage.pk is None
                or target != field.target_field.value_from_object(admitted_stage)
                or not self.writes_stage(fields)
            ):
                raise ValidationError({field.name: "Save must write the stage admitted by its owning verb."})
            previous, following = self._admit(persisted, target, admitted=admitted_stage is not None)
            stored._validate_binding(persisted, following)
            self.validate_stored_row(persisted, stored)
            if self.writes_stage(fields):
                projected = self.project_stage(previous, following)
                if fields is not None:
                    fields.update(projected)
            super().save(*args, **kwargs)

    def _loaded_write_fields(self) -> set[str] | None:
        # Fix the implicit partial write before validation can load deferred values.
        deferred = self.get_deferred_fields()
        columns = self._meta.concrete_fields
        if not any(field.attname in deferred and not field.generated for field in columns):
            return None
        return {
            field.attname
            for field in columns
            if field not in self._meta.pk_fields and field.attname not in deferred
        } or None

    def _read_row(self, *, lock: bool, using: str | None = None) -> Self | None:
        if self._state.adding:
            return None
        cls = type(self)
        rows = row_lock_queryset(cls) if lock else cls._base_manager.all()
        return rows.using(using).filter(pk=self.pk).order_by().first()

    def _snapshot(self, persisted: Self | None, fields: set[str] | None) -> Self:
        if persisted is None or fields is None:
            return self
        columns = self._meta.concrete_fields
        values = [
            getattr(self if field.name in fields or field.attname in fields else persisted, field.attname)
            for field in columns
        ]
        stored = type(self).from_db(persisted._state.db, [field.attname for field in columns], values)
        for field, value in zip(columns, values, strict=True):
            if (
                isinstance(field, models.ForeignKey) and field.is_cached(self)
                and self.__dict__.get(field.attname, models.DEFERRED) == value
            ):
                field.set_cached_value(stored, field.get_cached_value(self))
        self.carry_instance_facts(stored)
        return stored

    def _validate_container(self, stage: StageT | None) -> None:
        stage_field = self._stage_field()
        if getattr(self, stage_field.attname) is None:
            return
        container = _foreign_key(type(self), "stage_container_field_name")
        value = getattr(self, container.attname)
        record = self._meta.verbose_name
        label = container.verbose_name
        if value is None:
            raise ValidationError({container.name: f"A staged {record} requires its {label}."})
        if stage is None or getattr(stage, type(stage).container_field().attname) != value:
            raise ValidationError({stage_field.name: f"Stage must belong to the {record}'s {label}."})

    def _validate_binding(self, persisted: Self | None, stage: StageT | None) -> None:
        self._validate_container(stage)
        names = (self.stage_field_name, self.stage_container_field_name, *self.stage_scope_fields)
        columns = []
        for name in names:
            field = self._meta.get_field(name)
            if not isinstance(field, models.Field) or not field.concrete:
                raise ImproperlyConfigured(f"{self._meta.label}.stage_scope_fields must name concrete fields.")
            columns.append(field.attname)
        if persisted is None or any(getattr(self, name) != getattr(persisted, name) for name in columns):
            self.validate_stage_scope()

    def _admit(
        self, persisted: Self | None, target: Any, *, manual: bool = False, admitted: bool = False,
    ) -> tuple[StageT | None, StageT | None]:
        field = self._stage_field()
        source = getattr(persisted, field.attname) if persisted is not None else None
        model = self.stage_model()
        keys = {value for value in (source, target) if value is not None}
        stages = model._base_manager.in_bulk(keys, field_name=field.target_field.name) if keys else {}
        previous, following = stages.get(source), stages.get(target)
        if source != target and (manual or not is_sudo()):
            model.validate_transition(previous, following, manual=manual, admitted=admitted, adding=self._state.adding)
        return previous, following
