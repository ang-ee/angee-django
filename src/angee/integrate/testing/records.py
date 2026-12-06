"""Fixtures for native credentials, integration rows and sync streams."""

from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

from angee.integrate.credentials import CredentialKind
from angee.integrate.states import StreamDefinition


def make_integration(
    slug: str,
    *,
    kind: Any = CredentialKind.STATIC_TOKEN,
    material: dict[str, Any] | None = None,
    backend_class: str | None = None,
    model: type[Any] | None = None,
    **attrs: Any,
) -> Any:
    """Create the iam credential chain and an integration model row for tests.

    Builds owner → OAuth client → credential → vendor → model row. ``kind``/
    ``material`` pick the credential kind (default a static token); pass
    ``kind=CredentialKind.OAUTH`` for an OAuth-backed integration. ``model`` may
    be a concrete MTI child such as ``VcsBridge``. Omitted ``backend_class``
    values use the model field's default; parent-only integrations have no selector.
    """

    if material is None:
        material = {"access_token": "token"} if kind == CredentialKind.OAUTH else {"api_key": "x"}
    oauth_clients = apps.get_model("integrate", "OAuthClient").objects
    credentials = apps.get_model("integrate", "Credential").objects
    vendors = apps.get_model("integrate", "Vendor").objects
    model = model or apps.get_model("integrate", "Integration")
    user_model = get_user_model()
    with system_context(reason="test integrate integration setup"):
        user = user_model.objects.create_user(
            username=f"{slug}-owner", email=f"{slug}-owner@example.com", audience="member",
        )
        oauth_client = oauth_clients.create(
            slug=slug,
            display_name=slug.title(),
            client_id=f"{slug}-cid",
            authorize_endpoint="https://provider.example/auth",
            token_endpoint="https://provider.example/token",
        )
        credential = credentials.upsert_for_user(user, oauth_client, kind, material)
        vendor = vendors.create(slug=slug, display_name=slug.title())
        values = {
            "vendor": vendor,
            "credential": credential,
            "owner": user,
            "lifecycle": "connected",
            **attrs,
        }
        if backend_class is not None:
            values["backend_class"] = backend_class
        return model.objects.create(**values)


def current_stream(bridge: Any, key: str, partition: str = "", **facts: Any) -> Any:
    """Open a test stream through its declaration-owned manager contract."""

    stream = apps.get_model("integrate", "SyncStream")
    return stream.objects.current(bridge, StreamDefinition(key, partition, **facts))
