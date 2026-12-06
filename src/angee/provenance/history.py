"""Native Django history capture composed through django-simple-history."""

from __future__ import annotations

import operator
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from functools import reduce
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, Self, cast

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.db import models, router, transaction
from django.db.models import Case, Exists, Expression, OuterRef, Q, Subquery, Value, When
from django.db.models.base import ModelBase
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from django.utils.functional import classproperty
from simple_history.manager import HistoricalQuerySet, HistoryManager
from simple_history.models import HistoricalRecords
from simple_history.signals import pre_create_historical_record
from simple_history.utils import get_change_reason_from_object, get_history_manager_for_model

from angee.base.fields.implementation import ImplClassField
from angee.provenance.bases import ChangesetHistory as ChangesetHistory
from angee.provenance.context import changeset, changeset_model_label, current_changeset, write_group
from angee.provenance.querysets import HistoryQuerySet, model_history

BASELINE_REASON = "history.baseline"
"""The change reason of a baseline: a row's stored state recorded before its first tracked write.

A baseline is the state before the boundary that triggered it, never a write of its own.
"""

UNLOADED = object()
"""Default for a history argument the caller has not loaded; the history owner reads it itself."""


def _copy_history_metadata(source: models.Model, target: models.Model) -> None:
    """Keep native history overrides while loading authoritative stored fields."""

    for name in ("_history_date", "_history_user", "_change_reason"):
        if hasattr(source, name):
            setattr(target, name, getattr(source, name))


class ModelHistoricalQuerySet[T: models.Model](HistoricalQuerySet[T]):
    """Stock historical rows under the Angee-declared row type variable.

    Stock ``HistoricalQuerySet`` declares no type parameters: django-stubs reads
    the untyped class as implicitly generic and Django's ``__class_getitem__``
    returns it unchanged. ``ModelHistory`` installs this base, and a typed
    ``historical_queryset`` subclasses it, so the provenance mypy plugin binds
    the concrete historical row to ``T``.
    """

    def versions_of(self, pk: Any, *, before: Any = None) -> Self:
        """The versions of tracked row ``pk`` in this table, those recorded before version ``before`` if given.

        The latest comes first: sequence ids order one table's versions, dates may tie.
        Each argument is a value or an ``OuterRef``, so a reader fetches what a check wraps in ``Exists``.
        """

        key = cast(_GeneratedHistory, self.model).instance_type._meta.pk.attname
        rows = self.filter(**{key: pk})
        if before is not None:
            rows = rows.filter(history_id__lt=before)
        return cast(Self, rows.order_by("-history_id"))

    def dated_versions_of(self, pk: Any, *, until: Any = None, excluding_changeset: Any = None) -> Self:
        """The versions of row ``pk`` dated no later than ``until`` and outside ``excluding_changeset``, if given.

        The latest comes first by date: dates order versions across tables, as an MTI
        descendant's versions, which carry an ancestor's columns, are read. Each
        argument is a value or an ``OuterRef``.
        """

        key = cast(_GeneratedHistory, self.model).instance_type._meta.pk.attname
        rows = self.filter(**{key: pk})
        if until is not None:
            rows = rows.filter(history_date__lte=until)
        if excluding_changeset is not None:
            rows = rows.exclude(changeset_id=excluding_changeset)
        return cast(Self, rows.order_by("-history_date", "-history_id"))


class _GeneratedHistory(Protocol):
    """Class attributes simple-history's history-model factory sets; stock 3.13 declares none."""

    instance_type: type[models.Model]
    tracked_fields: list[models.Field[Any, Any]]

    def get_default_history_user(self, instance: models.Model) -> models.Model | None: ...


