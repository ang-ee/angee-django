"""GraphQL surface of IAM."""

from __future__ import annotations

from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from strawberry import auto
from strawberry_django.auth.utils import get_current_user

from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.node import AngeeNode

User = cast(type[Any], get_user_model())
Group = cast(type[Any], apps.get_model("iam", "Group"))


@strawberry_django.type(User)
class CurrentUserType(AngeeNode):
    username: auto
    first_name: auto
    last_name: auto


@strawberry_django.type(Group)
class GroupType(AngeeNode):
    name: auto
    description: auto


@strawberry.type
class IAMQuery:
    @strawberry.field
    def current_user(self, info: strawberry.Info) -> CurrentUserType | None:
        user = get_current_user(info)
        return cast(CurrentUserType, user) if user.is_authenticated else None


_GROUP_RESOURCE = hasura_model_resource(
    GroupType,
    model=Group,
    name="groups",
    filterable=["id", "name", "description"],
    sortable=["name"],
    aggregatable=["id"],
    groupable=["name"],
    writable=["name", "description"],
    id_column="sqid",
)


schemas = {
    "public": {
        "query": [IAMQuery],
        "types": [CurrentUserType],
    },
    "console": {
        "query": [IAMQuery, _GROUP_RESOURCE.query],
        "mutation": [_GROUP_RESOURCE.mutation],
        "types": [CurrentUserType, GroupType, *_GROUP_RESOURCE.types],
    },
}
