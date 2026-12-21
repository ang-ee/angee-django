"""Angee permission, replay, and document policies over native provenance history."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from itertools import groupby
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.db import models
from django.db.models import Exists, ExpressionWrapper, F, OuterRef, Q
from django.db.models.fields.reverse_related import ManyToOneRel
from django.db.models.functions import Cast
from rebac import (
    PermissionDenied,
    RebacMixin,
    RebacTrackedMixin,
    system_context,
)
from rebac.actors import is_sudo
from rebac.errors import SchemaError
from rebac.field_backing import resolve_field_backing
from rebac.field_visibility import gated_read_fields, redacted_fields
from rebac.managers import RebacManager
from rebac.resources import model_resource_type
from rebac.schema import ConstBinding, FieldBinding
from simple_history.exceptions import NotHistoricalModelError
from simple_history.manager import HistoryManager
from simple_history.utils import get_history_manager_for_model

from angee.base.lineage import concrete_child_models, concrete_lineage
from angee.base.models.locks import ImmutableFieldsMixin
from angee.base.models.merge import MergeableMixin
from angee.base.models.merge_references import MergeContractMixin
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.trash import TrashMixin
from angee.base.permissions import candidate_relationships
from angee.provenance.context import changeset_model, write_group
from angee.provenance.contrib.angee.managers import AngeeHistoryManager, AngeeHistoryUnscopedManager
from angee.provenance.history import BASELINE_REASON, UNLOADED
from angee.provenance.history import HistoryMixin as CaptureHistoryMixin
from angee.provenance.history import ModelHistory as CaptureHistory
from angee.provenance.querysets import model_history

logger = logging.getLogger(__name__)

_REVERT_REFUSALS = {
    "later_change": "A later change to this record prevents this revert.",
    "earlier_state_unavailable": "The state before this change is no longer recorded, so it cannot be reverted.",
}
"""What the revert verb tells a person for each code :meth:`ModelHistory.revert_blockers` returns."""


class HistoryDocumentMixin(models.Model):
    """Noncapturing document-history extension contract for sibling capabilities.

    Declaring document contributions does not install a history descriptor or
    capture managers. HistoryMixin opts into capture separately.
    """

    timeline_subject: ClassVar[bool] = True
    """Whether this record admits its own history timeline; bookkeeping rows may opt out."""

    class Meta:
        abstract = True

    @classmethod
    def history_related_columns(cls) -> dict[type[models.Model], tuple[str, ...]]:
        """Related snapshot columns that identify this document's record."""

        return {}

    @classmethod
    def history_related_scopes(cls, predicate: Q, root_pk: Any, *, direct: bool) -> dict[type[models.Model], Q]:
        """Predicates on owned representations admitted with this document."""

        return {}


class HistoricalReferenceMixin(MergeContractMixin):
    """Native historical snapshots retain identity without blocking creation undo."""

    class Meta:
        abstract = True

    @classmethod
    def blocks_target_delete(cls, target: type[models.Model]) -> bool:
        return False


def record_history(model: type[models.Model]) -> HistoryManager | None:
    """Read captured record history only through its own native REBAC identity."""

    if not model_resource_type(model):
        return None
    try:
        return get_history_manager_for_model(model._meta.concrete_model or model)
    except NotHistoricalModelError:
        return None


