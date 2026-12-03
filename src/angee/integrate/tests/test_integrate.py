"""Tests for the integration runtime abstract bases."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.test.utils import isolate_apps
from rebac import system_context

from angee.base.fields.state import StateField
from angee.iam.testing import create_user
from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError
from angee.integrate.models import Bridge, IntegrationLifecycle, IntegrationRuntimeStatus
from angee.integrate.registry import models_with
from angee.integrate_vcs.registry import check_source_kind_contracts, source_kind_models

Credential = apps.get_model("integrate", "Credential")
Integration = apps.get_model("integrate", "Integration")
OAuthClient = apps.get_model("integrate", "OAuthClient")
Source = apps.get_model("integrate_vcs", "Source")
Template = apps.get_model("integrate_vcs", "Template")
VcsBridge = apps.get_model("integrate_vcs", "VcsBridge")
Vendor = apps.get_model("integrate", "Vendor")


@pytest.mark.parametrize(
    ("kind", "material", "headers"),
    [
        (CredentialKind.OAUTH, {"access_token": "token"}, {"Authorization": "Bearer token"}),
        (CredentialKind.STATIC_TOKEN, {"api_key": "token"}, {"Authorization": "Bearer token"}),
        (CredentialKind.SSH_KEY, {"private_key": "key"}, {}),
        (CredentialKind.BASIC_AUTH, {"username": "user", "password": "pass"}, {"Authorization": "Basic dXNlcjpwYXNz"}),
        (CredentialKind.APP_KEYS, {"app_id": "app", "app_secret": "secret"}, {}),
    ],
)
def test_credential_kind_owns_material_validation_and_authentication(kind, material, headers) -> None:
    """Every supported persisted kind dispatches to its existing implementation."""

    handler = CredentialKind(kind.value).handler
    assert set(handler.input_material_fields()) == set(material)
    handler.validate(material)
    credential = Credential(kind=kind.value, material=Credential.encode_material(material))
    assert credential.reveal() == material
    assert credential.auth_headers() == headers


def test_unknown_credential_kind_is_rejected() -> None:
    with pytest.raises(ValueError):
        CredentialKind("unsupported")


@pytest.mark.parametrize(
    ("kind", "material", "missing"),
    [
        (CredentialKind.SSH_KEY, {}, {"private_key"}),
        (CredentialKind.OAUTH, {}, {"access_token"}),
        (CredentialKind.BASIC_AUTH, {}, {"username", "password"}),
        (CredentialKind.BASIC_AUTH, {"username": "test-user"}, {"password"}),
        (CredentialKind.APP_KEYS, {}, {"app_id", "app_secret"}),
        (CredentialKind.APP_KEYS, {"app_secret": "synthetic-secret"}, {"app_id"}),
    ],
)
def test_credential_material_errors_identify_only_missing_fields(kind, material, missing) -> None:
    handler = kind.handler
    with pytest.raises(ValidationError) as failure:
        handler.validate(material)
    assert failure.value.message_dict == {field: ["This field is required."] for field in missing}
    handler.validate({**material, **dict.fromkeys(missing, "synthetic-value")})


@pytest.fixture
def concrete_bridge() -> Iterator[type[Bridge]]:
    """Inspect a concrete bridge without registering a nonexistent runtime table."""

    with isolate_apps():

        class ConcreteBridge(Bridge, Integration):
            """Concrete bridge used only to inspect inherited field declarations."""

            class Meta(Bridge.Meta):
                """Django model options for the concrete bridge test double."""

                abstract = False
                app_label = "tests"
                db_table = "test_integrate_bridge"
                rebac_resource_type = "tests/bridge"

        yield ConcreteBridge


def test_integrate_bases_are_abstract() -> None:
    """Bridge is an abstract inheritance base only."""

    assert Bridge._meta.abstract is True
    assert "integration" not in {field.name for field in Bridge._meta.local_fields}


def test_bridge_implementation_property_is_owned_by_integration(concrete_bridge: type[Bridge]) -> None:
    """A typed bridge contract must not shadow the parent's native selection."""

    assert "capability_impl" not in vars(Bridge)
    assert concrete_bridge.capability_impl is Integration.capability_impl


def test_bridge_declares_runtime_contract_methods() -> None:
    """Bridge exposes the contract domain subclasses implement."""

    for method_name in ("sync", "handle_webhook", "verify_webhook", "start_live", "stop_live"):
        assert callable(getattr(Bridge, method_name))


def test_concrete_bridge_inherits_scheduler_field(concrete_bridge: type[Bridge]) -> None:
    """A domain concrete bridge receives the scheduler index field."""

    field = concrete_bridge._meta.get_field("next_sync_at")

    assert isinstance(field, models.DateTimeField)


def test_bridge_sync_stage_preserves_live_column_shape(concrete_bridge: type[Bridge]) -> None:
    """The enum field keeps messaging channels' existing varchar(32) storage."""

    field = concrete_bridge._meta.get_field("sync_stage")
    assert isinstance(field, StateField)
    assert field.max_length == 32
    previous = models.CharField(
        max_length=32,
        choices=Bridge.SyncStage.choices,
        default=Bridge.SyncStage.IDLE,
        db_index=True,
    )
    assert field.deconstruct()[3] == previous.deconstruct()[3]
    assert field.db_type(connection) == previous.db_type(connection)
    assert [field.get_prep_value(stage) for stage in Bridge.SyncStage] == [stage.value for stage in Bridge.SyncStage]


