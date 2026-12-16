"""Reviewed archive import over the workflow, decision and storage owners."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar, cast

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from angee.base.implementations import ImplBase, check_impl_registry, resolve_all_impl_classes, resolve_impl_class
from angee.base.models.identity import public_id_of
from angee.decisions.contracts import DecisionContext, DecisionFact, DecisionProposal, DecisionRequest
from angee.provenance.evidence import FactAuthority
from angee.workflows.context import StepContext
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.maps import MapItem
from angee.workflows.steps import NextPage, Settlement, Step, StepMode, Workload


class ArchiveProposal(BaseModel):
    """One recognized extractor's immutable review identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    extractor: str
    label: str
    target_resource: str


class ArchiveProbeOutput(BaseModel):
    """The proposals retained by bounded recognition."""

    model_config = ConfigDict(extra="forbid")
    proposals: list[ArchiveProposal]


class ArchiveMappingUnit(BaseModel):
    """One admitted extractor and target for the workflow map body."""

    model_config = ConfigDict(extra="forbid")
    extractor: str = Field(min_length=1)
    target: str = Field(min_length=1)


class ArchiveExecutionOutput(ArchiveMappingUnit):
    """One extractor's JSON journal result."""

    result: JsonValue


class ArchiveGateConfig(BaseModel):
    """Optional actor-visible reviewer for a shared archive graph."""

    model_config = ConfigDict(extra="forbid")
    assignee: str = ""


@dataclass(frozen=True, slots=True)
class ArchiveExecutionReporter:
    """Expose the heartbeat and native context for resumable archive IO.

    Paged extractors read ``context.state`` and return ``context.next_page(...)``;
    the workflow engine retains their checkpoint and owns retries and fencing.
    """

    context: StepContext

    def heartbeat(self) -> None:
        """Refresh the fenced IO attempt and notice cancellation."""
        self.context.heartbeat()
        self.context.raise_if_canceled()


class ArchiveExtractor(ImplBase, ABC):
    """Registered vendor adapter for a storage container and target resource."""
    registry_setting = "ANGEE_WORKFLOW_ARCHIVE_EXTRACTOR_CLASSES"

    target_resource: ClassVar[str] = ""
    subject_resource: ClassVar[str] = "storage.File"
    target_filters: ClassVar[dict[str, Any]] = {}
    """Django predicates narrowing writable targets, rechecked before execution."""
    target_instructions: ClassVar[str] = ""
    """User-facing recovery instructions when no writable target is eligible."""

    @abstractmethod
    def recognizes(self, subject: Any) -> bool:
        """Boundedly recognize the subject, returning exactly a bool."""

    @abstractmethod
    def execute(self, subject: Any, target_pk: str, reporter: ArchiveExecutionReporter) -> JsonValue | NextPage:
        """Ingest the reviewed target; return journal facts or a native continuation."""

    @classmethod
    def registered_classes(cls) -> tuple[type[ArchiveExtractor], ...]:
        """Resolve and validate registered extractors in stable key order."""
        classes = resolve_all_impl_classes(cls)
        for extractor in classes:
            extractor.validate_contract()
        return classes

    @classmethod
    def resolve_class(cls, key: str) -> type[ArchiveExtractor]:
        """Resolve and validate one registered extractor."""
        extractor = resolve_impl_class(cls, key)
        extractor.validate_contract()
        return extractor

    @classmethod
    def validate_contract(cls) -> None:
        """Require usable labels and a storage subject for this adapter."""
        if not cls.key or not cls.display_label().strip():
            raise ImproperlyConfigured("Archive extractors require a key and label.")
        for attr in ("subject_resource", "target_resource"):
            label = getattr(cls, attr)
            try:
                model = apps.get_model(label)
            except (LookupError, ValueError) as error:
                raise ImproperlyConfigured(f"Archive extractor {cls.key!r} has unknown {attr}.") from error
            if model._meta.label != label:
                raise ImproperlyConfigured(f"Archive extractor {cls.key!r} must use canonical {attr}.")
        if cls.subject_resource not in {"storage.File", "storage.Drive"}:
            raise ImproperlyConfigured("Archive extractors require a storage.File or storage.Drive subject.")


def _subject(ctx: Any) -> Any:
    subject = ctx.subject
    if subject is None or subject._meta.label not in {"storage.File", "storage.Drive"}:
        raise ValidationError("Archive imports require a storage.File or storage.Drive subject.")
    return subject


def _proposal(extractor: type[ArchiveExtractor]) -> ArchiveProposal:
    return ArchiveProposal(
        extractor=extractor.key, label=extractor.display_label(), target_resource=extractor.target_resource,
    )


def _validate_proposals(proposals: list[ArchiveProposal]) -> str | None:
    if not proposals or len({proposal.extractor for proposal in proposals}) != len(proposals):
        raise ValidationError("Archive review requires distinct recognized extractors.")
    for proposal in proposals:
        if proposal != _proposal(ArchiveExtractor.resolve_class(proposal.extractor)):
            raise ValidationError("Archive extractor metadata changed after recognition.")
    resources = {proposal.target_resource for proposal in proposals}
    return resources.pop() if len(resources) == 1 else None


