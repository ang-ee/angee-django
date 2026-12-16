"""Native import-export adapter for whole workflow graph documents."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models.fields import NOT_PROVIDED
from import_export import fields, widgets
from pydantic import ValidationError as PydanticValidationError

from angee.base.fields.text import ModelLabelField
from angee.base.rebac_schema import composed_rebac_schema
from angee.resources.entries import ResourceGroup
from angee.resources.exceptions import DatabaseRequired, ResourceLoadError
from angee.resources.kinds import ResourceEntryKind
from angee.resources.loader import AngeeResource, DeclarationReading
from angee.resources.widgets import NativeJSONWidget, is_xref
from angee.workflows.definition import (
    Definition,
    Issue,
    ReferenceAdmission,
    SourcedWorkflowExtension,
    WorkflowExtension,
    resolve_await_contracts,
)

WORKFLOW_EXTENSION_KIND = "workflows.workflowextension"
"""Install resource kind for additive workflow graph fragments."""


class WorkflowExtensionResourceKind(ResourceEntryKind):
    """Parse composer-owned workflow extension declarations."""

    key = WORKFLOW_EXTENSION_KIND

    @classmethod
    def read(cls, entry: Any) -> tuple[SourcedWorkflowExtension, ...]:
        """Pair typed rows with the addon order already carried by the entry."""

        declarations: list[SourcedWorkflowExtension] = []
        for index, row in enumerate(entry.read_declarations(), start=1):
            try:
                extension = WorkflowExtension.model_validate(row)
                extension.fragment()
            except (PydanticValidationError, ValueError) as error:
                raise ResourceLoadError(f"{entry.display} row {index}: {error}") from error
            declarations.append(SourcedWorkflowExtension(entry.addon.name, extension))
        return tuple(declarations)

    @classmethod
    def after_load(
        cls,
        declarations: Any,
        *,
        loaded_groups: Any,
        dry_run: bool,
    ) -> None:
        """Refuse extensions whose base definition was absent from this load."""

        del dry_run
        loaded: set[str] = set()
        for group, resource in loaded_groups:
            if not isinstance(resource, WorkflowDefinitionResource):
                continue
            for xref in group.dataset["_xref"]:
                instance = resource.instance_for_xref(xref)
                if instance is not None:
                    assert isinstance(instance, apps.get_model("workflows", "Workflow"))
                    loaded.add(instance.key)
        missing = sorted({item.extension.extends for item in declarations} - loaded)
        if missing:
            raise ResourceLoadError(
                "Workflow extensions require their base definition in the same resource load; missing: "
                + ", ".join(missing)
            )


class WorkflowDefinitionResource(AngeeResource):
    """Delegate declaration persistence to the workflow's save/publish owner."""

    publish = fields.Field(column_name="publish", readonly=True, default=True, widget=widgets.BooleanWidget())
    reference_admission = fields.Field(
        column_name="reference_admission", readonly=True, widget=NativeJSONWidget(),
    )
    never_create_only = {
        "draft": (
            "draft is installed and published on every changed row, so it is never create_only: under "
            "create_only a changed row would publish the draft staff hold."
        ),
        "publish": (
            "publish applies on every changed row, so it is never create_only: under create_only a changed "
            "row would publish, whatever the entry declares."
        ),
        "reference_admission": "reference_admission applies to every changed install row, so it is never create_only.",
    }

    def _extensions_for(self, key: str) -> tuple[SourcedWorkflowExtension, ...]:
        """Return this load's contributions, retaining the published set for a narrow load."""

        if self.kind_declarations is None:
            workflow = (
                self._meta.model.system_queryset()
                .filter(key=key).select_related("published").first()
            )
            return (
                workflow.published.definition.retained_extensions()
                if workflow is not None and workflow.published_id is not None
                else ()
            )

        return tuple(
            item
            for item in self.kind_declarations.get(WORKFLOW_EXTENSION_KIND, ())
            if isinstance(item, SourcedWorkflowExtension) and item.extension.extends == key
        )

    @classmethod
    def check_declarations(
        cls, groups: Sequence[ResourceGroup], reading: DeclarationReading,
    ) -> list[checks.CheckMessage]:
        """Check each declared workflow as its install would publish it, without the database.

        An install composes the workflow's extensions from the same load, fills each
        await from the expected workflow's published contract and runs
        ``Definition.check`` with its subject model; here the contract comes from the
        expected workflow's own declaration in the reading. A workflow awaiting one
        the reading does not declare, or naming a configuration row it does not
        declare, is left to the load with a warning. Operator-kept configuration is
        not read: an install falls back to the declaration as written, which is
        what this checks. A row declared unpublished is checked only as far as its
        install goes, composing its extensions.
        """

        extensions = tuple(
            item for item in reading.kind_declarations.get(WORKFLOW_EXTENSION_KIND, ())
            if isinstance(item, SourcedWorkflowExtension)
        )
        messages: list[checks.CheckMessage] = []
        declared: list[_Declared] = []
        composed: dict[str, Any] = {}
        for group in groups:
            for xref, row in zip(group.dataset["_xref"], group.dataset.dict, strict=True):
                key = _given(row, "key")
                where = f"Workflow {key!r} ({group.entry.display}, row {xref!r})"
                draft = _given(row, "draft")
                try:
                    document = Definition.model_validate(
                        json.loads(draft) if isinstance(draft, str) else draft,
                    ).with_extensions(
                        [item for item in extensions if item.extension.extends == key],
                    ).model_dump(mode="json", by_alias=True)
                except PydanticValidationError as error:
                    messages.extend(_refusals(where, group, Definition.parse_issues(error)))
                    continue
                except (ValueError, ImproperlyConfigured, ValidationError) as error:
                    messages.append(checks.Error(f"{where}: {error}", obj=group.model, id="workflows.E003"))
                    continue
                admission = _given(row, "reference_admission")
                if admission is not None:
                    try:
                        ReferenceAdmission.checked(
                            NativeJSONWidget().clean(admission),
                            definition=Definition.model_validate(document),
                            subject_model=_given(row, "subject_model") or "", schema=composed_rebac_schema(),
                        )
                    except (ValidationError, ValueError, ImproperlyConfigured) as error:
                        messages.append(checks.Error(f"{where}: {error}", obj=group.model, id="angee.E059"))
                if isinstance(key, str):
                    composed[key] = document
                publish = _given(row, "publish")
                if publish is None or widgets.BooleanWidget().clean(publish):
                    declared.append(_Declared(group, where, document, _given(row, "subject_model") or ""))

        def contract(expects: str) -> dict[str, dict[str, Any]] | None:
            return Definition.model_validate(composed[expects]).output_schemas if expects in composed else None

        for item in declared:
            try:
                messages.extend(item.refusals(reading, composed, contract))
            except DatabaseRequired as error:
                messages.append(error.warning(item.where))
        return messages

    def _row_content_hash(self, row: Mapping[str, Any]) -> str:
        """Include matching contribution declarations in the base row ledger hash."""

        payload = dict(row)
        key = payload.get("key")
        extensions = self._extensions_for(key) if isinstance(key, str) else ()
        payload["_workflow_extensions"] = [item.fingerprint() for item in extensions]
        return super()._row_content_hash(payload)

    def save_instance(self, instance: Any, is_create: bool, row: Mapping[str, Any], **kwargs: Any) -> None:
        """Install the cleaned document and retain the native import ledger hooks."""

        del is_create
        self.before_save_instance(instance, row, **kwargs)
        layout = instance.layout
        if "layout" not in row and isinstance(layout, dict):
            # A kept canvas layout belongs to the previous document; positions of removed nodes are dropped.
            nodes = (instance.draft or {}).get("nodes", {})
            layout = {key: position for key, position in layout.items() if key in nodes}
        installed = type(instance).objects.install_definition(
            key=instance.key,
            name=instance.name,
            description=instance.description,
            subject_model=instance.subject_model,
            draft=instance.draft,
            layout=layout,
            extensions=self._extensions_for(instance.key),
            publish=(
                self.fields["publish"].clean(row) if "publish" in row else self.fields["publish"].default
            ),
            actor=kwargs.get("actor"),
            reference_admission=(
                self.fields["reference_admission"].clean(row) if "reference_admission" in row else NOT_PROVIDED
            ),
        )
        self.adopt_persisted_instance(instance, installed, row, **kwargs)


