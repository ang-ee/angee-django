"""Checklists: the items a model declares and the results recorded against them.

A model composing :class:`ChecklistMixin` declares its :meth:`~ChecklistMixin.checklist`,
ordered categories and items that composed donors extend through ``super()``,
and the content token its results are compared with
(:meth:`~ChecklistMixin.checklist_revision_expression`). A :class:`ChecklistResult`
is one append-only outcome for one item on one record: its status, its detail and
the record's token when it was recorded. Its evidence is one
:class:`ChecklistEvidence` link per record that produced it.

**Read.** A result shows when its declared ``checklists/result#read`` admits
the reader.
The addon that owns a checklist type declares the type's ``record``-backed
relation on ``checklists/result`` and ``parent``-backed relation on
``checklists/evidence``. Cited sources retain their own read gates. The latest result per
item wins, so an unreadable latest result shows nothing, never an older
readable one.

**Status.** Results are recorded, never derived: computable readiness stays a
verb-eligibility condition. One SQL rule assesses items, categories and the
record (:class:`angee.checklists.managers.ChecklistStatuses`); cells, filters,
counts and the record projection read it. A content change, as the model's
token defines it, makes passed and not-applicable results unresolved; risks
and conflicts stay visible. A result whose key left the checklist still counts
while it is a risk, a conflict or unresolved. A model whose token changes reach
a refresh keeps the rule's answer per record (:class:`ChecklistState`), which
its cells, filters, counts and node projection read instead.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from functools import cached_property
from operator import attrgetter
from typing import Any, ClassVar, Self

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from rebac import current_actor, current_evaluator, generic_target
from rebac.field_backing import canonical_model
from rebac.resources import model_resource_type

from angee.base.fields.relations import RetainedGenericRelation
from angee.base.fields.state import StateField
from angee.base.models.append_only import AppendOnlyModel
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel, AngeeModel
from angee.base.models.derived import DerivedFrom
from angee.base.models.merge_references import MergePolicy
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.permissions import declared_rebac_definition
from angee.base.prefetch import ReaderBatch, ReaderMemo
from angee.base.refs import RecordRef, record_view_refs
from angee.checklists.contracts import (
    MARK_CODES,
    SWITCHED_OFF,
    Checklist,
    ChecklistFinding,
    ChecklistStatus,
    ChecklistWait,
)
from angee.checklists.managers import (
    ChecklistAssessment,
    ChecklistEvidenceManager,
    ChecklistResultManager,
    ChecklistStateManager,
    recording,
)

_READER = ReaderMemo("_checklist_reader_answers")


class _ListedPage:
    """One reader's listed rows, so what a row shows beside its statuses is read once for all of them.

    Assessments admit citations once for the page. Waits are read only when a
    row asks for them.
    """

    def __init__(
        self, model: type[ChecklistMixin], records: Sequence[ChecklistMixin], reader: Any,
        assessments: Mapping[Any, ChecklistAssessment],
    ) -> None:
        self.model = model
        self.records = records
        self.reader = reader
        self.assessments = assessments
        self.scope = current_evaluator()

    @cached_property
    def waiting(self) -> Mapping[Any, Mapping[str, ChecklistWait]]:
        return self.model.checklist_waiting_page(self.records, actor=self.reader)


class ChecklistMixin(models.Model):
    """A model whose rows carry a declared checklist and its recorded results.

    Compose it before the model base, on the topmost REBAC-typed MTI ancestor
    the results key on, and declare the type's ``record``-backed relation on
    ``checklists/result`` with its permission arms
    (:meth:`ChecklistResult.check`). A child may declare the checklist the
    ancestor's rows carry when the child owns the content: the hooks are read on
    the queried model.
    """

    checklist_results = RetainedGenericRelation(
        "checklists.ChecklistResult",
        content_type_field="parent_content_type",
        object_id_field="parent_object_id",
    )
    """The row's results, for queries; deleting the row deletes them through their owner's teardown."""
    _checklist_page = ReaderBatch("_remember_checklist_page")
    """Each listed row's assessed status, and the page they share for what else a row shows."""
    checklist_state_kept: ClassVar[bool] = False
    """Whether every change of this model's content token reaches :meth:`ChecklistStateManager.refresh`.

    A model that sets it keeps a :class:`ChecklistState` per record, and its
    statuses, filters, counts and node projection read that state instead of
    assessing each record again. The state can lag a change of the token until
    the refresh reaches the record. ``ChecklistRunSubject`` sets it: its refresh
    and its sweep are that reach.
    """

    class Meta:
        """Abstract checklist composition."""

        abstract = True

    @classmethod
    def checklist(cls) -> Checklist:
        """Return this model's checklist; donors extend it through ``super()``.

        It declares the codes of the selection's marks for every item
        (:data:`~angee.checklists.contracts.MARK_CODES`); no donor declares them
        again.
        """

        return Checklist().extend(codes={None: MARK_CODES})

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression | None:
        """Return the record's content token as an SQL expression over its own rows.

        Results are compared with it by equality: an opaque string covering the
        content the checks read, excluding lifecycle and audit stamps, and the
        versions of their logic (:attr:`Checklist.logic_digest`) when the
        checklist declares any. A model with a non-empty checklist must declare
        a token (``checklists.E005``).
        """

        return None

    @classmethod
    def checklist_selection_expression(cls) -> models.Expression | None:
        """Return what decides which of the record's items run, as one SQL JSON value per record, or ``None``.

        The selection's inputs, such as the checks a company switched off and a
        supplier's own settings, read from wherever they are kept. They stay out
        of the content token: :meth:`checklist_switched_off` turns them into the
        items switched off, which are marked instead of checked, so switching an
        item off or on reaches that item alone. Use a JSON column, or a
        ``JSONObject`` of scalars: SQLite nests a JSON column inside
        ``JSONObject`` as text. ``None``, the default, switches nothing off.
        """

        return None

    @classmethod
    def checklist_switched_off(cls, selection: Any) -> Mapping[str, Iterable[str]]:
        """Return the items ``selection`` switches off, by key, each with the codes that say why.

        The model's rule over the value :meth:`checklist_selection_expression`
        read: it reads nothing else, so the records of a page or a sweep are
        assessed from one statement. Each key is a declared item and each code
        one the checklist declares for it. Nothing is switched off by default.
        Callers read it through :meth:`checklist_marks`.
        """

        del selection
        return {}

    @classmethod
    def checklist_marks(cls, selection: Any) -> dict[str, list[str]]:
        """Return the marks ``selection`` calls for: each switched-off item's mark codes, in declared order.

        A mark's codes are ``switched_off`` and then the rule's
        (:meth:`checklist_switched_off`), each once and in the order the
        checklist declares them for the item, so one selection always calls for
        the same codes. The stored checklist state keeps this answer, and a
        refresh compares it, so a change of the value or of the rule reaches the
        records it concerns. Raises ``ValueError`` for an item or a code the
        checklist does not declare.
        """

        checklist = cls.checklist()
        switched_off = {key: set(codes) for key, codes in cls.checklist_switched_off(selection).items()}
        if undeclared := sorted(set(switched_off) - set(checklist.keys)):
            raise ValueError(f"{cls._meta.label}.checklist_switched_off() names undeclared items {undeclared!r}.")
        marks: dict[str, list[str]] = {}
        for key in checklist.keys:
            if key not in switched_off:
                continue
            declared = checklist.item_codes(key)
            if unknown := sorted(switched_off[key] - set(declared)):
                raise ValueError(
                    f"{cls._meta.label}.checklist_switched_off() gives item {key!r} undeclared codes {unknown!r}.",
                )
            reasons = switched_off[key] - set(MARK_CODES)
            marks[key] = [SWITCHED_OFF, *(code for code in declared if code in reasons)]
        return marks

    def checklist_switched_off_items(self) -> dict[str, list[str]]:
        """Read which of this record's items its selection switches off now, each with its mark's codes.

        Read as configuration, under a named system context; empty for a model
        that declares no selection. :meth:`ChecklistResultManager.select`
        records the marks.
        """

        return _result_model().objects.switched_off_items(self)

    @classmethod
    def checklist_closed_expression(cls) -> models.Expression | None:
        """Return whether a record's checklist is closed, as an SQL boolean over its own rows, or ``None``.

        A closed record's results are history: they read as they were recorded,
        not compared with its content token, so a record decided on its checks
        keeps them after a change of its token. ``None``, the default, closes
        no record.
        """

        return None

    def checklist_finding(self, key: str, *, actor: Any) -> ChecklistFinding:
        """Return the finding for one declared item, from this record's stored facts.

        The rule of one item. It only reads, scoping its reads by ``actor``, and
        returns ``unresolved`` with the reason in ``detail`` when the item cannot
        be judged yet. Its caller records the finding, so the checklist stays
        recorded, never derived. A model whose items are evaluated implements it.
        """

        raise NotImplementedError(f"{type(self).__name__} must implement checklist_finding().")

    def checklist_waiting(self, *, actor: Any) -> Mapping[str, ChecklistWait]:
        """Say which items wait on a person, by item key, as ``actor`` may know it.

        The checklist knows results, not what stands behind an unresolved one. A
        record whose items can wait on a person, on an open question say, names
        here what each waits on; its reader's page then says "needs your answer"
        or "waiting for" beside the item instead of a bare unresolved. None wait
        by default.
        """

        del actor
        return {}

    @classmethod
    def checklist_waiting_page(
        cls, records: Sequence[Self], *, actor: Any,
    ) -> Mapping[Any, Mapping[str, ChecklistWait]]:
        """Answer :meth:`checklist_waiting` for each of ``records``, by primary key.

        A list asks this once for the rows it shows. A model that can read the
        waits of many records together overrides it; the default asks each
        record in turn.
        """

        return {record.pk: record.checklist_waiting(actor=actor) for record in records}

    def checklist_record(
        self,
        key: str,
        status: str,
        detail: str = "",
        *,
        evidence: Iterable[models.Model] = (),
        revision: str | None = None,
        codes: Iterable[str] = (),
    ) -> ChecklistResult:
        """Record one result for item ``key`` under the ambient actor; see :meth:`ChecklistResultManager.record`.

        ``revision`` is the token the finding was evaluated at; the recorder
        refuses it when the record has moved on. ``codes`` are the finding's
        codes, each declared for the item.
        """

        return _result_model().objects.record(
            self, key, status, detail, evidence=evidence, revision=revision, codes=codes,
        )

    def checklist_revision(self) -> str | None:
        """Capture the canonical revision in the snapshot used for evaluation."""
        return _result_model().objects.revision(self)

    def checklist_record_batch(
        self, *, revision: str | None, results: Iterable[ChecklistFinding],
    ) -> tuple[ChecklistResult, ...]:
        """Publish all evaluated findings atomically if their revision remains current."""
        return _result_model().objects.record_batch(self, revision=revision, results=results)

    def checklist_assessment(self) -> ChecklistAssessment:
        """Read the current checklist for the ambient actor."""
        return _result_model().objects.assess(self)

    def _checklist_projection(self) -> ChecklistAssessment:
        """Reuse a page's assessment only for its GraphQL reader."""
        page = self._listed_checklist_page(current_actor())
        return page.assessments[self.pk] if page is not None else self.checklist_assessment()

    def _listed_checklist_page(self, reader: Any) -> _ListedPage | None:
        page = _READER.get(self, "page", reader)
        scope = current_evaluator()
        return page if scope is not None and isinstance(page, _ListedPage) and page.scope is scope else None

    def _checklist_waits(self) -> Mapping[str, ChecklistWait]:
        """What this row's items wait on for the reader: from the page's one read, or read for this row."""
        reader = current_actor()
        page = self._listed_checklist_page(reader)
        if isinstance(page, _ListedPage):
            return page.waiting.get(self.pk, {})
        return self.checklist_waiting(actor=reader)

    @classmethod
    def _remember_checklist_page(cls, records: Sequence[Self], reader: Any) -> None:
        """Read this page coherently and remember each answer only for its reader."""
        if current_evaluator() is not None and all(
            record._listed_checklist_page(reader) is not None for record in records
        ):
            return
        assessments = _result_model().objects.assess_page(cls, [record.pk for record in records], actor=reader)
        page = _ListedPage(cls, records, reader, assessments)
        for record in records:
            _READER.remember(record, "page", reader, page)