class ModelHistory(CaptureHistory):
    """Native history adapted to abstract sources and generated module names.

    Every concrete descendant of a tracked source owns a history table, including
    MTI children. Source rows, history and their Changeset foreign keys share one
    database; replay reads and locks that same source. Generic capture retains
    native separate-history routing outside this Angee adapter.
    Native history construction receives a detached
    snapshot with stored gated values, never the caller's redacted projection.
    """

    bases: tuple[type[models.Model], ...]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("use_base_model_db", True) is not True:
            raise ImproperlyConfigured(
                "Angee ModelHistory requires use_base_model_db=True for Changeset and replay storage."
            )
        kwargs["use_base_model_db"] = True
        super().__init__(*args, **kwargs)
        self.bases = (*self.bases, HistoricalReferenceMixin)

    def capture_children(self, model: type[models.Model]) -> tuple[type[models.Model], ...]:
        """Share Angee's structural lineage owner for composed and isolated models."""

        return concrete_child_models(model)

    def revert_blockers(self, model: Any, changesets: Iterable[Any]) -> dict[Any, str]:
        """Map each changeset whose revert this table refuses to why: ``later_change`` or ``earlier_state_unavailable``.

        A later write, including an unattributed one, after the last version a
        changeset wrote of a row refuses it; a baseline is the state before the
        write that recorded it, never a later write. So does a first version that is
        no creation and has no earlier state: no earlier version in the table, nor a
        version of a tracked MTI descendant's history dated no later, which carries
        the inherited columns (a ``Person`` created through its child records its
        ``Party`` state there). A merge that left its survivor unchanged
        (:meth:`merge_survivors`) is refused when the survivor has no recorded state,
        or a write dated after the merge. A changeset refused both ways reports its
        later change. The states are read through the builders :meth:`changeset_states`
        fetches them with (``versions_of``, ``dated_versions_of``). One statement for the
        rows the changesets wrote, and one for their merge survivors where a merge can
        originate, answer any number of changesets, whatever they hold: a history page
        costs that per touched table, at any page size. The list asks it to offer a revert; the verb
        asks it again under its row locks and stays the final judge.
        """

        page = {changeset.pk: changeset for changeset in changesets}
        history = model.history
        key = model._meta.pk.attname
        same_row = {key: OuterRef(key)}
        later = Q(
            ~Exists(
                history.filter(**same_row, changeset_id=OuterRef("changeset_id"), history_id__gt=OuterRef("history_id"))
            ),
            Exists(
                history.filter(**same_row, history_id__gt=OuterRef("history_id"))
                .exclude(history_change_reason=BASELINE_REASON)
            ),
        )
        carriers = [get_history_manager_for_model(table) for table in self.carriers(model)[1:]]
        unrecorded = Q(
            ~Q(history_type="+"),
            ~Exists(history.versions_of(OuterRef(key), before=OuterRef("history_id"))),
            *(
                ~Exists(carrier.dated_versions_of(
                    OuterRef(key), until=OuterRef("history_date"), excluding_changeset=OuterRef("changeset_id"),
                ))
                for carrier in carriers
            ),
        )
        refused = (
            history.filter(later | unrecorded, changeset_id__in=list(page))
            .annotate(rewritten=ExpressionWrapper(later, output_field=models.BooleanField()))
            .order_by()
            .values_list("changeset_id", "rewritten")
            .distinct()
        )
        blockers: dict[Any, str] = {}
        for pk, rewritten in refused:
            if rewritten:
                blockers[pk] = "later_change"
            else:
                blockers.setdefault(pk, "earlier_state_unavailable")
        survivor = OuterRef("survivor")
        survivors = self.merge_survivors(model, page.values()).values_list(
            "pk",
            "unchanged",
            "standing",
            Exists(history.versions_of(survivor)),
            Exists(
                history.versions_of(survivor)
                .filter(history_date__gt=OuterRef("recorded_at"))
                .exclude(history_change_reason=BASELINE_REASON)
            ),
            *(Exists(carrier.dated_versions_of(survivor)) for carrier in carriers),
        )
        for pk, unchanged, standing, versioned, rewritten, *carried in survivors:
            if not unchanged or not standing:
                continue
            if rewritten:
                blockers[pk] = "later_change"
            elif not versioned and not any(carried):
                blockers.setdefault(pk, "earlier_state_unavailable")
        return blockers

    def merge_survivors(self, model: Any, changesets: Iterable[Any]) -> models.QuerySet[Any]:
        """The given merges whose origin is a row of this table's lineage, each annotated with that ``survivor``.

        An unchanged merge survivor has no new snapshot; its touched owner and origin
        still define a boundary, without an artificial stamp-only save. Each row says
        whether the merge wrote no version of the survivor here (``unchanged``) and
        whether the survivor still stands (``standing``): the boundary is the
        survivor's when both hold. One statement, whatever the changesets hold, and
        none for a table whose lineage holds no ``MergeableMixin`` model: only its
        ``merge`` opens a merge boundary, so no merge's origin is one of its rows.
        """

        changeset_type = changeset_model()
        lineage = concrete_lineage(model)
        merges = changeset_type._base_manager.all()
        if not any(issubclass(table, MergeableMixin) for table in lineage):
            merges = merges.none()
        survivor = OuterRef("survivor")
        return merges.filter(
            pk__in=[changeset.pk for changeset in changesets],
            activity=changeset_type.Activity.MERGE,
            origin_content_type__in=list(ContentType.objects.get_for_models(*lineage).values()),
        ).annotate(
            survivor=Cast("origin_object_id", output_field=model._meta.pk),
            unchanged=~Exists(model.history.filter(changeset_id=OuterRef("pk")).versions_of(survivor)),
            standing=Exists(model._base_manager.filter(pk=survivor)),
        ).order_by()

    def changeset_states(self, model: Any, changeset: Any) -> Iterable[tuple[Any, Any, Any]]:
        """Yield first, last and pre-boundary versions; sequence IDs break date ties.

        A changeset :meth:`revert_blockers` refuses raises its refusal first, in
        words for a person; the model label and changeset are logged, never
        returned. The pre-boundary state is the latest earlier version in the table
        or a tracked MTI descendant's history, read through the builders the refusal
        reads. The caller holds the operational row locks throughout restoration.
        """

        if (code := self.revert_blockers(model, (changeset,)).get(changeset.pk)) is not None:
            logger.info("Revert of changeset %s refused on %s: %s", changeset.pk, model._meta.label, code)
            raise ValidationError(_REVERT_REFUSALS[code], code=code)
        history = model.history
        key = model._meta.pk.attname
        rows = history.filter(changeset_id=changeset.pk).order_by(key, "history_id")
        for pk, grouped in groupby(rows.iterator(), key=lambda row: getattr(row, key)):
            versions = list(grouped)
            first, last = versions[0], versions[-1]
            own = history.versions_of(pk, before=first.history_id).first()
            carried = self.carried_version(model, pk, before=first.history_date, changeset=changeset)
            previous = max((v for v in (own, carried) if v is not None), key=lambda v: v.history_date, default=None)
            yield first, last, previous
        for survivor, unchanged, standing in self.merge_survivors(model, (changeset,)).values_list(
            "survivor", "unchanged", "standing",
        ):
            if unchanged and standing:
                boundary = history.versions_of(survivor).first() or self.carried_version(model, survivor)
                yield boundary, boundary, boundary

    def carried_version(self, model: Any, pk: Any, *, before: Any = None, changeset: Any = None) -> Any:
        """Return the latest version of ``pk`` in a tracked MTI descendant's history, which carries ``model``'s columns.

        ``before`` bounds it to versions dated no later (the state before a
        boundary), excluding ``changeset``'s own.
        """

        excluding_changeset = None if before is None else changeset.pk
        versions = [
            version
            for table in self.carriers(model)[1:]
            if (version := get_history_manager_for_model(table).dated_versions_of(
                pk, until=before, excluding_changeset=excluding_changeset,
            ).first()) is not None
        ]
        return max(versions, key=lambda version: version.history_date, default=None)

    def redacted(
        self,
        version: Any,
        actor: Any,
        *,
        current: Any = UNLOADED,
        retained: bool | object = UNLOADED,
    ) -> frozenset[str]:
        """Return fields hidden by the row's current or retained snapshot policy.

        A page may supply its bulk-loaded current row and retention decision so
        this owner does not probe those facts again for every retained version.
        """

        target = version.history_object
        model = type(target)
        row = current
        if row is UNLOADED:
            row = model.objects.with_actor(actor).with_action("read").filter(pk=target.pk).first()
        if row is not None:
            return redacted_fields(row)
        hidden = frozenset(field.name for field in model._meta.concrete_fields)
        if retained is UNLOADED:
            retained = model._base_manager.filter(pk=target.pk).exists()
        if retained:
            return hidden
        if not self.snapshot_allows(version, "read", actor=actor):
            return hidden
        return frozenset(
            name for name in gated_read_fields(model) if not self.snapshot_allows(version, f"read__{name}", actor=actor)
        )

    def snapshot_allows(self, snapshot: Any, action: str, *, actor: Any) -> bool:
        """Check retained relationship facts through native candidate permissions.

        Unlike ``instance``, native ``history_object`` does not refill excluded
        fields from a current row. Omitted columns remain unresolved facts, never
        constructor defaults that might accidentally grant access. This preflight
        cannot reproduce a deleted row's stored grants; current rows must use
        their ordinary permission owner before considering a snapshot.
        """

        if is_sudo():
            return True
        if actor is None:
            return False
        target = snapshot.history_object
        resource = model_resource_type(type(target))
        if resource is None:
            return True
        tracked = {field.attname for field in snapshot.tracked_fields}
        for field in target._meta.concrete_fields:
            if field.attname not in tracked:
                setattr(target, field.attname, F(field.attname))
        try:
            candidate = candidate_relationships(target, action)
            if candidate is None:
                return False
            definition, required, relations = candidate.definition, candidate.required, candidate.relationships
            for relation in definition.relations:
                if relation.name not in required or isinstance(relation.backing, ConstBinding):
                    continue
                # New-row preflight knows an absent ledger or reverse relation
                # is empty. A retained snapshot cannot prove that former fact.
                if not isinstance(relation.backing, FieldBinding):
                    relations[relation.name] = None
                    continue
                arms = resolve_field_backing(definition, relation)
                if not arms:
                    return False
                if any(
                    arm.generic is None
                    and not isinstance(
                        target._meta.get_field(arm.path.split("__", 1)[0]),
                        (models.ForeignKey, models.OneToOneField),
                    )
                    for arm in arms
                ):
                    relations[relation.name] = None
                    continue
                # Native preflight trusts an inserted FK's constraint. A history
                # column retains the identity after the target itself is gone.
                arm_for = {arm.target_resource_type: arm for arm in arms}
                for subject in relations.get(relation.name) or ():
                    arm = arm_for.get(subject.subject_type)
                    if arm is None or not arm.target_model._base_manager.filter(
                        **{arm.target_id_attr: subject.subject_id},
                    ).exists():
                        relations[relation.name] = None
                        break
            return candidate.allows(actor, action)
        except (
            FieldDoesNotExist,
            ImproperlyConfigured,
            ObjectDoesNotExist,
            SchemaError,
            ValidationError,
        ):
            # Retained evidence can outlive a relationship target or its schema.
            # Neither grants access when native preflight cannot resolve it.
            return False

    def authorize_revert(self, first: Any, last: Any, previous: Any, actor: Any) -> None:
        """Admit both the current row and the snapshot's proposed relationships.

        A denial names no row: a changeset may have touched rows the actor cannot read.
        """

        snapshot = previous or last
        target = snapshot.history_object
        action = target.history_revert_permission
        denied = PermissionDenied(f"Reverting needs {action} on every row this change touched, and one is not yours.")
        stored = type(target)._base_manager.filter(pk=target.pk).first()
        if stored is not None:
            try:
                stored.require_access(action, actor=actor)
            except PermissionDenied:
                raise denied from None
            if action == "write":
                # Existing records may be writable through stored grants which
                # an id-less proposed-relationship check cannot reproduce.
                return
        if not self.snapshot_allows(snapshot, action, actor=actor):
            raise denied

    def revert_order(self, first: Any, last: Any, previous: Any) -> tuple[Any, ...]:
        """Restore parents first; remove creations after reference replay, children first."""

        model = first.instance_type
        removal = previous is None or previous.history_type == "-"
        depth = len(model._meta.get_parent_list())
        return (2 if removal else 0, -depth if removal else depth, model._meta.label_lower, first.pk)

    def stage_revert(self, first: Any, last: Any, previous: Any) -> None:
        """Ordinary rows need no uniqueness staging."""

    def revert_row(self, first: Any, last: Any, previous: Any) -> list[Any]:
        """Replay one exact native predecessor onto every column its history tracks.

        A multi-table child's save records only the child's history, so its version
        carries the inherited columns too and restores them; a parent level that
        recorded its own version of the same write restores the same values.
        """

        model = first.instance_type
        row = model._base_manager.filter(pk=getattr(first, model._meta.pk.attname)).first()
        if previous is None or previous.history_type == "-":
            if row is not None:
                row.revert_removal(reason=f"Revert changeset {first.changeset_id}")
            return []
        restored = previous.instance
        if row is None:
            for parent in model._meta.get_parent_list():
                stored = parent._base_manager.filter(pk=restored.pk).first()
                if stored is None:
                    raise ValidationError(f"{parent._meta.label} {restored.pk}: the MTI parent is unavailable.")
                for field in parent._meta.local_concrete_fields:
                    setattr(restored, field.attname, getattr(stored, field.attname))
            restored.save()
            row = restored
        else:
            # Compare the stored snapshots directly: native ``diff_against`` reads
            # editable fields only, and a revert restores trash and audit columns too.
            tracked = {field.attname for field in previous.tracked_fields}
            changed = {
                field.name
                for field in model._meta.concrete_fields
                if not field.primary_key
                and field.attname in tracked
                and not (field.is_relation and field.remote_field.parent_link)
                and getattr(last, field.attname) != getattr(previous, field.attname)
            }
            if isinstance(row, TrashMixin) and "is_trashed" in changed:
                row.revert_removal(previous)
                changed.difference_update(row.TRASH_FIELDS)
            attnames = [model._meta.get_field(name).attname for name in changed]
            for attname in attnames:
                setattr(row, attname, getattr(previous, attname))
            if changed:
                if isinstance(row, ImmutableFieldsMixin):
                    # Replay restores the exact predecessor, write-once identities a merge moved included.
                    row.allow_immutable_save(*attnames)
                row.save(update_fields=sorted(changed))
        return row.revert_subjects()

    def get_extra_fields(self, model: Any, fields: Any) -> dict[str, Any]:
        """Rebuild snapshots with excluded columns as system bookkeeping."""

        extra = super().get_extra_fields(model, fields)
        native_instance = extra["instance"].fget

        def get_instance(record: Any) -> Any:
            # Native construction fills excluded columns (counters) from the stored
            # row through the default manager. That read rebuilds a snapshot for
            # replay, not a projection to the caller: a gated counter would refuse it.
            with system_context(reason="angee.history.instance") if record._history_excluded_fields else nullcontext():
                return native_instance(record)

        extra["instance"] = property(get_instance)
        return extra


