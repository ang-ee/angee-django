"""Workflow publication, registered step contracts, and reader projections."""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from graphlib import CycleError
from typing import Annotated, Any, ClassVar, cast

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from pydantic import BaseModel, ConfigDict, Field, RootModel, TypeAdapter, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError
from rebac.schema import Schema

from angee.base.fields.text import ModelLabelField
from angee.base.form_spec import relation_positions
from angee.base.implementations import impl_registry
from angee.base.json_schema import materialize_schema, schema_nodes, validate, validator
from angee.base.models.base import AngeeModel
from angee.base.fields.relations import generic_pointer_model
from angee.base.serialization import canonical_json, canonical_json_sha256
from angee.provenance.evidence import EvidenceReference
from angee.workflows.bindings import (
    InputBinding,
    SourceBinding,
    ValueBinding,
)
from angee.workflows.graph import MAP_BODY_SUFFIX as MAP_BODY_SUFFIX
from angee.workflows.graph import BodyDeclaration, NodeDeclaration, ReadsAs, WorkflowGraph
from angee.workflows.graph import PlannedNode as PlannedNode
from angee.workflows.graph import ResultBinding as ResultBinding
from angee.workflows.graph import StepRow as StepRow
from angee.workflows.graph import declared_node_key as declared_node_key
from angee.workflows.graph import map_body_key as map_body_key
from angee.workflows.maps import Map
from angee.workflows.schemas import (
    compose_schema,
    embed_schema,
    schema_assignable,
    schema_at,
    union_schema,
    unmatched_properties,
)
from angee.workflows.states import (
    CANCELED_OUTCOME,
    DONE_OUTCOME,
    ERROR_OUTCOME,
    INPUT_SOURCE,
    INTERRUPTED_OUTCOME,
    ITEM_SOURCE,
    NodeKey,
    Outcome,
    StepRunStatus,
)
from angee.workflows.steps import EmptyOutput, Step, resolve_step

type Position = tuple[
    Annotated[float, Field(strict=True, allow_inf_nan=False)],
    Annotated[float, Field(strict=True, allow_inf_nan=False)],
]
type Layout = dict[NodeKey, Position]
_LAYOUT: TypeAdapter[Layout] = TypeAdapter(Layout)
"""Persisted node positions share one finite, two-coordinate shape."""
_ACTION: TypeAdapter[NodeKey] = TypeAdapter(NodeKey)
"""Blocked actions use the same stable identifier vocabulary as graph declarations."""


class ReferenceAdmissionRule(BaseModel):
    """One model permission, with explicit subject and top-level input opt-ins."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    permission: str = Field(strict=True, min_length=1)
    subject: bool = Field(default=False, strict=True)
    inputs: tuple[Annotated[str, Field(strict=True, min_length=1)], ...] = ()


class ReferenceAdmission(RootModel[dict[str, ReferenceAdmissionRule]]):
    """Trusted install policy, stored separately from a person's graph document."""

    @model_validator(mode="after")
    def canonical_models(self) -> ReferenceAdmission:
        normalized = {}
        for label, rule in sorted(self.root.items()):
            try:
                model = generic_pointer_model(apps.get_model(label))
            except (LookupError, ValueError) as error:
                raise ValueError(f"Unknown reference model {label!r}.") from error
            key = model._meta.label_lower
            if key in normalized:
                raise ValueError(f"Duplicate canonical reference model {key!r}.")
            normalized[key] = rule
        self.root = normalized
        return self

    @classmethod
    def checked(
        cls, value: Any, *, definition: Definition, subject_model: str, schema: Schema | None = None,
    ) -> ReferenceAdmission:
        """Validate the allow-list, effective permission and declared relation positions."""
        try:
            admission = cls.model_validate(value)
            for label, rule in admission.root.items():
                model = apps.get_model(label)
                if not issubclass(model, AngeeModel):
                    raise ValidationError(f"{label} has no reference admission contract.")
                model.validate_reference_permissions(rule.permission, schema=schema)
                if rule.subject and (
                    not subject_model or generic_pointer_model(apps.get_model(subject_model)) is not model
                ):
                    raise ValidationError(f"{label} is not the declared subject model.")
                for name in rule.inputs:
                    field = schema_at(
                        materialize_schema(definition.input_schema, annotations=frozenset({"relation"})), (name,),
                    )
                    relations = {
                        generic_pointer_model(apps.get_model(node["relation"]["resource"]))
                        for node in schema_nodes(field) if node.get("relation", {}).get("resource")
                    }
                    if model not in relations:
                        raise ValidationError(f"Input {name!r} does not declare a relation to {label}.")
            return admission
        except (PydanticValidationError, LookupError, ValueError) as error:
            raise ValidationError({"reference_admission": str(error)}) from error


def _has_path(value: Any, path: tuple[str | int, ...]) -> bool:
    """Whether a JSON value holds an item at ``path``."""
    for part in path:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and isinstance(part, int) and 0 <= part < len(value):
            value = value[part]
        else:
            return False
    return True


class Issue(BaseModel):
    """One document issue located in the authored document."""

    node: str | None = None
    path: list[str | int] = Field(default_factory=list)
    code: str
    message: str

    @property
    def blocks_draft(self) -> bool:
        """Whether this issue rejects a draft as well as a publication."""
        return self.code in {"parse", "unknown_step"}


@dataclass(frozen=True)
class ReplacedConfig:
    """One configuration value an operator set on a step that a re-applied declaration did not keep."""

    label: str
    key: str
    reason: str

    GONE: ClassVar[str] = "the step is gone"
    OTHER_STEP: ClassVar[str] = "the step is now another"
    DECLARED: ClassVar[str] = "the declaration now sets it"
    INVALID: ClassVar[str] = "the step no longer accepts it"


def _step_declarations(document: Any) -> dict[str, dict[str, Any]]:
    """Each step declaration of a raw document by its key: every node, and a map's body under its body key."""
    nodes = document.get("nodes") if isinstance(document, dict) else None
    found: dict[str, dict[str, Any]] = {}
    for key, node in (nodes if isinstance(nodes, dict) else {}).items():
        if not isinstance(node, dict):
            continue
        found[key] = node
        if isinstance(node.get("body"), dict):
            found[map_body_key(key)] = node["body"]
    return found


def _config(declaration: Mapping[str, Any] | None) -> dict[str, Any]:
    config = declaration.get("config") if declaration is not None else None
    return dict(config) if isinstance(config, dict) else {}


@dataclass(frozen=True)
class KeptConfig:
    """A re-applied declaration with the operator's step configuration laid over it."""

    document: Any
    kept: tuple[tuple[str, str], ...]
    """The step label and configuration key of each operator's value the document carries."""
    replaced: tuple[ReplacedConfig, ...]

    def as_declared(self, declared: Any) -> KeptConfig:
        """The declaration as written, reporting every value this one carried as no longer accepted."""
        refused = tuple(ReplacedConfig(label, key, ReplacedConfig.INVALID) for label, key in self.kept)
        return KeptConfig(declared, (), (*self.replaced, *refused))

    @property
    def notice(self) -> str:
        """Say what the declaration replaced, for the workflow's operator; empty when it replaced nothing."""
        if not self.replaced:
            return ""
        lost = "; ".join(f"{item.label}: {item.key} ({item.reason})" for item in self.replaced)
        return f"A re-applied declaration replaced configuration set here. {lost}."