class ModelHistoryManager[T: models.Model](HistoryManager[T]):
    """Native bulk construction extended to accept deletion snapshots.

    ``self.model`` is the regular historical class; like the native manager, this
    reads its ``instance_type``, ``tracked_fields`` and ``get_default_history_user``
    class attributes. ``T`` is the Angee-declared row type the provenance mypy
    plugin binds, as for ``ModelHistoricalQuerySet``.
    """

    def bulk_history_create(
        self,
        objs: Iterable[models.Model],
        batch_size: int | None = None,
        update: bool = False,
        default_user: models.Model | None = None,
        default_change_reason: str = "",
        default_date: datetime | None = None,
        custom_historical_attrs: dict[str, Any] | None = None,
        *,
        history_type: str | None = None,
    ) -> list[models.Model]:
        """Capture stored rows through the native bulk-history manager contract."""

        objects = list(objs)
        if not objects:
            return []
        if any(obj.pk is None for obj in objects):
            raise ValueError("History capture requires a primary key for every stored row.")
        tracked = cast(_GeneratedHistory, self.model).instance_type
        history = model_history(tracked)
        if history is None:
            raise ImproperlyConfigured(f"{self.model._meta.label}: no native history capture owner.")
        return history.bulk_history_create(
            tracked,
            [obj.pk for obj in objects],
            history_type or ("~" if update else "+"),
            instances={obj.pk: obj for obj in objects},
            batch_size=batch_size,
            default_user=default_user,
            default_change_reason=default_change_reason,
            default_date=default_date,
            custom_historical_attrs=custom_historical_attrs,
        )

    def _construct_history(
        self,
        objs: Iterable[models.Model],
        batch_size: int | None = None,
        update: bool = False,
        default_user: models.Model | None = None,
        default_change_reason: str = "",
        default_date: datetime | None = None,
        custom_historical_attrs: dict[str, Any] | None = None,
        *,
        history_type: str | None = None,
    ) -> list[T]:
        """Fill upstream 3.13's constructor-loop gap for explicit deletion history types."""

        # django-simple-history treats its absent enable switch as true.
        if not getattr(settings, "SIMPLE_HISTORY_ENABLED", True):
            return []
        generated = cast(_GeneratedHistory, self.model)
        rows = []
        for instance in objs:
            attrs = {field.attname: getattr(instance, field.attname) for field in generated.tracked_fields}
            row = self.model(
                # django-simple-history allows an optional instance-level history-date override.
                history_date=getattr(instance, "_history_date", default_date or timezone.now()),
                # django-simple-history allows an optional instance-level history-user override.
                history_user=getattr(
                    instance, "_history_user", default_user or generated.get_default_history_user(instance)
                ),
                history_change_reason=get_change_reason_from_object(instance) or default_change_reason,
                history_type=history_type or ("~" if update else "+"),
                **attrs,
                **(custom_historical_attrs or {}),
            )
            # django-simple-history adds history_relation only when reverse history is configured.
            if hasattr(self.model, "history_relation"):
                setattr(row, "history_relation_id", instance.pk)
            rows.append(row)
        return self.model._meta.managers_map["objects"].using(self.db).bulk_create(rows, batch_size=batch_size)