def test_concrete_bridge_uses_django_mti_parent_link(concrete_bridge: type[Bridge]) -> None:
    """A concrete bridge is a Django MTI child of Integration."""

    parent_link = concrete_bridge._meta.get_field("integration_ptr")

    assert parent_link.primary_key is True
    assert parent_link.remote_field.model is Integration


def test_bridge_registry_is_explicit_about_the_bridge_base() -> None:
    """Bridge discovery takes the base model from the caller that owns it."""

    assert models_with(base=Bridge)
    assert all(issubclass(model, Bridge) for model in models_with(base=Bridge))


def test_source_kind_registry_is_deterministic_and_checked() -> None:
    """Source-kind output declarations are discovered and validated by the registry."""

    models_with_source_kind = source_kind_models()
    labels = [model._meta.label_lower for model in models_with_source_kind]

    assert labels == sorted(labels)
    assert Template in models_with_source_kind
    assert "template" in Source.available_kinds()
    assert not [error for error in check_source_kind_contracts() if error.id.startswith("angee.integrate_vcs.")]


def test_report_status_records_integration_telemetry() -> None:
    """report_status writes telemetry on the integration row itself."""

    integration = Integration()

    integration.report_status(status=IntegrationRuntimeStatus.ERROR, error="boom")

    assert integration.lifecycle == IntegrationLifecycle.DISCONNECTED
    assert integration.runtime_status == IntegrationRuntimeStatus.ERROR
    assert integration.last_used_status == "error"
    assert integration.last_error == "Integration operation failed."
    assert integration.last_error_at is not None
    assert integration.last_used_at is not None

    # A healthy report clears the error it recorded, and never moves the
    # lifecycle — a status report is not the operator.
    integration.report_status(status=IntegrationRuntimeStatus.OK)

    assert integration.lifecycle == IntegrationLifecycle.DISCONNECTED
    assert integration.runtime_status == IntegrationRuntimeStatus.OK
    assert integration.last_used_status == "ok"
    assert integration.last_error == ""
    assert integration.last_error_at is None


def test_integration_lifecycle_is_connection_focused() -> None:
    """One shared lifecycle answers whether an integration is connected."""

    assert IntegrationLifecycle.values == ["disconnected", "connected", "paused"]
    assert Integration().lifecycle == IntegrationLifecycle.DISCONNECTED
    assert IntegrationLifecycle.from_value("CONNECTED") is IntegrationLifecycle.CONNECTED


def test_report_status_normalizes_names_and_values_and_rejects_the_rest() -> None:
    """A status resolves by runtime-status member name or value — the shape GraphQL serializes.

    A status arrives as the uppercase member name (``ERROR``) as often as the
    stored value. Anything that is neither fails at the vocabulary that could
    not read it, naming that vocabulary — a *lifecycle* value included, because
    the operator declares the lifecycle and a runtime report is not the
    operator, and the legacy fused values, which the ``integrate`` runtime
    migration erases from every column rather than translating here.
    """

    integration = Integration()

    for reported in ("ERROR", "error"):
        integration.report_status(status=reported)
        assert integration.runtime_status == IntegrationRuntimeStatus.ERROR

    for reported in ("OK", "ok"):
        integration.report_status(status=reported)
        assert integration.runtime_status == IntegrationRuntimeStatus.OK

    for rejected in ("CONNECTED", "connected", "paused", "nonsense", "active", "draft", "disabled"):
        with pytest.raises(ValueError, match="Unsupported integration runtime status"):
            integration.report_status(status=rejected)


def test_report_status_updates_unsaved_integration_in_memory() -> None:
    """report_status updates an unsaved integration without trying to persist it."""

    integration = Integration()

    integration.report_status(status=IntegrationRuntimeStatus.ERROR, error="boom")

    assert integration.runtime_status == IntegrationRuntimeStatus.ERROR
    assert integration.last_error == "Integration operation failed."


@pytest.mark.django_db
@pytest.mark.parametrize("kind", [CredentialKind.OAUTH, CredentialKind.STATIC_TOKEN])
def test_test_connection_refuses_a_credential_that_needs_reconnecting(kind: str) -> None:
    """Every kind fails closed: a failed refresh or a revoked credential asks to reconnect."""

    user = create_user(f"probe-reconnect-{kind}")
    with system_context(reason="test probe reconnect"):
        if kind == CredentialKind.OAUTH:
            client = OAuthClient.objects.create(
                slug="probe-reconnect", display_name="Probe", client_id="probe",
                token_endpoint="https://idp.example/token", supports_refresh=True,
            )
            credential = Credential.objects.upsert_for_user(
                user, client, CredentialKind.OAUTH, {"access_token": "a", "refresh_token": "r", "expires_in": 3600}
            )
            credential.last_refresh_status = "failed"
        else:
            credential = Credential.objects.create_local_credential(
                user, kind=CredentialKind.STATIC_TOKEN, name="probe", material={"api_key": "k"}
            )
            credential.status = "revoked"
        credential.save(update_fields=["last_refresh_status", "status", "updated_at"])
        vendor = Vendor.objects.create(slug=f"probe-reconnect-{kind}", display_name="Probe")
        integration = VcsBridge.objects.create(
            owner=user, vendor=vendor, credential=credential, backend_class="local", lifecycle="connected",
        )
        with pytest.raises(IntegrationError) as refused:
            integration.probe_credential()

    assert refused.value.public_message == "Reconnect this account."
