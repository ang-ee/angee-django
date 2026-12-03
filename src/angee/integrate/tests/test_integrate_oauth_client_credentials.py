"""An OAuth client's identifier and secret are RFC 6749 ``VSCHAR`` strings on every write that sets them.

A value pasted from a console brings its surroundings: a list bullet, a non-breaking
or zero-width space, a line break. The columns store a value without the whitespace
around it and refuse any other character outside printable ASCII, naming the
character and where it is, never the value (``OAuthClientCredentialMixin``). A row
written before the rule keeps what it holds through writes that leave it as it is,
and never reaches the provider: its secret is refused where a flow starts and before
any token request, which marks no user's grant failed. Every secret here is synthetic.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml
from django.apps import apps
from django.core.exceptions import FieldError, ValidationError
from django.db import connection
from django.db.models import F, Value
from django.db.models.functions import Concat
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import system_context
from rebac.models import PermissionAuditEvent

from angee.base.testing.packages import make_addon
from angee.graphql.testing.documents import execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.iam.testing import create_platform_admin as _platform_admin
from angee.iam.testing import create_user
from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth.client import OAuthClientProtocol
from angee.integrate.oauth.errors import CLIENT_NOT_CONFIGURED, OAuthFlowError
from angee.integrate.testing.http import mock_transport
from angee.integrate.tests.test_integrate_graphql import _schema

Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
OAuthClient = apps.get_model("integrate", "OAuthClient")
Resource = apps.get_model("resources", "Resource")

pytestmark = pytest.mark.django_db

_CREDENTIALS = ("client_id", "client_secret")
_ENDPOINTS = {"authorize_endpoint": "https://provider.example/auth", "token_endpoint": "https://provider.example/token"}

_PASTES = [
    pytest.param("\u2022 synthetic-secret", "U+2022 BULLET at position 1", id="bullet"),
    pytest.param("synthetic\u00a0secret", "U+00A0 NO-BREAK SPACE at position 10", id="no-break-space"),
    pytest.param("synthetic\u200bsecret", "U+200B ZERO WIDTH SPACE at position 10", id="zero-width-space"),
    pytest.param("synthetic\nsecret", "U+000A at position 10", id="line-break"),
]


def _client(slug: str, **fields: Any) -> Any:
    with system_context(reason="tests.oauth_client_credentials.create"):
        return OAuthClient.objects.create(
            slug=slug, display_name=slug.title(), **{"client_id": "cid", **_ENDPOINTS, **fields},
        )


def _store_raw(client: Any, **values: str) -> None:
    """Write a value as a row from before the rule holds it, past the field's own refusal."""

    columns = []
    for name, value in values.items():
        field = client._meta.get_field(name)
        stored = field._fernet().encrypt(value.encode()).decode() if name == "client_secret" else value
        columns.append((connection.ops.quote_name(field.column), stored))
    with connection.cursor() as cursor:
        cursor.execute(
            f"UPDATE {connection.ops.quote_name(client._meta.db_table)} SET "
            + ", ".join(f"{column} = %s" for column, _ in columns)
            + " WHERE id = %s",
            [*(stored for _, stored in columns), client.pk],
        )


@pytest.mark.parametrize(("pasted", "named"), _PASTES)
def test_a_secret_outside_vschar_is_refused_on_save_clean_and_update_naming_the_character_never_the_value(
    pasted: str, named: str,
) -> None:
    with pytest.raises(ValidationError) as on_save:
        _client("refused-on-save", client_secret=pasted)
    [message] = on_save.value.message_dict["client_secret"]
    assert named in message
    assert "re-enter it exactly" in message
    assert "synthetic" not in message

    unsaved = OAuthClient(slug="refused-on-clean", display_name="Refused", client_id="cid", client_secret=pasted)
    with system_context(reason="tests.oauth_client_credentials.clean"), pytest.raises(ValidationError) as on_clean:
        unsaved.full_clean()
    assert any(named in text for text in on_clean.value.message_dict["client_secret"])

    client = _client("refused-on-update")
    with system_context(reason="tests.oauth_client_credentials.update"), pytest.raises(ValidationError):
        OAuthClient.objects.filter(pk=client.pk).update(client_secret=pasted)
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=client.pk).client_secret == ""
        assert not OAuthClient.objects.filter(slug="refused-on-save").exists()


def test_a_client_id_outside_vschar_is_refused_too() -> None:
    with pytest.raises(ValidationError) as refused:
        _client("refused-id", client_id="cid\u200b.apps.example")
    [message] = refused.value.message_dict["client_id"]
    assert "The client ID holds U+200B ZERO WIDTH SPACE at position 4" in message