class ModelHistory(HistoricalRecords):
    """Capture concrete descendants and full stored snapshots through native hooks."""

    @property
    def capture_enabled(self) -> bool:
        """Honor the native simple-history switch at the registered history owner."""

        # django-simple-history treats its absent enable switch as true.
        return bool(getattr(settings, "SIMPLE_HISTORY_ENABLED", True))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("history_manager", ModelHistoryManager)
        kwargs.setdefault("historical_queryset", ModelHistoricalQuerySet)
        kwargs.setdefault("bases", (ChangesetHistory,))
        super().__init__(*args, **kwargs)
        if not any(issubclass(base, ChangesetHistory) for base in self.bases):
            self.bases = tuple(base for base in self.bases if base is not models.Model) + (ChangesetHistory,)

    def contribute_to_class(self, cls: Any, name: str) -> None:
        super().contribute_to_class(cls, name)
        setattr(cls, name, self)

    def finalize(self, sender: type[models.Model], **kwargs: Any) -> None:
        if sender._meta.abstract or sender._meta.proxy or not issubclass(sender, self.cls):
            return
        declaration = next(
            (
                owner.__dict__[self.manager_name]
                for owner in sender.__mro__
                if isinstance(owner.__dict__.get(self.manager_name), ModelHistory)
            ),
            self,
        )
        if declaration is not self:
            return
        selected = (("base", sender._base_manager), ("default", sender._default_manager))
        checked: set[int] = set()
        for role, manager in selected:
            if id(manager) in checked:
                continue
            checked.add(id(manager))
            if not isinstance(manager.get_queryset(), HistoryQuerySet):
                raise ImproperlyConfigured(
                    f"{sender._meta.label}: ModelHistory requires a history-capable {role} manager. "
                    "Declare a manager composing HistoryQuerySet and select it through the native Meta manager options."
                )
        super().finalize(sender, **kwargs)
        pre_create_historical_record.connect(
            self.set_changeset,
            sender=get_history_manager_for_model(sender).model,
            weak=False,
        )

    def set_changeset(self, instance: models.Model, history_instance: ChangesetHistory, **kwargs: Any) -> None:
        """Set nullable attribution according to the storage owner's context policy."""

        context = current_changeset(required=True, record=True)
        history_instance.changeset_id = context.pk if context is not None else None

    def get_change_reason_for_object(self, instance: models.Model, history_type: str, using: str | None) -> str:
        """Honor a native instance override before the logical boundary's reason."""

        context = current_changeset()
        return get_change_reason_from_object(instance) or (context.change_reason if context is not None else "")

    def record_rows(self, model: type[models.Model], count: int) -> None:
        """Accumulate durable captures in memory; the boundary closes them once."""

        context = current_changeset()
        if context is None:
            return
        label = model._meta.label_lower

        def committed() -> None:
            context.touched.append(label)
            context.counts[label] = context.counts.get(label, 0) + count

        transaction.on_commit(committed)

    def diff(self, first: Any, last: Any, *, previous: Any = UNLOADED) -> Any:
        """Return the native field delta across one changeset boundary.

        Page assemblers pass their already loaded predecessor. Standalone callers
        retain the same owner contract and let the history table resolve it.
        """

        target = last.history_object
        model = type(target)
        if previous is UNLOADED:
            key = model._meta.pk.attname
            previous = get_history_manager_for_model(model).versions_of(
                getattr(last, key), before=first.history_id,
            ).first()
        fields = {
            field.name: field
            for field in model._meta.concrete_fields
            if field.editable and not field.primary_key and not (field.remote_field and field.remote_field.parent_link)
        }
        included = [field.name for field in last.tracked_fields if field.name in fields]
        deleted = last.history_type == "-"
        if deleted and (
            first.history_type == "+" and previous is None or previous is not None and previous.history_type == "-"
        ):
            included = []
            previous = current = last
        elif deleted:
            previous = previous if previous is not None else last
            current = type(last)(**{fields[name].attname: None for name in included})
        else:
            previous = previous if previous is not None else type(last)()
            current = last
        return current.diff_against(previous, included_fields=included)

    def bulk_history_create(
        self,
        model: type[models.Model],
        keys: Iterable[Any],
        history_type: str,
        *,
        instances: Mapping[Any, models.Model] | None = None,
        batch_size: int | None = None,
        default_user: models.Model | None = None,
        default_change_reason: str = "",
        default_date: datetime | None = None,
        custom_historical_attrs: dict[str, Any] | None = None,
    ) -> list[models.Model]:
        """Batch stored snapshots of this model and its tracked MTI descendants.

        ``instances`` supplies only native history metadata overrides.
        Each batch records pending receiver keys, consumed by native receivers.
        """

        if not self.capture_enabled:
            return []
        captured: list[models.Model] = []
        manager = get_history_manager_for_model(model)
        with write_group() as group:
            keys = list(dict.fromkeys(keys))
            names = [field.attname for field in self.fields_included(model)]
            for rows in cast(HistoryQuerySet, model._base_manager.all()).capture_batches(keys):
                snapshots = list(rows.only(*names).order_by())
                if not snapshots:
                    continue
                for snapshot in snapshots:
                    if instances is not None and snapshot.pk in instances:
                        _copy_history_metadata(instances[snapshot.pk], snapshot)
                context = current_changeset(required=True, record=True)
                records = manager._construct_history(
                    snapshots,
                    batch_size=batch_size,
                    history_type=history_type,
                    default_user=default_user,
                    default_change_reason=default_change_reason
                    or (context.change_reason if context is not None else ""),
                    default_date=default_date,
                    custom_historical_attrs={**(custom_historical_attrs or {}), "changeset": context},
                )
                captured.extend(records)
                group.seen.update((model._meta.label_lower, snapshot.pk, history_type) for snapshot in snapshots)
                for record, snapshot in zip(records, snapshots, strict=True):
                    self.create_historical_record_m2ms(record, snapshot)
                self.record_rows(model, len(records))
            for child in self.capture_children(model):
                history = model_history(child)
                if history is not None:
                    history.bulk_history_create(
                        child,
                        keys,
                        history_type,
                        instances=instances,
                        batch_size=batch_size,
                        default_user=default_user,
                        default_change_reason=default_change_reason,
                        default_date=default_date,
                        custom_historical_attrs=custom_historical_attrs,
                    )
        return captured

    def carriers(self, model: type[models.Model]) -> tuple[type[models.Model], ...]:
        """Return the tables whose versions carry ``model``'s columns: its own and its tracked MTI descendants'.

        A multi-table child's version stores the inherited columns too, so a row
        created through a child (a ``Person``) has its parent's state in the
        child's history even while the parent table (``Party``) has none.
        """

        tables, pending = [model], [model]
        while pending:
            for child in self.capture_children(pending.pop()):
                if model_history(child) is not None:
                    tables.append(child)
                    pending.append(child)
        return tuple(tables)

    def recorded(self, model: type[models.Model]) -> Q:
        """Whether the outer row (``OuterRef("pk")``) has a version carrying ``model``'s columns yet.

        A tracked write carries this test on the read it already makes of the
        rows it is about to change (:meth:`HistoryQuerySet.update`).
        """

        return reduce(operator.or_, (
            Q(Exists(get_history_manager_for_model(table).filter(**{table._meta.pk.attname: OuterRef("pk")})))
            for table in self.carriers(model)
        ))

    def current_version(self, model: type[models.Model]) -> Expression:
        """The outer row's (``OuterRef("pk")``) current version: its latest version's id, as text; ``NULL`` before one.

        Every tracked write records a version in its own transaction, numbered after
        the row lock it writes under, so a committed tracked change always gives the
        row an id no earlier state of it had. Compare versions for equality, never by
        order: equal means the row's tracked columns are as they were. A model whose
        columns tracked MTI descendants carry (:meth:`carriers`) joins each table's
        latest id. While capture is off nothing is versioned, and this is ``NULL``;
        a reader that needs a version of a row without one gives it its baseline
        (:meth:`record_missing_baselines`).
        """

        if not self.capture_enabled:
            return Value(None, output_field=models.CharField())
        latest = [
            Cast(
                Subquery(get_history_manager_for_model(table).versions_of(OuterRef("pk")).values("history_id")[:1]),
                models.CharField(),
            )
            for table in self.carriers(model)
        ]
        if len(latest) == 1:
            return latest[0]
        joined = Concat(*(part for version in latest for part in (version, Value("."))))
        return Case(When(self.recorded(model), then=joined), output_field=models.CharField())

    def record_baselines(self, model: type[models.Model], keys: Sequence[Any]) -> None:
        """Snapshot the stored state of ``keys``, rows with no history yet, before a tracked write changes them.

        A row written before its model kept history (or whose history was
        pruned) has no version a revert could restore. Its first tracked write
        records the stored state first, in a system changeset of its own, never
        the write's. A baseline is a ``~`` snapshot, not a creation: reverting it
        is refused for want of a predecessor, so no revert removes a row that
        predates its history. A queryset update finds these rows on its own key
        read (:meth:`recorded`); an instance save, which reads nothing first,
        probes its one row (:meth:`record_missing_baselines`). There is no
        backfill: only a write, or a reader that versions the rows it read
        (:meth:`current_version`), baselines a row.
        """

        if not keys:
            return
        with changeset(fresh=True, activity="system", change_reason=BASELINE_REASON), write_group() as group:
            pending = set(group.seen)
            self.bulk_history_create(model, keys, "~")
            # The baseline is not the native capture the following write still owes.
            group.seen.intersection_update(pending)

    def record_missing_baselines(self, model: type[models.Model], keys: Sequence[Any]) -> None:
        """Record the baseline of each of ``keys`` no version carries yet; nothing while capture is off.

        One probe (:meth:`recorded`) selects them; :meth:`record_baselines` owns
        the snapshot. Afterwards each has a :meth:`current_version`.
        """

        if not keys or not self.capture_enabled:
            return
        missing = model._base_manager.filter(pk__in=keys).exclude(self.recorded(model))
        self.record_baselines(model, list(missing.order_by("pk").values_list("pk", flat=True)))

    def record_baseline(self, instance: models.Model) -> None:
        """Record the stored state of ``instance`` before a tracked touch when no version carries it yet.

        An instance reads nothing before it is touched, so this probes its one
        row (:meth:`record_missing_baselines`).
        """

        self.record_missing_baselines(type(instance)._meta.concrete_model or type(instance), [instance.pk])

    def create_historical_record(self, instance: models.Model, history_type: str, using: str | None = None) -> None:
        """Keep native signals and M2M capture on the same stored-snapshot writer."""

        model = type(instance)
        key = (model._meta.label_lower, instance.pk, history_type)
        with write_group() as group:
            if key in group.seen:
                group.seen.remove(key)
                return
            current_changeset(required=True, record=True)
            alias = using or router.db_for_write(model, instance=instance)
            names = [field.attname for field in self.fields_included(model)]
            try:
                snapshot = model._base_manager.using(alias).only(*names).get(pk=instance.pk)
            except ObjectDoesNotExist as error:
                if history_type == "-":
                    # Django's collector sends pre_delete for every collected row before
                    # deleting any; a receiver on an earlier row (messaging's chatter
                    # teardown) may already have deleted this one through its own capturing
                    # delete, which wrote the "-" snapshot. Nothing is left to capture.
                    return
                raise type(error)(f"Cannot capture missing {model._meta.label} row {instance.pk!r}.") from error
            _copy_history_metadata(instance, snapshot)
            super().create_historical_record(snapshot, history_type, using=alias)
            self.record_rows(model, 1)

    def pre_delete(self, instance: models.Model, **kwargs: Any) -> None:
        """Snapshot while stored values exist, inside Django's delete transaction."""

        super().pre_delete(instance, **kwargs)
        # django-simple-history treats its absent enable switch as true.
        if getattr(settings, "SIMPLE_HISTORY_ENABLED", True) and not self.cascade_delete_history:
            self.create_historical_record(instance, "-", using=kwargs.get("using"))

    def post_delete(self, instance: models.Model, using: str | None = None, **kwargs: Any) -> None:
        """Retain native cascade cleanup; retained snapshots were written before deletion."""

        if self.cascade_delete_history:
            super().post_delete(instance, using=using, **kwargs)

    def get_meta_options(self, model: type[models.Model]) -> dict[str, Any]:
        options = super().get_meta_options(model)
        options["app_label"] = model._meta.app_label
        return options

    def copy_fields(self, model: type[models.Model]) -> dict[str, models.Field]:
        """Copy MTI identity as a regular historical relation, not an inheritance link.

        An implementation key's copy records the key its row saved, refusing none.
        """

        fields = super().copy_fields(model)
        for name, field in fields.items():
            # simple-history shallow-copies scalar fields. A manager may already
            # have resolved their live-table columns before this history clone.
            field.__dict__.pop("cached_col", None)
            if isinstance(field, ImplClassField):
                field.refuses_unknown_keys = False
            source = model._meta.get_field(name)
            if not isinstance(source, models.ForeignKey):
                continue
            assert isinstance(field, models.ForeignKey)
            related = source.remote_field.model
            if model._meta.apps is not apps and isinstance(related, type) and related._meta.apps is apps:
                field.remote_field.model = related
                field.remote_field.field_name = source.target_field.name
            if source.auto_created and source.remote_field.parent_link:
                field.auto_created = False
                field.remote_field.parent_link = False
        return fields

    def fields_included(self, model: type[models.Model]) -> list[models.Field]:
        """Keep snapshot fields, excluding virtual and row-derived generated columns."""

        return [
            field
            for field in super().fields_included(model)
            if (field.concrete or field.is_relation or field.auto_created)
            and not isinstance(field, models.GeneratedField)
        ]

    def capture_children(self, model: type[models.Model]) -> tuple[type[models.Model], ...]:
        """Follow Django's native reverse parent links for directly inherited tables."""

        return tuple(
            sorted(
                (
                    relation.related_model
                    for relation in model._meta.related_objects
                    if relation.parent_link
                    and relation.related_model._meta.managed
                    and tuple(relation.related_model._meta.parents) == (model,)
                ),
                key=lambda child: child._meta.label_lower,
            )
        )

    def get_history_user(self, instance: models.Model) -> models.Model | None:
        """Honor a native instance override before attribution storage's user."""

        # django-simple-history allows an optional instance-level history-user override.
        if hasattr(instance, "_history_user"):
            return instance._history_user
        context = current_changeset()
        return context.history_user() if context is not None else None

    def get_extra_fields(self, model: Any, fields: Any) -> dict[str, Any]:
        extra = super().get_extra_fields(model, fields)
        extra["provenance_history"] = classproperty(lambda cls: self)
        if model._meta.apps is not apps:
            if self.user_id_field is None and self.user_model is None:
                user = get_user_model()
                extra["history_user"].remote_field.model = user
                extra["history_user"].remote_field.field_name = user._meta.pk.name
            field = ChangesetHistory._meta.get_field("changeset").clone()
            field.remote_field.model = apps.get_model(changeset_model_label())
            field.remote_field.field_name = field.remote_field.model._meta.pk.name
            extra["changeset"] = field
        return extra


