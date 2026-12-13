"""Pull field mappings into Projects' native source statements."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast, override

from django.apps import apps
from django.core.exceptions import ValidationError
from import_export.fields import Field
from pydantic import BaseModel, ConfigDict, model_validator
from pydantic import Field as ConfigField
from rebac.resources import model_resource_type

from angee.base.serialization import canonical_json_sha256
from angee.integrate.mappings import FieldMapping, MappingProjection, ReplicaPartition
from angee.scheduling.zones import ZoneName, get_zone_info

if TYPE_CHECKING:
    from django.db.models import Model

    from angee.integrate.models import Integration, RecordLink, SyncStream
    from angee.projects.models import Task


class ProjectMappingConfig(BaseModel):
    """Translate source option IDs and attach configured native tag IDs."""

    model_config = ConfigDict(extra="forbid")

    status_map: dict[str, Literal["open", "paused", "done", "dropped"]] = ConfigField(default_factory=dict)
    tags: list[str] = ConfigField(default_factory=list)


class TaskLifecycleRule(BaseModel):
    """One source option's lifecycle and tags, with an alternate when dated."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["open", "done", "dropped"] = "open"
    dropped_reason: Literal["duplicate", "declined", "obsolete"] | None = None
    tags: list[str] = ConfigField(default_factory=list)
    done_if_completed: bool = False
    completed_tags: list[str] = ConfigField(default_factory=list)

    @model_validator(mode="after")
    def require_drop_reason(self) -> Self:
        if (self.status == "dropped") != bool(self.dropped_reason):
            raise ValueError("Supply a dropped reason exactly when the mapped status is dropped.")
        return self


class TaskMappingConfig(BaseModel):
    """Translate option IDs and resolve optional references scoped to native streams."""

    model_config = ConfigDict(extra="forbid")

    status_map: dict[str, TaskLifecycleRule] = ConfigField(default_factory=dict)
    priority_map: dict[str, Literal["none", "low", "medium", "high", "urgent"]] = ConfigField(default_factory=dict)
    date_only_zone: ZoneName = ""
    project_source: ReplicaPartition | None = None
    parent_source: ReplicaPartition | None = None
    party_source: ReplicaPartition | None = None
    tags: list[str] = ConfigField(default_factory=list)
    review_tags: list[str] = ConfigField(default_factory=list)


def _source_date(value: Any, bound: Literal["start", "end"] = "start") -> date | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("A date input must name its start or end.")
    stamp = value.get(bound)
    if stamp is not None and not isinstance(stamp, str):
        raise ValueError("Date bounds must be ISO-formatted text.")
    return date.fromisoformat(stamp[:10]) if stamp else None


def _completion(value: Any, *, date_only_zone: str) -> str | None:
    if (day := _source_date(value)) is None:
        return None
    stamp = value["start"]
    if len(stamp) == 10:
        return datetime.combine(day, time.min, get_zone_info(date_only_zone)).isoformat()
    instant = datetime.fromisoformat(stamp)
    if instant.tzinfo is None:
        zone = value.get("time_zone")
        if not isinstance(zone, str) or not zone:
            raise ValueError("A timed completion requires an explicit offset or time zone.")
        instant = instant.replace(tzinfo=get_zone_info(zone))
    return instant.isoformat()


def _choice[V](value: Any, options: Mapping[str, V], default: V) -> V:
    if value is None:
        return default
    if not isinstance(value, Mapping) or not isinstance(option := value.get("id"), str):
        raise ValueError("An option input must include its stable ID.")
    if option not in options:
        raise ValueError("A source option has no configured translation.")
    return options[option]