def keep_operator_config(declared: Any, *, stored: Any, base: Any) -> KeptConfig:
    """Lay the step configuration an operator set on ``stored`` over a re-applied ``declared`` document.

    ``base`` is the document the declaration installed last. A configuration key
    whose stored value differs from ``base``, or that the operator removed, is
    the operator's. It is kept on a step that ``declared`` still has under the
    same key with the same step, unless ``declared`` itself now gives that key
    another value than ``base`` did: then the declaration wins and the value is
    reported. A step that is gone, or is now another, reports every value the
    operator set on it. Only configuration is kept; the graph is the declaration's.

    An empty ``base`` means no declaration is remembered. The stored keys
    ``declared`` does not set are then kept, and nothing is reported: which
    values were the operator's cannot be told.
    """

    merged = copy.deepcopy(declared)
    now, before, was = _step_declarations(merged), _step_declarations(stored), _step_declarations(base)
    kept: list[tuple[str, str]] = []
    replaced: list[ReplacedConfig] = []
    for key, old in before.items():
        new, origin = now.get(key), was.get(key)
        label = str((new or old).get("label") or key)
        old_config, new_config = _config(old), _config(new)
        if not base:
            if new is not None and new.get("step") == old.get("step"):
                extra = {name: value for name, value in old_config.items() if name not in new_config}
                if extra:
                    new["config"] = new_config | extra
                    kept.extend((label, name) for name in extra)
            continue
        # A step the declaration did not have, or had as another, is the operator's as it stands.
        origin_config = _config(origin) if origin is not None and origin.get("step") == old.get("step") else {}
        set_here = {name: value for name, value in old_config.items()
                    if name not in origin_config or origin_config[name] != value}
        removed_here = [name for name in origin_config if name not in old_config]
        if new is None or new.get("step") != old.get("step"):
            reason = ReplacedConfig.GONE if new is None else ReplacedConfig.OTHER_STEP
            replaced.extend(ReplacedConfig(label, name, reason) for name in (*set_here, *removed_here))
            continue
        config = dict(new_config)
        # The declaration wins a key only where it now gives it another value than it gave before.
        moved = {name for name in config if name not in origin_config or config[name] != origin_config[name]}
        for name, value in set_here.items():
            if name not in moved:
                config[name] = value
            elif config[name] != value:
                replaced.append(ReplacedConfig(label, name, ReplacedConfig.DECLARED))
        for name in removed_here:
            if name in moved:
                replaced.append(ReplacedConfig(label, name, ReplacedConfig.DECLARED))
            else:
                config.pop(name, None)
        if config != new_config:
            new["config"] = config
            carried = (name for name in (*set_here, *removed_here) if config.get(name) != new_config.get(name))
            kept.extend((label, name) for name in carried)
    return KeptConfig(merged, tuple(kept), tuple(replaced))


def resolve_await_contracts(
    declarations: Iterable[tuple[str, Body, list[str | int]]],
    contract: Callable[[str], dict[str, dict[str, Any]] | None],
) -> list[Issue]:
    """Replace each await's authored outcomes with the contract of the workflow it expects.

    ``contract`` returns the expected workflow's outcome schemas, or ``None``
    when it has none to offer: publication reads the readable published version,
    the declaration check the definition declared beside it. An expected workflow
    without a contract, or with one that does not validate, is the await's issue.
    """

    issues: list[Issue] = []
    for key, node, path in declarations:
        if node.step != "await_run":
            continue
        config = node.config
        expects = config.get("expects")
        config.pop("outcomes", None)
        if not isinstance(expects, str) or not expects:
            continue
        try:
            outcomes = contract(expects)
        except (ImproperlyConfigured, ValidationError, PydanticValidationError):
            issues.append(Issue(
                node=key, path=[*path, "config", "expects"], code="expected_workflow",
                message=f"Expected workflow {expects!r} has an invalid published contract.",
            ))
            continue
        if outcomes is None:
            issues.append(Issue(
                node=key, path=[*path, "config", "expects"], code="expected_workflow",
                message=f"Expected workflow {expects!r} must be readable and published.",
            ))
            continue
        config["outcomes"] = outcomes
    return issues


class DefinitionInvalid(ValidationError):
    """A document cannot be published; typed diagnostics remain available."""

    def __init__(self, issues: list[Issue]) -> None:
        self.issues = issues
        fields: dict[str, list[str]] = {}
        for issue in issues:
            path = ".".join(str(part) for part in issue.path) if issue.path else "__all__"
            fields.setdefault(path, []).append(issue.message)
        super().__init__(fields)


class Body(BodyDeclaration):
    """A declared step and its registered implementation contracts."""

    @cached_property
    def implementation(self) -> type[Step[Any, Any, Any]]:
        """Resolve this declaration's implementation once for all its contracts."""
        return resolve_step(self.step, validate_deployment=False)

    def config_references(self) -> Iterator[tuple[tuple[str | int, ...], dict[str, Any], str]]:
        """Read declared relations from this node's configuration before parsing it."""
        try:
            implementation = self.implementation
        except ImproperlyConfigured:
            return iter(())  # Definition.issues owns unknown-step diagnostics.
        return implementation.config_references(self.config)

    @cached_property
    def parsed_config(self) -> Any:
        """Parse once for all declaration contracts, preserving validator semantics."""
        return self.implementation.parse_config(self.config)


class Node(Body, NodeDeclaration):
    """One registered graph step and its optional registered map body."""

    body: Body | None = None


class ExtensionPoint(BaseModel):
    """One named insertion boundary owned by a base workflow definition."""

    model_config = ConfigDict(extra="forbid")
    after: NodeKey | None = None
    before: NodeKey | None = None

    @model_validator(mode="after")
    def exactly_one_boundary(self) -> ExtensionPoint:
        """Require one unambiguous side of one base node."""

        if (self.after is None) == (self.before is None):
            raise ValueError("An extension point must declare exactly one of `after` or `before`.")
        return self


class ExtensionEdge(BaseModel):
    """One internal fragment route in the definition's native edge vocabulary."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)
    source: NodeKey = Field(alias="from")
    outcome: Outcome = DONE_OUTCOME
    target: NodeKey = Field(alias="to")


class WorkflowExtension(BaseModel):
    """A typed install declaration contributing one connected graph fragment.

    ``at`` names a point of the base definition or one an earlier-composed
    fragment declares. ``points`` names boundaries over this fragment's own
    nodes, where a fragment composed later may splice in turn.
    """

    model_config = ConfigDict(extra="forbid")
    extends: str = Field(min_length=1)
    at: NodeKey
    sequence: int = 0
    nodes: dict[NodeKey, Node] = Field(min_length=1)
    edges: list[ExtensionEdge] = Field(default_factory=list)
    bindings: dict[NodeKey, InputBinding] = Field(default_factory=dict)
    points: dict[NodeKey, ExtensionPoint] = Field(default_factory=dict, exclude_if=lambda points: not points)

    def fragment(self) -> dict[NodeKey, Node]:
        """Apply the optional flat edge/binding declarations to copied nodes."""

        for name, point in self.points.items():
            if (point.after or point.before) not in self.nodes:
                raise ValueError(f"Point {name!r} must name a node this extension contributes.")
        nodes = {key: node.model_copy(deep=True) for key, node in self.nodes.items()}
        for key, binding in self.bindings.items():
            if key not in nodes:
                raise ValueError(f"Binding target {key!r} is not contributed by this extension.")
            if "input" in nodes[key].model_fields_set:
                raise ValueError(f"Node {key!r} declares input both under nodes and bindings.")
            nodes[key].input = copy.deepcopy(binding)
        for edge in self.edges:
            if edge.source not in nodes or edge.target not in nodes:
                raise ValueError(
                    f"Edge {edge.source!r}.{edge.outcome} -> {edge.target!r} must stay inside its extension."
                )
            targets = nodes[edge.source].targets(edge.outcome)
            if edge.target in targets:
                continue
            nodes[edge.source].next[edge.outcome] = [*targets, edge.target] if targets else edge.target
        return nodes


@dataclass(frozen=True)
class SourcedWorkflowExtension:
    """An extension declaration paired with its composer-ordered addon owner."""

    source_addon: str
    extension: WorkflowExtension
    declared_fingerprint: str | None = None

    def fingerprint(self) -> str:
        """Identify the exact source declaration across later retained publications."""

        return self.declared_fingerprint or canonical_json_sha256({
            "addon": self.source_addon,
            "definition": self.extension.model_dump(mode="json", by_alias=True),
        })


class PublishedContribution(BaseModel):
    """Provenance needed to display and retain a composed version's fragment."""

    model_config = ConfigDict(extra="forbid")
    addon: str
    extends: str
    at: NodeKey
    sequence: int
    nodes: tuple[NodeKey, ...]
    fingerprint: str
    points: dict[NodeKey, ExtensionPoint] = Field(default_factory=dict, exclude_if=lambda points: not points)
    routes: dict[NodeKey, dict[Outcome, str | list[str]]] = Field(
        default_factory=dict, exclude_if=lambda routes: not routes,
    )
    """Authored routes of this fragment's nodes that a splice at one of its points rewrote."""