def test_surrounding_whitespace_is_dropped_on_save_and_on_clean() -> None:
    client = _client("stripped", client_id="  cid.apps.example \n", client_secret="\tsynthetic secret value \r\n")
    with system_context(reason="tests.oauth_client_credentials.verify"):
        stored = OAuthClient.objects.get(pk=client.pk)
    # A space inside is VSCHAR and stays; the paste's surroundings go, from the row and the saved instance alike.
    assert (stored.client_id, stored.client_secret) == ("cid.apps.example", "synthetic secret value")
    assert (client.client_id, client.client_secret) == (stored.client_id, stored.client_secret)

    unsaved = OAuthClient(slug="cleaned", display_name="Cleaned", client_id=" cid ", client_secret=" synthetic \n")
    unsaved.clean_fields(exclude=[field.name for field in OAuthClient._meta.fields if field.name not in _CREDENTIALS])
    assert (unsaved.client_id, unsaved.client_secret) == ("cid", "synthetic")


def test_the_settings_sync_stores_a_trailing_line_break_stripped_and_refuses_a_bullet() -> None:
    entry = {"slug": "from-settings", "display_name": "From settings", "client_id": "cid", **_ENDPOINTS}

    (synced,) = OAuthClient.objects.sync_from_settings([{**entry, "client_secret": "synthetic-secret\n"}])
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=synced.pk).client_secret == "synthetic-secret"

    with pytest.raises(ValidationError, match="U\\+2022 BULLET at position 1"):
        OAuthClient.objects.sync_from_settings([{**entry, "client_secret": "\u2022 synthetic-secret"}])
    with system_context(reason="tests.oauth_client_credentials.verify"):
        assert OAuthClient.objects.get(pk=synced.pk).client_secret == "synthetic-secret"


def test_the_console_write_refuses_a_pasted_bullet_on_its_field() -> None:
    admin = _platform_admin("oauth-credentials-admin")
    client = _client("console-write")
    result = execute_schema(
        _schema(),
        """
        mutation Update($id: String!, $secret: String!) {
          update_oauth_clients_by_pk(pk_columns: {id: $id}, _set: {client_secret: $secret}) { id }
        }
        """,
        {"id": str(client.sqid), "secret": "\u2022 synthetic-secret"},
        user=admin,
    )

    assert result.errors
    errors = result.errors[0].extensions["validationErrors"]["client_secret"]
    assert any("U+2022 BULLET at position 1" in text for text in errors)
    assert not any("synthetic" in text for text in errors)


def test_a_stored_secret_from_before_the_rule_is_refused_before_the_provider_is_asked() -> None:
    """Readiness stays secret-free; a flow start and every token request refuse the secret, without a request."""

    admin = _platform_admin("oauth-credentials-stored-admin")
    client = _client("stored-bullet")
    _store_raw(client, client_secret="\u2022 synthetic-secret")
    with system_context(reason="tests.oauth_client_credentials.stored"):
        stored = OAuthClient.objects.get(pk=client.pk)
        problem = stored.client_credential_problem()
        assert problem is not None and "The client secret holds U+2022 BULLET at position 1" in problem
        assert "synthetic" not in problem
        assert stored.configuration_state == "ready"
        with pytest.raises(OAuthFlowError) as refused:
            stored.require_configured()
        assert (refused.value.code, str(refused.value)) == (CLIENT_NOT_CONFIGURED, problem)
        assert refused.value.public_message == "This connection is not configured."

    with mock_transport(lambda request: httpx2.Response(401, json={"error": "invalid_client"})) as requests:
        with pytest.raises(OAuthFlowError) as on_refresh:
            OAuthClientProtocol(stored).refresh_token(refresh_token="synthetic-refresh")
    assert on_refresh.value.code == CLIENT_NOT_CONFIGURED
    assert requests == []

    listed = _data(execute_schema(
        _schema(),
        "query($id: String!) { oauth_clients_by_pk(id: $id) { configuration_state client_credential_problem } }",
        {"id": str(client.sqid)},
        user=admin,
    ))["oauth_clients_by_pk"]
    assert listed == {"configuration_state": "ready", "client_credential_problem": problem}


def test_a_stored_client_id_from_before_the_rule_reads_as_needing_its_client() -> None:
    client = _client("stored-id-bullet")
    _store_raw(client, client_id="\u2022cid")
    with system_context(reason="tests.oauth_client_credentials.stored_id"):
        stored = OAuthClient.objects.get(pk=client.pk)
        assert stored.configuration_state == "needs_client"
        assert OAuthClient.objects.enabled_for_slug("stored-id-bullet") is None
        assert "client ID holds U+2022 BULLET at position 1" in str(stored.client_credential_problem())


