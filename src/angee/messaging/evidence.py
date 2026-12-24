"""Mail evidence messaging contributes to parties' handle suggestions.

Parties declares the ``ANGEE_PARTIES_SHARED_SENDER_PROVIDERS`` and
``ANGEE_PARTIES_SIGNING_PROVIDERS`` hooks and reads no messaging model; messaging's
autoconfig appends these. ``PartyManager.reconcile_suggestions`` owns the
contract: a signing provider yields every signing, since a suggestion it no longer
supports is withdrawn.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import PermissionDenied, to_subject_ref

from angee.base.permissions import actor_user_id
from angee.parties.managers import Signing


def authenticated_author_id(user: Any, *, actor: Any) -> Any:
    """Check the concrete user actor and return personal proof when applicable."""
    if not isinstance(user, get_user_model()) or not user.is_active:
        raise PermissionDenied("Original authorship requires an authenticated user.")
    reference = to_subject_ref(actor) if actor is not None else None
    author_id = actor_user_id(reference)
    if reference is None or reference.optional_relation or author_id != user.pk or user.pk is None:
        raise PermissionDenied("Original authorship requires the same concrete user actor.")
    return author_id if user.is_person else None


def shared_senders() -> Iterable[Any]:
    """Return the handles that speak for a list or a system: senders of automated mail (``automated_sender_ids``)."""

    return apps.get_model("messaging", "Message").objects.automated_sender_ids()


def signings() -> Iterator[Signing]:
    """Yield each signature fragment with a sender who signed it."""

    return apps.get_model("messaging", "Part").objects.signings()
