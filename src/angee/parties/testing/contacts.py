"""Contact merge setup for tests of consumers that retain handle identities."""

from typing import Any

from django.apps import apps
from rebac import actor_context, system_context
from rebac.roles import grant as grant_role

from angee.base.models.identity import public_id_of
from angee.iam.testing import create_user


def merge_as_contact_administrator(kept: Any, merged: Any) -> Any:
    """Merge ``merged`` into ``kept`` through the handle owner's merge, as a contact administrator, who may merge two
    different addresses; return the administrator."""

    party_model = apps.get_model("parties", "Party")
    handle_model = apps.get_model("parties", "Handle")
    administrator = create_user(f"compose-contact-administrator-{merged.pk}")
    with system_context(reason="tests.messaging.compose.merge"):
        grant_role(actor=administrator, role="parties/role:contact_admin")
        party = party_model._base_manager.create(display_name="Client", created_by=administrator)
        for handle in (kept, merged):
            party_model.objects.assert_handle(party, handle, asserted_by=administrator)
    with actor_context(administrator):
        handle_model._base_manager.get(pk=kept.pk).with_actor(administrator).merge(records=[public_id_of(merged)])
    return administrator