def test_other_secrets_keep_any_character() -> None:
    """A Basic-auth password may hold a bullet, a non-breaking space or a line break."""

    user = create_user("oauth-credentials-password-owner")
    password = "\u2022 p\u00e4ss\u00a0word\n"
    credential = Credential.objects.create_local_credential(
        user, kind=CredentialKind.BASIC_AUTH, name="Mail login", material={"username": "ada", "password": password},
    )
    with system_context(reason="tests.oauth_client_credentials.password"):
        assert Credential.objects.get(pk=credential.pk).reveal() == {"username": "ada", "password": password}


def test_an_expression_never_writes_a_client_id_past_the_rule() -> None:
    client = _client("expressions")
    with system_context(reason="tests.oauth_client_credentials.expressions"):
        for expression in (F("slug"), Concat(Value("\u2022"), F("slug")), Value("\u2022cid")):
            with pytest.raises(FieldError):
                OAuthClient.objects.filter(pk=client.pk).update(client_id=expression)
        assert OAuthClient.objects.get(pk=client.pk).client_id == "cid"


def _junk_row(slug: str) -> Any:
    """A client whose stored secret holds a pasted bullet, as rows written before the rule may."""

    client = _client(slug)
    _store_raw(client, client_secret="\u2022 synthetic-secret")
    with system_context(reason="tests.oauth_client_credentials.junk"):
        return OAuthClient.objects.get(pk=client.pk)


def _stored_secret(client: Any) -> str:
    with system_context(reason="tests.oauth_client_credentials.stored_secret"):
        return str(OAuthClient.objects.get(pk=client.pk).client_secret)


def test_a_stored_bad_secret_survives_writes_that_do_not_set_it() -> None:
    """Disabling, renaming, a full save and the settings sync without a secret all work; the secret stays as held."""

    client = _junk_row("junk-writes")
    with system_context(reason="tests.oauth_client_credentials.junk_writes"):
        client.is_enabled = False
        client.save(update_fields=["is_enabled", "updated_at"])
        client.display_name = "Renamed"
        client.full_clean()
        client.save()
    entry = {"slug": "junk-writes", "display_name": "From settings", "client_id": "cid", **_ENDPOINTS}
    OAuthClient.objects.sync_from_settings([entry])

    with system_context(reason="tests.oauth_client_credentials.junk_writes.verify"):
        stored = OAuthClient.objects.get(pk=client.pk)
        assert (stored.is_enabled, stored.display_name) == (False, "From settings")
    assert _stored_secret(client) == "\u2022 synthetic-secret"
    # Setting a new bad value is still refused.
    with pytest.raises(ValidationError, match="U\\+2022 BULLET"):
        OAuthClient.objects.sync_from_settings([{**entry, "client_secret": "\u2022 another-secret"}])


def _ciphertext(client: Any) -> str:
    """The secret column as stored: its ciphertext, which a re-encryption of the same value changes."""

    column = connection.ops.quote_name(client._meta.get_field("client_secret").column)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {column} FROM {connection.ops.quote_name(client._meta.db_table)} WHERE id = %s", [client.pk],
        )
        return str(cursor.fetchone()[0])


def test_the_settings_sync_writes_no_secret_it_was_not_given() -> None:
    """An entry without ``client_secret`` leaves the stored ciphertext as it is: the column is written as itself."""

    client = _client("sync-keeps", client_secret="kept-secret")
    stored = _ciphertext(client)
    entry = {"slug": "sync-keeps", "display_name": "From settings", "client_id": "cid", **_ENDPOINTS}

    OAuthClient.objects.sync_from_settings([entry])

    assert _ciphertext(client) == stored
    assert _stored_secret(client) == "kept-secret"


def test_a_held_value_is_answered_from_the_row_as_loaded_reading_and_auditing_nothing() -> None:
    """A rename of a row holding a bad secret reads its secret column no further and writes no audit row."""

    client = _junk_row("held-memo")
    column = client._meta.get_field("client_secret").column
    with system_context(reason="tests.oauth_client_credentials.held_memo"):
        audited = PermissionAuditEvent.objects.count()
        with CaptureQueriesContext(connection) as queries:
            client.display_name = "Renamed"
            client.full_clean()
            client.save()
        assert PermissionAuditEvent.objects.count() == audited
    reads = [query["sql"] for query in queries if query["sql"].lstrip().upper().startswith("SELECT")]
    assert not [sql for sql in reads if column in sql and client._meta.db_table in sql]
    assert _stored_secret(client) == "\u2022 synthetic-secret"


