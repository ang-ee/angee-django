from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Self, cast

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.db.models.expressions import Combinable
from django.utils import timezone
from rebac import is_sudo

from angee.base.fields import FractionalRankField, ToneField


class StageTone(models.TextChoices):
    """Semantic stage colors shared with the frontend tone vocabulary."""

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
    """Abstract base for one user-named stage in a container-scoped pipeline."""

    container_field_name: ClassVar[str] = ""
    default_stage_field_name: ClassVar[str] = "default_stage"

    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    tone = ToneField(choices_enum=StageTone, default=StageTone.NEUTRAL)
    position = FractionalRankField(db_default=FractionalRankField.STEP)
    fold = models.BooleanField(default=False)
    rotting_days = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        """Django model options for the abstract ordered-stage primitive."""

        abstract = True
        ordering = ("position", "name")

    def __str__(self) -> str:
        """Return the user-owned stage name."""

        return self.name

    @classmethod
    def container_field(cls) -> models.ForeignKey:
        """Return the declared container relation, failing fast if misconfigured."""

        if not cls.container_field_name:
            raise ImproperlyConfigured(f"{cls._meta.label} must declare container_field_name.")
        try:
            field = cls._meta.get_field(cls.container_field_name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(
                f"{cls._meta.label}.container_field_name names unknown field {cls.container_field_name!r}."
            ) from error
        if not isinstance(field, models.ForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.container_field_name} must be a foreign key.")
        return field

    @classmethod
    def for_container(cls, container: models.Model | Combinable) -> models.QuerySet[Self]:
        """Return every stage configured for ``container`` in pipeline order."""

        cls.container_field()
        using = container._state.db if isinstance(container, models.Model) else None
        return cls._base_manager.using(using).filter(**{cls.container_field_name: container}).order_by("position", "pk")

    @classmethod
    def for_record(cls, record: StagedModelMixin[Any]) -> models.QuerySet[Self]:
        """Return the stages ``record`` may hold, in pipeline order."""

        container = record.stage_container()
        if container is None:
            return cls._base_manager.none()
        return cls.for_container(container)

    @classmethod
    def resolve_default(
        cls, container: models.Model, *, stages: models.QuerySet[Self] | None = None
    ) -> Self | None:
        """Return the container's configured default stage, or resolve its fallback."""

        default_id = getattr(container, f"{cls.default_stage_field_name}_id", None)
        if stages is None:
            stages = cls.for_container(container)
        if default_id is not None:
            configured = stages.filter(pk=default_id).first()
            if configured is not None:
                return configured
        return cls.resolve_default_fallback(stages)

    @classmethod
    def resolve_default_fallback(cls, stages: models.QuerySet[Self]) -> Self | None:
        """Select the first ordered stage when no valid configured default exists."""

        return stages.first()

    @classmethod
    def validate_transition(
        cls,
        previous: Self | None,
        following: Self | None,
        *,
        manual: bool,
        admitted: bool,
        adding: bool,
    ) -> None:
        """Refuse a stage move the pipeline's rules do not admit; the default admits every move."""

        return None

    @classmethod
    def provision(
        cls, container: models.Model, rows: Iterable[Mapping[str, Any]], *, key: str = "name"
    ) -> dict[Any, Self]:
        """Create the container's missing stages once; return every row by its ``key`` value."""

        cls.container_field()
        provisioned: dict[Any, Self] = {}
        for row in rows:
            values = dict(row)
            lookup = values.pop(key)
            stage, _created = cls._default_manager.db_manager(container._state.db).get_or_create(
                **{cls.container_field_name: container, key: lookup}, defaults=values,
            )
            provisioned[lookup] = stage
        return provisioned


class StagedModelMixin[StageT: Stage = Stage](models.Model):
    """Own a record's stage: scope, admission, projection and the entered-at stamp."""

    stage_field_name: ClassVar[str] = "stage"
    stage_container_field_name: ClassVar[str] = ""
    stage_scope_fields: ClassVar[tuple[str, ...]] = ()
    """Record fields the stage model's :meth:`Stage.for_record` reads (e.g. ``("job",)``).

    Every save and :meth:`clean` requires the stage to belong to the record's
    container.  Applicability is judged only when the write changes the record's
    binding: on create, or when the stage, the container or one of these fields
    differs from the committed row.  A record resting in a stage that was later
    narrowed away from it therefore stays editable; moving it, or changing an
    input listed here, is judged again.  An override that reads a record field it
    does not list here lets a change of that field leave the record in a stage
    that does not apply.
    """

    stage_entered_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        """Django model options for the abstract staged-record mixin."""

        abstract = True

    @classmethod
    def stage_model(cls) -> type[StageT]:
        """Return the concrete stage model declared by this record."""

        try:
            field = cls._meta.get_field(cls.stage_field_name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(
                f"{cls._meta.label}.stage_field_name names unknown field {cls.stage_field_name!r}."
            ) from error
        related_model = field.related_model
        if not isinstance(related_model, type) or not issubclass(related_model, Stage):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.stage_field_name} must relate to a Stage subclass.")
        return cast(type[StageT], related_model)

    def stage_container(self) -> models.Model | None:
        """Return the native (possibly cached) container, including unsaved field edits."""

        return getattr(self, self._stage_container_field().name)

    def _bind_stage_relations(self, using: str) -> None:
        """Resolve container and scope relations on the write database before invoking record hooks."""
        for name in (self._stage_container_field().name, self.stage_field_name, *self.stage_scope_fields):
            field = self._meta.get_field(name)
            if not isinstance(field, models.ForeignKey):
                continue
            cached = field.get_cached_value(self, default=None)
            if cached is not None:
                if cached._state.db == using or cached._state.adding:
                    continue
                field.delete_cached_value(self)
            if field.name == self.stage_field_name or getattr(self, field.attname) is None:
                continue
            rows = field.related_model._base_manager.using(using)
            field.set_cached_value(self, rows.get(field.get_reverse_related_filter(self)))

    def resolve_default_stage(self) -> StageT | None:
        """Resolve this record's container-owned default among its applicable stages."""

        container = self.stage_container()
        if container is None:
            return None
        stage_model = self.stage_model()
        stages = stage_model.for_record(self).using(container._state.db)
        return stage_model.resolve_default(container, stages=stages)

    def _apply_stage_default(self) -> None:
        if (
            self._state.adding
            and getattr(self, f"{self.stage_field_name}_id") is None
            and getattr(self, self.stage_field_name, None) is None
        ):
            default = self.resolve_default_stage()
            if default is not None:
                field = self._meta.get_field(self.stage_field_name)
                setattr(self, field.attname, default.pk)
                field.set_cached_value(self, default)

    def validate_stage_scope(self, *, using: str | None = None) -> None:
        """Reject a stage outside this record's container or inapplicable to the record."""

        stage_id = getattr(self, f"{self.stage_field_name}_id", None)
        if stage_id is None:
            return
        stage_model = self.stage_model()
        stages = stage_model.for_record(self)
        if using:
            stages = stages.using(using)
        if stages.filter(pk=stage_id).exists():
            return
        rows = stage_model._base_manager.using(using or self._state.db)
        self._validate_stage_container(rows.filter(pk=stage_id).first())
        raise ValidationError({self.stage_field_name: f"Stage does not apply to this {self._meta.verbose_name}."})

    def writes_stage(self, update_fields: Iterable[str] | None) -> bool:
        """Whether a save with ``update_fields`` writes the stage; a create or a full save always does."""

        if self._state.adding or update_fields is None:
            return True
        return bool({self.stage_field_name, f"{self.stage_field_name}_id"} & set(update_fields))

    def stage_transition(
        self,
        *,
        target: StageT | None = None,
        manual: bool = False,
        admitted: bool = False,
        lock: bool = False,
    ) -> tuple[StageT | None, StageT | None]:
        """Read the persisted previous stage and the move's target, then have the stage owner admit it."""

        target_id = target.pk if target is not None else getattr(self, f"{self.stage_field_name}_id")
        return self._admit_stage_move(self._persisted_row(lock=lock), target_id, manual=manual, admitted=admitted)

    def project_stage(self, previous: StageT | None, following: StageT | None) -> set[str]:
        """Write the companion facts a stage move implies and return the fields written."""

        previous_id = previous.pk if previous is not None else None
        following_id = following.pk if following is not None else None
        if previous_id == following_id:
            return set()
        self.stage_entered_at = timezone.now() if following is not None else None
        return {"stage_entered_at"}

    def carry_instance_facts(self, stored: Self) -> None:
        """Copy onto a partial save's stored-row snapshot the facts this instance holds outside its columns."""

    def validate_stored_row(self, persisted: Self | None, stored: Self) -> None:
        """Validate the row this save stores, under the save's row lock; the default adds nothing."""

    def clean(self) -> None:
        """Check scope before projecting the pending move for model cleaning."""

        self._apply_stage_default()
        persisted = self._persisted_row(lock=False)
        previous, following = self._admit_stage_move(
            persisted, getattr(self, f"{self.stage_field_name}_id"), manual=False, admitted=False
        )
        self._validate_stage_container(following)
        if self._rebinds_stage(persisted):
            self.validate_stage_scope()
        self.project_stage(previous, following)
        super().clean()

    def save(self, *args: Any, admitted_stage: StageT | None = None, **kwargs: Any) -> None:
        """Persist the record with its stage move admitted, scoped and projected in one transaction."""

        stage_attname = f"{self.stage_field_name}_id"
        update_fields = set(kwargs["update_fields"]) if kwargs.get("update_fields") is not None else None
        stage_written = self.writes_stage(update_fields)
        if admitted_stage is not None and (
            not stage_written or admitted_stage.pk is None or getattr(self, stage_attname) != admitted_stage.pk
        ):
            raise ValidationError({self.stage_field_name: "Save must write the stage admitted by its owning verb."})
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        kwargs["using"] = using
        with transaction.atomic(using=using):
            if self._state.adding:
                self._bind_stage_relations(using)
                self._apply_stage_default()
            persisted = self._persisted_row(lock=True, using=using)
            stored = self._stored_row(persisted, update_fields)
            previous, following = self._admit_stage_move(
                persisted,
                getattr(stored, stage_attname),
                manual=False,
                admitted=admitted_stage is not None,
                using=using,
            )
            stored._validate_stage_container(following)
            if stored._rebinds_stage(persisted):
                if not self._state.adding:
                    stored._bind_stage_relations(using)
                stored.validate_stage_scope(using=using)
            self.validate_stored_row(persisted, stored)
            projected = self.project_stage(previous, following) if stage_written else set()
            if update_fields is not None:
                update_fields.update(projected)
                kwargs["update_fields"] = update_fields
            super().save(*args, **kwargs)

    def _stage_container_field(self) -> models.ForeignKey:
        """Return the declared container relation, failing fast if misconfigured."""

        if not self.stage_container_field_name:
            raise ImproperlyConfigured(f"{self._meta.label} must declare stage_container_field_name.")
        try:
            field = self._meta.get_field(self.stage_container_field_name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(
                f"{self._meta.label}.stage_container_field_name names unknown field "
                f"{self.stage_container_field_name!r}."
            ) from error
        return cast(models.ForeignKey, field)

    def _persisted_row(self, *, lock: bool, using: str | None = None) -> Self | None:
        """Return the committed row, under the row lock when ``lock`` is set; ``None`` before the first save."""

        if self._state.adding:
            return None
        model = type(self)
        rows = model._base_manager.db_manager(using or self._state.db).filter(pk=self.pk)
        if lock:
            rows = rows.select_related(None).select_for_update()
        return rows.order_by().first()

    def _stored_row(self, persisted: Self | None, update_fields: set[str] | None) -> Self:
        """Return the row a save writes: ``self``, or for a partial save a snapshot over ``persisted``."""

        if persisted is None or update_fields is None:
            return self
        fields = self._meta.concrete_fields
        written = {field.attname for field in fields if {field.name, field.attname} & update_fields}
        stored = type(self).from_db(
            persisted._state.db,
            [field.attname for field in fields],
            [getattr(self if field.attname in written else persisted, field.attname) for field in fields],
        )
        for field in fields:
            if (
                isinstance(field, models.ForeignKey)
                and field.is_cached(self)
                and self.__dict__.get(field.attname, models.DEFERRED) == getattr(stored, field.attname)
            ):
                field.set_cached_value(stored, field.get_cached_value(self))
        self.carry_instance_facts(stored)
        return stored

    def _validate_stage_container(self, stage: StageT | None) -> None:
        """Reject a stage outside this record's container; ``stage`` is the loaded row of the record's stage."""

        if getattr(self, f"{self.stage_field_name}_id", None) is None:
            return
        container_field = self._stage_container_field()
        record, container_label = self._meta.verbose_name, container_field.verbose_name
        container_id = getattr(self, container_field.attname)
        if container_id is None:
            raise ValidationError({container_field.name: f"A staged {record} requires its {container_label}."})
        if stage is None or getattr(stage, type(stage).container_field().attname) != container_id:
            raise ValidationError({self.stage_field_name: f"Stage must belong to the {record}'s {container_label}."})

    def _rebinds_stage(self, persisted: Self | None) -> bool:
        """Whether this row changes the stage, the container or a :attr:`stage_scope_fields` input; a create does."""

        names = (self.stage_field_name, self._stage_container_field().name, *self.stage_scope_fields)
        fields = [
            field for field in map(self._meta.get_field, names) if isinstance(field, models.Field) and field.concrete
        ]
        if len(fields) != len(names):
            raise ImproperlyConfigured(f"{self._meta.label}.stage_scope_fields must name concrete fields.")
        if persisted is None:
            return True
        return any(getattr(self, field.attname) != getattr(persisted, field.attname) for field in fields)

    def _admit_stage_move(
        self, persisted: Self | None, target_id: Any, *, manual: bool, admitted: bool, using: str | None = None
    ) -> tuple[StageT | None, StageT | None]:
        """Load the persisted and target stage rows once and let the stage owner admit a move between them."""

        previous_id = getattr(persisted, f"{self.stage_field_name}_id") if persisted is not None else None
        stage_model = self.stage_model()
        stage_ids = {pk for pk in (previous_id, target_id) if pk is not None}
        stages = stage_model._base_manager.using(using or self._state.db).in_bulk(stage_ids)
        previous = stages.get(previous_id) if previous_id is not None else None
        following = stages.get(target_id) if target_id is not None else None
        if previous_id != target_id and (manual or not is_sudo()):
            stage_model.validate_transition(
                previous, following, manual=manual, admitted=admitted, adding=self._state.adding
            )
        return previous, following
