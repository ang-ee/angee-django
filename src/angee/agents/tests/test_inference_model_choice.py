"""How a step chooses its inference model, and the optional approval lock that admits it."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError
from rebac import system_context

from angee.agents.checks import check_approved_deployments
from angee.agents.models import (
    InferenceModelStatus,
    InferenceModelUnavailable,
    InferenceModelUse,
    inference_model_field,
)
from angee.agents.testing.providers import make_provider
from angee.agents.testing.roles import Role
from angee.base.schemas.forms import config_form_spec

InferenceModel = apps.get_model("agents", "InferenceModel")

ENDPOINT = "http://localhost:11434/v1"


class ClassifyingStepConfig(BaseModel):
    """A step config declaring its model choices, as consumer steps do."""

    model_config = ConfigDict(extra="forbid")
    classification_model: str | None = inference_model_field(Role.CLASSIFICATION)
    mapping_model: str | None = inference_model_field(Role.MAPPING)


@pytest.fixture
def catalogue(db: None) -> Any:
    provider = make_provider("choice-ollama", backend_class="ollama")
    with system_context(reason="test.agents.choice.seed"):
        rows = {
            "ordinary": InferenceModel.objects.create(provider=provider, name="ordinary"),
            "default": InferenceModel.objects.create(provider=provider, name="default", is_default=True),
            "configured": InferenceModel.objects.create(provider=provider, name="configured"),
            "run": InferenceModel.objects.create(provider=provider, name="run"),
            "retired": InferenceModel.objects.create(
                provider=provider, name="retired", status=InferenceModelStatus.RETIRED,
            ),
            "decision": InferenceModel.objects.create(
                provider=provider, name="decision", model_use=InferenceModelUse.DECISION,
            ),
        }
    return provider, rows


def lock(*names: str, role: str = "mapping") -> dict[str, list[dict[str, str]]]:
    return {role: [{"backend": "ollama", "native_model": name, "endpoint": ENDPOINT} for name in names]}


def test_inference_model_field_offers_a_picker_of_the_callable_models_of_its_role() -> None:
    assert ClassifyingStepConfig().model_dump() == {"classification_model": None, "mapping_model": None}
    spec = config_form_spec(ClassifyingStepConfig.model_json_schema(by_alias=True), owner="ClassifyingStepConfig")
    field = spec["properties"]["classification_model"]
    assert field["label"] == "Classification Model"
    assert field["nullable"] and field["omittable"]
    assert field["relation"] == {
        "resource": "agents.InferenceModel",
        "filters": [
            {"operator": "in", "field": "model_use", "value": ["decision"]},
            {"operator": "nin", "field": "status", "value": ["deprecated", "retired"]},
        ],
    }
    assert spec["properties"]["mapping_model"]["relation"]["filters"][0]["value"] == ["chat", "multimodal"]


def test_the_field_admits_its_value_for_an_actor_in_validation_context(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner = provider.owner
    assert ClassifyingStepConfig.model_validate({"mapping_model": str(rows["decision"].sqid)}).mapping_model
    admitted = ClassifyingStepConfig.model_validate(
        {"classification_model": str(rows["decision"].sqid), "mapping_model": str(rows["configured"].sqid)},
        context={"actor": owner},
    )
    assert admitted.classification_model == str(rows["decision"].sqid)
    for field, value, message in (
        ("mapping_model", str(rows["decision"].sqid), "one of these uses: chat, multimodal"),
        ("mapping_model", str(rows["retired"].sqid), "Select an available inference model."),
        ("classification_model", "imd_missing", "no longer exists"),
    ):
        with pytest.raises(PydanticValidationError, match=message) as refused:
            ClassifyingStepConfig.model_validate({field: value}, context={"actor": owner})
        assert refused.value.errors()[0]["loc"] == (field,)


def test_choose_prefers_the_run_then_the_step_then_the_catalogue_default(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner = provider.owner
    run, configured = str(rows["run"].sqid), str(rows["configured"].sqid)
    assert InferenceModel.objects.choose(owner, Role.MAPPING, model=run, configured=configured) == rows["run"]
    assert InferenceModel.objects.choose(owner, Role.MAPPING, configured=configured) == rows["configured"]
    assert InferenceModel.objects.choose(owner, Role.MAPPING) == rows["default"]
    assert InferenceModel.objects.choose(owner, Role.MAPPING, catalogue_default=False) is None
    assert InferenceModel.objects.choose(owner, Role.RECOGNITION) is None


def test_choose_refuses_an_unusable_choice_without_falling_back(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    owner = provider.owner
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    configured = str(rows["configured"].sqid)
    with system_context(reason="test.agents.choice.stranger"):
        stranger = get_user_model().objects.create_user(username="choice-no-read")
    refusals = (
        (str(rows["retired"].sqid), InferenceModelUnavailable, "Select an available inference model."),
        (str(rows["decision"].sqid), InferenceModelUnavailable, "one of these uses: chat"),
        ("imd_missing", InferenceModelUnavailable, "The selected inference model no longer exists."),
    )
    for chosen, error, message in refusals:
        with pytest.raises(error, match=message):
            InferenceModel.objects.choose(owner, Role.MAPPING, configured=chosen)
        with pytest.raises(error, match=message):
            InferenceModel.objects.choose(owner, Role.MAPPING, model=chosen, configured=configured)
    with pytest.raises(PermissionDenied, match="You cannot read the selected inference model."):
        InferenceModel.objects.choose(stranger, Role.MAPPING, configured=configured)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = lock("default")
    with pytest.raises(PermissionDenied, match="not approved"):
        InferenceModel.objects.choose(owner, Role.MAPPING, configured=configured)
    assert InferenceModel.objects.choose(owner, Role.MAPPING) == rows["default"]


def test_a_decision_role_offers_and_chooses_only_decision_models(catalogue: Any, settings: Any) -> None:
    """Classification answers typed questions, which only a decision deployment serves."""

    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner = provider.owner
    assert InferenceModel.objects.choose(owner, Role.CLASSIFICATION) == rows["decision"]
    with pytest.raises(InferenceModelUnavailable, match="one of these uses: decision"):
        InferenceModel.objects.choose(owner, Role.CLASSIFICATION, configured=str(rows["ordinary"].sqid))


def test_choose_reads_the_same_statements_whatever_the_catalogue_size(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner, configured = provider.owner, str(rows["configured"].sqid)

    def statements() -> tuple[int, int]:
        counts = []
        for kwargs in ({}, {"configured": configured}):
            # A changed setting reloads the permission schema once; measure the read after it.
            InferenceModel.objects.choose(owner, Role.MAPPING, **kwargs)
            with CaptureQueriesContext(connection) as captured:
                InferenceModel.objects.choose(owner, Role.MAPPING, **kwargs)
            counts.append(len(captured))
        return counts[0], counts[1]

    small = statements()
    # Both paths read the schema revision, then one scoped read of the catalogue or of the given row.
    assert small == (2, 2)
    with system_context(reason="test.agents.choice.large_catalogue"):
        for index in range(12):
            InferenceModel.objects.create(provider=provider, name=f"extra-{index}")
    assert statements() == small
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = lock("extra-11", "configured")
    assert statements() == small


def test_the_default_stops_at_the_first_usable_model(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = lock("default", "ordinary")
    with patch.object(InferenceModel, "deployment_identity", autospec=True,
                      side_effect=InferenceModel.deployment_identity) as identity:
        assert InferenceModel.objects.choose(provider.owner, Role.MAPPING) == rows["default"]
    assert identity.call_count == 1
    with patch.object(InferenceModel, "approvals_for", side_effect=InferenceModel.approvals_for) as approvals:
        assert tuple(InferenceModel.objects.usable(provider.owner, Role.MAPPING)) == (rows["default"], rows["ordinary"])
    assert approvals.call_count == 1


def test_approval_matches_a_stable_identity_with_optional_row_pins(catalogue: Any, settings: Any) -> None:
    _provider, rows = catalogue
    model = rows["ordinary"]
    identity = model.deployment_identity()
    stable = {"backend": "ollama", "native_model": "ordinary", "endpoint": ENDPOINT}
    assert {key: identity[key] for key in stable} == stable
    for approved in (stable, {**stable, "model": identity["model"]}, {**stable, "provider": identity["provider"]},
                     identity, {**stable, "endpoint": f" {ENDPOINT}/ "}):
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [approved]}
        model.require_approved("mapping")
    for denied in ({**stable, "native_model": "other"}, {**stable, "endpoint": "http://localhost:9999/v1"},
                   {**stable, "model": str(rows["default"].sqid)}, {**stable, "provider": "int_other"}):
        settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [denied]}
        with pytest.raises(PermissionDenied, match="not approved"):
            model.require_approved("mapping")
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"classification": [stable]}
    with pytest.raises(PermissionDenied, match="not approved"):
        model.require_approved("mapping")


MALFORMED_ENTRIES = [
    {"native_model": "ordinary", "endpoint": ""},
    {"backend": "ollama", "endpoint": ""},
    {"backend": "ollama", "native_model": "ordinary"},
    {"model": "imd_x", "provider": "int_x"},
    {"backend": "ollama", "native_model": "ordinary", "endpoint": "", "natve_model": "ordinary"},
    {"backend": "ollama", "native_model": 7, "endpoint": ""},
    {"backend": "ollama", "native_model": "ordinary", "endpoint": "", "model": None},
]


@pytest.mark.parametrize("entry", MALFORMED_ENTRIES)
def test_a_malformed_approval_entry_fails_closed(settings: Any, entry: dict[str, Any]) -> None:
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [entry]}
    with pytest.raises(ValueError, match="mapping deployment approval policy is invalid"):
        InferenceModel().require_approved("mapping")


@pytest.mark.parametrize("policy", [*({"mapping": [entry]} for entry in MALFORMED_ENTRIES), [], {"mapping": None}])
def test_the_system_check_refuses_a_malformed_lock_at_startup(settings: Any, policy: Any) -> None:
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = policy
    (error,) = check_approved_deployments()
    assert error.id == "agents.E001" and "ANGEE_INFERENCE_APPROVED_DEPLOYMENTS is invalid" in error.msg


@pytest.mark.parametrize("policy, location", [
    ({"mapping": [{"backend": "ollama", "native_model": "x", "endpoint": "", "natve_model": "x"}]},
     "mapping.0.natve_model"),
    ({"mapping": [{"native_model": "x", "endpoint": ""}]}, "mapping.0.backend"),
    ({"mapping": None}, "mapping:"),
    ([], "its root"),
])
def test_the_system_check_names_the_role_and_entry_it_refuses(settings: Any, policy: Any, location: str) -> None:
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = policy
    (error,) = check_approved_deployments()
    assert f"is invalid at {location}" in error.msg


@pytest.mark.parametrize("policy", [None, {}, lock("ordinary"), {"mapping": [], "classification": ()}])
def test_the_system_check_accepts_a_well_formed_lock(settings: Any, policy: Any) -> None:
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = policy
    assert check_approved_deployments() == []