def test_the_console_disables_a_client_holding_a_bad_secret() -> None:
    admin = _platform_admin("oauth-credentials-disable-admin")
    client = _junk_row("junk-console")

    result = execute_schema(
        _schema(),
        """
        mutation Disable($id: String!) {
          update_oauth_clients_by_pk(pk_columns: {id: $id}, _set: {is_enabled: false}) { is_enabled }
        }
        """,
        {"id": str(client.sqid)},
        user=admin,
    )

    assert _data(result)["update_oauth_clients_by_pk"] == {"is_enabled": False}
    assert _stored_secret(client) == "\u2022 synthetic-secret"


def test_discovery_persists_only_the_endpoints_it_filled(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _junk_row("junk-discovery")
    with system_context(reason="tests.oauth_client_credentials.discovery"):
        OAuthClient.objects.filter(pk=client.pk).update(
            discovery_url="https://issuer.example/.well-known/openid-configuration", userinfo_endpoint="",
        )
        client.refresh_from_db()
        discovery = {"userinfo_endpoint": "https://issuer.example/userinfo", "issuer": "https://issuer.example"}
        with mock_transport(lambda request: httpx2.Response(200, json=discovery)):
            client.discover_endpoints(persist=True)
        stored = OAuthClient.objects.get(pk=client.pk)
    assert (stored.userinfo_endpoint, stored.issuer) == ("https://issuer.example/userinfo", "https://issuer.example")
    assert _stored_secret(client) == "\u2022 synthetic-secret"


def test_a_resource_load_adopting_a_client_with_a_bad_secret_works(tmp_path: Path) -> None:
    client = _junk_row("junk-adopted")
    (tmp_path / "resources").mkdir()
    (tmp_path / "resources" / "010_integrate.oauthclient.yaml").write_text(
        yaml.safe_dump([{"xref": "adopted", "slug": "junk-adopted", "environment": "prod", "display_name": "Adopted"}])
    )
    addon = make_addon(
        name="tests.oauth_client_adoption", label="oauth_client_adoption", path=tmp_path,
        resources={"install": [{"path": "010_integrate.oauthclient.yaml", "adopt": ["slug", "environment"]}]},
    )

    Resource.objects.load_addons((addon,), tiers=[Resource.Tier.INSTALL])

    with system_context(reason="tests.oauth_client_credentials.adopted"):
        assert OAuthClient.objects.get(pk=client.pk).display_name == "Adopted"
    assert _stored_secret(client) == "\u2022 synthetic-secret"


@pytest.mark.django_db(transaction=True)
def test_a_refresh_refused_for_the_clients_bad_secret_marks_no_users_grant_failed() -> None:
    """The refusal is the deployment's: the grant stays healthy, and re-entering the secret heals it."""

    client = _junk_row("junk-refresh")
    user = create_user("oauth-credentials-refresh-owner")
    with system_context(reason="tests.oauth_client_credentials.refresh"):
        account = ExternalAccount.objects.connect_oauth(
            client, user=user, external_id="refresh-subject",
            tokens={"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "token_type": "Bearer"},
            claims={"sub": "refresh-subject"},
        )
        credential = account.credential
        Credential.objects.filter(pk=credential.pk).update(expires_at=timezone.now() - timedelta(minutes=5))
        credential.refresh_from_db()

    with mock_transport(lambda request: httpx2.Response(401, json={"error": "invalid_client"})) as requests:
        with pytest.raises(OAuthFlowError) as refused:
            credential.refresh_now()

    assert refused.value.code == CLIENT_NOT_CONFIGURED
    assert requests == []
    with system_context(reason="tests.oauth_client_credentials.refresh.verify"):
        stored = Credential.objects.get(pk=credential.pk)
        assert stored.last_refresh_status != "failed"


def test_a_public_clients_bad_id_is_refused_before_a_token_request() -> None:
    """A public client has no secret to judge, but its client ID is judged as the model judges it."""

    client = _client("junk-public", manual_redirect_uri="https://provider.example/code")
    _store_raw(client, client_id="\u2022cid")
    with system_context(reason="tests.oauth_client_credentials.public"):
        stored = OAuthClient.objects.get(pk=client.pk)
    with mock_transport(lambda request: httpx2.Response(200, json={"access_token": "synthetic"})) as requests:
        with pytest.raises(OAuthFlowError) as refused:
            OAuthClientProtocol(stored).refresh_token(refresh_token="synthetic-refresh")
    assert refused.value.code == CLIENT_NOT_CONFIGURED
    assert "client ID holds U+2022 BULLET" in str(refused.value)
    assert requests == []
