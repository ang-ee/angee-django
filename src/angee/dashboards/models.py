"""Persistent copy-on-write dashboard snapshots."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NoReturn, Self

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import IntegrityError, models, transaction
from rebac import PermissionDenied, current_actor, system_context, to_subject_ref

from angee.base.fields.state import StateField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.locks import ImmutableFieldsMixin, OptimisticLockMixin
from angee.base.models.ownership import OwnerMixin
from angee.base.models.trash import ArchiveMixin, ArchiveQuerySet, TrashMixin, TrashQuerySet
from angee.base.querysets import require_rebac_queryset
from angee.base.rebac_schema import effective_rebac_definition
from angee.graphql.access import is_gated_read_axis
from angee.graphql.data.hasura import declared_hasura_resource_fields
from angee.graphql.introspection import FieldPathError, require_field_for_path
from angee.provenance.context import changeset, changeset_model, require_changeset
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.resources.loader import BaselineResource
from angee.resources.mixins import ResourceLoadMixin

DASHBOARD_SCHEMA_VERSION = 1
MAX_COLUMNS = 24
MAX_WIDGETS = 100
MAX_SNAPSHOT_BYTES = 256 * 1024
MAX_WIDGET_HEIGHT = 100
MAX_LAYOUT_ROWS = 1_000
MAX_FILTER_DEPTH = 10
MAX_FILTER_CLAUSES = 100


def widget_visibility_answers(policies: Sequence[Mapping[str, Any]], actor: Any) -> list[bool]:
    """Batch declared listing scopes, never infer authority from result counts.

    ``resource`` declares the container-scope ``key`` (for example
    ``{"resource": "projects.Task", "key": "queue__slug", "value": "incoming"}``).
    Use the Task resource that declares the key, not the related Queue resource.
    Listing admission reads that container, never a source row. The source
    query still enforces its own row permissions. Unknown/invalid policies fail
    validation; an inaccessible or missing scope yields false.
    """

    scopes: dict[tuple[type[models.Model], str], list[tuple[int, Any]]] = {}
    for index, policy in enumerate(policies):
        if set(policy) != {"resource", "key", "value"} or not all(
            isinstance(value, str) and value for value in policy.values()
        ):
            raise ValidationError({"visibility": "Declare a resource, key and non-empty value."})
        try:
            model = apps.get_model(policy["resource"])
            key = policy["key"].replace(".", "__")
            if "." in policy["key"] or key not in declared_hasura_resource_fields(
                model, "hasura_container_scope_fields"
            ):
                raise ValidationError({"visibility": "Use a declared container scope key."})
            field = require_field_for_path(model, key)
            container_path, separator, _leaf = key.rpartition("__")
            container = require_field_for_path(model, container_path).related_model if separator else model
        except (LookupError, ValueError, FieldDoesNotExist, FieldPathError) as error:
            raise ValidationError({"visibility": "The scope resource or key does not exist."}) from error
        if container is None or not isinstance(field, models.Field):
            raise ValidationError({"visibility": "Use a scalar key on a related scope."})
        definition = effective_rebac_definition(container)
        if field.is_relation or not field.unique or definition is None or is_gated_read_axis(model, key):
            raise ValidationError({"visibility": "Use a unique, ungated scalar key on a permission-managed scope."})
        scopes.setdefault((container, field.name), []).append((index, field.to_python(policy["value"])))
    allowed = [False] * len(policies)
    for (model, key), entries in scopes.items():
        rows = require_rebac_queryset(model, actor=actor) if actor is not None else model._base_manager.none()
        readable = set(rows.filter(**{f"{key}__in": [value for _, value in entries]}).values_list(key, flat=True))
        for index, value in entries:
            allowed[index] = value in readable
    return allowed


class DashboardConflictError(Exception):
    """The caller's persisted dashboard identity is no longer current."""

    def __init__(self, current_revision: int | None = None) -> None:
        self.current_revision = current_revision
        super().__init__("The dashboard changed since it was loaded.")


def _as_int(value: Any, path: str, *, positive: bool = False) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError({"snapshot": f"{path} must be an integer."})
    if (positive and value <= 0) or (not positive and value < 0):
        raise ValidationError({"snapshot": f"{path} is outside the allowed range."})
    return value


