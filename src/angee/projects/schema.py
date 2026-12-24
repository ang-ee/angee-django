"""Strawberry-Django resources and authored actions for projects."""

from __future__ import annotations

from datetime import date, datetime
from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from graphql import GraphQLError
from rebac import current_actor
from rebac.graphql.strawberry_django import optimize
from rebac.resources import model_for_resource_type
from strawberry import auto
from strawberry.experimental.pydantic import input as pydantic_input
from strawberry.scalars import JSON
from strawberry.types import get_object_definition
from strawberry_django.utils.gql_compat import get_field_arguments

from angee.base.models.base import AngeeModel
from angee.graphql import capabilities
from angee.graphql.actions import ActionResult, action_guard, authorized_action_target, authorized_permission_target
from angee.graphql.data.hasura import (
    AngeeHasuraWriteBackend,
    SortAlias,
    declared_hasura_resource_fields,
    declared_hasura_write_relation_fields,
    hasura_model_resource,
    public_pk_decoder,
    row_annotations,
)
from angee.graphql.ids import PublicID, instance_for_id, optional_public_id
from angee.graphql.inputs import InputReference, input_values
from angee.graphql.node import NODE_DISPLAY_NAME_DESCRIPTION, AngeeNode
from angee.graphql.relations import (
    RECORD_REFERENCE_READ,
    RecordReferenceNode,
    actor_scoped_to_many,
    actor_scoped_to_one,
)
from angee.graphql.subscriptions import changes
from angee.iam.audit import AuthoredRefMixin
from angee.iam.identity import user_public_id
from angee.iam.schema import UserType
from angee.parties.schema import PartyType
from angee.projects.inputs import MilestoneTemplate, TaskOrder
from angee.projects.models import ProjectSetupState, TaskOrderingQuerySet
from angee.projects.models import Task as TaskModel
from angee.storage.schema import FolderType
from angee.tags.schema import TaggedNode, tags_input_extensions

Project = apps.get_model("projects", "Project")
Milestone = apps.get_model("projects", "Milestone")
Task = apps.get_model("projects", "Task")
TaskRelation = apps.get_model("projects", "TaskRelation")
Participant = apps.get_model("projects", "Participant")
Link = apps.get_model("projects", "Link")
ProjectBinding = apps.get_model("projects", "ProjectBinding")
ActivityType = apps.get_model("projects", "ActivityType")
Activity = apps.get_model("projects", "Activity")
Folder = apps.get_model("storage", "Folder")
Party = apps.get_model("parties", "Party")
User = get_user_model()

_PROJECT_PERMISSIONS = ("write", "share", "delete", 'manage')
_TASK_PERMISSIONS = ("write", "share", "delete", 'manage', 'manage', "comment")
strawberry.enum(ProjectSetupState)

_PROJECT_EXTENSION_FILTER_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_filterable_fields",
)
_PROJECT_EXTENSION_ORDER_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_sortable_fields",
)
_PROJECT_EXTENSION_AGGREGATE_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_aggregatable_fields",
)
_PROJECT_EXTENSION_GROUP_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_groupable_fields",
)
_PROJECT_EXTENSION_INSERT_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_insertable_fields",
)
_PROJECT_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(
    Project,
    "hasura_updatable_fields",
)
_PROJECT_EXTENSION_PUBLIC_ID_FIELDS = declared_hasura_write_relation_fields(Project)


_MILESTONE_EXTENSION_FILTER_FIELDS = declared_hasura_resource_fields(Milestone, "hasura_filterable_fields")
_MILESTONE_EXTENSION_INSERT_FIELDS = declared_hasura_resource_fields(Milestone, "hasura_insertable_fields")
_MILESTONE_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(Milestone, "hasura_updatable_fields")
_MILESTONE_EXTENSION_PUBLIC_ID_FIELDS = declared_hasura_write_relation_fields(Milestone)


_TASK_EXTENSION_FILTER_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_filterable_fields",
)
_TASK_EXTENSION_ORDER_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_sortable_fields",
)
_TASK_EXTENSION_AGGREGATE_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_aggregatable_fields",
)
_TASK_EXTENSION_GROUP_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_groupable_fields",
)
_TASK_EXTENSION_INSERT_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_insertable_fields",
)
_TASK_EXTENSION_UPDATE_FIELDS = declared_hasura_resource_fields(
    Task,
    "hasura_updatable_fields",
)
_TASK_EXTENSION_FORBIDDEN_INSERT_FIELDS = set(
    declared_hasura_resource_fields(Task, "hasura_forbidden_insertable_fields")
)
_TASK_EXTENSION_PUBLIC_ID_FIELDS = declared_hasura_write_relation_fields(Task)

DroppedReason = TaskModel.TaskDroppedReason
strawberry.enum(DroppedReason)
TaskVisibility = TaskModel.TaskVisibility
strawberry.enum(TaskVisibility)


@pydantic_input(model=MilestoneTemplate, all_fields=True)
class ProjectMilestoneSetupInput:
    """Typed milestone template; addons contribute native setup choices."""

    due_rule: JSON | None = None


@pydantic_input(model=TaskOrder, all_fields=True)
class TaskOrderInput:
    """Bounded visible neighbors; the model resolves project scope and rank."""


@strawberry.input
class TaskOrderFields:
    """Task-owned board placement, independent of explicit numeric rank writes."""

    task_order: TaskOrderInput | None = strawberry.UNSET