def _result_model() -> type[ChecklistResult]:
    model = apps.get_model("checklists", "ChecklistResult")
    assert issubclass(model, ChecklistResult)
    return model


class ChecklistResult(ParentAccessMixin, AppendOnlyModel, AuditMixin, RecordRefMixin, AngeeDataModel, concrete=True):
    """One recorded outcome of one checklist item on one parent.

    The ``parent`` generic foreign key stores :func:`rebac.generic_target`; the
    target type's addon declares the relation authorizing this parent
    (``permissions.zed``). ``revision`` is the parent's content token when the
    result was recorded. ``codes`` are the finding's codes, each declared for the
    item when it was recorded; no status reads them. A result whose first code is
    a mark's was recorded by the record's selection (:attr:`is_mark`), and one
    restored when its item was switched on again names its original in
    ``restored_from``. Rows are append-only: the
    latest row per item is its result. Merging the parent keeps the rows on the
    merged parent; deleting the parent, or any parent a result has as evidence,
    deletes the results through
    :meth:`ChecklistResultManager.delete_for_record` and
    :meth:`~ChecklistResultManager.delete_supported_by`.
    """

    system_written = ('create', 'update', 'delete')
    parent_permissions = {"read": "read"}
    parent_bounded_only = True
    system_write_reasons = (
        "checklists.record",
        "checklists.select",
        "checklists.delete",
    )
    binding_fields = ("parent_content_type", "parent_object_id")

    sqid_prefix = "ckr_"
    record_ref_name = "parent"
    merge_policy = MergePolicy.KEEP

    parent_content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, related_name="+")
    parent_object_id = models.PositiveBigIntegerField()
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    key = models.CharField(max_length=100)
    status = StateField(choices_enum=ChecklistStatus, status_display="pill")
    detail = models.TextField(blank=True, default="")
    revision = models.CharField(max_length=255, blank=True, default="")
    codes = models.JSONField(default=list, db_default=[], blank=True)
    restored_from = models.ForeignKey(
        "self", null=True, blank=True, default=None, on_delete=models.DO_NOTHING, related_name="+", editable=False,
    )
    """The earlier result this one restores at its token, when its item was switched on again.

    A restored result has its original's record and a copy of each of its
    evidence links, so whatever deletes the original deletes it in the same
    pass; the deletion collector reads nothing more for it.
    """

    objects = ChecklistResultManager()

    class Meta:
        """Django model options for a checklist result."""

        abstract = True
        ordering = ("-created_at", "-id")
        rebac_resource_type = "checklists/result"
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id", "key", "created_at")),)

    def __str__(self) -> str:
        """Return a readable label for Django displays."""

        return f"{self.key}: {self.status}"

    @property
    def is_mark(self) -> bool:
        """Whether the selection recorded this result, not a check: its first code is a mark code.

        Only :meth:`ChecklistResultManager.select` writes ``switched_off`` or
        ``switched_on`` (:data:`~angee.checklists.contracts.MARK_CODES`); a
        finding carrying either is refused.
        """

        return bool(self.codes) and self.codes[0] in MARK_CODES

    def require_parent(self) -> models.Model:
        """Both the result and its evidence need a live canonical target."""
        parent = self.parent
        if parent is None:
            raise ValidationError({"parent": "The checklist parent must exist."})
        return parent

    def change_related_records(self) -> tuple[RecordRef, ...]:
        """A recorded result changes its parent's reads, including the views its parent inherits."""

        return record_view_refs(self.record_ref)

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Keep the result's existing parent pair as its canonical, immutable parent; insert through the recorder only.

        The recorder (:meth:`ChecklistResultManager.record`, ``record_batch``)
        is the one insert path, so every result reaches its record's stored
        state; a save, a bulk insert or a fixture load of a result is refused.
        """

        super().validate_persistence(previous, fields=fields, reason=reason)
        if previous is None:
            target = generic_target(self.require_parent(), using=self._state.db)
            if (self.parent_content_type_id, self.parent_object_id) != (target.content_type.pk, target.object_id):
                raise ValidationError({"parent": "A result must use its parent's canonical identity."})
            if not recording.get():
                raise PermissionDenied(
                    "A checklist result is inserted only by its recorder (ChecklistResultManager.record or "
                    "record_batch), so its record's stored checklist state follows it.",
                )

    @classmethod
    def teardown_for_target(cls, target: models.Model) -> None:
        """Delete a deleted parent's results and their evidence links, whoever deletes the parent."""

        cls.objects.delete_for_record(target)

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Require declared checklists, and the edge's declared target types, to agree.

        A checklist type composes :class:`ChecklistMixin` on its canonical model
        and declares a ``parent``-backed relation for it; each declared target
        composes the mixin. Each model with items declares unique keys, known
        categories and a content token. Compiled declarations are read, so the
        check also runs before database provisioning.
        """

        errors = super().check(**kwargs)
        owners: set[type[models.Model]] = set()
        for model in sorted(cls._meta.apps.get_models(), key=attrgetter("_meta.label")):
            if not issubclass(model, ChecklistMixin):
                continue
            errors.extend(_checklist_errors(model))
            owner = canonical_model(model)
            if owner is not None and issubclass(owner, ChecklistMixin):
                owners.add(owner)
                continue
            errors.append(
                checks.Error(
                    f"{model._meta.label} composes ChecklistMixin, but its results key on "
                    + (f"{owner._meta.label}, which does not." if owner else "no REBAC type."),
                    hint="Compose ChecklistMixin on the topmost REBAC-typed MTI ancestor.",
                    obj=model,
                    id="checklists.E001",
                )
            )
        declared = set(cls.declared_target_models(definition_for=declared_rebac_definition).values())
        for owner in sorted(owners - declared, key=attrgetter("_meta.label")):
            errors.append(
                checks.Error(
                    f"{owner._meta.label} composes ChecklistMixin, but {model_resource_type(cls)} declares no "
                    f"relation for {model_resource_type(owner)}.",
                    hint="Declare the type's `parent`-backed relation and permission arms "
                    "in the owning addon's permissions.extends.zed.",
                    obj=owner,
                    id="checklists.E002",
                )
            )
        for target in sorted(declared - owners, key=attrgetter("_meta.label")):
            errors.append(
                checks.Error(
                    f"{model_resource_type(cls)} declares a relation for {model_resource_type(target)}, but "
                    f"{target._meta.label} does not compose ChecklistMixin.",
                    hint="Compose ChecklistMixin on the model, or remove the relation.",
                    obj=cls,
                    id="checklists.E003",
                )
            )
        return errors


def _checklist_errors(model: type[ChecklistMixin]) -> list[checks.CheckMessage]:
    """Validate one model's composed checklist declaration."""

    if model._meta.abstract:
        return []
    checklist = model.checklist()
    errors: list[checks.CheckMessage] = [
        checks.Error(
            f"{model._meta.label}.checklist(): {problem}.",
            hint="Give every item and category a unique key, every item a declared category, every code "
            "a lowercase identifier declared once for a declared item, and every logic version a positive "
            "integer under its addon's app label.",
            obj=model,
            id="checklists.E004",
        )
        for problem in checklist.problems()
    ]
    if checklist.items and model.checklist_revision_expression() is None:
        errors.append(
            checks.Error(
                f"{model._meta.label} declares checklist items but no checklist_revision_expression().",
                hint="Return the record's content token, the string its results are compared with.",
                obj=model,
                id="checklists.E005",
            )
        )
    if model.checklist_selection_expression() is not None and checklist.items and not set(MARK_CODES) <= set(
        checklist.codes.get(None, ()),
    ):
        errors.append(
            checks.Error(
                f"{model._meta.label} declares a selection, but its checklist() does not declare the marks' codes "
                f"{sorted(MARK_CODES)!r}.",
                hint="Extend the checklist ChecklistMixin.checklist() returns, through super().",
                obj=model,
                id="checklists.E006",
            )
        )
    return errors