def _overlaps(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return (
        left["x"] < right["x"] + right["w"]
        and right["x"] < left["x"] + left["w"]
        and left["y"] < right["y"] + right["h"]
        and right["y"] < left["y"] + left["h"]
    )


def _first_slot(placed: Sequence[Mapping[str, Any]], width: int, height: int, columns: int) -> tuple[int, int]:
    bottom = max((int(item["y"]) + int(item["h"]) for item in placed), default=0)
    for y in range(bottom + 1):
        for x in range(columns - width + 1):
            probe = {"id": "__probe__", "x": x, "y": y, "w": width, "h": height}
            if not any(_overlaps(probe, item) for item in placed):
                return x, y
    return 0, bottom


def canonical_dashboard_snapshot(value: Any) -> dict[str, Any]:
    """Validate and canonically pack one complete versioned snapshot."""

    if not isinstance(value, dict) or value.get("schemaVersion") != DASHBOARD_SCHEMA_VERSION:
        raise ValidationError({"snapshot": "Unsupported dashboard schema version."})
    if set(value) != {"schemaVersion", "columns", "widgets"}:
        raise ValidationError({"snapshot": "Snapshot contains unknown fields."})
    columns = _as_int(value.get("columns"), "columns", positive=True)
    if columns > MAX_COLUMNS:
        raise ValidationError({"snapshot": f"columns must be at most {MAX_COLUMNS}."})
    widgets = value.get("widgets")
    if not isinstance(widgets, list) or len(widgets) > MAX_WIDGETS:
        raise ValidationError({"snapshot": f"widgets must contain at most {MAX_WIDGETS} items."})
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    if len(encoded) > MAX_SNAPSHOT_BYTES:
        raise ValidationError({"snapshot": f"snapshot must be at most {MAX_SNAPSHOT_BYTES} bytes."})

    ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for index, raw in enumerate(widgets):
        path = f"widgets[{index}]"
        if not isinstance(raw, dict):
            raise ValidationError({"snapshot": f"{path} must be an object."})
        allowed_widget_keys = {
            "schemaVersion",
            "id",
            "definitionRef",
            "kind",
            "kindVersion",
            "title",
            "visibility",
            "data",
            "options",
            "x",
            "y",
            "w",
            "h",
            "isArchived",
        }
        if set(raw) - allowed_widget_keys:
            raise ValidationError({"snapshot": f"{path} contains unknown fields."})
        widget_id = raw.get("id")
        if not isinstance(widget_id, str) or not widget_id or widget_id in ids:
            raise ValidationError({"snapshot": f"{path}.id must be non-empty and unique."})
        ids.add(widget_id)
        if raw.get("schemaVersion") != DASHBOARD_SCHEMA_VERSION:
            raise ValidationError({"snapshot": f"{path}.schemaVersion is unsupported."})
        if not isinstance(raw.get("kind"), str) or not raw["kind"]:
            raise ValidationError({"snapshot": f"{path}.kind is required."})
        _as_int(raw.get("kindVersion"), f"{path}.kindVersion", positive=True)
        if not isinstance(raw.get("title"), str) or not isinstance(raw.get("options"), dict):
            raise ValidationError({"snapshot": f"{path} has invalid title or options."})
        if "visibility" in raw:
            if not isinstance(raw["visibility"], dict):
                raise ValidationError({"visibility": "The widget visibility policy must be an object."})
            widget_visibility_answers([raw["visibility"]], None)
        data = raw.get("data")
        if not isinstance(data, dict) or data.get("shape") not in {"value", "series", "rows", "none", "resourceView"}:
            raise ValidationError({"snapshot": f"{path}.data has an invalid shape."})
        shape = data["shape"]
        if raw["kind"] == "authored" or (shape == "none" and "binding" in data):
            binding = data.get("binding")
            if (
                shape != "none"
                or set(data) != {"shape", "binding"}
                or not isinstance(binding, dict)
                or set(binding) != {"dashboardKey", "widgetId"}
                or not all(isinstance(binding.get(key), str) and binding[key] for key in ("dashboardKey", "widgetId"))
            ):
                raise ValidationError({"snapshot": f"{path}.data requires a binding and no source."})
        elif shape == "none":
            if set(data) != {"shape"}:
                raise ValidationError({"snapshot": f"{path}.data accepts only shape for source-free widgets."})
        elif shape == "resourceView":
            if set(data) != {"shape", "preset"} or not isinstance(data.get("preset"), str) or not data["preset"]:
                raise ValidationError({"snapshot": f"{path}.data requires a resource-view preset."})
            route = raw["options"].get("fullViewRoute")
            if not isinstance(route, str) or not route.strip():
                raise ValidationError({"snapshot": f"{path}.options.fullViewRoute is required."})
        elif (
            set(data) != {"shape", "source"}
            or not isinstance(data.get("source"), dict)
            or not isinstance(data["source"].get("resource"), str)
            or not data["source"]["resource"]
        ):
            raise ValidationError({"snapshot": f"{path}.data.source.resource is required."})
        rect = {
            "x": _as_int(raw.get("x"), f"{path}.x"),
            "y": _as_int(raw.get("y"), f"{path}.y"),
            "w": _as_int(raw.get("w"), f"{path}.w", positive=True),
            "h": _as_int(raw.get("h"), f"{path}.h", positive=True),
        }
        if rect["w"] > columns or rect["h"] > MAX_WIDGET_HEIGHT or rect["y"] + rect["h"] > MAX_LAYOUT_ROWS:
            raise ValidationError({"snapshot": f"{path} exceeds dashboard layout limits."})
        archived = raw.get("isArchived")
        if not isinstance(archived, bool):
            raise ValidationError({"snapshot": f"{path}.isArchived must be a boolean."})
        validated.append({**raw, **rect})

    placed: list[dict[str, Any]] = []
    active = sorted(
        (widget for widget in validated if not widget["isArchived"]),
        key=lambda item: (item["y"], item["x"], item["id"]),
    )
    packed_by_id: dict[str, dict[str, Any]] = {}
    for widget in active:
        x, y = _first_slot(placed, widget["w"], widget["h"], columns)
        if y + widget["h"] > MAX_LAYOUT_ROWS:
            raise ValidationError({"snapshot": "Packed widgets exceed dashboard layout limits."})
        packed = {**widget, "x": x, "y": y}
        placed.append(packed)
        packed_by_id[widget["id"]] = packed
    canonical = [packed_by_id.get(widget["id"], widget) for widget in validated]
    return {"schemaVersion": DASHBOARD_SCHEMA_VERSION, "columns": columns, "widgets": canonical}


def _invalid_query(path: str, message: str) -> NoReturn:
    raise ValidationError({"snapshot": f"{path}: {message}"})


def _validate_filter(value: Any, resource: Any, path: str, *, depth: int = 0, clauses: list[int] | None = None) -> None:
    if depth > MAX_FILTER_DEPTH:
        _invalid_query(path, f"filter nesting must be at most {MAX_FILTER_DEPTH} levels")
    if not isinstance(value, dict):
        _invalid_query(path, "filter must be an object")
    counter = clauses if clauses is not None else [0]
    for field_name, raw_lookup in value.items():
        if field_name in {"AND", "OR"}:
            branches = raw_lookup if isinstance(raw_lookup, list) else [raw_lookup]
            if not branches:
                _invalid_query(f"{path}.{field_name}", "logical branches cannot be empty")
            for index, branch in enumerate(branches):
                _validate_filter(branch, resource, f"{path}.{field_name}[{index}]", depth=depth + 1, clauses=counter)
            continue
        if field_name == "NOT":
            _validate_filter(raw_lookup, resource, f"{path}.NOT", depth=depth + 1, clauses=counter)
            continue
        field = resource.query.fields.get(field_name)
        if field is None or field.filter is None:
            _invalid_query(f"{path}.{field_name}", "field is not filterable")
        lookup = (
            raw_lookup
            if isinstance(raw_lookup, dict)
            else {"isNull": True}
            if raw_lookup is None
            else {"inList": raw_lookup}
            if isinstance(raw_lookup, list)
            else {"exact": raw_lookup}
        )
        if not lookup:
            _invalid_query(f"{path}.{field_name}", "at least one comparison is required")
        for operator, operand in lookup.items():
            counter[0] += 1
            if counter[0] > MAX_FILTER_CLAUSES:
                _invalid_query(path, f"filters may contain at most {MAX_FILTER_CLAUSES} comparisons")
            if operator not in field.filter.operators:
                _invalid_query(f"{path}.{field_name}.{operator}", "operator is not available for this field")
            if operator == "isNull" and not isinstance(operand, bool):
                _invalid_query(f"{path}.{field_name}.{operator}", "operand must be a boolean")
            if operator in {"inList", "notInList", "hasKeysAny", "hasKeysAll"} and not isinstance(operand, list):
                _invalid_query(f"{path}.{field_name}.{operator}", "operand must be an array")
            string_operators = {
                "hasKey",
                "contains",
                "iContains",
                "startsWith",
                "iStartsWith",
                "endsWith",
                "iEndsWith",
                "like",
                "iLike",
                "notLike",
                "notILike",
                "similar",
                "notSimilar",
                "regex",
                "iRegex",
                "notRegex",
                "notIRegex",
            }
            if operator in string_operators and not isinstance(operand, str):
                _invalid_query(f"{path}.{field_name}.{operator}", "operand must be a string")
            if isinstance(operand, float) and not math.isfinite(operand):
                _invalid_query(f"{path}.{field_name}.{operator}", "operand must be finite")


def validate_dashboard_queries(snapshot: Mapping[str, Any]) -> None:
    """Validate active queries and declared row columns against the console contract."""

    from angee.graphql.schema import GraphQLSchemas

    resources: dict[str, Any] = {}
    for resource in GraphQLSchemas.from_discovery().resources("console"):
        for label in (resource.model_label, resource.canonical_label):
            if label:
                resources[label] = resource
                resources[label.casefold()] = resource

    for index, widget in enumerate(snapshot["widgets"]):
        if widget["isArchived"]:
            continue
        path = f"widgets[{index}].data"
        data = widget["data"]
        if data["shape"] != "rows" and "columns" in widget["options"]:
            _invalid_query(f"widgets[{index}].options.columns", "columns are only valid for row widgets")
        if data["shape"] in {"none", "resourceView"}:
            continue
        if set(data) != {"shape", "source"}:
            _invalid_query(path, "query widgets accept only shape and source")
        source = data["source"]
        allowed_source_keys = {"resource", "filter", "groups", "sort", "measure", "fields", "limit", "refresh"}
        unknown_source_keys = set(source) - allowed_source_keys
        if unknown_source_keys:
            _invalid_query(f"{path}.source", f"unknown keys: {', '.join(sorted(unknown_source_keys))}")
        resource_name = source["resource"]
        matched_resource = resources.get(resource_name) or resources.get(resource_name.casefold())
        if matched_resource is None:
            _invalid_query(f"{path}.source.resource", f'unknown console resource "{resource_name}"')
        resource = matched_resource

        shape = data["shape"]
        if shape == "value" and resource.roots.aggregate_name is None:
            _invalid_query(path, "resource has no aggregate operation")
        if shape == "series" and (resource.roots.group_name is None or resource.roots.group_count_name is None):
            _invalid_query(path, "resource has no complete grouped aggregate operation")
        if shape == "rows" and (resource.roots.list_name is None or resource.roots.aggregate_name is None):
            _invalid_query(path, "resource has no complete list operation")

        filter_value = source.get("filter")
        if filter_value is not None:
            _validate_filter(filter_value, resource, f"{path}.source.filter")

        groups = source.get("groups", [])
        if not isinstance(groups, list):
            _invalid_query(f"{path}.source.groups", "groups must be an array")
        if shape == "series" and len(groups) != 1:
            _invalid_query(f"{path}.source.groups", "series widgets require exactly one group")
        if shape != "series" and groups:
            _invalid_query(f"{path}.source.groups", "groups are only valid for series widgets")
        seen_groups: set[str] = set()
        for group_index, group in enumerate(groups):
            group_path = f"{path}.source.groups[{group_index}]"
            if not isinstance(group, dict) or set(group) - {"field", "granularity"}:
                _invalid_query(group_path, "group has an invalid shape")
            axis = resource.query.axes.get(group.get("field"))
            if axis is None or axis.server is None:
                _invalid_query(f"{group_path}.field", "axis does not support server grouping")
            group_id = f"{group['field']}:{group.get('granularity', '')}"
            if group_id in seen_groups:
                _invalid_query(group_path, "group is duplicated")
            seen_groups.add(group_id)
            granularity = group.get("granularity")
            if granularity and granularity not in {item.name for item in axis.extractions}:
                _invalid_query(f"{group_path}.granularity", "extraction is not available for this axis")

        measure = source.get("measure", {"op": "count"})
        if not isinstance(measure, dict) or set(measure) - {"op", "field"}:
            _invalid_query(f"{path}.source.measure", "measure has an invalid shape")
        op = measure.get("op")
        field_name = measure.get("field")
        if op == "count":
            if field_name is not None:
                _invalid_query(f"{path}.source.measure.field", "count does not accept a field")
        elif not any(item.op == op and item.field == field_name for item in resource.aggregate_measures):
            _invalid_query(f"{path}.source.measure", "measure is not exposed by this resource")

        fields = source.get("fields", [resource.query.identity.field] if shape == "rows" else [])
        if not isinstance(fields, list) or any(not isinstance(item, str) for item in fields):
            _invalid_query(f"{path}.source.fields", "fields must be an array of names")
        if shape == "rows" and not fields:
            _invalid_query(f"{path}.source.fields", "row widgets require at least one field")
        if shape != "rows" and fields:
            _invalid_query(f"{path}.source.fields", "fields are only valid for row widgets")
        for field_name in fields:
            field = resource.query.fields.get(field_name)
            if field is None or field.row is None:
                _invalid_query(f"{path}.source.fields", f'field "{field_name}" has no readable row projection')

        if shape == "rows" and "columns" in widget["options"]:
            columns_path = f"widgets[{index}].options.columns"
            columns = widget["options"]["columns"]
            if not isinstance(columns, list) or not columns:
                _invalid_query(columns_path, "columns must be a non-empty array")
            seen_columns: set[str] = set()
            for column_index, column in enumerate(columns):
                column_path = f"{columns_path}[{column_index}]"
                if (
                    not isinstance(column, dict)
                    or set(column) - {"path", "label"}
                    or not isinstance(column.get("path"), str)
                    or not column["path"]
                    or ("label" in column and (not isinstance(column["label"], str) or not column["label"]))
                ):
                    _invalid_query(column_path, "column requires a path and an optional non-empty string label")
                if column["path"] not in fields:
                    _invalid_query(f"{column_path}.path", "column must be selected in source.fields")
                if column["path"] in seen_columns:
                    _invalid_query(f"{column_path}.path", "column is duplicated")
                seen_columns.add(column["path"])

        limit = source.get("limit")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100):
            _invalid_query(f"{path}.source.limit", "limit must be an integer from 1 to 100")

        sort = source.get("sort", [])
        if not isinstance(sort, list):
            _invalid_query(f"{path}.source.sort", "sort must be an array")
        if shape != "rows" and sort:
            _invalid_query(f"{path}.source.sort", "sort is only valid for row widgets")
        for sort_index, term in enumerate(sort):
            term_path = f"{path}.source.sort[{sort_index}]"
            if (
                not isinstance(term, dict)
                or set(term) != {"field", "direction"}
                or term["direction"] not in {"ASC", "DESC"}
            ):
                _invalid_query(term_path, "sort term has an invalid shape")
            field = resource.query.fields.get(term["field"])
            if field is None or field.sort is None:
                _invalid_query(f"{term_path}.field", "field is not sortable")

        refresh = source.get("refresh")
        if refresh is not None:
            if not isinstance(refresh, dict) or refresh.get("mode") not in {"live", "interval", "manual"}:
                _invalid_query(f"{path}.source.refresh", "refresh policy has an invalid shape")
            expected_keys = {"mode", "seconds"} if refresh.get("mode") == "interval" else {"mode"}
            if set(refresh) != expected_keys:
                _invalid_query(f"{path}.source.refresh", "refresh policy has unexpected fields")
            if refresh.get("mode") == "interval" and (
                not isinstance(refresh.get("seconds"), int)
                or isinstance(refresh.get("seconds"), bool)
                or not 5 <= refresh["seconds"] <= 3_600
            ):
                _invalid_query(f"{path}.source.refresh.seconds", "interval must be from 5 to 3600 seconds")


