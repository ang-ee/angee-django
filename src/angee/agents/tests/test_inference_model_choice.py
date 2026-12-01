"""How a step chooses its inference model, and the optional approval lock that admits it."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test.utils import CaptureQueriesContext
from pydantic import BaseModel
from rebac import system_context

from angee.agents.models import (
    TEXT_INFERENCE_MODEL_USES,
    InferenceModelStatus,
    InferenceModelUnavailable,
    InferenceModelUse,
    inference_model_field,
)
from angee.agents.testing.providers import make_provider
from angee.base.schemas.forms import config_form_spec

InferenceModel = apps.get_model("agents", "InferenceModel")

CHAT = frozenset({InferenceModelUse.CHAT})
DECISION = frozenset({InferenceModelUse.DECISION})


class ClassifyingStepConfig(BaseModel):
    """A step config declaring its model choices, as consumer steps do."""

    classification_model: str | None = inference_model_field("classification", uses=DECISION)
    mapping_model: str | None = inference_model_field("mapping", uses=TEXT_INFERENCE_MODEL_USES)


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


def test_inference_model_field_offers_a_picker_of_the_callable_models_of_its_uses() -> None:
    assert ClassifyingStepConfig().model_dump() == {"classification_model": None, "mapping_model": None}
    spec = config_form_spec(ClassifyingStepConfig.model_json_schema(by_alias=True), owner="ClassifyingStepConfig")
    field = spec["properties"]["classification_model"]
    assert field["label"] == "Classification model"
    assert field["nullable"] and field["omittable"]
    assert field["relation"] == {
        "resource": "agents.InferenceModel",
        "filters": [
            {"operator": "in", "field": "model_use", "value": ["decision"]},
            {"operator": "nin", "field": "status", "value": ["deprecated", "retired"]},
        ],
    }
    assert spec["properties"]["mapping_model"]["label"] == "Mapping model"
    assert spec["properties"]["mapping_model"]["relation"]["filters"][0]["value"] == ["chat", "multimodal"]


def test_choose_prefers_the_run_then_the_step_then_the_catalogue_default(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner = provider.owner
    run, configured = str(rows["run"].sqid), str(rows["configured"].sqid)
    assert InferenceModel.objects.choose(owner, "mapping", uses=CHAT, model=run, configured=configured) == rows["run"]
    assert InferenceModel.objects.choose(owner, "mapping", uses=CHAT, configured=configured) == rows["configured"]
    assert InferenceModel.objects.choose(owner, "mapping", uses=CHAT) == rows["default"]
    assert InferenceModel.objects.choose(owner, "mapping", uses=CHAT, catalogue_default=False) is None
    assert InferenceModel.objects.choose(owner, "mapping", uses={InferenceModelUse.IMAGE}) is None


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
        ("imd_missing", PermissionDenied, "You cannot read the configured inference model."),
    )
    for chosen, error, message in refusals:
        with pytest.raises(error, match=message):
            InferenceModel.objects.choose(owner, "mapping", uses=CHAT, configured=chosen)
        with pytest.raises(error, match=message):
            InferenceModel.objects.choose(owner, "mapping", uses=CHAT, model=chosen, configured=configured)
    with pytest.raises(PermissionDenied, match="cannot read"):
        InferenceModel.objects.choose(stranger, "mapping", uses=CHAT, configured=configured)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [rows["default"].deployment_identity()]}
    with pytest.raises(PermissionDenied, match="not approved"):
        InferenceModel.objects.choose(owner, "mapping", uses=CHAT, configured=configured)
    assert InferenceModel.objects.choose(owner, "mapping", uses=CHAT) == rows["default"]


def test_a_decision_role_offers_and_chooses_only_decision_models(catalogue: Any, settings: Any) -> None:
    """Classification answers typed questions, which only a decision deployment serves."""

    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner = provider.owner
    assert InferenceModel.objects.choose(owner, "classification", uses=DECISION) == rows["decision"]
    with pytest.raises(InferenceModelUnavailable, match="one of these uses: decision"):
        InferenceModel.objects.choose(owner, "classification", uses=DECISION, configured=str(rows["ordinary"].sqid))


def test_choose_reads_the_same_statements_whatever_the_catalogue_size(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    owner, configured = provider.owner, str(rows["configured"].sqid)

    def statements() -> tuple[int, int]:
        counts = []
        for kwargs in ({}, {"configured": configured}):
            # A changed setting reloads the permission schema once; measure the read after it.
            InferenceModel.objects.choose(owner, "mapping", uses=CHAT, **kwargs)
            with CaptureQueriesContext(connection) as captured:
                InferenceModel.objects.choose(owner, "mapping", uses=CHAT, **kwargs)
            counts.append(len(captured))
        return counts[0], counts[1]

    small = statements()
    # Two statements for the default, one scoped catalogue read; four for a given model, its row and read check.
    assert small == (2, 4)
    with system_context(reason="test.agents.choice.large_catalogue"):
        for index in range(12):
            InferenceModel.objects.create(provider=provider, name=f"extra-{index}")
    assert statements() == small
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [
        {"backend": "ollama", "native_model": name, "endpoint": "http://localhost:11434/v1"}
        for name in ("extra-11", "configured")
    ]}
    assert statements() == small


def test_approval_matches_a_stable_identity_with_optional_row_pins(catalogue: Any, settings: Any) -> None:
    provider, rows = catalogue
    model = rows["ordinary"]
    identity = model.deployment_identity()
    stable = {"backend": "ollama", "native_model": "ordinary", "endpoint": "http://localhost:11434/v1"}
    assert {key: identity[key] for key in stable} == stable
    for approved in (stable, {**stable, "model": identity["model"]}, {**stable, "provider": identity["provider"]},
                     identity):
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


@pytest.mark.parametrize("entry", [
    {"native_model": "ordinary", "endpoint": ""},
    {"backend": "ollama", "endpoint": ""},
    {"backend": "ollama", "native_model": "ordinary"},
    {"model": "imd_x", "provider": "int_x"},
    {"backend": "ollama", "native_model": "ordinary", "endpoint": "", "natve_model": "ordinary"},
    {"backend": "ollama", "native_model": 7, "endpoint": ""},
    {"backend": "ollama", "native_model": "ordinary", "endpoint": "", "model": None},
])
def test_a_malformed_approval_entry_fails_closed(settings: Any, entry: dict[str, Any]) -> None:
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"mapping": [entry]}
    with pytest.raises(ValueError, match="mapping deployment approval policy is invalid"):
        InferenceModel().require_approved("mapping")