class ChecklistEvidence(DerivedFrom, concrete=True):
    """One retained link from a checklist result to a record that produced it.

    ``parent`` binds the checked record, through its canonical identity. The
    recording addon declares its parent-backed permissions on
    ``checklists/evidence``. ``record`` retains the source evidence identity;
    the recorder must be able to read that source before recording it. Native
    field gates withhold both identity columns from readers who cannot read the
    source, including on retained results and reverse-relation reads.

    Deleting an evidence record deletes every result it supports, whatever its
    other links: the result must not outlive the evidence supporting it. The
    item then reads as it did before the result was recorded.
    """

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "checklists.record_evidence",
        "checklists.select",
        "checklists.delete",
    )
    binding_fields = ("result", "content_type", "object_id", "parent_content_type", "parent_object_id")
    record_ref_name = "record"
    accepts_any_record_target = True
    record_identity_read = True

    sqid_prefix = "cke_"

    result = models.ForeignKey("checklists.ChecklistResult", on_delete=models.CASCADE, related_name="evidence")
    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")

    objects = ChecklistEvidenceManager()

    class Meta:
        """Django model options for a checklist evidence link."""

        abstract = True
        ordering = ("id",)
        rebac_resource_type = "checklists/evidence"
        indexes = (
            models.Index(fields=("content_type", "object_id")),
            models.Index(fields=("parent_content_type", "parent_object_id")),
        )
        constraints = (
            models.UniqueConstraint(
                fields=("result", "content_type", "object_id"),
                name="%(app_label)s_evidence_unique",
            ),
        )

    def __str__(self) -> str:
        """Return a readable label for Django displays."""

        return f"{self.result_id}<-{self.content_type_id}:{self.object_id}"

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Bind new evidence to its result's canonical parent on every insert path."""

        super().validate_persistence(previous, fields=fields, reason=reason)
        if previous is not None:
            return
        # The persisted result owns this immutable parent, not a caller's cached instance.
        result = _result_model()._base_manager.using(self._state.db).get(pk=self.result_id)
        parent = result.require_parent()
        target = generic_target(parent, using=self._state.db)
        supplied = (self.parent_content_type_id, self.parent_object_id)
        if supplied != (None, None) and supplied != (target.content_type.pk, target.object_id):
            raise ValidationError({"parent": "Evidence must use its result's canonical parent."})
        self.parent = parent

    @classmethod
    def teardown_for_target(cls, target: models.Model) -> None:
        """Delete the results ``target`` is evidence of, with all their links, whoever deletes ``target``."""

        _result_model().objects.delete_supported_by(target)


