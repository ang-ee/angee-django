"""The proposal and the evidence accompanying one question."""

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from inspect import signature
from typing import Annotated, Any, cast

from django.apps import apps
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models
from django.template.defaultfilters import yesno
from django.utils.translation import pgettext
from pydantic import (
    MISSING,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    InstanceOf,
    JsonValue,
    TypeAdapter,
    ValidationInfo,
    model_validator,
)
from rebac import RebacMixin, actor_context
from rebac.schema.walker import field_gated_actions

from angee.base.fields.state import StateField
from angee.base.models.identity import instances_from_public_ids, public_id_for
from angee.base.permissions import effective_rebac_definition, require_rebac_queryset
from angee.base.refs import generic_pointer_model
from angee.base.validators import SavedRow
from angee.decisions.mixins import DecisionTargetMixin
from angee.graphql.data.metadata import data_resource_contributions
from angee.graphql.schema import schema_parts_for
from angee.provenance.evidence import (
    EvidenceFact,
    EvidenceReference,
    FactAuthority,
    ReferenceAdmissionDenied,
    current_reference_policy,
)


class DecisionRecordReference(EvidenceReference):
    """A public evidence identity with optional tab/search navigation.

    ``page`` retains the source page; the target addon's ``search`` keys select
    that page in its record view.
    """

    label: str = ""
    tab: str | None = None
    page: int | None = None
    search: dict[str, str | None] = {}


