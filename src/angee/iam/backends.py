"""IAM's login backend."""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.backends import ModelBackend as DjangoModelBackend


class ModelBackend(BaseBackend):
    """Django's password check, for active people only.

    Built on `BaseBackend`, not Django's `ModelBackend`, so it grants none of
    Django's own permissions: rebac decides access.
    """

    authenticate = DjangoModelBackend.authenticate

    def user_can_authenticate(self, user: Any) -> bool:
        return user.is_active and user.is_person

    def get_user(self, user_id: Any) -> Any | None:
        """Load the signed-in user on every request; None signs them out."""
        user_model = get_user_model()
        try:
            user = user_model.objects.get_for_session(user_id)
        except user_model.DoesNotExist:
            return None
        return user if self.user_can_authenticate(user) else None