_CaptureManagerBase = models.Manager.from_queryset(HistoryQuerySet)


class CaptureManager[T: models.Model](_CaptureManagerBase[T]):
    """Named native manager contract for models opting into captured querysets."""

    model: type[T]


class HistoryMixin(models.Model):
    """Opt a Django model into instance, collector, and queryset history capture."""

    history = ModelHistory(inherit=True)
    objects: ClassVar[models.Manager[Self]] = CaptureManager()
    _base_manager: ClassVar[models.Manager[Self]]
    _default_manager: ClassVar[models.Manager[Self]]
    if TYPE_CHECKING:
        save_without_historical_record = models.Model.save

    class Meta:
        abstract = True
        base_manager_name = "objects"

    def save_base(
        self,
        raw: bool = False,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        """Validate attribution before SQL and scope native save dispatch to one group."""

        alias = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=alias, savepoint=not raw), write_group() as group:
            # django-simple-history suppresses capture via an optional instance marker.
            if not raw and not hasattr(self, "skip_history_when_saving"):
                history = model_history(type(self))
                if history is not None and history.capture_enabled:
                    current_changeset(required=True, record=True)
                    if not self._state.adding:
                        history.record_baseline(self)
            # A model owner may expand this save's UPDATE to related rows. Its
            # own snapshot still belongs to post_save, after every MTI table is
            # saved, with native metadata and raw/skip-history semantics intact.
            saving = {
                (model._meta.label_lower, self._get_pk_val(model._meta))
                for model in (self._meta.concrete_model or type(self), *self._meta.all_parents)
            } - group.saving
            group.saving.update(saving)
            try:
                super().save_base(raw, force_insert, force_update, alias, update_fields)
            finally:
                group.saving.difference_update(saving)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Keep instance and collector receivers in one ephemeral write group."""

        history = model_history(type(self))
        if history is not None and history.capture_enabled and not history.cascade_delete_history:
            current_changeset(required=True)
        with write_group():
            return super().delete(*args, **kwargs)