class TriggerResource(AngeeResource):
    """Install declarations disabled; enabling grants the workflow principal.

    A re-applied row keeps the trigger's activation unless it changes the rule
    (``Trigger.changes_rule_of``), which disables it with its reason.
    """

    def before_import_row(self, row: dict[str, Any], **kwargs: Any) -> None:
        """Treat activation as operator state, never declaration input."""
        row.update(enabled=False, disabled_reason="")
        super().before_import_row(row, **kwargs)

    def before_save_instance(self, instance: Any, row: Mapping[str, Any], **kwargs: Any) -> None:
        """Install a new declaration disabled; keep a re-applied one's activation unless its rule changes.

        The stored row is read under ``TriggerManager.lock_stored``, the locks ``Trigger.save``
        and the operator's verbs take, so an enable or disable finishes first or waits; a row
        the load leaves unchanged is never locked.
        """
        stored = None if instance._state.adding else type(instance).objects.lock_stored(instance)
        if stored is not None and not instance.changes_rule_of(stored):
            instance.enabled, instance.disabled_reason = stored.enabled, stored.disabled_reason
        else:
            instance.enabled, instance.disabled_reason = False, ""
        super().before_save_instance(instance, row, **kwargs)


@dataclass(frozen=True)
class _Declared:
    """One declared, published workflow row, composed with its extensions."""

    group: ResourceGroup
    where: str
    document: Any
    subject_model: str

    def refusals(
        self, reading: DeclarationReading, composed: Mapping[str, Any],
        contract: Callable[[str], dict[str, dict[str, Any]] | None],
    ) -> list[checks.CheckMessage]:
        """Refuse the row as its publication would, or leave what needs the database to the load."""

        definition = Definition.model_validate(self.document)
        unknown = sorted({
            expects for _, node, _ in definition.declarations()
            if node.step == "await_run" and isinstance(expects := node.config.get("expects"), str)
            and expects and expects not in composed
        })
        if unknown:
            return [checks.Warning(
                f"{self.where} awaits {', '.join(map(repr, unknown))}, which these addons do not declare; "
                "the load checks it against the published workflow.",
                obj=self.group.model, id="workflows.W001",
            )]
        undeclared = sorted({
            item for _, _, relation, item in definition.config_references()
            if isinstance(item, str) and is_xref(item) and not _declares(reading, item, relation)
        })
        if undeclared:
            return [checks.Warning(
                f"{self.where} names {', '.join(map(repr, undeclared))}, which these addons do not declare; "
                "the load resolves it.",
                obj=self.group.model, id="workflows.W002",
            )]
        issues = resolve_await_contracts(list(definition.declarations()), contract)
        try:
            subject_model = ModelLabelField.normalize(self.subject_model) if self.subject_model else ""
        except ValidationError:
            return [checks.Error(
                f"{self.where}: Unknown subject model {self.subject_model!r}.",
                obj=self.group.model, id="workflows.E003",
            )]
        _checked, checked_issues = Definition.check(
            definition.model_dump(mode="json", by_alias=True), subject_model=subject_model,
        )
        return _refusals(self.where, self.group, [*checked_issues, *issues])