class _ProjectRecordMapping(FieldMapping):
    """Common assembly and application of complete native statement aspects.

    A projection's ``members`` names each member aspect's stated keys, as
    ``{"participant": [{"party": <pk>}]}``; a key it no longer names is withdrawn.
    """

    version = 2
    required_fields = frozenset({"title"})
    text_field: ClassVar[str]

    def _identity(self, row: Mapping[str, Any]) -> dict[str, str]:
        model = apps.get_model(self.target_model)
        title = row.get("title") or ""
        if not isinstance(title, str):
            raise ValueError("A title input must contain text.")
        return {
            "title": (title.strip() or "Untitled")[:model._meta.get_field("title").max_length],
            self.text_field: row.get(self.text_field) or "",
        }

    @staticmethod
    def _optional_url(value: Any) -> tuple[str | None, dict[str, Any] | None]:
        """Keep unusable optional URLs as source evidence, without publishing a link."""
        if value is None or value == "":
            return None, None
        field = apps.get_model("projects", "Link")._meta.get_field("url")
        try:
            return field.clean(value, None), None
        except ValidationError as error:
            return None, {
                "field": "source_url",
                "reason": "invalid_url",
                "codes": sorted({item.code or "invalid" for item in error.error_list}),
            }

    @override
    def apply_record(
        self, values: Mapping[str, Any], *, link: RecordLink, owner: Any, config: BaseModel | None,
    ) -> Model:
        model = apps.get_model(self.target_model)
        target = link.target
        if target is None:
            if link.target_object_id:
                raise ValueError("The mapping's linked target no longer exists.")
            target = model.objects.create(title=values["aspects"]["identity"]["title"], owner=owner, created_by=owner)
        elif not isinstance(target, model):
            raise ValueError("The mapping cannot change its linked target type.")
        type(link).objects.bind_target(link, target)
        source = link.asserting_source()
        supported = []
        for aspect, facts in values["aspects"].items():
            stated = {}
            for name, value in facts.items():
                field = model._meta.get_field(name)
                if field.is_relation and value is not None:
                    stated[name] = field.related_model._base_manager.get(pk=value)
                else:
                    stated[name] = field.to_python(value)
            target.statements.set(aspect=aspect, values=stated, asserted_by=source, link=link)
            supported.append({"subject": target, "aspect": aspect})
        for aspect, keys in values.get("members", {}).items():
            for key in keys:
                target.statements.set(aspect=aspect, values={}, asserted_by=source, link=link, **key)
                supported.append({"subject": target, "aspect": aspect, **key})
        target.statements.withdraw_unsupported(source, supported, link=link)
        urls = dict.fromkeys(url for url in (link.source_url, values["url"]) if url)
        links = apps.get_model("projects", "Link").objects
        for url in urls:
            links.upsert(parent=target, url=url, preserve_existing=True, created_by=owner)
        if values["tags"]:
            tags = apps.get_model("tags", "TagAssignment").objects
            resource_type = model_resource_type(model)
            assert resource_type is not None
            tags.attach(resource_type, str(target.sqid), values["tags"])
        return target


class ProjectFieldMapping(_ProjectRecordMapping):
    """Translate configured project fields into Project's native aspects."""

    key = "project"
    target_model = "projects.Project"
    config_model = ProjectMappingConfig
    text_field = "body"
    fields: ClassVar[dict[str, Field]] = {
        slot: Field(column_name=slot) for slot in ("title", "body", "status", "dates", "source_url", "owner", "members")
    }

    @override
    def project(
        self, row: Mapping[str, Any], *, integration: Integration, external_key: str, config: BaseModel | None,
    ) -> MappingProjection:
        config = cast(ProjectMappingConfig, config)
        aspects: dict[str, dict[str, Any]] = {"identity": self._identity(row)}
        if "status" in row:
            aspects["lifecycle"] = {
                "status": _choice(row["status"], config.status_map, "open"),
                "status_changed_at": None,
            }
        if "dates" in row:
            aspects["schedule"] = {
                "start_date": _source_date(row["dates"]),
                "start_date_resolution": "day",
                "target_date": _source_date(row["dates"], "end"),
                "target_date_resolution": "day",
            }
            for key in ("start_date", "target_date"):
                if (value := aspects["schedule"][key]) is not None:
                    aspects["schedule"][key] = value.isoformat()
        url, url_review = self._optional_url(row.get("source_url"))
        values: dict[str, Any] = {
            "aspects": aspects,
            "url": url,
            "tags": sorted(set(config.tags)),
            "people": {key: row[key] for key in ("owner", "members") if key in row},
        }
        if url_review is not None:
            values["review"] = [url_review]
        return MappingProjection(values)