class DashboardQuerySet[DashboardT: Dashboard](
    TrashQuerySet[DashboardT],
    AngeeHistoryQuerySet[DashboardT],
):
    """Actor-scoped dashboards with removal reserved for personal snapshots."""

    def catalogue(self, owner: Any) -> Self:
        """Readable personal, owned and installed dashboards, including removed personal ones."""

        return self.filter(
            models.Q(scope="personal") | models.Q(owner=owner) | models.Q(is_baseline=True)
        ).order_by("sqid")

    def target_candidates(self, owner: Any, scope: str, scope_key: str | None) -> Self:
        """Readable dashboards for one scoped target: the owner's authored snapshot before the baseline."""

        if scope == "personal":
            raise ValueError("Personal dashboards resolve by public id.")
        return self.filter(
            models.Q(owner=owner) | models.Q(is_baseline=True), scope=scope, scope_key=scope_key
        ).order_by(models.F("owner").desc(nulls_last=True))

    def trash_targets(self) -> Self:
        """Installed and scoped snapshots reset through their owning verb."""

        return self.filter(scope="personal")


_DashboardManagerBase = AngeeHistoryManager.from_queryset(DashboardQuerySet)


class DashboardManager[DashboardT: Dashboard](_DashboardManagerBase[DashboardT]):
    """Own target resolution and snapshot writes, including CAS and child diffs."""

    def for_target(self, owner: Any, scope: str, scope_key: str | None) -> DashboardT | None:
        """Return the readable target, preferring the actor's authored snapshot."""

        return self.target_candidates(owner, scope, scope_key).first()

    def may_create(self, owner: Any, actor: Any = None) -> Any:
        """Authorize the actor to create an ordinary (non-baseline) dashboard owned by ``owner``.

        Persistence validation protects installed baselines. Check ordinary creation
        on the candidate row so the policy sees its owner.
        """

        return self.model(owner=owner, is_baseline=False).require_access("create", actor or current_actor())

    def create_personal(self, owner: Any, *, name: str, description: str = "", idempotency_key: str) -> DashboardT:
        actor = self.may_create(owner)
        if to_subject_ref(owner) != actor:
            raise PermissionDenied("A personal dashboard can only be created for the acting user.")
        name = name.strip() or "Untitled dashboard"
        claim_values = {"name": name, "description": description}
        with changeset(fresh=True), transaction.atomic():
            dashboard = changeset_model().objects.claim_created(
                f"dashboards.personal:{actor}",
                idempotency_key,
                values=claim_values,
                model=self.model,
                unavailable=ValidationError(
                    {"idempotency_key": "The claimed dashboard is unavailable."},
                ),
            )
            if dashboard is not None:
                return dashboard.with_actor(actor)
            dashboard = self.model(
                owner=owner,
                scope="personal",
                scope_key=None,
                name=name,
                description=description,
            )
            dashboard.full_clean()
            dashboard.sudo(reason="dashboards.create_personal").save()
            require_changeset().record_created(dashboard)
            return dashboard.with_actor(actor)

    def duplicate_personal(
        self, owner: Any, *, source: DashboardT, name: str, idempotency_key: str, snapshot: Any
    ) -> DashboardT:
        """Copy the displayed snapshot of a readable source into one personal dashboard.

        The displayed snapshot may carry newer declarations than the persisted
        source. Archived widgets and definition identities stay out of the copy.
        Creation and widget persistence share one transaction and replay key.
        """

        source.require_access("read", current_actor())
        visible = canonical_dashboard_snapshot(snapshot)
        widgets = []
        for index, widget in enumerate(visible["widgets"]):
            if widget["isArchived"]:
                continue
            duplicate = {**widget, "id": f"copy-{index + 1}"}
            duplicate.pop("definitionRef", None)
            widgets.append(duplicate)
        visible["widgets"] = widgets
        with transaction.atomic():
            created = self.create_personal(owner, name=name, idempotency_key=idempotency_key)
            if created.revision > 1:
                return created
            return self.save_snapshot(
                owner,
                scope="personal",
                scope_key=None,
                persisted_id=created.pk,
                expected_revision=created.revision,
                snapshot=visible,
                name=created.name,
            )

    def save_snapshot(
        self,
        owner: Any,
        *,
        scope: str,
        scope_key: str | None,
        persisted_id: int | None,
        expected_revision: int | None,
        snapshot: Any,
        declaration_revision: str = "",
        name: str = "",
        description: str = "",
    ) -> DashboardT:
        actor = current_actor()
        if actor is None:
            raise PermissionDenied("Dashboard snapshots require an acting user.")
        if scope not in {"personal", "addon", "resource"}:
            raise ValidationError({"scope": "Unknown dashboard scope."})
        # The caller's widget queries are validated once their write is decided, never before.
        canonical: dict[str, Any] | None = None
        with transaction.atomic(), system_context(reason="dashboards.save_snapshot"):
            current = None
            if persisted_id is not None:
                current = self.model.system_queryset(lock=("self",)).filter(pk=persisted_id).first()
                if current is None:
                    raise DashboardConflictError()
                if scope != "personal" and current.owner_id != owner.pk:
                    raise DashboardConflictError()
                if expected_revision is None:
                    raise DashboardConflictError(current.revision)
                current.require_revision(expected_revision)
                if current.scope != scope or current.scope_key != scope_key:
                    raise DashboardConflictError(current.revision)
            else:
                if to_subject_ref(owner) != actor:
                    raise PermissionDenied("New scoped dashboards can only be created for the acting user.")
                if expected_revision is not None:
                    raise DashboardConflictError()
                if scope == "personal":
                    raise ValidationError({"scope": "Create personal dashboards before saving them."})
                current = (
                    self.model.system_queryset(lock=("self",))
                    .filter(
                        owner=owner,
                        scope=scope,
                        scope_key=scope_key,
                    )
                    .first()
                )
                if current is not None:
                    raise DashboardConflictError(current.revision)
                canonical = canonical_dashboard_snapshot(snapshot)
                validate_dashboard_queries(canonical)
                current = self.model(
                    owner=owner,
                    scope=scope,
                    scope_key=scope_key,
                    name=name or scope_key or "Dashboard",
                    description=description,
                    columns=canonical["columns"],
                    declaration_revision=declaration_revision,
                )
                current.full_clean()
                try:
                    with transaction.atomic():
                        current.sudo(reason="dashboards.materialize").save()
                except IntegrityError as error:
                    raise DashboardConflictError() from error

            if current.scope != "personal" and to_subject_ref(current.owner) != actor:
                raise PermissionDenied("Scoped dashboards can only be edited by their owner.")
            if not current.with_actor(actor).has_access("write"):
                raise PermissionDenied("You cannot edit this dashboard.")
            if canonical is None:
                canonical = canonical_dashboard_snapshot(snapshot)
                validate_dashboard_queries(canonical)
            widget_model = current._meta.get_field("widgets").related_model
            assert widget_model is not None and issubclass(widget_model, DashboardWidget)
            existing_widgets = {
                widget.widget_key: widget
                for widget in widget_model.system_queryset(lock=("self",)).filter(dashboard=current)
            }
            changed = current.columns != canonical["columns"] or current.declaration_revision != declaration_revision
            dashboard_fields: list[str] = []
            if name and current.name != name:
                current.name = name
                dashboard_fields.append("name")
            if current.description != description:
                current.description = description
                dashboard_fields.append("description")
            changed = changed or bool(dashboard_fields)
            seen: set[str] = set()
            for sequence, item in enumerate(canonical["widgets"]):
                seen.add(item["id"])
                widget = existing_widgets.get(item["id"])
                fields = {
                    "definition_ref": item.get("definitionRef"),
                    "spec_version": item["schemaVersion"],
                    "kind": item["kind"],
                    "kind_version": item["kindVersion"],
                    "title": item["title"],
                    "data": item["data"],
                    "options": item["options"],
                    "visibility": item.get("visibility"),
                    "x": item["x"],
                    "y": item["y"],
                    "w": item["w"],
                    "h": item["h"],
                    "sequence": sequence,
                    "is_archived": item["isArchived"],
                }
                if widget is None:
                    widget = widget_model(dashboard=current, widget_key=item["id"], **fields)
                    widget.full_clean()
                    widget.sudo(reason="dashboards.widget.create").save()
                    changed = True
                else:
                    dirty = [field for field, value in fields.items() if getattr(widget, field) != value]
                    if dirty:
                        for field in dirty:
                            setattr(widget, field, fields[field])
                        widget.full_clean()
                        widget.sudo(reason="dashboards.widget.update").save(update_fields=dirty)
                        changed = True
            for key, widget in existing_widgets.items():
                if key not in seen and not widget.is_archived:
                    widget.is_archived = True
                    widget.sudo(reason="dashboards.widget.archive").save(update_fields=["is_archived"])
                    changed = True
            if changed:
                current.columns = canonical["columns"]
                current.declaration_revision = declaration_revision
                current.sudo(reason="dashboards.save_snapshot").save(
                    update_fields=["columns", "declaration_revision", *dashboard_fields],
                )
            return current.with_actor(actor)