def _given(row: Mapping[str, Any], name: str) -> Any:
    """A row's value for ``name``, or ``None`` when its file leaves the column out."""

    value = row.get(name)
    return None if value is NOT_PROVIDED else value


def _declares(reading: DeclarationReading, handle: str, relation: Mapping[str, Any]) -> bool:
    """Whether the reading declares the row a configuration relation names."""

    try:
        model = ModelLabelField.get_model(relation["resource"])
    except (LookupError, ValueError, ValidationError, ImproperlyConfigured):
        return False
    return reading.declares(handle, model)


def _refusals(where: str, group: ResourceGroup, issues: Sequence[Issue]) -> list[checks.CheckMessage]:
    """One error per issue, in the loader's words and at its place."""

    refusals: list[checks.CheckMessage] = []
    for issue in issues:
        place = ".".join(str(part) for part in issue.path)
        node = f"node {issue.node!r} " if issue.node else ""
        hint = (
            f"Register the step key in ANGEE_WORKFLOW_STEP_CLASSES from the autoconfig of "
            f"{group.entry.addon.name}, which declares this workflow, or of an addon it requires."
            if issue.code == "unknown_step" else None
        )
        refusals.append(checks.Error(
            f"{where}: {node}{place}: {issue.message}", hint=hint, obj=group.model, id="workflows.E003",
        ))
    return refusals
