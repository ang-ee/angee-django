"""GraphQL contributions for identity: sign in, sign out and the current user."""

from __future__ import annotations

from typing import cast

import strawberry
import strawberry_django
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from strawberry import auto

from angee.graphql.node import AngeeNode


@strawberry_django.type(get_user_model(), name="User")
class UserType(AngeeNode):
    """The signed-in user's own account."""

    username: auto
    email: auto


@strawberry.type
class LoginPayload:
    """Whether the credentials were accepted, and for whom."""

    ok: bool
    user: UserType | None = None


@strawberry.type
class Query:
    @strawberry.field
    def me(self, info: strawberry.Info) -> UserType | None:
        """Return the signed-in user, or null for an anonymous request."""

        user = info.context.request.user
        return cast(UserType, user) if user.is_authenticated else None


@strawberry.type
class Mutation:
    @strawberry.mutation
    def login(self, info: strawberry.Info, username: str, password: str) -> LoginPayload:
        """Check the credentials and bind the user to the session."""

        request = info.context.request
        user = authenticate(request, username=username, password=password)
        if user is None:
            return LoginPayload(ok=False)
        auth_login(request, user)
        return LoginPayload(ok=True, user=cast(UserType, user))

    @strawberry.mutation
    def logout(self, info: strawberry.Info) -> bool:
        """Clear the session."""

        auth_logout(info.context.request)
        return True


_BUCKET = {"query": [Query], "mutation": [Mutation], "types": [UserType]}

schemas = {"public": _BUCKET, "console": _BUCKET}