class TaskHasuraWriteBackend(AngeeHasuraWriteBackend):
    """Acquire Task ordering ownership before the native backend locks its row."""

    def update(
        self, info: strawberry.Info, pk: str, data: dict[str, Any], *, expected_revision: int | None = None,
    ) -> Any:
        if data.get("task_order") is not None and "sort_order" in data:
            raise ValidationError({"task_order": "Choose ordering neighbors or an explicit rank, not both."})
        model = cast(type[TaskModel], self.model)
        fields = model.ORDERING_FIELDS if data.get("task_order") is not None else data.keys()
        if not model.ORDERING_FIELDS.intersection(fields):
            return super().update(info, pk, data, expected_revision=expected_revision)
        rows = cast(TaskOrderingQuerySet[TaskModel], self.write_target_queryset())
        instance = instance_for_id(model, pk, queryset=rows)
        if instance is None:
            return super().update(info, pk, data, expected_revision=expected_revision)
        destinations = self._decode_public_id_fields({
            key: value for key, value in data.items() if key in {"project", "parent"}
        })
        with model.ordering_write(
            rows=rows.filter(pk=instance.pk),
            project_ids=(() if "project_id" not in destinations else (destinations["project_id"],)),
            parent_ids=(() if "parent_id" not in destinations else (destinations["parent_id"],)),
        ):
            return super().update(info, pk, data, expected_revision=expected_revision)


@strawberry.input
class ProjectSetupInput:
    """Project-owned setup facts, extended additively by installed addons."""

    milestones: list[ProjectMilestoneSetupInput]
    vault_template: PublicID = strawberry.field(metadata={InputReference: InputReference("knowledge.Vault")})


@strawberry.input
class TemplateRoleInput:
    """The person who takes a template task's ``assignee_role`` in the new project."""

    role: str
    user: PublicID


@strawberry.input
class ProjectLinkParentInput:
    """A project or task record that may own an external link."""

    model_label: str = strawberry.field(name="model_label")
    record_id: PublicID = strawberry.field(name="record_id")


@strawberry.input
class ProjectResourceTargetInput:
    """A REBAC resource address accepted by project container bindings."""

    resource_type: str = strawberry.field(name="resource_type")
    record_id: PublicID = strawberry.field(name="record_id")


def selectable_project_milestones(root: Any, info: strawberry.Info) -> list["MilestoneType"]:
    """Per-record eligible phases for a detail form; queries eligibility for each project.

    Resolve through a single-project field such as projects_by_pk. Contributor
    eligibility is row-specific and cannot be safely replaced by a broad prefetch.
    """

    if any(isinstance(part, int) for part in info.path.as_list()):
        raise GraphQLError(
            "selectable_milestones is only available on single-project reads such as projects_by_pk.",
            extensions={"code": "BAD_USER_INPUT"},
        )
    actor = current_actor()
    if actor is None:
        return []
    return root.selectable_milestones().with_actor(actor)


def setup_state_field(model: Any) -> Any:
    """Bind the shared readiness projection to its runtime model."""

    def resolve(root: Any) -> ProjectSetupState:
        return ProjectSetupState(root._setup_state)

    return strawberry_django.field(
        resolver=resolve, annotate={"_setup_state": lambda info: model.setup_state_expression(current_actor())},
    )


def overdue_milestone_count_field(model: Any) -> Any:
    """Bind the phase-scoped overdue projection to its runtime model."""

    def resolve(root: Any, milestone_name: str | None = None) -> int:
        return root._overdue_milestone_count

    return strawberry_django.field(resolver=resolve, annotate={
        "_overdue_milestone_count": lambda info: model.overdue_milestone_count_expression(
            current_actor(), **get_field_arguments(
                info._raw_info,
                info._raw_info.parent_type.fields[info.field_name],
                info._raw_info.field_nodes[0],
            ),
        ),
    })


def _due_status(root: Any) -> str | None:
    """The row's due status now (``angee.scheduling.due.DueStatus``), computed on read and never stored."""

    status = root.due_status()
    return status.value if status is not None else None


@strawberry.type
class ProjectSetupFields:
    """Project readiness and phase attention, shared by both schema projections."""

    display_name: str = strawberry_django.field(resolver=AngeeNode.display_name, only=["title"])
    setup_state: ProjectSetupState = setup_state_field(Project)
    overdue_milestone_count: int = overdue_milestone_count_field(Project)


@strawberry_django.type(Project)
class ProjectType(ProjectSetupFields, AuthoredRefMixin, AngeeNode):
    """GraphQL projection of a bounded project."""

    title: auto
    body: auto
    status: auto
    on_path: bool = strawberry_django.field(only=["status"])
    status_changed_at: auto
    start_date: auto
    start_date_resolution: auto
    target_date: auto
    target_date_resolution: auto
    is_template: auto
    due_anchors: JSON
    created_at: auto
    updated_at: auto
    revision: auto
    permissions = capabilities.permissions_field(_PROJECT_PERMISSIONS)

    owner: UserType | None = actor_scoped_to_one("owner")
    owns_items: auto
    current_milestone: "MilestoneType | None" = actor_scoped_to_one("current_milestone")

    selectable_milestones: list["MilestoneType"] = strawberry_django.field(
        resolver=selectable_project_milestones, description=selectable_project_milestones.__doc__,
    )

    folder: FolderType | None = actor_scoped_to_one("folder")
    converted_from: "TaskType | None" = actor_scoped_to_one("converted_from")
    created_from_template: "ProjectType | None" = actor_scoped_to_one("created_from_template")
    links: list["ProjectLinkType"] = actor_scoped_to_many("links")

    @strawberry_django.field(only=["lead_id"])
    def lead(self) -> strawberry.ID | None:
        """Return the lead's public id without exposing auth/user."""

        return optional_public_id(user_public_id(cast(Any, self).lead_id))


@strawberry_django.type(Project)
class ConsoleProjectType(ProjectSetupFields, AuthoredRefMixin, TaggedNode, AngeeNode):
    """Console project projection with a label-bearing lead relation."""

    title: auto
    body: auto
    status: auto
    on_path: bool = strawberry_django.field(only=["status"])
    status_changed_at: auto
    start_date: auto
    start_date_resolution: auto
    target_date: auto
    target_date_resolution: auto
    is_template: auto
    due_anchors: JSON
    created_at: auto
    updated_at: auto
    revision: auto
    permissions = capabilities.permissions_field(_PROJECT_PERMISSIONS)

    owner: UserType | None = actor_scoped_to_one("owner")
    owns_items: auto
    current_milestone: "MilestoneType | None" = actor_scoped_to_one("current_milestone")

    selectable_milestones: list["MilestoneType"] = strawberry_django.field(
        resolver=selectable_project_milestones, description=selectable_project_milestones.__doc__,
    )

    folder: FolderType | None = actor_scoped_to_one("folder")
    converted_from: "ConsoleTaskType | None" = actor_scoped_to_one("converted_from")
    created_from_template: "ConsoleProjectType | None" = actor_scoped_to_one("created_from_template")
    lead: UserType | None = actor_scoped_to_one("lead")
    links: list["ProjectLinkType"] = actor_scoped_to_many("links")