def title_case(name: str) -> str:
    """A fact value's key as the card writes it: camelCase and ``-_./:`` split into words, each capitalised.

    The web card's ``titleCase`` (``@angee/ui``), so ``due_date`` and ``dueDate`` both
    read "Due Date".
    """
    spaced = re.sub(r"[-_./:\s]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name))
    return re.sub(r"\b\w", lambda letter: letter.group(0).upper(), spaced, flags=re.ASCII)


EMPTY_VALUE = "—"
"""How an absent value reads: ``@angee/ui``'s ``EMPTY_VALUE``, the one placeholder the card writes too."""


def _value_text(value: JsonValue) -> str:
    if isinstance(value, list):
        return "; ".join(_value_text(item) for item in value)
    if isinstance(value, dict):
        return " · ".join(
            f"{title_case(name)} {_value_text(item)}" for name, item in value.items() if item not in (None, "")
        )
    if isinstance(value, bool):
        return str(yesno(value))
    return EMPTY_VALUE if value is None else str(value)


class DecisionFact(EvidenceFact):
    """One labelled value the card shows beside a question, with its authority and evidence.

    A fact whose ``columns`` name its column headings, one or more, is a **table**
    (:attr:`is_table`): its ``value`` is a list of rows, each a list of exactly one
    cell per heading, and a cell is a string, a finite number, a boolean or null. A
    table names no ``widget`` and no widget ``row``. Every other fact is plain,
    ``columns`` ``None``, and its stored form carries no ``columns`` key, so a context
    stored before tables existed reads unchanged. A table is one fact with one
    evidence list: a reader is shown it whole or not at all (``Decision.facts_for``).
    A table with no rows reads :data:`EMPTY_VALUE` under its headings, wherever it is
    shown: the card, the mail's ``table`` block and :meth:`as_text`. Its author caps its
    rows, writes its headings and formats its cells in the reader's language: a number
    reads as it is given.
    """

    evidence: tuple[DecisionRecordReference, ...] = ()
    widget: str | None = None
    row: dict[str, JsonValue] = Field(default_factory=dict)
    columns: Annotated[tuple[str, ...], Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @property
    def is_table(self) -> bool:
        """Whether this fact is a table: it names its column headings."""
        return self.columns is not None

    @property
    def authority_note(self) -> str:
        """What to say of this fact when its value is not the source's, in the active language; ``""`` else.

        A phrase that starts a line naming the facts it holds for: "Set by a person" for a value a person
        stated, whether they changed it or kept it, and "Not confirmed" for one read or derived that nobody
        has confirmed. A value stays a value; where it came from is said beside it, never inside it. One
        phrase per :class:`~angee.provenance.evidence.FactAuthority` member: a new member fails here, and the
        decisions tests that read every member, until it has its phrase. The card says the same words (its
        ``context.correction`` and ``context.unverified``). The phrases are gettext strings, and no catalog
        ships, so they read in English until a deployment provides one.
        """
        return {
            FactAuthority.SOURCE: "",
            FactAuthority.CORRECTION: pgettext("decision fact authority", "Set by a person"),
            FactAuthority.UNVERIFIED: pgettext("decision fact authority", "Not confirmed"),
        }[self.authority]

    @model_validator(mode="after")
    def validate_table(self) -> "DecisionFact":
        if self.columns is None:
            return self
        if self.widget is not None or self.row:
            raise ValueError("A table fact names no widget and no widget row.")
        if not isinstance(self.value, list):
            raise ValueError("A table fact's value is a list of rows, each a list of cells.")
        for row in self.value:
            if not isinstance(row, list):
                raise ValueError("A table fact's value is a list of rows, each a list of cells.")
            if len(row) != len(self.columns):
                raise ValueError(f"Each row of a table fact holds {len(self.columns)} cells, one per column.")
            if any(isinstance(cell, (list, dict)) or (isinstance(cell, float) and not math.isfinite(cell))
                   for cell in row):
                raise ValueError("A table cell is a string, a finite number, a boolean or null.")
        return self

    def as_text(self) -> str:
        """The value as one line of text.

        A plain value as the card's ``FactValue`` writes it without a widget: a list
        joined by ``;``, an object as ``Key value`` pairs joined by `` · `` (its keys by
        :func:`title_case`, its empty members left out), a boolean as Django's ``yesno``
        in the active language, a ``None`` inside a list as :data:`EMPTY_VALUE`. A
        table, which the card draws as a table, as its own text form: its rows
        (:meth:`text_rows`) joined by ``;``, each its cells joined by `` · ``, without its
        headings, or :data:`EMPTY_VALUE` when it has none. A fact a widget reads gives its
        bare value: its ``row`` is the widget's context, which only the widget reads, and no
        widget declares a text form yet.
        """
        if self.is_table:
            return "; ".join(" · ".join(row) for row in self.text_rows()) or EMPTY_VALUE
        return _value_text(self.value)

    def text_rows(self) -> list[list[str]]:
        """A table's rows with each cell as text, as :meth:`as_text` writes a value; only a table has rows."""
        if not self.is_table:
            raise ValueError("Only a table fact has rows.")
        return [[_value_text(cell) for cell in row] for row in cast(list[list[JsonValue]], self.value)]


def fact_runs(facts: Iterable[DecisionFact]) -> list[DecisionFact | list[DecisionFact]]:
    """``facts`` in order, as a reader is shown them: each run of consecutive plain facts one list, each table alone.

    The one grouping rule a question's facts are drawn by. Its twin is the card's run grouping in
    ``decisions/web/src/DecisionContext.tsx``, which draws a run as one grid.
    """
    runs: list[DecisionFact | list[DecisionFact]] = []
    for fact in facts:
        last = runs[-1] if runs else None
        if fact.is_table:
            runs.append(fact)
        elif isinstance(last, list):
            last.append(fact)
        else:
            runs.append([fact])
    return runs


class DecisionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    reason: str = ""
    facts: tuple[DecisionFact, ...] = ()
    references: tuple[DecisionRecordReference, ...] = ()

    def records(self) -> tuple[DecisionRecordReference, ...]:
        return self.references + tuple(ref for fact in self.facts for ref in fact.evidence)


class SetValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    # Mypy lacks PEP 661 sentinel types; Pydantic requires this exact omittable union.
    set: JsonValue | MISSING = MISSING  # type: ignore[valid-type]


class ChooseOptions(BaseModel):
    """How a value left to the answerer is offered: the relation picker's ``filter``, and the ``initial`` value.

    ``initial`` is the value the answerer starts from, which they keep or change; it
    is decoded at ask time as a ``set`` value is. An answer that leaves the field out
    takes it, and the verdict keeps it as answered (``Alternative.initial_values``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    # Keep Pydantic's sentinel out of the serialized JSON schema and omitted values.
    filter: dict[str, JsonValue] | MISSING = MISSING  # type: ignore[valid-type]
    initial: JsonValue | MISSING = MISSING  # type: ignore[valid-type]


class ChooseValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    choose: ChooseOptions


class CallMethod(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    call: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class RecordActions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    fields: dict[str, SetValue | ChooseValue] = Field(default_factory=dict)
    record: CallMethod | None = Field(default=None, exclude_if=lambda value: value is None)

    def named_model(self) -> type[models.Model] | None:
        """The model ``model`` names, or ``None`` when it names none."""
        try:
            return apps.get_model(self.model) if self.model else None
        except (LookupError, ValueError) as error:
            raise ValueError("Unknown action model.") from error

    def target_model(self, record: models.Model) -> type[models.Model]:
        """Keep canonical identity while naming a concrete action owner."""
        canonical = generic_pointer_model(type(record))
        target = self.named_model() or canonical
        if target._meta.abstract or generic_pointer_model(target) is not canonical:
            raise ValueError("The action model must share the concerned record's canonical identity.")
        return target

    def guard(self, record: models.Model, *, actor: Any) -> None:
        """Ask the called method's declared guard whether ``actor`` may call it with these arguments.

        The guard runs as ``actor`` and only reads. Its refusal, a
        ``PermissionDenied`` or ``ValidationError`` carrying a sentence written
        for that person, is raised as it is. An action that calls no method, or
        a method that declares no guard, asks nothing. Asking a question tests
        nobody: the caller that knows who will carry the action out asks here,
        on the record :meth:`resolve` admitted, before the act.
        """
        if self.record is None or not isinstance(record, DecisionTargetMixin):
            return
        name = record.decision_guards.get(self.record.call)
        if name is None:
            return
        with actor_context(actor):
            getattr(record, name)(**self.record.arguments)

    def resolve(
        self,
        record: models.Model,
        *,
        context: dict[str, Any],
        values: dict[str, JsonValue] | None = None,
    ) -> dict[str, Any]:
        """Validate the action owner and decode writes through its model fields.

        An unsaved ``record`` (:meth:`RecordCreate.new_record`) is one an answer would
        create: its fields are those its owner lets a create write, and a field whose
        write is gated per record is refused, since no record exists to ask. A
        ``choose`` field decodes the answer's value, or, when ``values`` is ``None``,
        the ``initial`` value it offers.
        """
        model = self.target_model(record)
        adding = record._state.adding
        if not isinstance(record, model):
            raise ValueError("Concern the concrete record named by the action model.")
        resources = [
            item.native_resource
            for parts in schema_parts_for(apps.get_app_config(model._meta.app_label)).values()
            for surface in parts.mutation
            for item in data_resource_contributions(surface)
            if item.model is model and item.native_resource is not None
        ]
        resolved = {}
        for name, operation in self.fields.items():
            try:
                field = model._meta.get_field(name)
            except FieldDoesNotExist as error:
                raise ValueError(f"Unknown field: {name}.") from error
            if not operation.model_fields_set:
                continue
            if (resources or field.many_to_many) and not any(
                name in (resource.insertable_fields if adding else resource.updatable_fields)
                for resource in resources
            ):
                raise ValueError(f"The record owner does not expose writes to {name}.")
            if field.one_to_many:
                raise ValueError(f"Set a scalar field or call its owner's method: {name}.")
            if not isinstance(field, models.Field):
                raise ValueError(f"Use an editable model field name: {field.name}.")
            if (
                field.auto_created
                or not (field.concrete or field.many_to_many)
                or field.name != name
                or field.primary_key
                or not field.editable
                or isinstance(field, StateField)
            ):
                raise ValueError(f"Use an editable model field name: {field.name}.")
            definition = effective_rebac_definition(model)
            permission = f"write__{name}"
            if adding and definition and permission in field_gated_actions(definition, "write"):
                raise ValueError(f"A record to create cannot carry {name}: its writes are gated per record.")
            if "actor" in context and definition and permission in field_gated_actions(definition, "write"):
                if not isinstance(record, RebacMixin):
                    raise ValueError(f"The record for {name} does not support actor scoping.")
                if not record.with_actor(context["actor"]).has_access(permission):
                    raise ValueError(f"The actor cannot write {name}.")
            if isinstance(operation, ChooseValue):
                if values is not None:
                    value = values[name]
                elif "initial" in operation.choose.model_fields_set:
                    value = operation.choose.initial
                else:
                    continue
            else:
                value = operation.set
            try:
                if field.is_relation:
                    if field.many_to_many:
                        identities = TypeAdapter(list[str]).validate_python(value, strict=True)
                    elif value is not None and not isinstance(value, str):
                        raise ValueError(f"Use a related record public id or null for {name}.")
                    elif value is None and not field.null:
                        raise ValueError(f"The field {name} cannot be null.")
                    else:
                        identities = [] if value is None else [value]
                    # Request construction validates shape; admission/application supply the read actor.
                    if "actor" not in context:
                        continue
                    related_model = field.related_model
                    if related_model is None:
                        raise ValueError(f"The related record model for {name} is unavailable.")
                    try:
                        queryset = require_rebac_queryset(related_model, actor=context["actor"])
                    except ImproperlyConfigured as error:
                        raise ValueError(f"The related record for {name} does not support actor scoping.") from error
                    policy = current_reference_policy() if context.get("reference", False) else None
                    if policy is not None:
                        queryset = policy.queryset(related_model, context["actor"], role="asking")
                    by_id = instances_from_public_ids(related_model, identities, queryset=queryset)
                    if by_id.keys() != set(identities):
                        raise ReferenceAdmissionDenied(f"The related record for {name} is absent or unreadable.")
                    related = [by_id[identity] for identity in identities]
                    context.get("related_records", []).extend(related)
                    decoded = tuple(related) if field.many_to_many else next(iter(related), None)
                    if not field.many_to_many and related:
                        field.run_validators(field.to_python(related[0].pk))
                else:
                    decoded = field.clean(value, record)
            except (ValidationError, TypeError) as error:
                raise ValueError(f"Invalid proposed value for {name}: {error}") from error
            resolved[name] = decoded
        if self.record:
            call = self.record.call
            if call == "delete" or not isinstance(record, DecisionTargetMixin) or call not in record.decision_methods:
                raise ValueError(f"Undeclared decision method: {call}.")
            bound = getattr(record, call, None)
            if not callable(bound):
                raise ValueError(f"Unknown decision method: {call}.")
            # The declared arguments must satisfy the method's signature: a method with
            # required parameters (``cancel(reason)``) is a valid decision call when the
            # proposal names them; binding refuses a missing or unknown argument.
            try:
                signature(bound).bind(**self.record.arguments)
            except TypeError as error:
                raise ValueError(f"Invalid arguments for {call}: {error}") from error
        return resolved


class RecordCreate(RecordActions):
    """A record an alternative would create (``Alternative.creates``): the concrete ``model`` and its fields.

    It calls no method. The asker creates it, through its own owner, from the values
    :meth:`RecordActions.resolve` decodes on :meth:`new_record`; decisions never saves it.
    """

    model: str = Field(min_length=1)
    record: None = Field(default=None, exclude=True)

    def new_record(self) -> models.Model:
        """An unsaved record of ``model``, for :meth:`RecordActions.resolve`."""
        model = self.named_model()
        if model is None or model._meta.abstract:
            raise ValueError("A record to create names a concrete model.")
        return model()


class OfferedItem(BaseModel):
    """One item an alternative offers its answerer to select: a record, or a typed item its asker names.

    ``key`` names the item within its alternative, and a verdict keeps the keys its
    answerer selected (``Decision.verdict_items``). A key is an identity, never a
    description: a reader who may not read the item is still shown its key.
    ``record`` is the record the item is. ``type`` says what kind of item it is in
    the asker's own vocabulary; decisions never reads it. ``label`` is how a reader
    is shown the item, and a record item without one reads as its record. An item
    names a record, a label or both. ``evidence`` names the records a typed item is
    drawn from or relates.

    A reader is shown an item only when they read every record it names
    (:meth:`records`); any other item is shown as its key alone
    (``Decision.proposal_for``), and they cannot select it (``Decision.decide``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(min_length=1, pattern=r"\S")
    record: DecisionRecordReference | None = None
    type: str = ""
    label: str = ""
    evidence: tuple[DecisionRecordReference, ...] = ()

    @model_validator(mode="after")
    def validate_named(self) -> "OfferedItem":
        if self.record is None and not self.label.strip():
            raise ValueError("An offered item names its record or its label.")
        return self

    def records(self) -> tuple[DecisionRecordReference, ...]:
        """Every record a reader must read to be shown this item: its own record, then its evidence."""
        return (*((self.record,) if self.record is not None else ()), *self.evidence)


class Alternative(BaseModel):
    """One answer a proposal offers: its label, its record actions, the items it offers and its outcome.

    An alternative that offers ``items`` asks its answerer, when chosen, which of them
    to select, none or all of them included. A proposal stored before items existed
    stores none, and an alternative without items stores no ``items`` key, so it
    reads and compares unchanged.

    ``creates`` names the records the alternative would create, each by a key of the
    asker's choosing, with the ``model`` it creates and its fields set or left to the
    answerer (``choose``, which may start from an ``initial`` value). An answer's
    values for them are keyed by that key, as values for a concerned record are by
    its public id; the asker creates the record from them (``RecordActions.resolve``
    on ``RecordCreate.new_record``). An alternative that creates nothing stores no
    ``creates`` key.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(min_length=1, pattern=r"\S")
    label: str = Field(min_length=1, pattern=r"\S")
    actions: dict[str, RecordActions] = Field(default_factory=dict)
    outcome: str = Field(min_length=1, pattern=r"\S")
    items: tuple[OfferedItem, ...] = Field(default=(), exclude_if=lambda value: not value)
    creates: dict[Annotated[str, Field(min_length=1, pattern=r"\S")], RecordCreate] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def validate_items(self) -> "Alternative":
        keys = [item.key for item in self.items]
        if len(keys) != len(set(keys)):
            raise ValueError("Offered item keys must be unique within their alternative.")
        return self

    def initial_values(self) -> dict[str, dict[str, JsonValue]]:
        """The ``initial`` value of each ``choose`` field this alternative offers, keyed as an answer's values are."""

        found: dict[str, dict[str, JsonValue]] = {}
        for identity, actions in self.targets():
            for name, operation in actions.fields.items():
                if isinstance(operation, ChooseValue) and "initial" in operation.choose.model_fields_set:
                    found.setdefault(identity, {})[name] = operation.choose.initial
        return found

    def targets(self) -> tuple[tuple[str, RecordActions], ...]:
        """The records this alternative writes, each keyed as an answer's values are: concerned, then created."""

        return (*self.actions.items(), *self.creates.items())


class DecisionProposal(BaseModel):
    """Alternatives are the sole source of actions and continuation outcomes."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    multiple: bool = False
    alternatives: tuple[Alternative, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_alternatives(self, info: ValidationInfo) -> "DecisionProposal":
        keys = [alternative.key for alternative in self.alternatives]
        if len(keys) != len(set(keys)):
            raise ValueError("Alternative keys must be unique.")
        # A validation context made for other validators (a workflow draft's {"actor": ...}) names no records.
        context: dict[str, Any] = info.context or {}
        concerned = context.get("records")
        if concerned is None:
            return self
        records = {public_id_for(generic_pointer_model(type(record)), record.pk): record for record in concerned}
        # Values are keyed by concerned record or record to create; the two keys never meet.
        for alternative in self.alternatives:
            for identity, actions in alternative.actions.items():
                if identity not in records:
                    raise ValueError(f"Unknown concerned record: {identity}.")
                actions.resolve(records[identity], context=context)
            for key, actions in alternative.creates.items():
                if key in records:
                    raise ValueError(f"A record to create is keyed apart from the concerned records: {key}.")
                actions.resolve(actions.new_record(), context=context)
        return self

    def records(self) -> tuple[DecisionRecordReference, ...]:
        """Every record the alternatives' offered items name (:meth:`OfferedItem.records`), in authored order."""
        return tuple(
            reference for alternative in self.alternatives for item in alternative.items for reference in item.records()
        )

    @staticmethod
    def answered(
        selected: Sequence[Alternative], values: Mapping[str, Mapping[str, JsonValue]] | None,
    ) -> dict[str, dict[str, JsonValue]]:
        """The values an answer gives the ``selected`` records: its own, then each ``initial`` it omits."""
        answered: dict[str, dict[str, JsonValue]] = {
            identity: dict(fields) for identity, fields in (values or {}).items()
        }
        for alternative in selected:
            for identity, fields in alternative.initial_values().items():
                answered[identity] = {**fields, **answered.get(identity, {})}
        return answered

    def choose(
        self,
        chosen: Sequence[str],
        *,
        values: dict[str, dict[str, JsonValue]] | None = None,
        items: Mapping[str, Sequence[str]] | None = None,
        record_models: Mapping[str, type[models.Model]] | None = None,
    ) -> tuple[Alternative, ...]:
        """Validate a verdict and return the chosen alternatives in authored order.

        ``items`` maps each chosen alternative that offers items to the distinct keys
        selected from them, none included; no other alternative takes a selection.
        Each returned alternative offers only the items selected from it, in authored
        order, so whoever reads an answer reads what its answerer kept. A ``choose``
        field the answer leaves out takes its ``initial`` value (:meth:`answered`).
        """
        if isinstance(chosen, (str, bytes)) or not chosen or any(not isinstance(key, str) for key in chosen):
            raise ValueError("Choose at least one alternative.")
        if len(chosen) != len(set(chosen)) or not self.multiple and len(chosen) != 1:
            raise ValueError("Choose distinct alternatives; this proposal permits one unless multiple is true.")
        if set(chosen) - {alternative.key for alternative in self.alternatives}:
            raise ValueError("The verdict contains an unknown alternative.")
        selected = tuple(alternative for alternative in self.alternatives if alternative.key in chosen)
        written: set[tuple[str, str]] = set()
        for alternative in selected:
            for identity, actions in alternative.targets():
                for name in actions.fields:
                    if not actions.fields[name].model_fields_set:
                        continue
                    if (identity, name) in written:
                        raise ValueError(f"Choose only one value for {name.replace('_', ' ')}.")
                    written.add((identity, name))
        chosen_fields = {
            (identity, name)
            for alternative in selected
            for identity, actions in alternative.targets()
            for name, operation in actions.fields.items()
            if isinstance(operation, ChooseValue)
        }
        supplied = {(identity, name) for identity, fields in (values or {}).items() for name in fields}
        if supplied - chosen_fields or set(values or {}) - {identity for identity, _ in chosen_fields}:
            raise ValueError("Supply values only for choose fields of chosen alternatives.")
        answered = self.answered(selected, values)
        if chosen_fields - {(identity, name) for identity, fields in answered.items() for name in fields}:
            raise ValueError("Supply a value for every chosen choose field.")
        for alternative in selected:
            for identity, actions in alternative.targets():
                model = actions.named_model() or (record_models or {}).get(identity)
                if model is None:
                    continue
                for name, operation in actions.fields.items():
                    if isinstance(operation, ChooseValue) and model._meta.get_field(name).many_to_many:
                        TypeAdapter(list[str]).validate_python(answered[identity][name], strict=True)
        selection = TypeAdapter(dict[str, list[str]]).validate_python({} if items is None else items)
        offering = {alternative.key: alternative for alternative in selected if alternative.items}
        if selection.keys() != offering.keys():
            raise ValueError("Select items for every chosen alternative that offers them, and for no other.")
        for key, keys in selection.items():
            if len(keys) != len(set(keys)) or set(keys) - {item.key for item in offering[key].items}:
                raise ValueError("Select distinct items the chosen alternative offers.")
        return tuple(
            alternative.model_copy(update={
                "items": tuple(item for item in alternative.items if item.key in selection[alternative.key]),
            }) if alternative.key in offering else alternative
            for alternative in selected
        )


class DecisionKind(BaseModel):
    """How one decision kind reads to a person: its label and a short description of what it asks.

    The addon that asks a kind declares it in ``ANGEE_DECISIONS_KINDS``, keyed by
    the kind exactly as it asks it, through its autoconfig's
    ``"ANGEE_DECISIONS_KINDS:append"``. A kind nobody declares reads as its key
    (``Decision.kind_label``). Checked at start-up (``decisions.E005``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str = Field(min_length=1, pattern=r"\S")
    description: str = ""

    @classmethod
    def declared(cls, kind: str) -> "DecisionKind | None":
        """The declaration of ``kind`` in ``ANGEE_DECISIONS_KINDS`` (checked at start-up), or ``None``."""
        found = settings.ANGEE_DECISIONS_KINDS.get(kind)
        if found is None:
            return None
        return cls.model_construct(label=found["label"], description=found.get("description", ""))


class DecisionRequest(BaseModel):
    """One immutable question with optional named assignees.

    ``assigned_only`` restricts answers to named people who remain eligible. An
    empty assignment retains an open question while nobody can act on it.

    ``due_at`` and ``remind_after`` are instants the asker supplies; decisions does no
    date arithmetic on them and they stay fixed once asked.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True, revalidate_instances="always")
    kind: str = Field(min_length=1, pattern=r"\S")
    records: tuple[SavedRow, ...] = Field(min_length=1)
    assignees: tuple[Any, ...] = ()
    assigned_only: bool = False
    proposal: DecisionProposal
    requester: Any = None
    context: InstanceOf[DecisionContext] = Field(default_factory=DecisionContext)
    due_at: AwareDatetime | None = None
    remind_after: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_proposal(self) -> "DecisionRequest":
        DecisionProposal.model_validate(self.proposal.model_dump(mode="json"), context={"records": self.records})
        return self
