"""Per-model admission composes native scoped reads and keeps projection defaults."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from pydantic import ValidationError as ContractError
from rebac import actor_context, system_context

from angee.base.checks import check_reference_permissions
from angee.base.models.identity import public_id_of
from angee.provenance.context import changeset
from angee.provenance.evidence import EvidenceReference, readable_evidence, readable_records
from tests.referencepermissions.fixtures import install, revoke
from tests.referencepermissions.fixtures import reference_run as reference_run
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import Reference, ReferenceChild


def test_mixed_reference_permissions_preserve_reader_and_child_boundaries(references, reference_run):
    r = references
    refs = [EvidenceReference.of(r.source), EvidenceReference.of(r.selection)]
    resolved = readable_records(
        refs, (r.service,), reference=True, role="evidence",
    )
    assert set(resolved) == {r.source, r.selection}
    assert readable_records(
        [refs[1], refs[0], refs[1]], (r.service,), reference=True, role="evidence",
    ) == [r.selection, r.source]
    assert readable_evidence(refs, r.service) == refs[1:]
    with pytest.raises(PermissionDenied):
        readable_records([EvidenceReference.of(r.child)], (r.service,), permission="reference_read")
    revoke(r.source, "referencer", r.service)
    with pytest.raises(PermissionDenied):
        readable_records(refs[:1], (r.service,), permission="reference_read")


@pytest.mark.parametrize("permission", ["read", "unknown", "", None])
def test_invalid_or_missing_permission_fails_closed(references, permission):
    with pytest.raises((PermissionDenied, ValueError)):
        readable_records([EvidenceReference.of(references.source)], (references.service,), permission=permission)


def test_no_actor_and_untrusted_permission_fail_closed(references):
    ref = EvidenceReference.of(references.source)
    with pytest.raises(ContractError):
        EvidenceReference.model_validate({**ref.model_dump(), "permission": "reference_read"})
    with system_context(reason="tests.reference_permissions.admission"):
        with pytest.raises(PermissionDenied):
            readable_records([ref], (None,), permission="reference_read")
        with pytest.raises(ValidationError):
            readable_records([ref], (), permission="reference_read")



def test_canonical_child_uses_parent_allow_list_and_fresh_rows(references, reference_run):
    r = references
    r.concrete.name = "Forged caller value"
    resolved = readable_records([EvidenceReference.of(r.concrete)], (r.service,), reference=True, role="evidence")
    assert len(resolved) == 1 and type(resolved[0]) is Reference
    assert resolved[0].name == "Concrete reference"
    assert not Reference.objects.with_actor(r.service).filter(pk=r.concrete.pk).exists()


def test_actor_policy_is_resolved_separately_for_each_participant(references, reference_run):
    r = references
    with pytest.raises(PermissionDenied):
        readable_records([EvidenceReference.of(r.source)], (r.service, r.outsider), reference=True, role="asking")


@pytest.mark.parametrize("permission", ["read", "write", "manage", "delete", "create", "write__name", "unknown", ""])
def test_model_allow_list_system_check_uses_effective_permissions(references, monkeypatch, permission):
    monkeypatch.setattr(Reference, "reference_permissions", frozenset({permission}))
    findings = check_reference_permissions(databases=["default"])
    assert any(error.id == "angee.E058" and error.obj is Reference for error in findings)


@pytest.mark.parametrize("databases", [None, [], ["default"]])
@pytest.mark.parametrize("permission", ["reference_read", "unknown"])
def test_reference_permission_check_needs_no_database(monkeypatch, django_db_blocker, databases, permission):
    """Migration-time checks validate declarations even before REBAC's tables exist."""
    monkeypatch.setattr(Reference, "reference_permissions", frozenset({permission}))
    with django_db_blocker.block():
        findings = check_reference_permissions(databases=databases)
    assert [error.id for error in findings if error.obj is Reference] == (
        [] if permission == "reference_read" else ["angee.E058"]
    )


def test_concrete_model_label_still_uses_parent_allow_list(references, reference_run):
    row, = readable_records(
        [EvidenceReference(model=ReferenceChild._meta.label, id=public_id_of(references.concrete))],
        (references.service,), reference=True, role="subject",
    )
    assert type(row) is ReferenceChild and row.name == "Concrete reference"


def test_version_origin_is_not_a_workflow_run(references):
    r = references
    workflow = install(r)
    with actor_context(r.service), changeset(fresh=True, origin=workflow.published):
        with pytest.raises(PermissionDenied):
            readable_records([EvidenceReference.of(r.source)], (r.service,), reference=True, role="asking")