@strawberry_django.type(Milestone)
class MilestoneType(AuthoredRefMixin, AngeeNode):
    """GraphQL projection of a project milestone."""

    name: auto
    description: auto
    start_date: auto
    reached_at: auto
    reached_by: UserType | None = actor_scoped_to_one("reached_by")
    target_date: auto
    due_rule: auto
    due_basis: JSON
    due_status: str | None = strawberry_django.field(
        resolver=_due_status, only=["target_date", "due_rule", "due_basis"],
    )
    sort_order: auto
    created_at: auto
    updated_at: auto
    revision: auto
    permissions = capabilities.permissions_field(("write",))

    project: ProjectType | None = actor_scoped_to_one("project")


def _visibility_allowed(value: str, info: Any) -> Any:
    return Task.visibility_allowed_expression(current_actor(), value)


def _task_action_allowed(action: str, info: Any) -> Any:
    return Task.action_allowed_expression(current_actor(), action)


_VISIBILITY_ANNOTATIONS = {
    f"_visibility_allowed_{value}": partial(_visibility_allowed, value) for value in Task.TaskVisibility.values
}
_TASK_ACTION_ANNOTATIONS = {
    f"_task_action_{action}": partial(_task_action_allowed, action) for action in Task.hand_actions()
}



def _task_annotations(row: Any, info: strawberry.Info, annotations: dict[str, Any]) -> dict[str, Any]:
    """The row's verb annotations: optimized on reads, read once for a mutation payload."""

    return row_annotations(
        row, {name: partial(make, info) for name, make in annotations.items()}, Task.system_queryset(),
    )


@strawberry.type
class TaskProjectionMixin:
    """Shared SQL scalar projections for public and console task types."""

    setup_state: ProjectSetupState = setup_state_field(Task)
    overdue_milestone_count: int = overdue_milestone_count_field(Task)

    @strawberry_django.field(only=Task.visibility_audience_fields())
    def audience_label(self) -> str:
        """Project the task owner's audience explanation beside the visibility verb."""

        return cast(Any, self).visibility_audience_label()

    @strawberry_django.field(annotate=_VISIBILITY_ANNOTATIONS)
    def allowed_visibility(self, info: strawberry.Info) -> list[TaskVisibility]:
        """Choices returned by the same owner that validates visibility writes."""
        allowed = _task_annotations(self, info, _VISIBILITY_ANNOTATIONS)
        return [
            TaskVisibility(value) for value in Task.TaskVisibility.values
            if allowed.get(f"_visibility_allowed_{value}")
        ]

    @strawberry_django.field(annotate=_TASK_ACTION_ANNOTATIONS)
    def task_actions(self, info: strawberry.Info) -> list[str]:
        """Hand verbs the viewer may run on this row, from the verbs' own permission and blockers."""
        allowed = _task_annotations(self, info, _TASK_ACTION_ANNOTATIONS)
        return [action for action in Task.hand_actions() if allowed.get(f"_task_action_{action}")]

    @strawberry_django.field(annotate={"_priority_rank": lambda info: Task.priority_rank_expression()})
    def priority_rank(self) -> int:
        """Return the priority's position in its declared order."""

        return cast(Any, self).priority_rank()

    @strawberry_django.field(annotate={"_promoted_phase": lambda info: Task.objects.promoted_phase_expression()})
    def promoted_phase(self) -> str | None:
        """Return the phase name only through its own read scope."""

        return cast(Any, self).promoted_phase()


@strawberry_django.type(Task)
class TaskType(TaskProjectionMixin, AuthoredRefMixin, AngeeNode):
    """GraphQL projection of one human action."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name,
        only=["title"],
        description=NODE_DISPLAY_NAME_DESCRIPTION,
    )
    title: auto
    note: auto
    status: auto
    visibility: auto
    owner: UserType | None = actor_scoped_to_one("owner")
    dropped_reason: auto
    priority: auto
    assignee_role: auto
    due_date: auto
    due_at: auto
    due_rule: auto
    due_basis: JSON
    due_status: str | None = strawberry_django.field(
        resolver=_due_status, only=["due_date", "due_at", "due_rule", "due_basis"],
    )
    sort_order: auto
    sub_sort_order: auto
    done_at: auto
    dropped_at: auto
    created_at: auto
    updated_at: auto
    revision: auto
    permissions = capabilities.permissions_field(_TASK_PERMISSIONS)

    project: ProjectType | None = actor_scoped_to_one("project")
    milestone: MilestoneType | None = actor_scoped_to_one("milestone")
    parent: "TaskType | None" = actor_scoped_to_one("parent")
    repeated_from: "TaskType | None" = actor_scoped_to_one("repeated_from")

    @strawberry_django.field(only=["assignee_id"])
    def assignee(self) -> strawberry.ID | None:
        """Return the assignee's public id without exposing auth/user."""

        return optional_public_id(user_public_id(cast(Any, self).assignee_id))

    @strawberry_django.field(only=["delegate_id"])
    def delegate(self) -> strawberry.ID | None:
        """Return the delegated agent user's public id without exposing auth/user."""

        return optional_public_id(user_public_id(cast(Any, self).delegate_id))


