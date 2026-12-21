"""An account merge leaves the person's contact card linked to the account they keep."""

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import actor_context

from angee.iam.testing import create_platform_admin

Person = apps.get_model("parties", "Person")
User = get_user_model()


def _account(admin: Any, username: str, *, card: bool) -> Any:
    """A person account; ``create_person`` links its card, ``create_user`` leaves it without one."""

    with actor_context(admin):
        if card:
            return User.objects.create_person(username, f"{username}@example.com", first_name=username.title())
        return User.objects.create_user(username, f"{username}@example.com", audience="member")


@pytest.mark.parametrize("kept_card", [pytest.param(False, id="kept-has-no-card"), pytest.param(True, id="both")])
def test_the_merged_account_s_card_ends_linked_to_the_kept_account(db: None, kept_card: bool) -> None:
    """With no card of its own the kept account takes the merged one's; otherwise the merged card folds into its."""

    admin = create_platform_admin("card-merge-admin", password=None)
    kept = _account(admin, "kept", card=kept_card)
    merged = _account(admin, "merged", card=True)
    card = Person._base_manager.get(user=merged)
    own = Person._base_manager.filter(user=kept).first()

    with actor_context(admin):
        kept.with_actor(admin).merge(records=[merged.public_id])

    card.refresh_from_db()
    linked = Person._base_manager.get(user=kept, merged_into__isnull=True)
    if kept_card:
        assert linked == own
        assert (card.merged_into_id, card.user_id) == (own.pk, merged.pk)
    else:
        assert linked == card


def test_a_kept_card_merged_away_folds_the_merged_card_into_its_survivor(db: None) -> None:
    """The kept account's card was itself merged into another person: the merged card follows it there."""

    admin = create_platform_admin("card-merge-admin", password=None)
    kept = _account(admin, "kept", card=True)
    merged = _account(admin, "merged", card=True)
    own = Person._base_manager.get(user=kept)
    with actor_context(admin):
        survivor = Person.objects.create(display_name="Survivor")
        survivor.with_actor(admin).merge(records=[own.public_id])
        card = Person._base_manager.get(user=merged)

        kept.with_actor(admin).merge(records=[merged.public_id])

    card.refresh_from_db()
    assert card.merged_into_id == survivor.pk