DashboardObjects: DashboardManager[Dashboard] = DashboardManager()


class Dashboard(
    ImmutableFieldsMixin,
    OptimisticLockMixin,
    ResourceLoadMixin,
    TrashMixin,
    OwnerMixin,
    HistoryMixin,
    AngeeDataModel,
    concrete=True,
):
    """One installed baseline or actor-owned complete dashboard snapshot."""

    resource_class = BaselineResource
    immutable_fields = ("is_baseline",)
    sqid_prefix = "dsh_"
    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}
    owned_relations = ("widgets",)

    class DashboardScope(models.TextChoices):
        PERSONAL = "personal", "Personal"
        ADDON = "addon", "Addon"
        RESOURCE = "resource", "Resource"

    is_baseline = models.BooleanField(default=False, editable=False)
    """An installed shared definition, independent of an authored snapshot's owner."""

    scope = StateField(choices_enum=DashboardScope, db_index=True)
    scope_key = models.CharField(max_length=255, null=True, blank=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    columns = models.PositiveSmallIntegerField(default=12)
    spec_version = models.PositiveSmallIntegerField(default=DASHBOARD_SCHEMA_VERSION)
    declaration_revision = models.CharField(max_length=128, blank=True, default="")

    objects = DashboardObjects

    class Meta:
        abstract = True
        ordering = ("name", "sqid")
        rebac_resource_type = "dashboards/dashboard"
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(scope="personal", scope_key__isnull=True)
                    | (
                        models.Q(scope__in=("addon", "resource"))
                        & models.Q(scope_key__isnull=False)
                        & ~models.Q(scope_key="")
                    )
                ),
                name="dashboard_scope_key_shape",
            ),
            models.CheckConstraint(
                condition=models.Q(columns__gte=1, columns__lte=MAX_COLUMNS),
                name="dashboard_columns_range",
            ),
            models.CheckConstraint(condition=models.Q(revision__gte=1), name="dashboard_revision_positive"),
            models.CheckConstraint(
                condition=(models.Q(scope="personal") | models.Q(is_trashed=False)),
                name="dashboard_scoped_not_trashed",
            ),
            models.UniqueConstraint(
                fields=("owner", "scope", "scope_key"),
                condition=models.Q(owner__isnull=False) & ~models.Q(scope="personal"),
                name="dashboard_owner_scoped_target",
            ),
            models.UniqueConstraint(
                fields=("scope", "scope_key"),
                condition=models.Q(is_baseline=True),
                name="dashboard_installed_scoped_target",
            ),
            models.CheckConstraint(
                condition=models.Q(is_baseline=False) | models.Q(owner__isnull=True, scope__in=("addon", "resource")),
                name="dashboard_baseline_shape",
            ),
        )

    def __str__(self) -> str:
        return self.name

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Keep installed baselines writable only by audited system writers."""

        super().validate_persistence(previous, fields=fields, reason=reason)
        if self.is_baseline and not self.accepts_system_reason(reason):
            raise PermissionDenied("Dashboard baselines require an audited resource writer.")

    def insert_owner_default(self) -> Any:
        """Keep installed scoped baselines ownerless; authored snapshots name their owner."""

        if self.is_baseline:
            return None
        return super().insert_owner_default()

    def reset_snapshot(self, *, expected_revision: int) -> None:
        """Remove the acting owner's scoped override at its expected revision, under its row lock."""

        actor = current_actor()
        with transaction.atomic(), system_context(reason="dashboards.reset_snapshot"):
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            locked.require_revision(expected_revision)
            if locked.scope == "personal" or actor is None or to_subject_ref(locked.owner) != actor:
                raise PermissionDenied("Only the owner can reset a scoped dashboard.")
            locked.sudo(reason="dashboards.reset_snapshot").delete()

    def snapshot(self) -> dict[str, Any]:
        """Return the complete persisted snapshot in the public wire shape."""

        widgets = [
            {
                "schemaVersion": widget.spec_version,
                "id": widget.widget_key,
                **({"definitionRef": widget.definition_ref} if widget.definition_ref else {}),
                "kind": widget.kind,
                "kindVersion": widget.kind_version,
                "title": widget.title,
                "data": widget.data,
                "options": widget.options,
                **({"visibility": widget.visibility} if widget.visibility is not None else {}),
                "x": widget.x,
                "y": widget.y,
                "w": widget.w,
                "h": widget.h,
                "isArchived": widget.is_archived,
            }
            for widget in self.widgets.order_by("sequence", "sqid")
        ]
        return {"schemaVersion": self.spec_version, "columns": self.columns, "widgets": widgets}

    def validate_installed_snapshot(self) -> None:
        """Validate one resource-owned baseline after all declared rows load."""

        if not self.is_baseline:
            raise ValidationError({"is_baseline": "Dashboard resources must name installed baselines."})
        if self.owner_id is not None:
            raise ValidationError({"owner": "Resource-installed dashboards cannot name an actor owner."})
        if self.scope not in {self.DashboardScope.ADDON, self.DashboardScope.RESOURCE}:
            raise ValidationError({"scope": "Resource-installed dashboards require addon or resource scope."})
        snapshot = self.snapshot()
        canonical = canonical_dashboard_snapshot(snapshot)
        if canonical != snapshot:
            raise ValidationError(
                {"widgets": "Installed dashboard widgets must use a canonical, non-overlapping layout."}
            )
        validate_dashboard_queries(snapshot)

    @classmethod
    def after_resource_load(
        cls,
        instances: Iterable[Self],
        *,
        tier: str,
        source: str,
    ) -> None:
        """Validate snapshots, including unchanged resource rows."""

        loaded = tuple(instances)
        for instance in loaded:
            instance.validate_installed_snapshot()
        super().after_resource_load(loaded, tier=tier, source=source)