@strawberry_django.type(Task)
class ConsoleTaskType(TaskProjectionMixin, AuthoredRefMixin, TaggedNode, AngeeNode):
    """Console task projection with label-bearing user relations."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name,
        only=["title"],
        description=NODE_DISPLAY_NAME_DESCRIPTION,
    )
    title: auto
    note: auto
    status: auto
    visibility: auto
    owner: UserType | None = actor_scoped_to_one("owner")
    dropped_reason: auto
    priority: auto
    assignee_role: auto
    due_date: auto
    due_at: auto
    due_rule: auto
    due_basis: JSON
    due_status: str | None = strawberry_django.field(
        resolver=_due_status, only=["due_date", "due_at", "due_rule", "due_basis"],
    )
    sort_order: auto
    sub_sort_order: auto
    done_at: auto
    dropped_at: auto
    created_at: auto
    updated_at: auto
    revision: auto
    permissions = capabilities.permissions_field(_TASK_PERMISSIONS)

    project: ConsoleProjectType | None = actor_scoped_to_one("project")
    milestone: MilestoneType | None = actor_scoped_to_one("milestone")
    parent: "ConsoleTaskType | None" = actor_scoped_to_one("parent")
    repeated_from: "ConsoleTaskType | None" = actor_scoped_to_one("repeated_from")
    assignee: UserType | None = actor_scoped_to_one("assignee")
    delegate: UserType | None = actor_scoped_to_one("delegate")


@strawberry_django.type(TaskRelation)
class TaskRelationType(AuthoredRefMixin, AngeeNode):
    """GraphQL projection of a canonical directed task relation."""

    kind: auto
    created_at: auto
    updated_at: auto

    task: TaskType | None = actor_scoped_to_one("task")
    related_task: TaskType | None = actor_scoped_to_one("related_task")

    @strawberry.field
    def inverse_kind(self) -> str:
        """Return the computed relation vocabulary from the other endpoint."""

        return cast(Any, self).inverse_kind


@strawberry_django.type(Participant)
class ProjectParticipantType(AuthoredRefMixin, AngeeNode):
    """GraphQL projection of project or task involvement, not access."""

    kind: auto
    created_at: auto
    updated_at: auto

    project: ProjectType | None = actor_scoped_to_one("project")
    task: TaskType | None = actor_scoped_to_one("task")
    party: PartyType | None = actor_scoped_to_one("party")


@strawberry_django.type(Link)
class ProjectLinkType(AuthoredRefMixin, AngeeNode):
    """GraphQL projection of a project/task external URL."""

    url: auto
    title: auto
    metadata: JSON
    created_at: auto
    updated_at: auto

    @strawberry.field
    def parent_model(self) -> str:
        """Return the parent's Django model label."""

        return cast(Any, self).record_model_label

    @strawberry.field
    def parent_id(self) -> strawberry.ID:
        """Return the parent's stable public id."""

        return cast(strawberry.ID, cast(Any, self).record_public_id)


@strawberry_django.type(ProjectBinding)
class ProjectBindingType(AuthoredRefMixin, RecordReferenceNode):
    """GraphQL projection of one explicit project container binding."""

    created_at: auto
    updated_at: auto
    project: ProjectType | None = actor_scoped_to_one("project")

    @strawberry_django.field(annotate=RECORD_REFERENCE_READ, only=["content_type_id", "object_id"])
    def target_type(self) -> str | None:
        """Name the target's resource type only while that target is readable."""

        return cast(Any, self).record_ref.resource_type if RecordReferenceNode.reference_id(self) else None

    target_id: PublicID | None = strawberry_django.field(
        resolver=RecordReferenceNode.reference_id, only=["content_type_id", "object_id"],
        annotate=RECORD_REFERENCE_READ,
    )


@strawberry_django.type(ActivityType)
class ActivityTypeType(AngeeNode):
    """The installed, resource-declared kinds of activity."""

    key: auto
    name: auto
    glyph: auto


@strawberry_django.type(Activity)
class ActivityNode(AuthoredRefMixin, AngeeNode):
    """A record child; listed only through its record or the assignee's own rows."""

    title: auto
    note: auto
    state: auto
    due_date: auto
    assignee: UserType | None = actor_scoped_to_one("assignee")
    permissions = capabilities.permissions_field(("write",))

    @strawberry_django.field(only=["activity_type_id"])
    def activity_type(self) -> str | None:
        return cast(Any, self).activity_type_id


@strawberry.input
class ActivityScheduleInput:
    """An activity to schedule."""

    model_label: str = strawberry.field(name="model_label")
    record_id: strawberry.ID = strawberry.field(name="record_id")
    title: str
    assignee: PublicID | None = None
    due_date: date | None = strawberry.field(name="due_date", default=None)
    note: str = ""
    activity_type: str | None = strawberry.field(name="activity_type", default=None)


@strawberry.input
class ActivityLogInput:
    """An exchange that already happened, logged on its record."""

    model_label: str = strawberry.field(name="model_label")
    record_id: strawberry.ID = strawberry.field(name="record_id")
    activity_type: str = strawberry.field(name="activity_type")
    occurred_on: date = strawberry.field(name="occurred_on")
    note: str


def _activity_record(model_label: str, record_id: strawberry.ID) -> AngeeModel | None:
    model = cast(type[AngeeModel], Activity.declared_target_model(model_label))
    return instance_for_id(model, str(record_id), queryset=model._default_manager.all())


def _record(model_label: str, record_id: strawberry.ID) -> AngeeModel:
    """Resolve a declared record root under its native actor-scoped manager."""

    record = _activity_record(model_label, record_id)
    if record is None:
        raise ObjectDoesNotExist("Record not found.")
    return record


def _record_activities(info: strawberry.Info, model_label: str, record_id: strawberry.ID, include_done: bool) -> Any:
    """Return the record's activities the actor reads, optimized for the selected activity fields."""

    record = _activity_record(model_label, record_id)
    if record is None:
        return []
    return list(optimize(Activity.objects.for_record(record, include_done=include_done), info))


@strawberry.type
class ActivityQuery:
    """Activities pinned to a record, or selected from the assignee's own rows."""

    @strawberry.field(name="record_activities")
    def record_activities(
        self, info: strawberry.Info, model_label: str, record_id: strawberry.ID, include_done: bool = True,
    ) -> list[ActivityNode]:
        """Return the record's activities: open first, then by due date and identity."""

        return _record_activities(info, model_label, record_id, include_done)


    @strawberry.field
    def my_activities(self, info: strawberry.Info) -> list[ActivityNode]:
        return cast(list[ActivityNode], list(optimize(Activity.objects.assigned_to(current_actor()), info)))