@dataclass(frozen=True)
class GraphBody:
    """A map's published body: the step it runs for each item. Its config is read per reader."""

    step: str
    step_label: str


@dataclass(frozen=True)
class GraphNode:
    """A published node's reader vocabulary, ports and execution order."""

    key: str
    label: str
    step_label: str
    rank: int
    outcomes: dict[str, str]
    body_key: str | None
    body: GraphBody | None = None


@dataclass(frozen=True)
class GraphEdge:
    """One routed outcome from a published node to a target."""

    source: str
    outcome: str
    target: str


@dataclass(frozen=True)
class GraphTopology:
    """Payload-free structure of the immutable graph."""

    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]


class Definition(WorkflowGraph[Node]):
    """The published graph and its registered step and schema contracts."""

    _graph_error = ValidationError
    outcome_labels: dict[str, str] = Field(default_factory=dict)
    outcome_reads_as: dict[str, ReadsAs] = Field(default_factory=dict, exclude_if=lambda reads: not reads)
    """How a reader takes each run outcome that is not a plain success, frozen at publication."""
    blocks: tuple[str, ...] = ()
    points: dict[NodeKey, ExtensionPoint] = Field(default_factory=dict)
    contributions: tuple[PublishedContribution, ...] = ()

    @field_validator("blocks")
    @classmethod
    def canonical_blocks(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Validate and canonicalize ``app.Model:action`` declarations once."""

        normalized: list[str] = []
        for value in values:
            model_label, separator, action = value.partition(":")
            if not separator or ":" in action:
                raise ValueError("A workflow block must use the `app.Model:action` form.")
            try:
                model_label = generic_pointer_model(ModelLabelField.get_model(model_label))._meta.label
                action = _ACTION.validate_python(action, strict=True)
            except (ValueError, PydanticValidationError) as error:
                raise ValueError(f"Invalid workflow block {value!r}.") from error
            normalized.append(f"{model_label}:{action}")
        if len(set(normalized)) != len(normalized):
            raise ValueError("Workflow blocks must be unique.")
        return tuple(normalized)

    @classmethod
    def rekey(
        cls,
        document: Any,
        *,
        keys: object = None,
        layout: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Translate client identities through the typed routing and binding owners.

        Config and literal values stay opaque. Missing sources remain dangling;
        renamed map bodies retain their suffix. The result uses authored keys so
        subsequent diagnostics use the same captured identity map as the client.
        """
        if keys is not None:
            try:
                keys = TypeAdapter(dict[str, str]).validate_python(keys, strict=True)
            except PydanticValidationError as error:
                raise ValidationError(
                    {"node_keys": "Node keys must map client identities to authored keys."}
                ) from error
        addressed = copy.deepcopy(document)
        if keys is not None and isinstance(addressed, dict) and isinstance(addressed.get("nodes"), dict):
            nodes = addressed["nodes"]
            if set(nodes) != set(keys):
                raise DefinitionInvalid(
                    [Issue(path=["nodes"], code="parse", message="Node identities must match the key map.")]
                )
            duplicates = {key for key, count in Counter(keys.values()).items() if count > 1}
            if duplicates:
                raise DefinitionInvalid(
                    [
                        Issue(node=id_, path=["nodes", id_], code="parse", message="Node keys must be unique.")
                        for id_, key in keys.items() if key in duplicates
                    ]
                )
            ambiguous = [id_ for id_, key in keys.items() if key != id_ and key in keys]
            if ambiguous:
                raise DefinitionInvalid([
                    Issue(node=id_, path=["nodes", id_], code="parse",
                          message="A node key cannot equal another node's client identity.")
                    for id_ in ambiguous
                ])
            addressed["nodes"] = {keys[id_]: value for id_, value in nodes.items()}
        try:
            definition = cls.model_validate(addressed)
        except PydanticValidationError as error:
            raise DefinitionInvalid(cls.parse_issues(error)) from error
        keys = keys or {key: key for key in definition.nodes}

        def reference(source: str) -> str:
            if source in {INPUT_SOURCE, ITEM_SOURCE}:
                return source
            head, separator, suffix = source.partition(".")
            return keys.get(head, head) + separator + suffix

        def bindings(binding: InputBinding | None) -> None:
            for value in cls._bindings(binding).values():
                if isinstance(value, SourceBinding):
                    value.source = (
                        [reference(source) for source in value.source]
                        if isinstance(value.source, list)
                        else reference(value.source)
                    )

        for _, node, _ in definition.declarations():
            bindings(node.input)
        for node in definition.nodes.values():
            if "next" not in node.model_fields_set:
                continue
            node.next = {
                outcome: (
                    [reference(target) for target in targets] if isinstance(targets, list) else reference(targets)
                )
                for outcome, targets in node.next.items()
            }
        for contribution in definition.contributions:
            contribution.nodes = tuple(keys.get(key, key) for key in contribution.nodes)
            contribution.routes = {
                keys.get(key, key): {
                    outcome: (
                        [reference(target) for target in targets] if isinstance(targets, list) else reference(targets)
                    )
                    for outcome, targets in routes.items()
                }
                for key, routes in contribution.routes.items()
            }
        for point in (
            *definition.points.values(),
            *(point for contribution in definition.contributions for point in contribution.points.values()),
        ):
            if point.after is not None:
                point.after = keys.get(point.after, point.after)
            if point.before is not None:
                point.before = keys.get(point.before, point.before)
        for result in definition.results:
            result.source = reference(result.source)
            bindings(result.output)
        positions = (
            cls.validate_layout({keys.get(key, key): value for key, value in layout.items()})
            if (isinstance(layout, dict))
            else cls.validate_layout(layout)
            if layout is not None
            else None
        )
        if positions is not None and (unknown := positions.keys() - definition.nodes.keys()):
            raise DefinitionInvalid([
                Issue(node=key, path=["layout", key], code="parse", message="Layout node is absent from the document.")
                for key in sorted(unknown)
            ])
        return definition.model_dump(mode="json", by_alias=True, exclude_unset=True), positions

    @staticmethod
    def validate_layout(layout: Any) -> dict[str, Any]:
        """Validate persisted layout through the single node-position declaration."""
        try:
            return _LAYOUT.dump_python(_LAYOUT.validate_python(layout), mode="json")
        except PydanticValidationError as error:
            raise ValidationError(
                {
                    ".".join(["layout", *(str(part) for part in item["loc"])]): item["msg"]
                    for item in error.errors(include_url=False, include_context=False, include_input=False)
                }
            ) from error

    def node_label(self, key: str) -> str:
        """Respect authored labels; unlabeled map groups use their key's title."""
        node = self.node(key)
        if node.label:
            return node.label
        map_group = isinstance(node, Node) and node.body is not None
        try:
            label = None if map_group else node.implementation.__dict__.get("label")
        except ImproperlyConfigured:
            label = None
        return label or key.replace("_", " ").capitalize()

    def node_step_label(self, key: str) -> str:
        """Name the implementation, retaining its declared key if it was removed."""
        node = self.node(key)
        try:
            return node.implementation.display_label()
        except ImproperlyConfigured:
            return node.step

    def topology(self) -> GraphTopology:
        """Project frozen labels and every routed port in stable execution order."""
        return GraphTopology(
            nodes=tuple(GraphNode(
                key=key, label=self.node_label(key), step_label=self.node_step_label(key), rank=rank,
                outcomes={outcome: self.node_outcome_label(key, outcome)
                          for outcome in sorted(node.outcome_labels.keys() | node.next.keys())},
                body_key=map_body_key(key) if node.body is not None else None,
                body=self.graph_body(key) if node.body is not None else None,
            ) for key, rank in self.ranks.items() for node in (self.nodes[key],)),
            edges=tuple(GraphEdge(source, outcome, target)
                        for source in self.ranks for outcome in sorted(self.nodes[source].next)
                        for target in sorted(self.nodes[source].targets(outcome))),
        )

    def graph_body(self, key: str) -> GraphBody:
        """Name a map's body as published: its step and the step's label."""
        body = self.node(map_body_key(key))
        return GraphBody(step=body.step, step_label=self.node_step_label(map_body_key(key)))

    def body_config_evidence(self, key: str) -> tuple[EvidenceReference, ...]:
        """The records a map body's config names, by its step's declared relations."""
        body_key = map_body_key(key)
        return tuple(sorted({EvidenceReference(model=relation["resource"], id=item)
                             for node, _, relation, item in self.config_references() if node == body_key},
                            key=lambda ref: (ref.model, ref.id)))

    def redacted_body_config(self, key: str, readable: set[tuple[str, str]]) -> tuple[Any, Any]:
        """A map body's config and form for a reader: each record it names that the reader cannot read
        nulled, as ``redacted_input`` does. An unregistered body step's references are unknown, so
        neither is returned.
        """
        body_key = map_body_key(key)
        body = self.node(body_key)
        try:
            schema = body.implementation.config_form_spec()
        except ImproperlyConfigured:
            return None, None
        projected = copy.deepcopy(body.config)
        hidden = [path for node, path, relation, item in self.config_references()
                  if node == body_key and (relation["resource"].lower(), item) not in readable]
        prefix = len(("nodes", key, "body", "config"))
        for path in sorted(hidden, key=len, reverse=True):
            parent: Any = projected
            for part in path[prefix:-1]:
                parent = parent[part]
            parent[path[-1]] = None
        return projected, schema

    def node_outcome_label(self, key: str, outcome: str) -> str:
        """Name a node result from its frozen declaration, including old documents."""
        node = self.node(key)
        if label := node.outcome_labels.get(outcome):
            return label
        try:
            label = node.implementation.available_outcomes(node.parsed_config).get(outcome)
        except ImproperlyConfigured:
            return outcome
        return label or outcome.replace("_", " ").capitalize()

    def run_outcome_label(self, outcome: str) -> str:
        """Name a terminal result using its published result vocabulary."""
        return self.outcome_labels.get(outcome) or outcome.replace("_", " ").capitalize()

    def run_outcome_reads_as(self, outcome: str) -> ReadsAs:
        """How a reader takes a run that ended with ``outcome``, as its publication froze it."""
        return self.outcome_reads_as.get(outcome, "success")

    def published_document(self) -> dict[str, Any]:
        """Freeze reader labels with the validated graph and step outcome contracts."""
        document = self.model_dump(mode="json", by_alias=True)
        for key, node, _ in sorted(self.declarations(), key=lambda item: item[0]):
            stored = document["nodes"][declared_node_key(key)]
            if key.endswith(MAP_BODY_SUFFIX):
                stored = stored["body"]
            stored["label"] = self.node_label(key)
            stored["outcome_labels"] = dict(sorted(
                node.implementation.available_outcomes(node.parsed_config).items()
            ))
        labels: dict[str, str] = {}
        reads: dict[str, ReadsAs] = {}
        for result in self.results:
            node = self.node(result.source)
            for outcome in sorted(node.implementation.available_outcomes(node.parsed_config)):
                if result.eligible(outcome):
                    label = (result.outcome.replace("_", " ").capitalize() if result.outcome
                             else self.node_outcome_label(result.source, outcome))
                    labels.setdefault(result.outcome or outcome, label)
                    reads.setdefault(result.outcome or outcome, result.reads_as)
        document["outcome_labels"] = dict(sorted(labels.items()))
        unusual = {outcome: read for outcome, read in sorted(reads.items()) if read != "success"}
        if unusual:
            document["outcome_reads_as"] = unusual
        else:
            document.pop("outcome_reads_as", None)
        return document

    def with_extensions(self, sourced: Sequence[SourcedWorkflowExtension]) -> Definition:
        """Return a composed copy, ordered by source addon and then sequence.

        A fragment splices at a base point or at one a fragment composed before it
        declares; base points splice first, by name, then fragment points in
        declaration order, so each anchor exists when its fragments arrive.
        """

        addon_order: dict[str, int] = {}
        indexed = list(enumerate(sourced))
        for _index, contribution in indexed:
            addon_order.setdefault(contribution.source_addon, len(addon_order))
        ordered = [
            contribution
            for _index, contribution in sorted(
                indexed,
                key=lambda item: (
                    addon_order[item[1].source_addon],
                    item[1].extension.sequence,
                    item[0],
                ),
            )
        ]
        composed = self.model_copy(deep=True)
        points = dict(composed.points)
        seen = set(composed.nodes)
        prepared: list[tuple[SourcedWorkflowExtension, dict[NodeKey, Node], NodeKey, NodeKey]] = []
        issues: list[Issue] = []
        for contribution in ordered:
            extension = contribution.extension
            if extension.at not in points:
                issues.append(Issue(
                    path=["points", extension.at],
                    code="extension_point",
                    message=(
                        f"{contribution.source_addon} extends unknown point {extension.at!r}."
                    ),
                ))
                continue
            collisions = seen & extension.nodes.keys()
            issues.extend(
                Issue(
                    node=key,
                    path=["nodes", key],
                    code="extension_collision",
                    message=f"{contribution.source_addon} contributes duplicate node key {key!r}.",
                )
                for key in sorted(collisions)
            )
            duplicated = sorted(points.keys() & extension.points.keys())
            issues.extend(
                Issue(
                    path=["points", name],
                    code="extension_point",
                    message=f"{contribution.source_addon} declares duplicate point {name!r}.",
                )
                for name in duplicated
            )
            if collisions or duplicated:
                continue
            try:
                fragment = extension.fragment()
                entry, exit_ = self._fragment_boundary(fragment)
            except ValueError as error:
                issues.append(Issue(
                    path=["points", extension.at],
                    code="extension_fragment",
                    message=f"{contribution.source_addon}: {error}",
                ))
                continue
            seen.update(fragment)
            points.update(extension.points)
            prepared.append((contribution, fragment, entry, exit_))
        if issues:
            raise DefinitionInvalid(issues)

        by_point: dict[str, list[tuple[SourcedWorkflowExtension, dict[NodeKey, Node], NodeKey, NodeKey]]] = {}
        for item in prepared:
            by_point.setdefault(item[0].extension.at, []).append(item)
        authored = [{key: copy.deepcopy(node.next) for key, node in item[1].items()} for item in prepared]
        splice_order = [*sorted(composed.points), *(name for item in prepared for name in item[0].extension.points)]
        for point_name in (name for name in splice_order if name in by_point):
            point = points[point_name]
            contributions = by_point[point_name]
            if point.after is not None:
                contributions = list(reversed(contributions))
            for _source, fragment, entry, exit_ in contributions:
                composed._insert_fragment(point, fragment, entry=entry, exit_=exit_)
        composed.contributions = tuple(
            PublishedContribution(
                addon=contribution.source_addon,
                extends=contribution.extension.extends,
                at=contribution.extension.at,
                sequence=contribution.extension.sequence,
                nodes=tuple(contribution.extension.nodes),
                fingerprint=contribution.fingerprint(),
                points=contribution.extension.points,
                routes={
                    key: routes
                    for key, routes in routes_by_key.items()
                    if key != exit_ and composed.nodes[key].next != routes
                },
            )
            for (contribution, _fragment, _entry, exit_), routes_by_key in zip(prepared, authored, strict=True)
        )
        return composed

    @staticmethod
    def _fragment_boundary(nodes: Mapping[NodeKey, Node]) -> tuple[NodeKey, NodeKey]:
        """Return the unique entry and exit of one internally connected fragment."""

        targets = {
            target
            for node in nodes.values()
            for outcome in node.next
            for target in node.targets(outcome)
        }
        unknown = targets - nodes.keys()
        if unknown:
            raise ValueError(
                "Fragment routes must stay inside contributed nodes; unknown target(s): "
                + ", ".join(sorted(unknown))
                + "."
            )
        entries = [key for key in nodes if key not in targets]
        exits = [key for key, node in nodes.items() if not any(node.targets(outcome) for outcome in node.next)]
        if len(entries) != 1 or len(exits) != 1:
            raise ValueError("A workflow extension requires exactly one entry and one exit node.")
        return entries[0], exits[0]

    def _insert_fragment(
        self,
        point: ExtensionPoint,
        fragment: Mapping[NodeKey, Node],
        *,
        entry: NodeKey,
        exit_: NodeKey,
    ) -> None:
        """Splice one prepared fragment at a declared base-node boundary."""

        self.nodes.update(fragment)
        if point.after is not None:
            anchor = self.nodes.get(point.after)
            if anchor is None:
                raise DefinitionInvalid([Issue(
                    node=point.after,
                    path=["points"],
                    code="extension_point",
                    message=f"Extension point references unknown node {point.after!r}.",
                )])
            routed = [(outcome, targets) for outcome in anchor.next if (targets := anchor.targets(outcome))]
            if len(routed) > 1:
                raise DefinitionInvalid([Issue(
                    node=point.after,
                    path=["nodes", point.after, "next"],
                    code="extension_point",
                    message="An `after` extension point requires at most one routed outcome.",
                )])
            if routed:
                outcome, targets = routed[0]
                original = anchor.next[outcome]
                anchor.next[outcome] = entry
                self.nodes[exit_].next[DONE_OUTCOME] = copy.deepcopy(original)
            else:
                anchor.next[DONE_OUTCOME] = entry
            return

        assert point.before is not None
        target = point.before
        if target not in self.nodes:
            raise DefinitionInvalid([Issue(
                node=target,
                path=["points"],
                code="extension_point",
                message=f"Extension point references unknown node {target!r}.",
            )])
        for node in self.nodes.values():
            if node is fragment.get(exit_):
                continue
            for outcome, declared in tuple(node.next.items()):
                targets = node.targets(outcome)
                if target not in targets:
                    continue
                replaced = [entry if candidate == target else candidate for candidate in targets]
                node.next[outcome] = replaced if isinstance(declared, list) else replaced[0]
        self.nodes[exit_].next[DONE_OUTCOME] = target

    def retained_extensions(self) -> tuple[SourcedWorkflowExtension, ...]:
        """Recover installed fragments from this immutable composed document."""

        retained: list[SourcedWorkflowExtension] = []
        for contribution in self.contributions:
            keys = set(contribution.nodes)
            nodes: dict[NodeKey, Node] = {}
            for key in contribution.nodes:
                node = self.nodes[key].model_copy(deep=True)
                next_: dict[Outcome, str | list[str]] = {}
                for outcome, declared in node.next.items():
                    targets = [target for target in node.targets(outcome) if target in keys]
                    if targets:
                        next_[outcome] = targets if isinstance(declared, list) else targets[0]
                node.next = copy.deepcopy(contribution.routes[key]) if key in contribution.routes else next_
                nodes[key] = node
            retained.append(SourcedWorkflowExtension(
                contribution.addon,
                WorkflowExtension(
                    extends=contribution.extends,
                    at=contribution.at,
                    sequence=contribution.sequence,
                    nodes=nodes,
                    points=contribution.points,
                ),
                contribution.fingerprint,
            ))
        return tuple(retained)

    @classmethod
    def check(cls, document: Any, *, subject_model: str | None = None) -> tuple[Definition | None, list[Issue]]:
        """Parse a document and return the complete typed validation issue list."""
        try:
            definition = cls.model_validate(document)
        except PydanticValidationError as error:
            return None, cls.parse_issues(error)
        return definition, definition.issues(subject_model=subject_model)

    @staticmethod
    def parse_issues(error: PydanticValidationError) -> list[Issue]:
        """Locate typed parse failures consistently for checks and authoring writes."""
        return [
            Issue(
                node=str(item["loc"][1]) if len(item["loc"]) > 1 and item["loc"][0] == "nodes" else None,
                path=list(item["loc"]),
                code="parse",
                message=item["msg"],
            )
            for item in error.errors(include_url=False, include_context=False, include_input=False)
        ]

    @staticmethod
    def node_outcomes(
        key: str, node: Body, path: list[str | int], *, implementation: type[Step[Any, Any, Any]] | None = None,
    ) -> tuple[dict[str, str], list[Issue]]:
        """Offer one declaration's outcomes and locate its config or outcome refusal."""
        try:
            step = implementation or node.implementation
            if implementation is None:
                step.validate_execution_timeout()
        except ImproperlyConfigured as error:
            return {}, [Issue(node=key, path=[*path, "step"], code="unknown_step", message=str(error))]
        fallback = step._with_error_outcome(step.outcomes)
        try:
            config = step.parse_config(node.config) if implementation is not None else node.parsed_config
        except ValidationError as error:
            # Django ValidationError has message_dict only for field-keyed errors.
            if hasattr(error, "message_dict"):
                return fallback, [
                    Issue(node=key, path=[*path, *field.split(".")], code="config", message=message)
                    for field, messages in error.message_dict.items() for message in messages
                ]
            return fallback, [Issue(node=key, path=[*path, "config"], code="config", message=str(error))]
        try:
            return step.available_outcomes(config, validate=True), []
        except ValidationError as error:
            return fallback, [Issue(node=key, path=[*path, "step"], code="outcome", message=str(error))]

    @staticmethod
    def node_schemas(node: Body) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """One declaration's configured input and output schemas, or none when its config does not resolve."""
        try:
            step, config = node.implementation, node.parsed_config
            return step.input_schema(config=config), step.output_schema(config=config)
        except (ImproperlyConfigured, ValidationError, PydanticValidationError):
            return None, None

    def node(self, key: str) -> Body:
        """Return the registered declaration for one stable node key."""
        return cast(Body, super().node(key))

    def declarations(self) -> Iterator[tuple[str, Body, list[str | int]]]:
        """Visit graph nodes and their nested bodies at authored document paths."""
        for key, node in self.nodes.items():
            yield key, node, ["nodes", key]
            if node.body is not None:
                yield map_body_key(key), node.body, ["nodes", key, "body"]

    def step(self, key: str) -> type[Step[Any, Any, Any]]:
        """Resolve one node's class once, without resolving unrelated draft nodes."""
        return self.node(key).implementation

    def step_config(self, step: str) -> Any:
        """Return the parsed config of the first declaration running the ``step`` key, or ``None``."""
        return next((node.parsed_config for _, node, _ in self.declarations() if node.step == step), None)

    @cached_property
    def unregistered_steps(self) -> frozenset[str]:
        """Declarations whose step key the step registry no longer binds.

        A retained run of such a graph stays readable: its reads answer from the
        published document and the Step base contract instead of the missing class.
        """
        registered = impl_registry(Step.registry_setting)
        return frozenset(key for key, node, _ in self.declarations() if node.step not in registered)

    def effect_idempotent(self, key: str) -> bool:
        """A node's effect idempotency for its config; an unregistered step or invalid config fails closed."""
        if key in self.unregistered_steps:
            return Step.effect_idempotent
        try:
            config = self.node(key).parsed_config
        except (ValidationError, PydanticValidationError):
            return Step.effect_idempotent
        return self.step(key).effect_idempotent_for(config)

    def output_schema(self, key: str, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Resolve node output, including the map body's typed item contract."""
        step = self.step(key)
        if step is Map:
            body = map_body_key(key)
            try:
                config = self.node(body).parsed_config
            except (ValidationError, PydanticValidationError):
                # The body reports its own config issue; its items keep the step's unconfigured contract.
                config = None
            return Map.output_schema_for(self.step(body), config)
        return step.output_schema(config=self.node(key).parsed_config, outcomes=outcomes)

    def node_input_schema(self, key: str) -> dict[str, Any]:
        """Give map admission the authored list contract instead of list[Any]."""
        schema = self.step(key).input_schema(config=self.node(key).parsed_config)
        if self.step(key) is Map:
            schema = copy.deepcopy(schema)
            schema["properties"]["items"] = embed_schema(self.map_items_schema(key), schema.setdefault("$defs", {}))
        return schema

    def map_items_schema(self, key: str) -> dict[str, Any]:
        """Use the producer's array contract or infer external items from the body."""
        node = self.nodes[key]
        body = self.node(map_body_key(key))
        if self.step(map_body_key(key)) is Map:
            return {}
        binding = node.input if isinstance(node.input, SourceBinding) else (node.input or {}).get("items")
        if isinstance(binding, SourceBinding):
            for source in binding.sources:
                if source in self.ancestors(key):
                    path = [*binding.path, *(["items"] if binding is node.input else [])]
                    return schema_at(self.output_schema(source), path) or {}
        if node.input is None and self.predecessors[key]:
            source = next(iter(self.predecessors[key]))
            return schema_at(self.output_schema(source), ["items"]) or {}
        target = self.step(map_body_key(key)).input_schema(config=body.parsed_config)
        item = target if body.input is None else compose_schema({}, (
            (value.path, expected, field is None or field in target.get("required", []), value.project)
            for field, value in self._bindings(body.input).items()
            if isinstance(value, SourceBinding) and ITEM_SOURCE in value.sources
            and (expected := self._field_schema(target, field)) is not None
        ))
        definitions: dict[str, Any] = {}
        return {"type": "array", "items": embed_schema(item, definitions), "$defs": definitions}

    def plan(self, rows: Any, *, terminal: bool = False) -> dict[str, str]:
        """Linear timeline: executed, current, then post-dominators of all live paths.

        An outcome with no target is an end, including an explicit result on a
        branching node. Error routes are excluded from the unchosen future.
        """
        rows = {row.node_key: row for row in rows if not row.is_mapped}
        states = {}
        current = []
        for key in self.nodes:
            row = rows.get(key)
            if row is None or row.status == StepRunStatus.SKIPPED:
                states[key] = "not_run"
            elif row.status in {StepRunStatus.READY, StepRunStatus.RUNNING, StepRunStatus.WAITING} or (
                row.status == StepRunStatus.FAILED and self.unrouted_failure([row]) and not terminal
            ):
                states[key] = "current"
                current.append(key)
            else:
                states[key] = "done"
        if terminal:
            return states
        reachable = set()
        mandatory: dict[str, set[str]] = {}
        for key in sorted(self.nodes, key=self.ranks.__getitem__, reverse=True):
            node = self.nodes[key]
            try:
                outcome_keys = set(self.step(key).available_outcomes(node.parsed_config))
            except ImproperlyConfigured:
                # A removed implementation cannot prevent inspection of the frozen graph.
                outcome_keys = set(node.next) | {DONE_OUTCOME}
            paths = [set().union(*(mandatory[target] for target in node.targets(outcome)))
                     for outcome in outcome_keys if outcome != ERROR_OUTCOME]
            mandatory[key] = {key} | (set.intersection(*paths) if paths else set())
        frontier = current[:]
        while frontier:
            key = frontier.pop()
            for outcome in self.nodes[key].next:
                if outcome == ERROR_OUTCOME:
                    continue
                for target in self.nodes[key].targets(outcome):
                    if target not in reachable:
                        reachable.add(target)
                        frontier.append(target)
        certain = set().union(*(mandatory[key] for key in current))
        for key in reachable:
            if states[key] == "not_run":
                states[key] = "certain" if key in certain else "optional"
        return states

    def issues(self, *, subject_model: str | None = None) -> list[Issue]:
        """Return publication issues; only parse/unknown-step issues block drafts."""
        issues, offered = self._node_issues(subject_model)
        issues.extend(self._point_issues())
        issues.extend(self._graph_issues())
        issues.extend(self._input_issues())
        issues.extend(self._result_issues(offered))
        if not issues:
            issues.extend(self._derived_contract_issues())
        return issues

    def _point_issues(self) -> list[Issue]:
        """Require every named extension boundary to resolve inside the base graph."""

        return [
            Issue(
                node=target,
                path=["points", name, "after" if point.after is not None else "before"],
                code="extension_point",
                message=f"Extension point references unknown node {target!r}.",
            )
            for name, point in self.points.items()
            for target in (point.after or point.before,)
            if target not in self.nodes
        ]

    def _node_issues(self, subject_model: str | None) -> tuple[list[Issue], dict[str, dict[str, str]]]:
        """Check registered steps, their declarations, and authored outgoing edges."""
        issues: list[Issue] = []
        offered: dict[str, dict[str, str]] = {}
        for key, node, path in self.declarations():
            if key in {INPUT_SOURCE, ITEM_SOURCE}:
                issues.append(
                    Issue(
                        node=key,
                        path=path,
                        code="reserved_node",
                        message="This key is reserved for a binding source.",
                    )
                )
            outcomes, node_issues = self.node_outcomes(key, node, path)
            issues.extend(node_issues)
            if any(issue.code == "unknown_step" for issue in node_issues):
                continue
            step = self.step(key)
            if step is Map and (not isinstance(node, Node) or node.body is None):
                issues.append(Issue(node=key, path=path, code="body", message="A map requires one non-map body."))
            if isinstance(node, Node) and node.body is not None and step is not Map:
                issues.append(Issue(node=key, path=[*path, "body"], code="body", message="Only a map has a body."))
            required_subject = step.subject_for(
                node.parsed_config if isinstance(node, Node) and not node_issues else None
            )
            if (
                subject_model is not None
                and required_subject is not None
                and ModelLabelField.normalize(subject_model) != ModelLabelField.normalize(required_subject)
            ):
                issues.append(
                    Issue(
                        node=key,
                        path=[*path, "step"],
                        code="subject",
                        message=f"Step requires subject model {required_subject!r}.",
                    )
                )
            for name, schema in (("input", step.input_schema), ("output", step.output_schema)):
                try:
                    schema()
                except ValidationError as error:
                    issues.append(
                        Issue(node=key, path=[*path, "step"], code="schema", message=f"{name}: {error}")
                    )
            if node_issues:
                continue
            config = node.parsed_config
            if not isinstance(node, Node):
                continue
            offered[key] = outcomes
            for outcome in sorted(step.required_outcomes(config)):
                if not node.targets(outcome):
                    issues.append(Issue(
                        node=key, path=["nodes", key, "next", outcome], code="required_outcome",
                        message=f"This step requires a route for outcome {outcome!r}.",
                    ))
            for outcome in node.next:
                if not node.targets(outcome):
                    issues.append(
                        Issue(
                            node=key,
                            path=["nodes", key, "next", outcome],
                            code="target",
                            message="An outcome entry requires at least one target; omit it to end the branch.",
                        )
                    )
                if outcome not in outcomes:
                    issues.append(
                        Issue(
                            node=key,
                            path=["nodes", key, "next", outcome],
                            code="outcome",
                            message=f"Unknown outcome {outcome!r}.",
                        )
                    )
                for target in node.targets(outcome):
                    if target not in self.nodes:
                        issues.append(
                            Issue(
                                node=key,
                                path=["nodes", key, "next", outcome],
                                code="target",
                                message=f"Unknown target {target!r}.",
                            )
                        )
        return issues, offered

    def _graph_issues(self) -> list[Issue]:
        """Check acyclicity, the single entry, and reachability in stable order."""
        issues: list[Issue] = []
        try:
            _ = self.ranks
        except CycleError as error:
            issues.append(Issue(code="cycle", message=str(error)))
        if len(self.entries) != 1:
            issues.append(Issue(code="entry", message="A workflow requires exactly one entry node."))
        if len(self.entries) == 1:
            reached = self._walk(self.successors, self.entries)
            issues.extend(
                Issue(node=key, path=["nodes", key], code="unreachable", message="Node is unreachable.")
                for key in self.nodes
                if key not in reached
            )
        return issues

    def _input_issues(self) -> list[Issue]:
        """Check explicit bindings and the default input supplied by incoming edges."""
        issues: list[Issue] = []
        incoming = self.predecessors
        for key, node, path in self.declarations():
            try:
                target_schema = self.node_input_schema(key)
            except (KeyError, ImproperlyConfigured):
                continue
            except ValidationError as error:
                if self.step(key) is Map:
                    issues.append(Issue(node=key, path=[*path, "input"], code="input", message=str(error)))
                continue
            if self.step(key) is Map and schema_at(self.map_items_schema(key), [0]) is None:
                issues.append(Issue(
                    node=key, path=[*path, "input"], code="input", message="Map items require a list schema.",
                ))
                continue
            parent = declared_node_key(key)
            mapped = key != parent
            if node.input is not None:
                issues.extend(
                    self._binding_issues(
                        node.input,
                        target_schema,
                        key,
                        [*path, "input"],
                        allowed=self.ancestors(parent) | {INPUT_SOURCE} | ({ITEM_SOURCE} if mapped else set()),
                    )
                )
            elif mapped:
                actual = schema_at(self.map_items_schema(parent), [0])
                if target_schema and (actual is None or not schema_assignable(actual, target_schema)):
                    issues.append(Issue(
                        node=key, path=[*path, "input"], code="input",
                        message="Incompatible default item input; bind explicitly.",
                    ))
            elif len(incoming[key]) > 1:
                issues.append(
                    Issue(
                        node=key,
                        path=["nodes", key, "input"],
                        code="input",
                        message="Multiple predecessor nodes require explicit input bindings.",
                    )
                )
            else:
                for source_key, routed_outcomes in incoming[key].items():
                    try:
                        source_step = self.step(source_key)
                        source_schema = self.output_schema(source_key, routed_outcomes - source_step.empty_outcomes)
                    except (ImproperlyConfigured, ValidationError):
                        continue
                    if (
                        routed_outcomes - source_step.empty_outcomes
                        and target_schema
                        and not schema_assignable(source_schema, target_schema)
                    ):
                        issues.append(
                            Issue(
                                node=key,
                                path=["nodes", key, "input"],
                                code="input",
                                message=f"Incompatible default input from {source_key!r}; bind explicitly.",
                            )
                        )
                    if routed_outcomes & source_step.empty_outcomes and not self._validator(target_schema).is_valid({}):
                        issues.append(
                            Issue(
                                node=key,
                                path=["nodes", key, "input"],
                                code="input",
                                message=("An empty-output edge, including an error edge, supplies {}; "
                                         "required input fields need explicit bindings."),
                            )
                        )
        return issues

    def _result_issues(self, offered: Mapping[str, dict[str, str]]) -> list[Issue]:
        """Check producer outcomes and the permitted sources of terminal result bindings."""
        issues: list[Issue] = []
        for index, result in enumerate(self.results):
            path: list[str | int] = ["results", index]
            if result.source not in self.nodes:
                issues.append(Issue(path=path, code="result", message=f"Unknown result producer {result.source!r}."))
            elif result.source in offered:
                outcomes = offered[result.source]
                if result.when is not None and set(result.when) - outcomes.keys():
                    issues.append(Issue(path=path, code="result", message="Result names an unknown producer outcome."))
                if result.output is not None:
                    if isinstance(result.output, SourceBinding) and any(
                        result.eligible(outcome)
                        for outcome in self.step(result.source).empty_outcomes | {ERROR_OUTCOME}
                    ):
                        issues.append(
                            Issue(
                                path=[*path, "output"],
                                code="binding",
                                message=("A whole result binding cannot select empty output, "
                                         "including the error outcome."),
                            )
                        )
                    allowed = (
                        {result.source, INPUT_SOURCE}
                        if isinstance(result.output, SourceBinding)
                        else ({result.source} | self.ancestors(result.source))
                    )
                    issues.extend(
                        self._binding_issues(
                            result.output,
                            {},
                            None,
                            [*path, "output"],
                            allowed=allowed,
                            outcomes={result.source: set(result.when)} if result.when else {},
                        )
                    )
        return issues

    def _derived_contract_issues(self) -> list[Issue]:
        """Check composed admission schemas and required whole-result paths last."""
        issues: list[Issue] = []
        try:
            self.input_schema
            for index, result in enumerate(self.results):
                self.result_schema(result)
                if isinstance(result.output, SourceBinding):
                    for source in result.output.sources:
                        source_schema = self._source_schema(source, set(result.when) if result.when else None)
                        if schema_at(source_schema, result.output.path, required=True) is None:
                            issues.append(
                                Issue(
                                    path=["results", index, "output"],
                                    code="binding",
                                    message="A whole result binding path must be required at every level.",
                                )
                            )
        except ValidationError as error:
            issues.append(Issue(code="binding", message=str(error)))
        return issues

    def _binding_issues(
        self,
        binding: InputBinding,
        target: dict[str, Any],
        node: str | None,
        path: list[str | int],
        *,
        allowed: set[str],
        outcomes: Mapping[str, set[str]] | None = None,
    ) -> list[Issue]:
        issues: list[Issue] = []
        target = schema_at(target, []) or {}
        fields = self._bindings(binding)
        if not isinstance(binding, SourceBinding):
            issues.extend(Issue(
                node=node, path=[*path, required], code="binding", message="A required input field has no binding.",
            ) for required in sorted(set(target.get("required", [])) - binding.keys()))
        for field, value in fields.items():
            location = path if field is None else [*path, field]
            expected = self._field_schema(target, field)
            if expected is None:
                issues.append(Issue(node=node, path=location, code="binding", message="Unknown target input field."))
                continue
            if isinstance(value, ValueBinding):
                for error in self._validator(expected).iter_errors(value.value):
                    issues.append(Issue(
                        node=node, path=location, code="binding", message=f"{error.json_path}: {error.message}",
                    ))
                continue
            messages = [] if value.sources else ["A source list cannot be empty."]
            if value.project and (field is not None or not target):
                messages.append("Projection requires a whole-object input binding and target schema.")
            for source in value.sources:
                if source not in allowed:
                    messages.append("A binding source must be an allowed producer or control-flow ancestor.")
                    continue
                if source == INPUT_SOURCE:
                    continue
                try:
                    schema = (schema_at(self.map_items_schema(declared_node_key(node)), [0]) or {}) if (
                        source == ITEM_SOURCE and node is not None
                    ) else self.output_schema(
                        source,
                        self.predecessors[declared_node_key(node)].get(source) if node
                        else (outcomes or {}).get(source),
                    )
                except (KeyError, ImproperlyConfigured):
                    messages.append(f"Unknown source {source!r}.")
                    continue
                except ValidationError:
                    # The source node already reports its invalid schema declaration.
                    continue
                actual = schema_at(schema, value.path)
                if actual is None:
                    messages.append("Unknown source output path.")
                elif expected and value.project:
                    messages.extend(
                        f"Projection cannot supply field {name!r}." for name in unmatched_properties(actual, expected)
                    )
                elif expected and not schema_assignable(actual, expected):
                    messages.append("Source and target schemas differ; compatibility is unproven.")
            issues.extend(Issue(node=node, path=location, code="binding", message=message) for message in messages)
        return issues

    @cached_property
    def _validators(self) -> dict[str, Any]:
        return {}

    def _validator(self, schema: dict[str, Any]) -> Any:
        """Retain each checked schema validator for this immutable definition."""
        key = canonical_json(schema)
        if key not in self._validators:
            self._validators[key] = validator(schema)
        return self._validators[key]

    def _source_schema(self, source: str, outcomes: set[str] | None = None) -> dict[str, Any]:
        return self.input_schema if source == INPUT_SOURCE else self.output_schema(source, outcomes)

    @staticmethod
    def _field_schema(target: dict[str, Any], field: str | None) -> dict[str, Any] | None:
        """Whole and untyped bindings retain their contract; typed fields project it."""
        return target if field is None or not target else schema_at(target, [field])

    @staticmethod
    def _bindings(binding: InputBinding | None) -> Mapping[str | None, SourceBinding | ValueBinding]:
        if isinstance(binding, SourceBinding):
            return {None: binding}
        return {field: value for field, value in (binding or {}).items()}

    def _consumer_schema(
        self, key: str, path: tuple[str | int, ...], opaque: list[tuple[str | int, ...]] | None,
    ) -> dict[str, Any] | None:
        """One input consumer's contract; a reader sets aside one an unregistered step owns.

        Any other configuration failure still raises, so a broken registered
        contract is never mistaken for a removed step.
        """
        try:
            return schema_at(self.node_input_schema(key), []) or {}
        except ImproperlyConfigured:
            if opaque is None or not self._reads_unregistered(key):
                raise
            opaque.append(path)
            return None

    def _reads_unregistered(self, key: str) -> bool:
        """Whether an unregistered step owns part of ``key``'s input contract.

        A node's contract reads its own step. A map's also reads its body and the
        upstream producer whose output it maps, so its control ancestors and their
        bodies count too.
        """
        reads = {key}
        if key in self.nodes and self.nodes[key].body is not None:
            upstream = self.ancestors(key)
            reads |= {map_body_key(key), *upstream, *(map_body_key(source) for source in upstream)}
        return not self.unregistered_steps.isdisjoint(reads)

    def _input_bindings(
        self, opaque: list[tuple[str | int, ...]] | None = None,
    ) -> Iterator[tuple[SourceBinding, dict[str, Any], bool]]:
        for key, node, _ in self.declarations():
            for field, binding in self._bindings(node.input).items():
                if isinstance(binding, SourceBinding) and INPUT_SOURCE in binding.sources:
                    target = self._consumer_schema(key, tuple(binding.path), opaque)
                    if target is None:
                        continue
                    expected = self._field_schema(target, field)
                    if expected is None:
                        raise ValidationError("Unknown target input field.")
                    yield binding, expected, field is None or field in target.get("required", [])

    def _compose_input(self, opaque: list[tuple[str | int, ...]] | None = None) -> dict[str, Any]:
        entry = self.nodes[self.entry]
        schema: dict[str, Any] = {"type": "object"}
        if entry.input is None:
            schema = self._consumer_schema(self.entry, (), opaque) or schema
        return compose_schema(schema, (
            (binding.path, expected, required, binding.project)
            for binding, expected, required in self._input_bindings(opaque)
        ))

    @cached_property
    def input_schema(self) -> dict[str, Any]:
        """Derive the admitted input from the entry and explicit input consumers.

        Binding paths contribute object properties or positional array items.
        Multiple consumers of the same path must declare equal schemas; broader
        schema implication is deliberately outside the binding contract.
        """
        return self._compose_input()

    @cached_property
    def _reader_input(self) -> tuple[dict[str, Any], tuple[tuple[str | int, ...], ...]]:
        """The retained input's reader contract and the paths only unregistered steps consume.

        Admission keeps failing on an unregistered step; a reader instead treats the
        input that step consumed as unreadable, since its references are unknown.
        """
        opaque: list[tuple[str | int, ...]] = []
        return self._compose_input(opaque), tuple(opaque)

    def validate_input(self, value: Any) -> Any:
        """Normalize the entry and validate the derived workflow-input schema."""
        step = self.step(self.entry)
        normalized = step.normalize_input(self.input_for(self.entry, value, []))
        if self.nodes[self.entry].input is None:
            value = {**value, **normalized} if isinstance(value, dict) and isinstance(normalized, dict) else normalized
        validate(self._validator(self.input_schema), value)
        return value

    def config_references(self) -> Iterator[tuple[str, tuple[str | int, ...], dict[str, Any], str]]:
        """Locate only schema-declared configuration relations, including map bodies."""
        for key, node, path in self.declarations():
            for nested, relation, item in node.config_references():
                yield key, (*path, "config", *nested), relation, item

    def input_references(self, value: Any) -> tuple[tuple[tuple[str | int, ...], EvidenceReference], ...]:
        """Locate the declared record references in the admitted run input."""
        return tuple(
            (path, EvidenceReference(model=relation["resource"], id=item))
            for path, relation, item in relation_positions(self._reader_input[0], value)
        )

    def input_evidence(self, value: Any) -> tuple[EvidenceReference, ...]:
        """Project the declared source identities needed at admission."""
        references = {(ref.model, ref.id) for _, ref in self.input_references(value)}
        return tuple(EvidenceReference(model=model, id=public_id) for model, public_id in sorted(references))

    def redacted_input(self, value: Any, readable: set[tuple[str, str]]) -> Any:
        """Null reference-marked values whose current source read is absent.

        Input consumed only by an unregistered step is nulled too: its references are unknown.
        """
        hidden = [path for path, ref in self.input_references(value) if (ref.model.lower(), ref.id) not in readable]
        hidden += [path for path in self._reader_input[1] if _has_path(value, path)]
        if not hidden:
            return value
        projected = copy.deepcopy(value)
        for path in sorted(hidden, key=len, reverse=True):
            if not path:
                return None
            parent = projected
            for part in path[:-1]:
                parent = parent[part]
            parent[path[-1]] = None
        return projected

    def _projected_input_fields(self, key: str) -> Collection[str]:
        """Resolve the registered input's root properties for a whole projection."""
        return (schema_at(self.node_input_schema(key), []) or {}).get("properties", {}).keys()

    def _entry_input(self, value: Any, key: str) -> Any:
        step = self.step(key)
        if not isinstance(value, dict) or step.input_model is None:
            return value
        properties = self._projected_input_fields(key)
        additional: set[str | int] = set()
        for binding, expected, _required in self._input_bindings():
            additional.update(binding.path[:1] or (schema_at(expected, []) or {}).get("properties", {}))
        return {key: item for key, item in value.items() if key not in additional or key in properties}

    def result_schema(self, result: ResultBinding) -> dict[str, Any]:
        """Describe one result's actual projection, retaining local schema refs."""
        if result.output is None:
            step = self.step(result.source)
            outcomes = set(result.when) if result.when else None
            if any(result.eligible(outcome) for outcome in step.empty_outcomes):
                empty = Step._schema(EmptyOutput, "serialization")
                return union_schema(self.output_schema(result.source, outcomes), empty) if (
                    result.when is None or set(result.when) - step.empty_outcomes
                ) else empty
            return self.output_schema(result.source, outcomes)
        definitions: dict[str, Any] = {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field, binding in self._bindings(result.output).items():
            if isinstance(binding, ValueBinding):
                actual: dict[str, Any] = {"const": binding.value}
                if field is not None:
                    required.append(field)
            else:
                choices = []
                for source in binding.sources:
                    source_schema = self._source_schema(
                        source, set(result.when) if source == result.source and result.when else None,
                    )
                    source_value = schema_at(source_schema, binding.path)
                    if source_value is None:
                        raise ValidationError("Unknown result output path.")
                    choices.append(embed_schema(source_value, definitions))
                actual = choices[0] if len(choices) == 1 else {"anyOf": choices}
            if field is None:
                return {**actual, "$defs": definitions}
            properties[field] = actual
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
            "$defs": definitions,
        }

    @cached_property
    def output_schemas(self) -> dict[str, dict[str, Any]]:
        """Combine result contracts with native terminal fallbacks by outcome."""
        empty = Step._schema(EmptyOutput, "serialization")
        alternatives = {outcome: [empty] for outcome in (
            DONE_OUTCOME, ERROR_OUTCOME, CANCELED_OUTCOME, INTERRUPTED_OUTCOME,
        )}
        for result in self.results:
            step = self.step(result.source)
            for outcome in step.available_outcomes(self.node(result.source).parsed_config):
                if result.eligible(outcome):
                    schema = self.result_schema(result.model_copy(update={"when": [outcome]}))
                    alternatives.setdefault(result.outcome or outcome, []).append(schema)
        return {outcome: union_schema(*choices) for outcome, choices in alternatives.items()}
