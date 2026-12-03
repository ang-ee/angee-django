"""Synthetic signing keys and local JWT bearer credentials for provider tests."""

import json
from functools import cache
from typing import Any

from django.apps import apps
from joserfc.jwk import RSAKey
from rebac import system_context

from angee.iam.testing import create_user
from angee.integrate.credentials import CredentialKind

TOKEN_ENDPOINT = "https://auth.provider.test/token"
ISSUER = "room-writer@robots.provider.test"
KEY_ID = "4f1c-key-id"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"


@cache
def signing_key() -> RSAKey:
    """Return one process-wide RSA key, so key generation runs once per test session."""

    return RSAKey.generate_key(2048)


def private_pem() -> str:
    return signing_key().as_pem(private=True).decode()


def neutral_key_file(**overrides: Any) -> str:
    """Return a key file in the provider-neutral vocabulary."""

    document = {"issuer": ISSUER, "private_key": private_pem(), "key_id": KEY_ID, "token_endpoint": TOKEN_ENDPOINT}
    return json.dumps({key: value for key, value in {**document, **overrides}.items() if value is not None})


def google_key_file(**overrides: Any) -> str:
    """Return a key file in Google's service-account format, with its extra members."""

    document = {
        "type": "service_account",
        "project_id": "project",
        "private_key_id": KEY_ID,
        "private_key": private_pem(),
        "client_email": ISSUER,
        "client_id": "1234567890",
        "auth_uri": "https://accounts.provider.test/o/oauth2/auth",
        "token_uri": TOKEN_ENDPOINT,
        "universe_domain": "provider.test",
    }
    return json.dumps({key: value for key, value in {**document, **overrides}.items() if value is not None})


def create_jwt_bearer(name: str = "room-writer", key_file: str | None = None, *, user: Any = None) -> Any:
    """Create, or re-enter, one JWT bearer credential through the manager's local-credential verb."""

    credentials = apps.get_model("integrate", "Credential").objects
    with system_context(reason="test jwt bearer create"):
        return credentials.create_local_credential(
            user or create_user(f"{name}-owner"),
            kind=CredentialKind.JWT_BEARER,
            name=name,
            material={"key_file": key_file or neutral_key_file()},
        )
