"""Per-model admission composes native scoped reads and keeps projection defaults."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from pydantic import ValidationError as ContractError
from rebac import system_context

from angee.provenance.evidence import EvidenceReference, readable_evidence, readable_records
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.fixtures import revoke
from tests.referencepermissions.models import Reference


def test_mixed_reference_permissions_preserve_reader_and_child_boundaries(references):
    r = references
    refs = [EvidenceReference.of(r.source), EvidenceReference.of(r.selection)]
    resolved = readable_records(
        refs, (r.service,), permission=lambda model: "reference_read" if model is Reference else "read",
    )
    assert set(resolved) == {r.source, r.selection}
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
