"""An IMAP channel claims the addresses its account is configured as for its owner, and nothing else."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.core.management import call_command
from rebac import system_context

from angee.iam.testing import create_user
from angee.integrate.credentials import CredentialKind
from angee.integrate.testing.records import make_integration
from angee.messaging_integrate_imap.backend import ImapChannelBackend

pytestmark = pytest.mark.django_db

Channel = apps.get_model("messaging", "Channel")
Handle = apps.get_model("parties", "Handle")


def _channel(**config: Any) -> Any:
    return make_integration(
        "imap-own",
        kind=CredentialKind.BASIC_AUTH,
        material={"username": "ada@example.com", "password": "pw"},
        model=Channel,
        backend_class="imap",
        config={"host": "192.0.2.10", **config},
    )


def _statements() -> dict[str, int]:
    """Every parties statement row count, by model: a rerun of an idempotent claim adds none."""
    return {
        model._meta.label: model._base_manager.count()
        for model in apps.get_app_config("parties").get_models()
        if model.__name__.endswith("Statement")
    }


def _handle(value: str) -> Any:
    return Handle._base_manager.get(platform="email", value=value)


def _discover(channel: Any, capture: Any) -> None:
    """Run the channel's connection discovery and its committed follow-ups."""
    with capture(execute=True):
        channel.await_discovery()


def test_account_handles_are_the_login_and_aliases_once_each_and_own_addresses_derive_from_them() -> None:
    with system_context(reason="tests.imap.own_addresses"):
        channel = _channel(own_addresses=["Desk <desk@example.com>", "ADA@example.com", "not an address"])
        backend = ImapChannelBackend(channel)
        handles = backend.account_handles()
        assert [(handle.platform, handle.value) for handle in handles][0] == ("email", "desk@example.com")
        assert {Handle.spelling_key_of(handle.platform, handle.value) for handle in handles} == {
            Handle.spelling_key_of("email", "desk@example.com"),
            Handle.spelling_key_of("email", "ada@example.com"),
        }
        assert len(handles) == 2
        assert backend.own_addresses() == {Handle.spelling_key_of(h.platform, h.value) for h in handles}


def test_committed_discovery_claims_the_configured_addresses_and_no_sender(
    django_capture_on_commit_callbacks: Any,
) -> None:
    with system_context(reason="tests.imap.own_addresses"):
        channel = _channel(own_addresses=["desk@example.com"])
        sender = Handle.objects.upsert(platform="email", value="colleague@example.com")
        assert not Handle._base_manager.filter(controller__isnull=False).exists()
        _discover(channel, django_capture_on_commit_callbacks)
        person = apps.get_model("parties", "Person").objects.for_user(channel.owner)
        for value in ("desk@example.com", "ada@example.com"):
            handle = _handle(value)
            assert (handle.controller_id, handle.party_id) == (channel.owner_id, person.pk)
        sender.refresh_from_db()
        assert sender.controller_id is None


def test_an_address_another_user_controls_stays_theirs(django_capture_on_commit_callbacks: Any) -> None:
    with system_context(reason="tests.imap.own_addresses"):
        holder = create_user("desk-holder", email="desk-holder@example.com")
        Handle.objects.claim_control(holder, platform="email", value="desk@example.com")
        channel = _channel(own_addresses=["desk@example.com"])
        _discover(channel, django_capture_on_commit_callbacks)
        assert _handle("desk@example.com").controller_id == holder.pk
        assert _handle("ada@example.com").controller_id == channel.owner_id


def test_the_repair_claims_existing_connected_channels_once(capsys: pytest.CaptureFixture[str]) -> None:
    with system_context(reason="tests.imap.own_addresses"):
        channel = _channel(own_addresses=["desk@example.com"])
        Channel.objects.create(owner=None, backend_class="manual", vendor=channel.vendor, lifecycle="connected")
        Channel._base_manager.create(
            owner=channel.owner,
            backend_class="imap",
            vendor=channel.vendor,
            lifecycle="disconnected",
            config={"host": "192.0.2.11", "own_addresses": ["unproven@example.com"]},
        )
    call_command("claim_channel_addresses")
    assert "2 channel address(es) controlled by their channel's owner; 0 held" in capsys.readouterr().out
    before = _statements()
    call_command("claim_channel_addresses")
    assert "2 channel address(es) controlled" in capsys.readouterr().out
    assert _statements() == before
    assert {_handle(value).controller_id for value in ("desk@example.com", "ada@example.com")} == {channel.owner_id}
    assert not Handle._base_manager.filter(platform="email", value="unproven@example.com").exists()