@strawberry.type
class ProjectActivityMutation:
    """Schedule, log, complete and drop record activities."""

    @strawberry.mutation(name="schedule_activity")
    @action_guard("Schedule activity failed.")
    def schedule_activity(self, info: strawberry.Info, input: ActivityScheduleInput) -> ActionResult:
        """Schedule an open activity."""

        record = _record(input.model_label, input.record_id)
        assignee = authorized_permission_target(info, User, input.assignee, "read") if input.assignee else None
        activity = Activity.objects.schedule(
            record, title=input.title, assignee=assignee, due_date=input.due_date, note=input.note,
            activity_type=input.activity_type,
        )
        return ActionResult(ok=True, message="Activity scheduled.", id=activity.sqid)

    @strawberry.mutation(name="log_activity")
    @action_guard("Log exchange failed.")
    def log_activity(self, info: strawberry.Info, input: ActivityLogInput) -> ActionResult:
        """Log an exchange that already happened as a done activity."""

        record = _record(input.model_label, input.record_id)
        activity = Activity.objects.log(
            record, activity_type=input.activity_type, occurred_on=input.occurred_on, note=input.note,
        )
        return ActionResult(ok=True, message="Exchange logged.", id=activity.sqid)


    @strawberry.mutation
    @action_guard("Activity completion failed.")
    def complete_activity(self, info: strawberry.Info, id: PublicID, feedback: str = "") -> ActionResult:
        row = authorized_permission_target(info, Activity, id, "write")
        row.complete(feedback=feedback)
        return ActionResult(ok=True, message="Activity completed.", id=row.sqid)

    @strawberry.mutation
    @action_guard("Activity dismissal failed.")
    def drop_activity(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        row = authorized_permission_target(info, Activity, id, "write")
        row.drop()
        return ActionResult(ok=True, message="Activity dropped.", id=row.sqid)


@strawberry.type
class ProjectTaskActionMutation:
    """Row-authorized lifecycle and maturation actions."""

    @strawberry.mutation
    @action_guard("Project setup failed.")
    def setup_project(
        self, info: strawberry.Info, id: PublicID, configuration: ProjectSetupInput, idempotency_key: str,
        expected_revision: int | None = None,
    ) -> ActionResult:
        """Complete the composed project setup under its owning transaction."""

        task = authorized_action_target(info, Task, id, "write")
        project = Project.objects.setup_from_task(
            task, configuration=input_values(info, configuration), idempotency_key=idempotency_key,
            expected_revision=expected_revision,
        )
        return ActionResult(ok=True, message="Project set up.", id=project.sqid)

    @strawberry.mutation
    @action_guard("Create project from template failed.")
    def create_project_from_template(
        self, info: strawberry.Info, id: PublicID, idempotency_key: str, title: str | None = None,
        task: PublicID | None = None, roles: list[TemplateRoleInput] | None = None,
    ) -> ActionResult:
        """Create a project from a readable template; with ``task``, the task's promoted project."""

        template = authorized_permission_target(info, Project, id, "read")
        source_task = authorized_action_target(info, Task, task, "write") if task is not None else None
        role_mapping = {
            entry.role: authorized_permission_target(info, User, entry.user, "read") for entry in roles or ()
        }
        project = Project.objects.create_from_template(
            template, idempotency_key=idempotency_key, values={"title": title} if title else None, task=source_task,
            role_mapping=role_mapping,
        )
        return ActionResult(ok=True, message="Project created from template.", id=project.sqid)

    @strawberry.mutation
    @action_guard("Set due anchor failed.")
    def set_project_due_anchor(
        self, info: strawberry.Info, id: PublicID, name: str, at: datetime | None = None, on: date | None = None,
        zone: str = "", expected_revision: int | None = None,
    ) -> ActionResult:
        """Set one named due anchor (an instant ``at`` or a day ``on``), or clear it with neither."""

        target = authorized_action_target(info, Project, id, "write")
        moment = {"at": at} if at is not None else {"on": on} if on is not None else None
        target.set_due_anchor(name, None if moment is None else {**moment, "zone": zone},
                              expected_revision=expected_revision)
        return ActionResult(ok=True, message="Due anchor set.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Reset task due date failed.")
    def reset_task_due_to_rule(
        self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None,
    ) -> ActionResult:
        """Hand a task's due date back to its due rule."""

        target = authorized_action_target(info, Task, id, "write")
        target.reset_due_to_rule(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Task due date follows its rule.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Reset milestone target date failed.")
    def reset_milestone_due_to_rule(
        self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None,
    ) -> ActionResult:
        """Hand a milestone's target date back to its due rule."""

        target = authorized_action_target(info, Milestone, id, "write")
        target.reset_due_to_rule(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Milestone target date follows its rule.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Pause project failed.")
    def pause_project(self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None) -> ActionResult:
        """Pause one writable project."""

        target = authorized_action_target(info, Project, id, "write")
        target.pause(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Project paused.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Resume project failed.")
    def resume_project(self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None) -> ActionResult:
        """Resume one writable project."""

        target = authorized_action_target(info, Project, id, "write")
        target.resume(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Project resumed.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Complete project failed.")
    def complete_project(
        self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None
    ) -> ActionResult:
        """Complete one writable project."""

        target = authorized_action_target(info, Project, id, "write")
        target.complete(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Project completed.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Drop project failed.")
    def drop_project(self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None) -> ActionResult:
        """Drop one writable project."""

        target = authorized_action_target(info, Project, id, "write")
        target.drop(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Project dropped.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Complete task failed.")
    def complete_task(self, info: strawberry.Info, id: PublicID, feedback: str = "") -> ActionResult:
        """Complete one writable task."""

        target = authorized_action_target(info, Task, id, "write")
        target.complete(feedback=feedback)
        return ActionResult(ok=True, message="Task completed.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Drop task failed.")
    def drop_task(
        self,
        info: strawberry.Info,
        id: PublicID,
        reason: DroppedReason,
    ) -> ActionResult:
        """Drop one writable task for a closed reason."""

        target = authorized_action_target(info, Task, id, "write")
        target.drop(reason)
        return ActionResult(ok=True, message="Task dropped.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Reopen task failed.")
    def reopen_task(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Reopen one writable task."""

        target = authorized_action_target(info, Task, id, "write")
        target.reopen()
        return ActionResult(ok=True, message="Task reopened.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Promote task to project failed.")
    def promote_task_to_project(
        self, info: strawberry.Info, id: PublicID, expected_revision: int | None = None
    ) -> ActionResult:
        """Promote one writable task while retaining its identity and provenance."""

        target = authorized_action_target(info, Task, id, "write")
        project = target.promote_to_project(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Task promoted to project.", id=project.sqid)

    @strawberry.mutation
    @action_guard("Change task visibility failed.")
    def set_task_visibility(
        self,
        info: strawberry.Info,
        id: PublicID,
        visibility: TaskVisibility,
        expected_revision: int | None = None,
    ) -> ActionResult:
        """Change a task audience through its narrowing or widening permission."""

        permission = Task.visibility_permission(visibility)
        target = authorized_permission_target(info, Task, id, permission)
        target.set_visibility(visibility, expected_revision=expected_revision)
        return ActionResult(ok=True, message="Task visibility changed.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Mark milestone reached failed.")
    def mark_milestone_reached(
        self,
        info: strawberry.Info,
        id: PublicID,
        expected_revision: int | None = None,
    ) -> ActionResult:
        """Record the first reached receipt on an authorized milestone."""

        target = authorized_permission_target(info, Milestone, id, 'write')
        target.mark_reached(expected_revision=expected_revision)
        return ActionResult(ok=True, message="Milestone reached.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Select project phase failed.")
    def set_project_current_milestone(
        self,
        info: strawberry.Info,
        id: PublicID,
        milestone: PublicID,
        expected_revision: int | None = None,
    ) -> ActionResult:
        """Select an eligible milestone through the project owner."""

        target = authorized_action_target(info, Project, id, "write")
        selected = authorized_permission_target(info, Milestone, milestone, "read")
        target.set_current_milestone(selected, expected_revision=expected_revision)
        return ActionResult(ok=True, message="Project phase selected.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Transfer project ownership failed.")
    def transfer_project_ownership(
        self,
        info: strawberry.Info,
        id: PublicID,
        owner: PublicID | None = None,
    ) -> ActionResult:
        """Transfer or clear the project's owner while retaining attribution."""

        target = authorized_permission_target(info, Project, id, 'manage')
        user = authorized_permission_target(info, User, owner, "read") if owner is not None else None
        target.transfer_ownership(user)
        return ActionResult(ok=True, message="Project ownership transferred.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Transfer task ownership failed.")
    def transfer_task_ownership(
        self,
        info: strawberry.Info,
        id: PublicID,
        owner: PublicID | None = None,
    ) -> ActionResult:
        """Transfer or clear the task's owner while retaining attribution."""

        target = authorized_permission_target(info, Task, id, 'manage')
        user = authorized_permission_target(info, User, owner, "read") if owner is not None else None
        target.transfer_ownership(user)
        return ActionResult(ok=True, message="Task ownership transferred.", id=target.sqid)

    @strawberry.mutation
    @action_guard("Attach link failed.")
    def attach_link(
        self,
        info: strawberry.Info,
        parent: ProjectLinkParentInput,
        url: str,
        title: str = "",
        metadata: JSON | None = None,
    ) -> ActionResult:
        """Create or refresh one URL-keyed link on a writable project or task."""

        target_model = Link.declared_target_model(parent.model_label)
        target_record = authorized_action_target(info, target_model, parent.record_id, "write")
        link = Link.objects.upsert(
            parent=target_record,
            url=url,
            title=title,
            metadata=cast(dict[str, Any] | None, metadata),
        )
        return ActionResult(ok=True, message="Link attached.", id=link.sqid)

    @strawberry.mutation
    @action_guard("Bind project resource failed.")
    def bind_project_resource(
        self,
        info: strawberry.Info,
        project_id: PublicID,
        target: ProjectResourceTargetInput,
    ) -> ActionResult:
        """Bind one writable resource to a shareable project."""

        project = authorized_permission_target(info, Project, project_id, "share")
        target_model = model_for_resource_type(target.resource_type)
        if target_model is None:
            raise ValueError(f"Unknown resource type {target.resource_type!r}.")
        target_record = authorized_action_target(info, target_model, target.record_id, "write")
        binding = ProjectBinding.objects.bind(project=project, target=target_record)
        return ActionResult(ok=True, message="Resource bound to project.", id=binding.sqid)

    @strawberry.mutation
    @action_guard("Unbind project resource failed.")
    def unbind_project_resource(
        self,
        info: strawberry.Info,
        project_id: PublicID,
        target: ProjectResourceTargetInput,
    ) -> ActionResult:
        """Remove one explicit resource binding from a shareable project."""

        project = authorized_permission_target(info, Project, project_id, "share")
        target_model = model_for_resource_type(target.resource_type)
        if target_model is None:
            raise ValueError(f"Unknown resource type {target.resource_type!r}.")
        target_record = authorized_action_target(info, target_model, target.record_id, "write")
        ProjectBinding.objects.unbind(project=project, target=target_record)
        return ActionResult(ok=True, message="Resource unbound from project.", id=project.sqid)


def _project_resource(node_type: type) -> Any:
    """Build the same Project resource around one schema-specific node type."""

    return hasura_model_resource(
        node_type,
        model=Project,
        name="projects",
        filterable=[
            "id",
            "title",
            "status",
            "owns_items",
            "lead",
            "owner",
            "current_milestone",
            "start_date",
            "start_date_resolution",
            "target_date",
            "target_date_resolution",
            "folder",
            "converted_from",
            "is_template",
            "created_from_template",
            "created_at",
            "updated_at",
            *_PROJECT_EXTENSION_FILTER_FIELDS,
        ],
        sortable=[
            "title",
            "status",
            "start_date",
            "target_date",
            "created_at",
            "updated_at",
            *_PROJECT_EXTENSION_ORDER_FIELDS,
        ],
        aggregatable=["id", *_PROJECT_EXTENSION_AGGREGATE_FIELDS],
        groupable=[
            "status",
            "lead",
            "start_date_resolution",
            "target_date_resolution",
            "folder",
            "target_date",
            *_PROJECT_EXTENSION_GROUP_FIELDS,
        ],
        insertable=[
            "owns_items",
            "title",
            "body",
            "status",
            "lead",
            "start_date",
            "start_date_resolution",
            "target_date",
            "target_date_resolution",
            "folder",
            "is_template",
            *_PROJECT_EXTENSION_INSERT_FIELDS,
        ],
        updatable=[
            "owns_items",
            "title",
            "body",
            "lead",
            "start_date",
            "start_date_resolution",
            "target_date",
            "target_date_resolution",
            "folder",
            "is_template",
            *_PROJECT_EXTENSION_UPDATE_FIELDS,
        ],
        write_backend=AngeeHasuraWriteBackend(
            Project,
            public_id_fields=("lead", "folder", *_PROJECT_EXTENSION_PUBLIC_ID_FIELDS),
        ),
        summary_fields=("title", "status", "start_date", "target_date"),
    )


_PUBLIC_PROJECT_RESOURCE = _project_resource(ProjectType)
_CONSOLE_PROJECT_RESOURCE = _project_resource(ConsoleProjectType)

_MILESTONE_RESOURCE = hasura_model_resource(
    MilestoneType,
    model=Milestone,
    name="project_milestones",
    filterable=[
        "id",
        "project",
        "name",
        "start_date",
        "target_date",
        "reached_at",
        "reached_by",
        "created_at",
        "updated_at",
        *_MILESTONE_EXTENSION_FILTER_FIELDS,
    ],
    sortable=[
        "project",
        "sort_order",
        "name",
        "start_date",
        "target_date",
        "reached_at",
        "reached_by",
        "created_at",
        "updated_at",
    ],
    aggregatable=["id", "sort_order"],
    groupable=["project", "start_date", "target_date"],
    insertable=[
        "project",
        "name",
        "description",
        "start_date",
        "target_date",
        "due_rule",
        "sort_order",
        *_MILESTONE_EXTENSION_INSERT_FIELDS,
    ],
    updatable=[
        "project",
        "name",
        "description",
        "start_date",
        "target_date",
        "due_rule",
        "sort_order",
        *_MILESTONE_EXTENSION_UPDATE_FIELDS,
    ],
    write_backend=AngeeHasuraWriteBackend(
        Milestone,
        public_id_fields=("project", *_MILESTONE_EXTENSION_PUBLIC_ID_FIELDS),
    ),
)


def _task_resource(node_type: type) -> Any:
    """Build the same Task resource around one schema-specific node type."""

    return hasura_model_resource(
        node_type,
        model=Task,
        name="project_tasks",
        get_queryset=lambda info: Task.objects.canonical(),
        filterable=[
            "owner",
            "id",
            "project",
            "milestone",
            "parent",
            "title",
            "status",
            "visibility",
            "dropped_reason",
            "assignee",
            "assignee_role",
            "delegate",
            "priority",
            "due_date",
            "due_at",
            "in_template",
            "done_at",
            "dropped_at",
            "created_at",
            "updated_at",
            *_TASK_EXTENSION_FILTER_FIELDS,
        ],
        filter_expressions={"in_template": lambda rows: cast(Any, rows).in_template_expression()},
        sortable=[
            "project",
            "milestone",
            "parent",
            "sort_order",
            "sub_sort_order",
            "title",
            "status",
            "visibility",
            "priority",
            "priority_rank",
            "due_date",
            "due_at",
            "done_at",
            "dropped_at",
            "created_at",
            "updated_at",
            *_TASK_EXTENSION_ORDER_FIELDS,
        ],
        sortable_aliases={
            "priority_rank": SortAlias("_priority_rank", lambda _info, _queryset: Task.priority_rank_expression()),
        },
        aggregatable=[
            "id",
            "sort_order",
            "sub_sort_order",
            *_TASK_EXTENSION_AGGREGATE_FIELDS,
        ],
        groupable=[
            "visibility",
            "project",
            "milestone",
            "parent",
            "status",
            "dropped_reason",
            "assignee",
            "delegate",
            "priority",
            "due_date",
            *_TASK_EXTENSION_GROUP_FIELDS,
        ],
        insertable=[
            *(
                field
                for field in (
                    "project",
                    "milestone",
                    "parent",
                    "title",
                    "note",
                    "status",
                    "visibility",
                    "dropped_reason",
                    "assignee",
                    "assignee_role",
                    "delegate",
                    "priority",
                    "due_date",
                    "due_rule",
                    "sort_order",
                    "sub_sort_order",
                )
                if field not in _TASK_EXTENSION_FORBIDDEN_INSERT_FIELDS
            ),
            *_TASK_EXTENSION_INSERT_FIELDS,
        ],
        updatable=[
            "project",
            "milestone",
            "parent",
            "title",
            "note",
            "assignee",
            "assignee_role",
            "delegate",
            "priority",
            "due_date",
            "due_rule",
            "sort_order",
            "sub_sort_order",
            *_TASK_EXTENSION_UPDATE_FIELDS,
        ],
        write_backend=TaskHasuraWriteBackend(
            Task,
            public_id_fields=(
                "project",
                "milestone",
                "parent",
                "assignee",
                "delegate",
                *_TASK_EXTENSION_PUBLIC_ID_FIELDS,
            ),
        ),
        summary_fields=("title", "status", "priority", "due_date"),
    )


_PUBLIC_TASK_RESOURCE = _task_resource(TaskType)
_CONSOLE_TASK_RESOURCE = _task_resource(ConsoleTaskType)

_TASK_RELATION_RESOURCE = hasura_model_resource(
    TaskRelationType,
    model=TaskRelation,
    name="project_task_relations",
    filterable=["id", "task", "related_task", "kind", "created_at", "updated_at"],
    sortable=["task", "related_task", "kind", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["task", "related_task", "kind"],
    insertable=["task", "related_task", "kind"],
    updatable=["kind"],
    field_id_decode={
        "task": public_pk_decoder(Task),
        "related_task": public_pk_decoder(Task),
    },
    write_backend=AngeeHasuraWriteBackend(TaskRelation, public_id_fields=("task", "related_task")),
)

_PARTICIPANT_RESOURCE = hasura_model_resource(
    ProjectParticipantType,
    model=Participant,
    name="project_participants",
    filterable=["id", "project", "task", "party", "kind", "created_at", "updated_at"],
    sortable=["project", "task", "party", "kind", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["project", "task", "party", "kind"],
    insertable=["project", "party", "kind"],
    updatable=["kind"],
    field_id_decode={
        "project": public_pk_decoder(Project),
        "task": public_pk_decoder(Task),
        "party": public_pk_decoder(Party),
    },
    write_backend=AngeeHasuraWriteBackend(Participant, public_id_fields=("project", "party")),
)

_LINK_RESOURCE = hasura_model_resource(
    ProjectLinkType,
    model=Link,
    name="project_links",
    filterable=["id", "url", "title", "created_at", "updated_at"],
    sortable=["url", "title", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["url"],
    insert=False,
    updatable=["title", "metadata"],
    write_backend=AngeeHasuraWriteBackend(Link),
)

_BINDING_RESOURCE = hasura_model_resource(
    ProjectBindingType,
    model=ProjectBinding,
    name="project_bindings",
    get_queryset=lambda info: ProjectBinding.objects.readable(),
    filterable=["id", "project", "created_at", "updated_at"],
    sortable=["project", "created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["project"],
    insert=False,
    update=False,
    delete=False,
)

_ACTIVITY_TYPE_RESOURCE = hasura_model_resource(
    ActivityTypeType,
    model=ActivityType,
    name="activity_types",
    filterable=["id", "key", "name"],
    sortable=["name", "key"],
    aggregatable=["id"],
    insertable=["key", "name", "glyph"],
    updatable=["name", "glyph"],
    write_backend=AngeeHasuraWriteBackend(ActivityType),
)

_COMMON_RESOURCE_TYPES = [
    *_ACTIVITY_TYPE_RESOURCE.types,
    *_MILESTONE_RESOURCE.types,
    *_TASK_RELATION_RESOURCE.types,
    *_PARTICIPANT_RESOURCE.types,
    *_LINK_RESOURCE.types,
    *_BINDING_RESOURCE.types,
]


def _projects_schema_bucket(
    project_resource: Any,
    project_type: type,
    task_resource: Any,
    task_type: type,
) -> dict[str, Any]:
    """Return the projects surface with its schema-specific Project and Task nodes."""

    task_order_input = strawberry.input(
        name=get_object_definition(task_resource.set_input_type, strict=True).name,
        extend=True,
    )(type("TaskOrderSetInput", (TaskOrderFields,), {
        "__doc__": "Task-owned ordering intent on the native update input.",
    }))
    return {
        "input_extensions": [task_order_input],
        "query": [
            project_resource.query,
            _MILESTONE_RESOURCE.query,
            task_resource.query,
            _TASK_RELATION_RESOURCE.query,
            _PARTICIPANT_RESOURCE.query,
            _LINK_RESOURCE.query,
            _BINDING_RESOURCE.query,
            _ACTIVITY_TYPE_RESOURCE.query,
            ActivityQuery,
        ],
        "mutation": [
            ProjectTaskActionMutation,
            ProjectActivityMutation,
            project_resource.mutation,
            _MILESTONE_RESOURCE.mutation,
            task_resource.mutation,
            _TASK_RELATION_RESOURCE.mutation,
            _PARTICIPANT_RESOURCE.mutation,
            _LINK_RESOURCE.mutation,
            _BINDING_RESOURCE.mutation,
            _ACTIVITY_TYPE_RESOURCE.mutation,
        ],
        "types": [
            project_type,
            MilestoneType,
            task_type,
            TaskRelationType,
            ProjectParticipantType,
            ProjectLinkType,
            ProjectBindingType,
            *project_resource.types,
            *task_resource.types,
            *_COMMON_RESOURCE_TYPES,
        ],
    }


_PUBLIC_PROJECTS_SCHEMA_BUCKET = _projects_schema_bucket(
    _PUBLIC_PROJECT_RESOURCE,
    ProjectType,
    _PUBLIC_TASK_RESOURCE,
    TaskType,
)
_CONSOLE_PROJECTS_SCHEMA_BUCKET = _projects_schema_bucket(
    _CONSOLE_PROJECT_RESOURCE,
    ConsoleProjectType,
    _CONSOLE_TASK_RESOURCE,
    ConsoleTaskType,
)
_CONSOLE_PROJECTS_SCHEMA_BUCKET["types"].append(UserType)
_CONSOLE_PROJECTS_SCHEMA_BUCKET["input_extensions"] = [
    *_CONSOLE_PROJECTS_SCHEMA_BUCKET["input_extensions"],
    *tags_input_extensions(_CONSOLE_PROJECT_RESOURCE),
    *tags_input_extensions(_CONSOLE_TASK_RESOURCE),
]

schemas = {
    "public": {**_PUBLIC_PROJECTS_SCHEMA_BUCKET},
    "console": {
        **_CONSOLE_PROJECTS_SCHEMA_BUCKET,
        "subscription": [
            changes(Project, field="projectChanged"),
            changes(Milestone, field="projectMilestoneChanged"),
            changes(Task, field="projectTaskChanged"),
            changes(TaskRelation, field="projectTaskRelationChanged"),
            changes(Participant, field="projectParticipantChanged"),
            changes(Link, field="projectLinkChanged"),
        ],
    },
}
