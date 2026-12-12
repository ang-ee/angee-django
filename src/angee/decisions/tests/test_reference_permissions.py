"""The asker may cite a narrow reference; every human role keeps ordinary read/write."""

import pytest
from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from pydantic import ValidationError as ContractError
from rebac import actor_context, system_context
from tests.referencepermissions.fixtures import grant, revoke
from tests.referencepermissions.fixtures import reference_run as reference_run
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import Reference

from angee.base.testing.signals import observe
from angee.decisions.contracts import DecisionRequest
from angee.decisions.signals import decision_asked
from angee.workflows.decision_steps import apply_proposals

Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")
Selection = apps.get_model("referencepermissions", "Selection")


def test_qualified_asker_cites_and_proposes_without_read_or_child_access(references, reference_run):
    r = references
    decision = Decision.objects.ask(r.selection.question(), actor=r.service)
    assert decision.context_for(r.service).references == ()
    assert len(decision.context_for(r.human).references) == 1
    assert not Reference.objects.with_actor(r.service).filter(pk__in=[r.source.pk, r.child.pk]).exists()
    assert not Reference.objects.with_actor(r.service).with_action("write").filter(pk=r.source.pk).exists()
    answered = decision.decide(actor=r.human, chosen=["select"])
    assert apply_proposals(answered, actor=r.human) == "done"
    assert Selection.system_queryset().get(pk=r.selection.pk).selected_id == r.source.pk


@pytest.mark.parametrize("role", ["assignee", "requester", "asker_assignee", "asker_requester"])
def test_qualified_human_roles_still_require_ordinary_read(references, reference_run, role):
    r = references
    person = r.service if role.startswith("asker_") else r.outsider
    changes = {"assignees": (person,)} if role.endswith("assignee") else {"requester": person}
    request = r.selection.question().model_copy(update=changes)
    with pytest.raises(PermissionDenied), observe(Decision) as events:
        Decision.objects.ask(request, actor=r.service)
    assert events == []
    assert not Decision.system_queryset().exists()
    assert not DecisionRecord.system_queryset().exists()


@pytest.mark.parametrize("failure", ["missing", "revoked", "unlisted", "other_actor", "child"])
def test_refused_reference_admission_writes_no_question_link_or_event(references, reference_run, monkeypatch, failure):
    r = references
    request = r.selection.question()
    actor = r.service
    if failure == "missing":
        r.selection.candidate = r.other
        request = r.selection.question()
    elif failure == "revoked":
        revoke(r.source, "referencer", r.service)
    elif failure == "unlisted":
        monkeypatch.setattr(Reference, "reference_permissions", frozenset())
    elif failure == "child":
        r.selection.candidate = r.child
        request = r.selection.question()
    else:
        actor = r.outsider
    asked = []

    def receive(sender, **kwargs):
        asked.append(kwargs["decision"])

    decision_asked.connect(receive, sender=Decision, weak=False)
    try:
        with observe(Decision) as events, pytest.raises((PermissionDenied, ValidationError)):
            Decision.objects.ask(request, actor=actor)
    finally:
        decision_asked.disconnect(receive, sender=Decision)
    assert events == asked == []
    assert not Decision.system_queryset().exists()
    assert not DecisionRecord.system_queryset().exists()


@pytest.mark.parametrize("lost", ["read", "write"])
def test_answering_and_applying_never_use_the_asker_permission(references, reference_run, lost):
    r = references
    decision = Decision.objects.ask(r.selection.question(choose=True), actor=r.service)
    values = {r.selection.public_id: {"selected": r.source.public_id}}
    if lost == "read":
        revoke(r.source, "reader", r.human)
        grant(r.source, "referencer", r.human)
    else:
        revoke(r.selection, "writer", r.human)
        grant(r.selection, "reader", r.human)
    with pytest.raises((PermissionDenied, ValidationError, ObjectDoesNotExist)):
        decision.decide(actor=r.human, chosen=["select"], values=values)
    assert Decision.system_queryset().get(pk=decision.pk).verdict is None
    if lost == "read":
        grant(r.source, "reader", r.human)
    else:
        grant(r.selection, "writer", r.human)
    answered = decision.decide(actor=r.human, chosen=["select"], values=values)
    revoke(r.source if lost == "read" else r.selection, "reader" if lost == "read" else "writer", r.human)
    with pytest.raises((PermissionDenied, ValidationError, ObjectDoesNotExist)):
        apply_proposals(answered, actor=r.human)
    assert Selection.system_queryset().get(pk=r.selection.pk).selected_id is None


def test_request_cannot_supply_a_permission(references):
    with pytest.raises(ContractError, match="Extra inputs"):
        DecisionRequest.model_validate({**references.selection.question().model_dump(), "reference_permission": "read"})


def test_actorless_evidence_readers_keep_ordinary_read(references):
    r = references
    # The actorless entrypoint already requires its owner's named system scope;
    # this test uses the existing system asker only to exercise that public path.
    request = r.selection.question(choose=True).model_copy(update={"assignees": ()})
    with actor_context(r.service), system_context(reason="tests.reference_permissions.actorless"):
        with pytest.raises(PermissionDenied):
            Decision.objects.ask(request, actor=None, evidence_readers=(r.service,))
        decision = Decision.objects.ask(request, actor=None, evidence_readers=(r.human,))
    assert decision.pk


def test_narrow_service_outside_its_run_is_refused(references):
    with pytest.raises((PermissionDenied, ValidationError)):
        Decision.objects.ask(references.selection.question(), actor=references.service)
    assert not Decision._base_manager.exists()
    assert not DecisionRecord._base_manager.exists()


def test_preparation_receives_fresh_concerns(references, reference_run, monkeypatch):
    r = references
    seen = []
    prepare = Decision.prepare_request

    def prepared(cls, request, *, actor):
        seen.append(request.records[0].name)
        return prepare(request, actor=actor)

    monkeypatch.setattr(Decision, "prepare_request", classmethod(prepared))
    r.selection.name = "Caller-controlled value"
    Decision.objects.ask(r.selection.question(), actor=r.service)
    assert seen == ["Choose"]
