"""GraphQL surface of IAM."""

from __future__ import annotations

from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import authenticate, get_user_model, update_session_auth_hash
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.views.decorators.debug import sensitive_variables
from rebac import current_actor, roles, system_context, to_subject_ref
from strawberry import auto
from strawberry.scalars import JSON
from strawberry_django.auth.utils import get_current_user
from strawberry_django.utils.requests import get_request

from angee.base.identity import canonical_subject_ref, public_subject_ref
from angee.graphql.actions import ActionResult, action_guard, authorized_permission_target, session_user
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.ids import PublicID, require_instance_for_id
from angee.graphql.node import AngeeNode
from angee.graphql.view_as import ViewAs

User = cast(type[Any], get_user_model())
Group = cast(type[Any], apps.get_model("iam", "Group"))


def _view_as(info: strawberry.Info) -> ViewAs | None:
    """Who is really signed in and whom they view as, or None outside a preview."""
    return ViewAs.bound_to(get_request(info))


@strawberry_django.type(User)
class CurrentUserType(AngeeNode):
    username: auto
    first_name: auto
    last_name: auto
    email: auto
    is_staff: auto
    is_active: auto
    preferences: JSON

    @strawberry_django.field(only=["password"])
    def has_usable_password(self, info: strawberry.Info) -> bool | None:
        return None if _view_as(info) else cast(Any, self).has_usable_password()

    @strawberry.field
    def role_refs(self) -> list[str]:
        return sorted(str(role) for role in roles.roles_of(cast(Any, self)))

    @strawberry.field
    def permitted(self, refs: list[str]) -> list[str]:
        try:
            return cast(Any, self).permitted(refs)
        except ValueError as error:
            raise ValidationError(str(error)) from None


@strawberry_django.type(User)
class ViewablePersonType(AngeeNode):
    """A person in the view-as picker: id and display name only."""


def _public_subject(row: Any) -> str:
    return str(public_subject_ref(to_subject_ref(row)))


@sensitive_variables("password")
def _check_strength(field: str, password: str, user: Any) -> None:
    """Apply Django's password rules to a typed password, with the refusal on its form field."""
    try:
        validate_password(password, user)
    except ValidationError as error:
        raise ValidationError({field: error.messages}) from None


@strawberry.type
class IAMGroupMemberType:
    id: str
    subject: str
    subject_type: str
    subject_id: str
    label: str


def _may_run(action: str, _info: strawberry.Info) -> Any:
    return User.objects.may_run(action, current_actor())


@strawberry_django.type(User)
class UserType(AngeeNode):
    first_name: auto
    last_name: auto
    username: auto
    email: str | None
    audience: auto
    is_staff: auto
    is_active: auto
    last_login: auto
    revision: auto

    @strawberry.field
    def assignment_subject(self) -> str:
        return _public_subject(self)

    @strawberry_django.field(annotate={f"_may_{a}": partial(_may_run, a) for a in User.account_actions()})
    def account_actions(self) -> list[str]:
        return [action for action in User.account_actions() if getattr(self, f"_may_{action}")]


@strawberry_django.type(Group)
class GroupType(AngeeNode):
    name: auto
    description: auto

    @strawberry.field
    def assignment_subject(self) -> str:
        return _public_subject(self)

    @strawberry.field
    def members(self) -> list[IAMGroupMemberType]:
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


@strawberry.type
class SubjectLabel:
    subject: str
    label: str


@strawberry.type
class IAMPeopleQuery:
    @strawberry.field
    def colleagues(self, info: strawberry.Info, limit: int = 20) -> list[UserType]:
        people = User.objects.colleagues_of(session_user(info))[: max(1, min(limit, 100))]
        return cast(list[UserType], list(people))

    @strawberry.field
    def iam_assignment_subject_labels(self, info: strawberry.Info, subjects: list[str]) -> list[SubjectLabel]:
        labels = User.objects.subject_labels(session_user(info), subjects)
        return [SubjectLabel(subject=subject, label=label) for subject, label in labels.items()]


@strawberry.type
class IAMViewAsQuery:
    @strawberry.field
    def real_user(self, info: strawberry.Info) -> CurrentUserType | None:
        """The admin behind a preview; `current_user` is the person they view as."""
        view_as = _view_as(info)
        return cast(CurrentUserType, view_as.real_user) if view_as else None

    @strawberry.field
    def viewable_people(self, info: strawberry.Info) -> list[ViewablePersonType]:
        view_as = _view_as(info)
        viewer = view_as.real_user if view_as else get_current_user(info)
        if not viewer.is_authenticated:
            return []
        people = User.objects.viewable_by(viewer).order_by("first_name", "last_name", "username")
        return cast(list[ViewablePersonType], list(people))


@strawberry.type
class LoginPayload:
    ok: bool
    user: CurrentUserType | None = None


