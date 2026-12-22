"""Ask-and-continue support over independent decisions."""

from typing import Any

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field, field_validator
from rebac import PermissionDenied, RebacMixin, actor_context, system_context

from angee.base.models.identity import public_id_of
from angee.base.models.persistence import PersistenceMixin
from angee.base.permissions import require_rebac_queryset
from angee.base.querysets import row_lock_paths, row_lock_queryset
from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRequest
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import StatementsMixin
from angee.workflows.states import DONE_OUTCOME
from angee.workflows.steps import Done, Settlement, Step, StepMode


def apply_proposals(decision: Any, *, actor: Any, ctx: Any = None) -> str:
    """Apply one verdict in authored order through each record's write owner.

    A chosen alternative that ``creates`` records is refused: a new record is its
    asker's to create, from the answer's values.

    On a record that keeps statements, the fields a chosen action sets are the
    applying person's statement, whether or not a value changed, and cite the
    decision. A reader tells an override by decision from a manual edit by that
    citation. An applying actor who is no person states nothing.
    """
    outcomes = set()
    with transaction.atomic(), actor_context(actor):
        if decision.is_open:
            raise ValidationError("The decision is still open.")
        if decision.verdict == []:
            raise ValidationError("A withdrawn decision cannot be applied.")
        selected = DecisionProposal.model_validate(decision.proposal).choose(
            decision.verdict, values=decision.verdict_values, items=decision.verdict_items,
        )
        links = {link.record_public_id: link for link in decision.records.with_actor(actor).all()}
        for alternative in selected:
            outcomes.add(alternative.outcome)
            if alternative.creates:
                raise ValidationError("Applying a verdict writes concerned records; its asker creates new ones.")
            for identity, actions in alternative.actions.items():
                link = links.get(identity)
                reference = link.record if link is not None else None
                if reference is None:
                    raise ValidationError("The record for a chosen action is missing or inaccessible.")
                target_model = actions.target_model(reference)
                targets = require_rebac_queryset(target_model, actor=actor).for_write().filter(pk=reference.pk)
                record = targets.get()
                try:
                    if isinstance(record, PersistenceMixin):
                        proposed = actions.resolve(record, context={"actor": actor},
                                                   values=(decision.verdict_values or {}).get(identity))
                        record.prepare_lock_subject(proposed).lock_subject()
                        record = targets.get()
                    else:
                        record = targets.select_for_update(of=row_lock_paths(target_model)).get()
                    if isinstance(record, RebacMixin) and not record.with_actor(actor).has_access("write"):
                        raise PermissionDenied(f"Denied: cannot write {target_model._meta.label} {identity!r}")
                    values = actions.resolve(record, context={"actor": actor},
                                             values=(decision.verdict_values or {}).get(identity))
                except ValueError as error:
                    raise ValidationError(str(error)) from error
                # Before this action writes: the called method's own guard, as the one applying.
                actions.guard(record, actor=actor)
                relations = {}
                updated = []
                for name, value in values.items():
                    if record._meta.get_field(name).many_to_many:
                        relations[name] = value
                    else:
                        setattr(record, name, value)
                        updated.append(name)
                if values:
                    record.full_clean()
                    if any(field.name == "updated_at" for field in record._meta.fields):
                        updated.append("updated_at")
                    if updated:
                        stated: dict[str, Any] = {}
                        if isinstance(record, StatementsMixin):
                            stated = {
                                "statement_evidence": (EvidenceReference.of(decision),), "state_unchanged": True,
                            }
                        record.save(update_fields=updated, **stated)
                    for name, value in relations.items():
                        getattr(record, name).set(value)
                    if ctx is not None:
                        ctx.record(record, operation="changed")
                if actions.record:
                    if ctx is not None:
                        ctx.record(record, operation="called")
                    getattr(record, actions.record.call)(**actions.record.arguments)
    return next(iter(outcomes)) if len(outcomes) == 1 else DONE_OUTCOME


class DecisionStep[I, O, C](Step[I, O, C]):
    """Ask one question, then apply its verdict in the step's body transaction."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.mode != StepMode.DATABASE:
            raise ImproperlyConfigured("Decision steps require DATABASE mode.")

    def run(self, ctx: Any) -> Settlement:
        """Ask, then apply the verdict once the question is answered.

        A step woken while its question is still open (``WorkflowExecutor.reask_decision``)
        asks again (``Ask.admit``). The question is locked first, so an answer given
        meanwhile is applied here or refused as stale. A step that finishes without
        asking again withdraws it: nothing would apply its answer.
        """
        question = ctx.step_run.decision
        if question is not None and question.is_open:
            question = row_lock_queryset(type(question)).get(pk=question.pk)
        if question is None or question.is_open:
            settlement = self.ask(ctx)
            if question is not None and isinstance(settlement, Done):
                with system_context(reason="workflows.ask.withdraw"):
                    question.withdraw(actor=ctx.actor, reason="Its step finished without asking it again.")
            return settlement
        decision = question.with_actor(ctx.actor)
        outcome = self.apply(ctx, decision)
        return self.continue_with(ctx, decision, outcome)

    def apply(self, ctx: Any, decision: Any) -> str:
        """Domain steps may dispatch all changes to a stronger record owner."""
        return apply_proposals(decision, actor=ctx.actor, ctx=ctx)

    def ask(self, ctx: Any) -> Settlement:
        raise NotImplementedError

    def continue_with(self, ctx: Any, decision: Any, outcome: str) -> Settlement:
        return ctx.done(
            {"decision": public_id_of(decision), "chosen": decision.verdict}, outcome=outcome,
        )


class DecisionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(min_length=1)
    assignees: tuple[str, ...] = ()
    proposal: DecisionProposal
    requester: str | None = None
    context: DecisionContext = Field(default_factory=DecisionContext)

    @field_validator("proposal")
    @classmethod
    def validate_applied(cls, proposal: DecisionProposal) -> DecisionProposal:
        """A configured question is applied by :func:`apply_proposals`, which creates no record."""
        if any(alternative.creates for alternative in proposal.alternatives):
            raise ValueError("A configured question writes its concerned record; it creates none.")
        return proposal


class AskDecision(DecisionStep[None, None, DecisionConfig]):
    """A configured question about the run's record."""

    key = "ask_decision"
    icon = "help"
    label = "Ask decision"
    summary = "Ask a person a configured question about the run's record."

    @classmethod
    def outcomes_for(cls, config: DecisionConfig) -> dict[str, str]:
        return {
            DONE_OUTCOME: "Chosen outcomes",
            **{alternative.outcome: alternative.label for alternative in config.proposal.alternatives},
        }

    def ask(self, ctx: Any) -> Settlement:
        user = apps.get_model("iam", "User")
        proposal = ctx.config.proposal.model_dump(mode="json")
        for alternative in proposal["alternatives"]:
            actions = alternative["actions"]
            if set(actions) - {"subject"}:
                raise ValidationError("Configured actions use the symbolic subject key.")
            alternative["actions"] = {public_id_of(ctx.subject): value for value in actions.values()}
        return ctx.ask(
            DecisionRequest(
                kind=ctx.config.kind,
                records=(ctx.subject,),
                assignees=tuple(ctx.load(user, identity) for identity in ctx.config.assignees),
                requester=None if ctx.config.requester is None else ctx.load(user, ctx.config.requester),
                proposal=DecisionProposal.model_validate(proposal),
                context=ctx.config.context,
            )
        )