class ChecklistState(AngeeModel, concrete=True):
    """One record's checklist as the status rule last assessed it, for one checklist model.

    Kept for the models that set :attr:`ChecklistMixin.checklist_state_kept`.
    It is the rule's answer for a reader who may read every result, stored at the
    content token ``revision``: the record's summary, each category, the first
    blocking item not yet passed, completion, and each declared item's status and
    staleness. ``checklist_type`` names the model whose checklist and token were
    read: a multi-table child that declares further items has a state of its own
    beside its parent's, on the same row. ``digest`` is that declaration's
    :attr:`~angee.checklists.contracts.Checklist.digest`, which carries the
    rule's version too.

    ``marks`` are the marks the record's selection called for when it was
    assessed (:meth:`ChecklistMixin.checklist_marks`), as ``revision`` is the
    token, and ``unapplied`` names the items whose latest result does not
    follow them yet: ``"off"`` for an item switched off that lacks its mark at
    the token, ``"on"`` for an item switched on whose latest result is still its
    ``switched_off`` mark, and ``"check"`` for one whose ``switched_on`` mark
    stands until its check records. No status reads either; ``complete`` holds
    only when nothing is unapplied, so the refresh owner takes the record: it
    applies ``"off"`` and ``"on"`` whatever runs are open, and starts the check
    of a ``"check"`` item once no run is open at the token.

    A record has a state exactly when it has results. The state is derived from
    results: kept by the result writers (recording and deleting results update
    it in their own transaction) and by the refresh, through which a change of
    the token or the selection reaches it (:meth:`ChecklistStateManager.refresh`), and rebuilt
    from results by ``manage.py checklist_states``. Lists, filters, counts, the
    node projection and in-flight read it, so they lag a change of the token
    until the refresh; gates read the record's own assessment.

    Internal to checklists: no sqid, no GraphQL surface, no REBAC resource type.
    It is read only as a subquery of a reader's record queryset, so whoever reads
    the record reads its state.
    """

    parent_content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, related_name="+")
    parent_object_id = models.PositiveBigIntegerField()
    checklist_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, related_name="+")
    digest = models.CharField(max_length=64)
    revision = models.CharField(max_length=255, null=True, blank=True)
    closed = models.BooleanField(default=False)
    status = StateField(choices_enum=ChecklistStatus)
    next_blocking = models.CharField(max_length=100, null=True, blank=True)
    complete = models.BooleanField(default=False)
    categories = models.JSONField(default=dict)
    items = models.JSONField(default=dict)
    stale = models.JSONField(default=dict)
    marks = models.JSONField(default=dict, db_default={})
    unapplied = models.JSONField(default=dict, db_default={})

    objects = ChecklistStateManager()

    class Meta:
        """Django model options for a stored checklist state."""

        abstract = True
        constraints = (
            models.UniqueConstraint(
                fields=("parent_content_type", "parent_object_id", "checklist_type"),
                name="%(app_label)s_state_unique",
            ),
        )

    def __str__(self) -> str:
        """Return a readable label for Django displays."""

        return f"{self.parent_content_type_id}:{self.parent_object_id}: {self.status}"

    @classmethod
    def change_batch_targets(cls, instances: Iterable[Any], *, update_fields: Iterable[str]) -> Iterable[models.Model]:
        """The checked records whose shown state a refresh changed, as their own checklist model's rows.

        Their readers' lists show the state, so each is published as a full
        update of its record; the state itself is no feed.
        """

        del update_fields
        by_type: dict[int, set[Any]] = {}
        for state in instances:
            by_type.setdefault(state.checklist_type_id, set()).add(state.parent_object_id)
        records: list[models.Model] = []
        for content_type_id, object_ids in sorted(by_type.items()):
            model = ContentType.objects.get_for_id(content_type_id).model_class()
            if model is not None:
                records.extend(model._base_manager.filter(pk__in=sorted(object_ids)).order_by("pk"))
        return records
