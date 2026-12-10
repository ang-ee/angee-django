"""A declared workflow is refused before any load, in the words its install would use."""

from typing import Any

import pytest
import tablib
from django.apps import apps
from django.core import checks
from django.db import connection
from django.test.utils import CaptureQueriesContext
from pydantic import BaseModel

from angee.resources.entries import ResourceEntry, ResourceGroup
from angee.resources.loader import DeclarationReading
from angee.resources.managers import without_database
from angee.workflows.awaits import AwaitRunInput
from angee.workflows.definition import Definition, DefinitionInvalid
from angee.workflows.resources import WORKFLOW_EXTENSION_KIND, WorkflowDefinitionResource
from angee.workflows.steps import Step

Resource = apps.get_model("resources", "Resource")
Workflow = apps.get_model("workflows", "Workflow")

pytestmark = pytest.mark.usefixtures("workflow_step_classes")

SOURCE = "install/100_workflows.workflow.yaml"
UNTYPED_MAP = {
    "nodes": {
        "files": {"step": "list_untyped", "next": {"done": "read"}},
        "read": {"step": "map", "body": {"step": "echo"}},
    },
    "results": [{"from": "read"}],
}
"""Today's refusal: a map fed a list whose items say nothing about what they are."""


class Listing(BaseModel):
    """A list of things, untyped."""

    items: list[Any]


class ListUntyped(Step[None, Listing, None]):
    """Produce a list without declaring its items."""

    key = "list_untyped"


class Runs(BaseModel):
    """Runs to await, one per item."""

    items: list[AwaitRunInput]


class ListRuns(Step[None, Runs, None]):
    """Produce runs for a mapped await."""

    key = "list_runs"


@pytest.fixture(autouse=True)
def untyped_listing(register_step):
    register_step(ListUntyped)
    register_step(ListRuns)


def check(*workflows: dict[str, Any]) -> list[checks.CheckMessage]:
    """Check declared workflow rows as one installed addon's install tier."""

    addon = apps.get_app_config("workflows")
    entry = ResourceEntry(addon=addon, tier=Resource.Tier.INSTALL, source_value=SOURCE, model=Workflow._meta.label)
    dataset = tablib.Dataset(headers=["_xref", "key", "name", "draft"])
    for workflow in workflows:
        dataset.append([workflow["key"], workflow["key"], workflow["key"], workflow["draft"]])
    group = ResourceGroup(entry, Workflow._meta.label, dataset, list(range(1, len(workflows) + 1)))
    reading = DeclarationReading((group,), {WORKFLOW_EXTENSION_KIND: ()}, {addon.label: addon.name})
    with without_database():
        return WorkflowDefinitionResource.check_declarations((group,), reading)


def test_a_map_fed_an_untyped_list_is_refused_before_any_load_in_its_installs_words(execution):
    actor, _ = execution
    with pytest.raises(DefinitionInvalid) as installed:
        Workflow.objects.install_definition(key="untyped", name="Untyped", draft=UNTYPED_MAP, actor=actor)

    refusals = check({"key": "untyped", "draft": UNTYPED_MAP})

    words = {issue.message for issue in installed.value.issues}
    assert "Incompatible default item input; bind explicitly." in words
    assert {message.id for message in refusals} == {"workflows.E003"}
    assert {message.msg.rsplit(": ", 1)[1] for message in refusals} == words
    assert all(f"workflows:{SOURCE}" in message.msg and message.obj is Workflow for message in refusals)


def test_an_unregistered_step_names_the_addon_whose_autoconfig_registers_it():
    refusals = check({"key": "unregistered", "draft": {"nodes": {"entry": {"step": "never_registered"}}}})

    assert [message.id for message in refusals] == ["workflows.E003"]
    assert "No impl for key 'never_registered'" in refusals[0].msg
    assert "the autoconfig of angee.workflows" in refusals[0].hint


def test_an_await_reads_the_outcomes_of_the_workflow_declared_beside_it():
    child = {"key": "child", "draft": {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry"}]}}
    parent = {"key": "parent", "draft": {
        "nodes": {
            "wait": {"step": "await_run", "config": {"expects": "child"}, "next": dict.fromkeys(
                ("done", "error", "canceled", "interrupted"), "after",
            )},
            "after": {"step": "list_untyped"},
        },
        "results": [{"from": "after"}],
    }}

    assert check(child, parent) == []
    assert [message.id for message in check(parent)] == ["workflows.W001"]


def test_an_await_of_a_workflow_that_maps_its_own_awaits_reads_its_contract():
    """The awaited workflow's item schema is computed before its own awaits read their contracts."""

    grandchild = {"key": "grandchild", "draft": {"nodes": {"entry": {"step": "echo"}}, "results": [{"from": "entry"}]}}
    child = {"key": "child", "draft": {
        "nodes": {
            "runs": {"step": "list_runs", "next": {"done": "wait"}},
            "wait": {"step": "map", "input": {"items": {"from": "runs", "path": ["items"]}},
                     "body": {"step": "await_run", "config": {"expects": "grandchild"}}},
        },
        "results": [{"from": "wait"}],
    }}
    parent = {"key": "parent", "draft": {
        "nodes": {"wait": {"step": "await_run", "config": {"expects": "child"}, "next": dict.fromkeys(
            ("done", "error", "canceled", "interrupted", "failed"), "after",
        )}, "after": {"step": "list_untyped"}},
        "results": [{"from": "after"}],
    }}

    messages = [message.msg.split(": ", 1)[1] for message in check(grandchild, child, parent)]
    assert messages == [], messages


@pytest.mark.django_db
def test_a_check_that_reaches_for_the_database_leaves_its_row_to_the_load(monkeypatch):
    def querying(cls, document, *, subject_model=None):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")

    monkeypatch.setattr(Definition, "check", classmethod(querying))

    refusals = check({"key": "querying", "draft": {"nodes": {"entry": {"step": "echo"}}}})

    assert [(message.id, message.level) for message in refusals] == [("resources.W001", checks.WARNING)]


@pytest.mark.django_db
def test_the_installed_declarations_are_checked_without_a_query():
    with CaptureQueriesContext(connection) as queries:
        messages = Resource.objects.check_declarations(apps.get_app_configs())

    assert [message for message in messages if message.level >= checks.ERROR] == []
    assert len(queries) == 0