class DashboardWidgetQuerySet[WidgetT: DashboardWidget](ArchiveQuerySet[WidgetT], AngeeHistoryQuerySet[WidgetT]):
    """Archive scopes layered over dashboard widget reads."""


DashboardWidgetManager = AngeeHistoryManager.from_queryset(DashboardWidgetQuerySet)


class DashboardWidget(ResourceLoadMixin, ArchiveMixin, AuditMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """One versioned widget specification inside a snapshot."""

    sqid_prefix = "dsw_"

    dashboard = models.ForeignKey("dashboards.Dashboard", on_delete=models.CASCADE, related_name="widgets")
    widget_key = models.CharField(max_length=128)
    definition_ref = models.CharField(max_length=128, null=True, blank=True)
    spec_version = models.PositiveSmallIntegerField(default=DASHBOARD_SCHEMA_VERSION)
    kind = models.CharField(max_length=128)
    kind_version = models.PositiveSmallIntegerField(default=1)
    title = models.CharField(max_length=240)
    data = models.JSONField()
    options = models.JSONField(default=dict, blank=True)
    visibility = models.JSONField(null=True, blank=True)
    x = models.PositiveSmallIntegerField(default=0)
    y = models.PositiveSmallIntegerField(default=0)
    w = models.PositiveSmallIntegerField(default=1)
    h = models.PositiveSmallIntegerField(default=1)
    sequence = models.PositiveSmallIntegerField(default=0)

    objects = DashboardWidgetManager()

    class Meta:
        abstract = True
        ordering = ("sequence", "sqid")
        rebac_resource_type = "dashboards/widget"
        constraints = (
            models.UniqueConstraint(fields=("dashboard", "widget_key"), name="dashboard_widget_key"),
            models.UniqueConstraint(
                fields=("dashboard", "definition_ref"),
                condition=models.Q(definition_ref__isnull=False),
                name="dashboard_widget_definition_ref",
            ),
            models.CheckConstraint(
                condition=models.Q(w__gte=1, h__gte=1, h__lte=MAX_WIDGET_HEIGHT),
                name="dashboard_widget_size",
            ),
            models.CheckConstraint(
                condition=models.Q(y__lte=MAX_LAYOUT_ROWS - models.F("h")), name="dashboard_widget_row",
            ),
        )

    def __str__(self) -> str:
        return self.title

    @classmethod
    def after_resource_load(
        cls,
        instances: Iterable[Self],
        *,
        tier: str,
        source: str,
    ) -> None:
        """Revalidate installed parents when a widget resource is loaded alone."""

        loaded = tuple(instances)
        dashboard_model = cls.dashboard.field.related_model
        dashboard_ids = sorted({widget.dashboard_id for widget in loaded})
        for dashboard in dashboard_model.objects.filter(pk__in=dashboard_ids, is_baseline=True):
            dashboard.validate_installed_snapshot()
        super().after_resource_load(loaded, tier=tier, source=source)