@strawberry.type
class IAMSessionMutation:
    @strawberry.mutation
    @sensitive_variables("password")
    def login(self, info: strawberry.Info, username: str, password: str) -> LoginPayload:
        request = get_request(info)
        # Nobody is signed in yet, so there is no actor to read the account or stamp last_login.
        with system_context(reason="iam.login"):
            user = authenticate(request, username=username, password=password)
            if user is None:
                return LoginPayload(ok=False)
            auth_login(request, user)
        return LoginPayload(ok=True, user=cast(CurrentUserType, user))

    @strawberry.mutation
    def logout(self, info: strawberry.Info) -> bool:
        auth_logout(get_request(info))
        return True

    @strawberry.mutation
    def update_preferences(self, info: strawberry.Info, preferences: JSON) -> CurrentUserType:
        user = session_user(info)
        if not isinstance(preferences, dict):
            raise ValidationError({"preferences": "Preferences must be a JSON object."})
        user.update_preferences(preferences)
        return cast(CurrentUserType, user)

    @strawberry.mutation
    @action_guard("Changing the password failed.")
    @sensitive_variables("current_password", "new_password")
    def change_password(self, info: strawberry.Info, current_password: str, new_password: str) -> ActionResult:
        user, request = session_user(info), get_request(info)
        if not user.has_usable_password():
            raise ValidationError({"current_password": "This account has no password; ask an admin for one."})
        with system_context(reason="iam.change_password"):
            user = authenticate(request, username=user.username, password=current_password)
        if user is None:
            raise ValidationError({"current_password": "The current password is not correct."})
        _check_strength("new_password", new_password, user)
        user.change_password(new_password)
        update_session_auth_hash(request, user)
        return ActionResult(ok=True, message="Password changed.")


def _user_pk(subject: str) -> str:
    ref = canonical_subject_ref(subject)
    if ref.subject_type != "auth/user" or ref.optional_relation:
        raise ValueError("A group member is a user: auth/user:<id>.")
    return ref.subject_id


@strawberry.type
class IAMGroupMembershipMutation:
    @strawberry.mutation
    def add_group_member(self, group_id: PublicID, subject: str) -> bool:
        require_instance_for_id(Group, group_id).members.add(_user_pk(subject))
        return True

    @strawberry.mutation
    def remove_group_member(self, group_id: PublicID, subject: str) -> bool:
        require_instance_for_id(Group, group_id).members.remove(_user_pk(subject))
        return True


@strawberry.type
class IssuedUserPassword:
    """Sign-in details, returned this once; only the hash is stored."""

    username: str
    password: str


@strawberry.type
class IAMUserAccountMutation:
    @strawberry.mutation
    @action_guard("Changing account access failed.")
    def set_user_active(self, id: PublicID, active: bool, expected_revision: int) -> ActionResult:
        require_instance_for_id(User, id).set_active(active, expected_revision=expected_revision)
        return ActionResult(ok=True, message="Account reactivated." if active else "Account deactivated.")

    @strawberry.mutation
    @action_guard("Renaming the account failed.")
    def rename_user(self, id: PublicID, first_name: str, last_name: str, expected_revision: int) -> ActionResult:
        first_name, last_name = first_name.strip(), last_name.strip()
        if not (first_name or last_name):
            raise ValidationError({"first_name": "Enter a first or last name."})
        user = require_instance_for_id(User, id)
        user.rename(first_name=first_name, last_name=last_name, expected_revision=expected_revision)
        return ActionResult(ok=True, message="Account renamed.")

    @strawberry.mutation
    def issue_user_password(self, id: PublicID) -> IssuedUserPassword:
        user = require_instance_for_id(User, id)
        return IssuedUserPassword(username=user.username, password=user.issue_password())

    @strawberry.mutation
    def reset_user_password(self, id: PublicID, expected_revision: int) -> IssuedUserPassword:
        user = require_instance_for_id(User, id)
        password = user.reset_password(expected_revision=expected_revision)
        return IssuedUserPassword(username=user.username, password=password)

    @strawberry.mutation
    @action_guard("Setting the password failed.")
    @sensitive_variables("password")
    def set_user_password(
        self, info: strawberry.Info, id: PublicID, password: str, expected_revision: int
    ) -> ActionResult:
        # Permission first: a caller without it must not learn the password rules.
        user = authorized_permission_target(info, User, id, "set_password")
        _check_strength("password", password, user)
        user.set_account_password(password, expected_revision=expected_revision)
        return ActionResult(ok=True, message="Password set.")


_USER_RESOURCE = hasura_model_resource(
    UserType,
    model=User,
    name="users",
    filterable=["id", "first_name", "last_name", "is_active"],
    sortable=["first_name", "last_name"],
    aggregatable=["id"],
    record_search_fields=("first_name", "last_name"),
    insertable=["username", "email", "first_name", "last_name", "audience"],
    updatable=["username", "email", "is_staff", "audience"],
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
        "mutation": [IAMSessionMutation],
        "types": [CurrentUserType],
    },
    "console": {
        "query": [IAMQuery, IAMPeopleQuery, IAMViewAsQuery, _USER_RESOURCE.query, _GROUP_RESOURCE.query],
        "mutation": [
            IAMSessionMutation,
            _USER_RESOURCE.mutation,
            _GROUP_RESOURCE.mutation,
            IAMGroupMembershipMutation,
            IAMUserAccountMutation,
        ],
        "types": [
            CurrentUserType,
            ViewablePersonType,
            UserType,
            GroupType,
            IAMGroupMemberType,
            *_USER_RESOURCE.types,
            *_GROUP_RESOURCE.types,
        ],
    },
}
