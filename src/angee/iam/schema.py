"""GraphQL surface of IAM."""

from __future__ import annotations

from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context, to_subject_ref
from strawberry import auto
from strawberry_django.auth.utils import get_current_user

from angee.base.identity import canonical_subject_ref, public_subject_ref
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.ids import PublicID, require_instance_for_id
from angee.graphql.node import AngeeNode

User = cast(type[Any], get_user_model())
Group = cast(type[Any], apps.get_model("iam", "Group"))


@strawberry_django.type(User)
class CurrentUserType(AngeeNode):
    username: auto
    first_name: auto
    last_name: auto


def _public_subject(row: Any) -> str:
    return str(public_subject_ref(to_subject_ref(row)))


@strawberry.type
class IAMGroupMemberType:
    id: str
    subject: str
    subject_type: str
    subject_id: str
    label: str


@strawberry_django.type(User)
class UserType(AngeeNode):
    first_name: auto
    last_name: auto
    username: auto
    email: str | None  # null where read__email hides it
    is_staff: auto
    is_active: auto

    @strawberry.field
    def assignment_subject(self) -> str:
        return _public_subject(self)


@strawberry_django.type(Group)
class GroupType(AngeeNode):
    name: auto
    description: auto

    @strawberry.field
    def assignment_subject(self) -> str:
        return _public_subject(self)

    @strawberry.field
    def members(self) -> list[IAMGroupMemberType]:
        # Group readers see every member, though they may not read those users' rows.
        with system_context(reason="iam.group.members"):
            users = cast(Any, self).members.order_by("username")
            return [
                IAMGroupMemberType(
                    id=user.sqid,
                    subject=_public_subject(user),
                    subject_type="auth/user",
                    subject_id=user.sqid,
                    label=str(user),
                )
                for user in users
            ]


@strawberry.type
class IAMQuery:
    @strawberry.field
    def current_user(self, info: strawberry.Info) -> CurrentUserType | None:
        user = get_current_user(info)
        return cast(CurrentUserType, user) if user.is_authenticated else None


def _user_pk(subject: str) -> str:
    ref = canonical_subject_ref(subject)
    if ref.subject_type != "auth/user" or ref.optional_relation:
        raise ValueError("A group member is a user: auth/user:<id>.")
    return ref.subject_id


@strawberry.type
class IAMGroupMembershipMutation:
    # rebac refuses the M2M change unless the actor can write the group.
    @strawberry.mutation
    def add_group_member(self, group_id: PublicID, subject: str) -> bool:
        require_instance_for_id(Group, group_id).members.add(_user_pk(subject))
        return True

    @strawberry.mutation
    def remove_group_member(self, group_id: PublicID, subject: str) -> bool:
        require_instance_for_id(Group, group_id).members.remove(_user_pk(subject))
        return True


_USER_RESOURCE = hasura_model_resource(
    UserType,
    model=User,
    name="users",
    filterable=["id", "first_name", "last_name", "is_active"],
    sortable=["first_name", "last_name"],
    aggregatable=["id"],
    record_search_fields=("first_name", "last_name"),
    insert=False,
    update=False,
    delete=False,
    id_column="sqid",
    subject_field="assignment_subject",
)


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
    subject_field="assignment_subject",
)


schemas = {
    "public": {
        "query": [IAMQuery],
        "types": [CurrentUserType],
    },
    "console": {
        "query": [IAMQuery, _USER_RESOURCE.query, _GROUP_RESOURCE.query],
        "mutation": [_GROUP_RESOURCE.mutation, IAMGroupMembershipMutation],
        "types": [
            CurrentUserType,
            UserType,
            GroupType,
            IAMGroupMemberType,
            *_USER_RESOURCE.types,
            *_GROUP_RESOURCE.types,
        ],
    },
}