class ArchiveProbe(Step[None, ArchiveProbeOutput, None]):
    """Run each matching provider's bounded recognition in IO mode."""

    key = "archive_probe"
    icon = "archive"
    label = "Probe archive"
    summary = "Find what an archive contains and propose where to import it."
    mode = StepMode.IO
    outcomes = {"recognized": "Recognized", "unrecognized": "Unrecognized"}

    def run(self, ctx: Any) -> Settlement:
        subject = _subject(ctx)
        proposals = []
        for extractor in ArchiveExtractor.registered_classes():
            if extractor.subject_resource != subject._meta.label:
                continue
            ctx.heartbeat()
            recognized = extractor().recognizes(subject)
            if type(recognized) is not bool:
                raise TypeError(f"{extractor.__name__}.recognizes() must return bool.")
            if recognized:
                proposals.append(_proposal(extractor))
        ctx.record(subject, "Archive source")
        return ctx.done(ArchiveProbeOutput(proposals=proposals), outcome="recognized" if proposals else "unrecognized")


class ArchiveGate(DecisionStep[ArchiveProbeOutput, list[ArchiveMappingUnit], ArchiveGateConfig]):
    """Choose one readable writable target for the recognized archive."""

    key = "archive_gate"
    icon = "help"
    label = "Confirm archive targets"
    summary = "Ask a person to confirm the archive's import targets."
    outcomes = {"mapped": "Mapped", "skipped": "Skipped", "unsupported": "Missing or incompatible targets"}

    def ask(self, ctx: Any) -> Settlement:
        subject = _subject(ctx)
        proposals = ctx.input.proposals
        resource = _validate_proposals(proposals)
        if resource is None:
            return ctx.done([], outcome="unsupported")
        targets_query = apps.get_model(resource).objects.with_actor(ctx.actor).with_action("write").for_write()
        for proposal in proposals:
            targets_query = targets_query.filter(**ArchiveExtractor.resolve_class(proposal.extractor).target_filters)
        targets = list(targets_query.order_by("pk"))
        if not targets:
            instructions = dict.fromkeys(
                ArchiveExtractor.resolve_class(proposal.extractor).target_instructions for proposal in proposals
            )
            return ctx.fail(" ".join([
                "No writable archive import target is available.",
                *(instruction for instruction in instructions if instruction),
            ]))
        mappings = {
            public_id_of(target): [
                ArchiveMappingUnit(extractor=item.extractor, target=public_id_of(target)).model_dump()
                for item in proposals
            ]
            for target in targets
        }
        assignee = ctx.load(apps.get_model("iam.User"), ctx.config.assignee) if ctx.config.assignee else ctx.actor
        return ctx.ask(
            DecisionRequest(
                kind="map-archive",
                records=(subject, *targets),
                assignees=(assignee,),
                requester=None,
                proposal=DecisionProposal.model_validate(
                    {
                        "alternatives": (
                            *(
                                {"key": public_id_of(target), "label": str(target), "outcome": "mapped"}
                                for target in targets
                            ),
                            {"key": "skip", "label": "Skip archive", "outcome": "skipped"},
                        )
                    }
                ),
                context=DecisionContext(
                    facts=(
                        DecisionFact(
                            pointer="/mappings",
                            label="Archive targets",
                            value=cast(JsonValue, mappings),
                            authority=FactAuthority.SOURCE,
                        ),
                    )
                ),
            ),
            state={"mappings": mappings},
        )

    def continue_with(self, ctx: Any, decision: Any, outcome: str) -> Settlement:
        if outcome == "skipped":
            return ctx.done([], outcome="skipped")
        resource = _validate_proposals(ctx.input.proposals)
        if resource is None:
            raise ValidationError("Archive extractors no longer agree on their target model.")
        mappings = [ArchiveMappingUnit.model_validate(item) for item in ctx.state["mappings"][decision.verdict[0]]]
        for item in mappings:
            ctx.record(ctx.load(apps.get_model(resource), item.target), "Archive import target")
        return ctx.done(mappings, outcome="mapped")


class ArchiveExecute(Step[ArchiveMappingUnit, ArchiveExecutionOutput, None]):
    """Authorize the target for writing before a fenced extractor effect."""

    key = "archive_execute"
    icon = "archive"
    label = "Import archive unit"
    summary = "Import one unit of an archive."
    mode = StepMode.IO
    workload = Workload.BULK
    effect_idempotent = True
    outcomes = {"completed": "Completed"}

    def run(self, ctx: Any) -> Settlement:
        subject = _subject(ctx)
        unit = ctx.input
        extractor = ArchiveExtractor.resolve_class(unit.extractor)
        if extractor.subject_resource != subject._meta.label:
            raise ValidationError("Archive extractor does not accept this storage container.")
        target = ctx.load(apps.get_model(extractor.target_resource), unit.target, permission="write")
        if not type(target)._base_manager.filter(pk=target.pk, **extractor.target_filters).exists():
            raise ValidationError(
                "The selected target no longer accepts this archive. Check its configuration and state.",
            )
        target_id = public_id_of(target)
        ctx.heartbeat()
        ctx.begin_effect()
        result = extractor().execute(subject, target_id, ArchiveExecutionReporter(ctx))
        ctx.record(target, "Imported archive target")
        if isinstance(result, NextPage):
            return result
        return ctx.done(
            ArchiveExecutionOutput(extractor=unit.extractor, target=target_id, result=result), outcome="completed"
        )


class ArchiveSummary(Step[list[MapItem[ArchiveExecutionOutput]], list[MapItem[ArchiveExecutionOutput]], None]):
    """Retain ordered item evidence after either map outcome."""

    key = "archive_summary"
    icon = "reports"
    label = "Summarize archive import"
    summary = "Summarize what an archive import did, item by item."
    outcomes = {"complete": "Complete", "partial": "Partial import"}

    def run(self, ctx: Any) -> Settlement:
        return ctx.done(ctx.input, outcome="partial" if any(item.outcome == "error" for item in ctx.input)
                        else "complete")


check_archive_extractor_registry = partial(check_impl_registry, ArchiveExtractor)
