"""System mail keeps its Python seals when the policy admits administrators."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import PermissionDenied, actor_context, system_context

from angee.base.build import extension_source_map
from angee.base.testing.permissions import bind_test_permissions as _apply_emitted_schema_paths
from angee.base.testing.permissions import permission_addon as _addon
from angee.base.testing.permissions import permissions_extension_addon as _contrib_addon
from angee.iam.testing import create_platform_admin, create_user
from angee.messaging.checks import check_messaging_seals
from angee.messaging.testing.fixtures import LOCMEM, SENDER, install_system_channel

Channel = apps.get_model("messaging", "Channel")
Message = apps.get_model("messaging", "Message")

_SEALED_THREAD_PERMISSIONS = ("share", "delete")


def test_the_installed_fragments_widen_the_integration_and_keep_the_seal() -> None:
    assert check_messaging_seals() == []


@pytest.mark.parametrize("permission", _SEALED_THREAD_PERMISSIONS)
def test_check_refuses_fragment_arms_on_the_sealed_thread_permissions(tmp_path: Path, permission: str) -> None:
    declaration = Path(apps.get_app_config("messaging").path, "permissions.zed").read_text(encoding="utf-8")
    messaging = _addon(tmp_path, "messaging", "permissions.zed", declaration)
    contrib = _contrib_addon(
        tmp_path,
        f"definition messaging/thread {{\n    relation helper: auth/user\n    permission {permission} = helper\n}}\n",
        name="channel_contrib",
    )
    assert check_messaging_seals([messaging]) == []
    sources = extension_source_map([messaging, contrib])
    runtime = tmp_path / "runtime"
    for relative, text in sources.items():
        output = runtime / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text)
    _apply_emitted_schema_paths([messaging, contrib], runtime, sources=sources)

    [error] = check_messaging_seals([messaging, contrib])
    assert error.id == "messaging.E003"
    assert f"messaging/thread#{permission}" in error.msg
    assert "channel_contrib" in error.msg



@pytest.fixture
def sealed_mail(db, settings):
    settings.MAILERS = {"default": LOCMEM, "transport": LOCMEM}
    settings.DEFAULT_FROM_EMAIL = SENDER
    channel = install_system_channel()
    admin, member = create_platform_admin("system-send-admin"), create_user("system-send-member")
    message = Message.objects.compose_as_system(
        reason="test.system_channel", to=["recipient@example.test"], text="System content.",
    )
    return channel, admin, member, message


def test_system_channel_refuses_personal_sends_including_administrators(sealed_mail) -> None:
    channel, admin, member, message = sealed_mail
    for actor in (admin, member):
        assert channel not in set(Channel.objects.with_actor(actor).outbound_email())
        with pytest.raises(PermissionDenied):
            Message.objects.compose(channel=channel, to=["recipient@example.test"], text="Personal.", actor=actor)
        with pytest.raises(PermissionDenied):
            message.require_reply(actor)
    assert message.with_actor(admin).has_access("read")
    assert not message.with_actor(member).has_access("read")
    assert message.trash_error() is not None
    with system_context(reason="test.system_channel.verify"):
        assert list(Message._base_manager.filter(channel=channel).values_list("pk", flat=True)) == [message.pk]


@pytest.mark.parametrize("target", ["thread", "integration", "owner"])
def test_system_mail_sharing_is_refused_by_python(sealed_mail, target) -> None:
    channel, admin, member, message = sealed_mail
    record = message.thread if target == "thread" else channel.integration_ptr
    with pytest.raises(PermissionDenied):
        if target == "owner":
            record.with_actor(admin).transfer_ownership(member)
        else:
            record.with_actor(admin).grant_record_access("viewer", member)
    assert not message.with_actor(member).has_access("read")


@pytest.mark.parametrize("writer", ["instance", "queryset"])
def test_system_mail_content_is_immutable_to_personal_writers(sealed_mail, writer) -> None:
    _channel, admin, _member, message = sealed_mail
    original = message.preview
    with actor_context(admin), pytest.raises((PermissionDenied, ValidationError)):
        if writer == "instance":
            message.with_actor(admin).preview = "Personal edit"
            message.save(update_fields=("preview",))
        else:
            Message.objects.filter(pk=message.pk).update(preview="Personal edit")
    with system_context(reason="test.system_channel.verify"):
        assert Message._base_manager.get(pk=message.pk).preview == original