class HistoryMixin(CaptureHistoryMixin, PersistenceMixin, RebacTrackedMixin, HistoryDocumentMixin):
    """Compose native tracked instance writes with inherited simple-history capture."""

    system_write_reasons: ClassVar[tuple[str, ...]] = ("changeset.revert",)
    history = ModelHistory(inherit=True)
    objects: ClassVar[RebacManager[Self]] = AngeeHistoryManager()
    _angee_base: ClassVar[models.Manager[Self]] = AngeeHistoryUnscopedManager()
    if TYPE_CHECKING:
        save_without_historical_record = models.Model.save

    history_revert_permission: ClassVar[str] = "write"
    """Permission admitting replay; immutable edges use their unlink/relink authority."""

    @classmethod
    def retained_reference_exists(cls, lookup: Mapping[str, Any]) -> bool:
        """Include stored pointer versions even while capture is disabled."""

        return get_history_manager_for_model(cls).filter(**lookup).exists()

    @classmethod
    @contextmanager
    def initialize_rows(cls, rows: Sequence[models.Model]) -> Iterator[bool]:
        """Capture one complete creation after all model-owned derived values land."""

        history = model_history(cls)
        if history is None:
            with super().initialize_rows(rows) as deferred:
                yield deferred
            return
        absent = object()
        prior = [(row, row.__dict__.get("skip_history_when_saving", absent)) for row in rows]
        for row, _previous in prior:
            row.__dict__["skip_history_when_saving"] = True
        try:
            with super().initialize_rows(rows):
                yield True
        finally:
            for row, previous in prior:
                if previous is absent:
                    row.__dict__.pop("skip_history_when_saving", None)
                else:
                    row.__dict__["skip_history_when_saving"] = previous
        if rows:
            get_history_manager_for_model(cls).bulk_history_create(rows)

    def save_update(self, write: Callable[[], int]) -> int:
        """Leave only this owner-expanded write's saved row to its native receiver.

        MTI child values and native history metadata are complete at post_save.
        Other writes, including those made by receivers, capture independently.
        """

        with write_group() as group:
            saving = {
                (model._meta.label_lower, self._get_pk_val(model._meta))
                for model in (self._meta.concrete_model or type(self), *self._meta.all_parents)
            } - group.saving
            group.saving.update(saving)
            try:
                return super().save_update(write)
            finally:
                group.saving.difference_update(saving)

    def history_tables(self) -> tuple[type[models.Model], ...]:
        """Return the concrete tables participating in this record's history."""

        return tuple(table for table in concrete_lineage(type(self)) if model_history(table) is not None)

    def history_identity_columns(self) -> dict[type[models.Model], tuple[str, ...]]:
        """Columns in each retained history table identifying this document.

        Both the forward document scope and its changeset inverse compose this
        declaration, including concrete ancestors, owned rows and pair endpoints.
        """

        columns: dict[type[models.Model], tuple[str, ...]] = {
            table: (table._meta.pk.attname,) for table in self.history_tables()
        }
        for name in self.owned_relations:
            relation = self._meta.get_field(name)
            if not isinstance(relation, ManyToOneRel) or relation.field.remote_field.parent_link:
                raise ImproperlyConfigured(f"{self._meta.label}.{name}: history requires an owned reverse FK.")
            child = relation.related_model
            assert child is not None
            if model_history(child) is None:
                raise ImproperlyConfigured(f"{child._meta.label}: an owned history relation must keep history.")
            columns[child] = (*columns.get(child, ()), relation.field.attname)
        for owner in self.history_tables():
            if issubclass(owner, HistoryDocumentMixin):
                for related, names in owner.history_related_columns().items():
                    columns[related] = (*columns.get(related, ()), *names)
        return columns

    def history_scope(self) -> dict[type[models.Model], Q]:
        """Snapshot predicates for this record's concrete tables and owned lines."""

        scopes = {}
        for table, columns in self.history_identity_columns().items():
            scope = Q()
            for column in columns:
                scope |= Q(**{column: self.pk})
            scopes[table] = scope
        return scopes

    def history_scopes(self) -> dict[type[models.Model], Q]:
        """Return document and generated-statement predicates for this record."""

        scopes = self.history_scope()
        related: dict[type[models.Model], Q] = {}
        tables = frozenset(self.history_tables())
        for model, predicate in scopes.items():
            if not issubclass(model, HistoryDocumentMixin):
                continue
            for representation, scope in model.history_related_scopes(
                predicate, self.pk, direct=model in tables
            ).items():
                related[representation] = related[representation] | scope if representation in related else scope
        return {**scopes, **related}

    def admitted_reverts(self, changesets: Iterable[Any]) -> frozenset[Any]:
        """Return page changeset keys belonging wholly to this history document.

        Each touched history table reports all page boundaries in one grouped
        query. A boundary is admitted only when it has at least one stored row
        and every stored row belongs to this record's declared document.
        """

        page = {
            changeset.pk: changeset
            for changeset in changesets
            if changeset.state == changeset.State.CLOSED and changeset.outcome == changeset.Outcome.SUCCESS
        }
        table_labels = {table._meta.label_lower for table in self.history_tables()}
        admitted = {
            changeset.pk
            for changeset in page.values()
            if changeset.activity == changeset.Activity.MERGE
            and changeset.record_ref.model_label.lower() in table_labels
            and str(changeset.record_ref.object_id) == str(self.pk)
        }
        candidates = {pk: changeset for pk, changeset in page.items() if pk not in admitted}
        scopes = self.history_scopes()
        touched: set[Any] = set()
        refused: set[Any] = set()
        by_label: dict[str, set[Any]] = {}
        for changeset in candidates.values():
            for label in set(changeset.touched):
                by_label.setdefault(label, set()).add(changeset.pk)
        for label, changeset_ids in sorted(by_label.items()):
            model = apps.get_model(label)
            if model_history(model) is None:
                raise ValidationError(f"{label}: the history owner is unavailable.")
            rows = model.history.filter(changeset_id__in=changeset_ids)
            predicate = scopes.get(model)
            if predicate is None:
                present = set(rows.values_list("changeset_id", flat=True).distinct())
                touched.update(present)
                refused.update(present)
                continue
            for totals in rows.values("changeset_id").annotate(
                total=models.Count("history_id"),
                admitted=models.Count("history_id", filter=predicate),
            ):
                changeset_id = totals["changeset_id"]
                touched.add(changeset_id)
                if totals["total"] != totals["admitted"]:
                    refused.add(changeset_id)
        admitted.update(pk for pk in candidates if pk in touched and pk not in refused)
        return frozenset(admitted)

    def revertable_changesets(self, changesets: Iterable[Any], *, actor: Any = None) -> frozenset[Any]:
        """Return admitted page keys when the reader may replay this record, less those a table's blockers refuse.

        Each touched table answers once for the page (``ModelHistory.revert_blockers``),
        so the list never offers a revert the verb refuses for a later change or an
        unavailable earlier state. The verb's other refusals stay its own.
        """

        page = tuple(changesets)
        admitted = self.admitted_reverts(page)
        if not admitted:
            return admitted
        if not isinstance(self, RebacMixin):
            raise ImproperlyConfigured("History replay admission requires RebacMixin.")
        if actor is not None:
            self.with_actor(actor)
        if not self.has_access(self.history_revert_permission):
            return frozenset()
        offered = {changeset.pk: changeset for changeset in page if changeset.pk in admitted}
        blocked = {pk for pk, changeset in offered.items() if changeset.merges_unreplayable_records()}
        for label in sorted({label for changeset in offered.values() for label in changeset.touched}):
            model = apps.get_model(label)
            history = model_history(model)
            if isinstance(history, ModelHistory):
                touching = [changeset for changeset in offered.values() if label in changeset.touched]
                blocked.update(history.revert_blockers(model, touching))
        return admitted - blocked

    class Meta:
        abstract = True
        base_manager_name = "_angee_base"

    def revert_subjects(self) -> list[Any]:
        """Rows whose derived state re-runs after a revert; ordinary rows have none."""

        return []