class TaskFieldMapping(_ProjectRecordMapping):
    """Translate task facts and preserve optional unresolved references for review.

    Bound ``parties`` become the task's ``participant`` statements, one per
    party resolved in ``party_source``.
    """

    key = "task"
    version = 3
    target_model = "projects.Task"
    config_model = TaskMappingConfig
    text_field = "note"
    fields: ClassVar[dict[str, Field]] = {
        slot: Field(column_name=slot)
        for slot in (
            "title", "note", "status", "priority", "due", "completed",
            "project", "parent", "assignee", "requestor", "parties", "source_url",
        )
    }

    @override
    def prepare_records(
        self, stream: SyncStream, records: Iterable[tuple[RecordLink | None, Mapping[str, Any] | None]],
    ) -> None:
        task = apps.get_model(self.target_model)
        proposals = (
            (link.target if link is not None else None, values["aspects"].get("structure") if values else None)
            for link, values in records
            if link is not None or values is not None
        )
        with task.replica_ordering_write(proposals):
            pass  # PostgreSQL holds the prepared ordering scopes until the page commits.

    @override
    def apply_record(
        self, values: Mapping[str, Any], *, link: RecordLink, owner: Any, config: BaseModel | None,
    ) -> Model:
        task = apps.get_model(self.target_model)
        with task.replica_ordering_write(((link.target, values["aspects"].get("structure")),)):
            return super().apply_record(values, link=link, owner=owner, config=config)

    @override
    def withdraw_record(self, link: RecordLink) -> None:
        task = apps.get_model(self.target_model)
        with task.replica_ordering_write(((link.target, None),)):
            super().withdraw_record(link)

    @staticmethod
    def _target(
        integration: Integration, scope: ReplicaPartition | None, external_key: str, target_label: str,
    ) -> Model | None:
        return scope.target(integration, external_key, apps.get_model(target_label)) if scope is not None else None

    def _reference(
        self, integration: Integration, *, values: Any, slot: str, scope: ReplicaPartition | None,
        target_label: str, external_key: str, review: list[dict[str, Any]],
    ) -> Any:
        keys = ReplicaPartition.relation_keys(values)
        if not keys:
            return None
        reason = "multiple"
        if len(keys) == 1:
            target = self._target(integration, scope, keys[0], target_label)
            reason = "missing"
            if target is not None:
                if slot != "parent":
                    return target.pk
                own = cast("Task | None", self._target(integration, scope, external_key, self.target_model))
                tasks = apps.get_model("projects", "Task").objects
                if own is None or not tasks.subtree_of(own).filter(pk=target.pk).exists():
                    return target.pk
                reason = "cycle"
        review.append({"field": slot, "reason": reason, "source_keys": keys})
        return None

    @override
    def project(
        self, row: Mapping[str, Any], *, integration: Integration, external_key: str, config: BaseModel | None,
    ) -> MappingProjection:
        config = cast(TaskMappingConfig, config)
        aspects: dict[str, dict[str, Any]] = {"identity": self._identity(row)}
        tags = set(config.tags)
        if "status" in row:
            completed = _completion(row.get("completed"), date_only_zone=config.date_only_zone)
            rule = _choice(row["status"], config.status_map, TaskLifecycleRule())
            use_completed = rule.done_if_completed and completed is not None
            status = "done" if use_completed else rule.status
            tags.update(rule.completed_tags if use_completed else rule.tags)
            aspects["lifecycle"] = {
                "status": status,
                "done_at": completed if status == "done" else None,
                "dropped_at": None,
                "dropped_reason": rule.dropped_reason if status == "dropped" else None,
            }
        if "priority" in row:
            aspects["priority"] = {"priority": _choice(row["priority"], config.priority_map, "none")}
        if "due" in row:
            due = _source_date(row["due"])
            aspects["schedule"] = {"due_date": due.isoformat() if due is not None else None}
        review: list[dict[str, Any]] = []
        if "project" in row or "parent" in row:
            structure = {
                "project": self._reference(
                    integration, values=row.get("project"), slot="project", scope=config.project_source,
                    target_label="projects.Project", external_key=external_key, review=review,
                ),
                "parent": self._reference(
                    integration, values=row.get("parent"), slot="parent", scope=config.parent_source,
                    target_label=self.target_model, external_key=external_key, review=review,
                ),
                "milestone": None,
            }
            aspects["structure"] = structure
        members: dict[str, list[dict[str, Any]]] = {}
        if "parties" in row:
            parties: set[Any] = set()
            missing: list[str] = []
            for key in ReplicaPartition.relation_keys(row["parties"]):
                party = self._target(integration, config.party_source, key, "parties.Party")
                if party is None:
                    missing.append(key)
                else:
                    parties.add(party.pk)
            if missing:
                review.append({"field": "parties", "reason": "missing", "source_keys": missing})
            members["participant"] = [{"party": pk} for pk in sorted(parties)]
        dependency_digest = (
            canonical_json_sha256([aspects.get("structure"), members, review])
            if "structure" in aspects or members else ""
        )
        if any(item["reason"] != "missing" for item in review):
            tags.update(config.review_tags)
        url, url_review = self._optional_url(row.get("source_url"))
        if url_review is not None:
            review.append(url_review)
        return MappingProjection({
            "aspects": aspects,
            "url": url,
            "tags": sorted(tags),
            "review": review,
            "people": {key: row[key] for key in ("assignee", "requestor") if key in row},
            "members": members,
        }, dependency_digest=dependency_digest)
