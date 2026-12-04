"""A step's configuration an operator set survives a re-applied declaration.

The declaration is an invented reading workflow. Its operator picks a model
for the reading step in the editor, with the editor's own two verbs; the
declaring addon then changes and is installed again.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest
from django.apps import apps
from pydantic import BaseModel, ConfigDict

from angee.workflows.definition import ReplacedConfig, keep_operator_config
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import publish_draft
from angee.workflows.testing.steps import Value

Workflow = apps.get_model("workflows", "Workflow")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


class ReaderConfig(BaseModel):
    """What a deployment may choose for the reading step."""

    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    threshold: int = 3
    tone: str | None = None


class Reader(Step[Value, Value, ReaderConfig]):
    """A step whose configuration names a deployment's own choice."""

    key = "reader"

    def run(self, ctx: Any) -> Any:
        return ctx.done(ctx.input)


class StrictReaderConfig(BaseModel):
    """The same step after an upgrade that took the model choice away."""

    model_config = ConfigDict(extra="forbid")
    threshold: int = 3


class StrictReader(Step[Value, Value, StrictReaderConfig]):
    key = "reader"

    def run(self, ctx: Any) -> Any:
        return ctx.done(ctx.input)


def _declaration(**config: Any) -> dict[str, Any]:
    return {"nodes": {"read": {"step": "reader", "label": "Read mail", "config": config}}}


def _declare(actor: Any, draft: dict[str, Any]) -> Any:
    return Workflow.objects.install_definition(key="reading", name="Reading", draft=draft, actor=actor)


def _set(workflow: Any, actor: Any, **config: Any) -> None:
    """What the operator does in the editor: change the step's configuration, save, publish."""
    draft = copy.deepcopy(Workflow.system_queryset().get(pk=workflow.pk).draft)
    draft["nodes"]["read"]["config"] = config
    publish_draft(workflow, draft=draft, actor=actor)


def _stored(workflow: Any) -> Any:
    return Workflow.system_queryset().select_related("published").get(pk=workflow.pk)


def _config(workflow: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The reading step's configuration in the draft and in the published document."""
    stored = _stored(workflow)
    return stored.draft["nodes"]["read"].get("config", {}), stored.published.document["nodes"]["read"]["config"]


@pytest.fixture
def actor(execution: tuple[Any, list[Any]], register_step: Any) -> Any:
    register_step(Reader)
    return execution[0]


def test_a_value_the_operator_set_survives_a_changed_declaration(actor: Any) -> None:
    workflow = _declare(actor, _declaration(threshold=3))
    _set(workflow, actor, threshold=3, model="local-a")

    changed = _declaration(threshold=3)
    changed["nodes"]["read"]["next"] = {"done": "file"}
    changed["nodes"]["file"] = {"step": "echo"}
    _declare(actor, changed)

    assert _config(workflow) == ({"threshold": 3, "model": "local-a"}, {"threshold": 3, "model": "local-a"})
    stored = _stored(workflow)
    assert set(stored.draft["nodes"]) == {"read", "file"}
    assert (stored.declared_draft, stored.declaration_notice) == (changed, "")


def test_the_declaration_wins_only_a_key_it_changes_and_says_so(actor: Any, caplog: pytest.LogCaptureFixture) -> None:
    workflow = _declare(actor, _declaration(threshold=3, tone="plain"))
    _set(workflow, actor, threshold=7, tone="warm", model="local-a")

    # The declaration changes the threshold and leaves the tone as it declared it before.
    with caplog.at_level(logging.WARNING, logger="angee.workflows.managers"):
        _declare(actor, _declaration(threshold=5, tone="plain"))
    assert _config(workflow)[0] == {"threshold": 5, "tone": "warm", "model": "local-a"}
    notice = (
        "A re-applied declaration replaced configuration set here. "
        "Read mail: threshold (the declaration now sets it)."
    )
    assert _stored(workflow).declaration_notice == notice
    assert [record.getMessage() for record in caplog.records] == [f"Workflow reading: {notice}"]

    # A later declaration that replaces nothing leaves the notice for the operator; saving a draft meets it.
    relabelled = _declaration(threshold=5, tone="plain")
    relabelled["nodes"]["read"]["label"] = "Read the mail"
    _declare(actor, relabelled)
    assert _config(workflow)[0] == {"threshold": 5, "tone": "warm", "model": "local-a"}
    assert _stored(workflow).declaration_notice == notice
    _set(workflow, actor, threshold=5, tone="warm", model="local-a")
    assert _stored(workflow).declaration_notice == ""


def test_a_key_the_declaration_drops_goes_and_one_the_operator_removed_stays_removed(actor: Any) -> None:
    workflow = _declare(actor, _declaration(threshold=4, tone="plain"))
    _set(workflow, actor, threshold=4)

    # The declaration stops setting the threshold; the operator had taken the tone away.
    _declare(actor, _declaration(tone="plain"))
    assert _config(workflow)[0] == {}
    assert _stored(workflow).declaration_notice == ""


@pytest.mark.parametrize(("node", "reason"), [
    ({"other": {"step": "reader", "label": "Read mail"}}, ReplacedConfig.GONE),
    ({"read": {"step": "echo", "label": "Read mail"}}, ReplacedConfig.OTHER_STEP),
])
def test_a_step_that_is_gone_or_is_now_another_reports_what_the_operator_set(
    actor: Any, node: dict[str, Any], reason: str,
) -> None:
    workflow = _declare(actor, _declaration(threshold=3))
    _set(workflow, actor, threshold=3, model="local-a")

    _declare(actor, {"nodes": node})
    stored = _stored(workflow)
    assert set(stored.draft["nodes"]) == set(node)
    assert all("config" not in declared or declared["config"] == {} for declared in stored.draft["nodes"].values())
    assert stored.declaration_notice == (
        f"A re-applied declaration replaced configuration set here. Read mail: model ({reason})."
    )


def test_a_workflow_with_no_remembered_declaration_keeps_the_keys_the_declaration_does_not_set(actor: Any) -> None:
    workflow = _declare(actor, _declaration(threshold=3))
    _set(workflow, actor, threshold=7, model="local-a")
    # A row installed before the declaration was remembered.
    Workflow.system_queryset().filter(pk=workflow.pk).update(declared_draft={})

    _declare(actor, _declaration(threshold=5))
    assert _config(workflow)[0] == {"threshold": 5, "model": "local-a"}
    stored = _stored(workflow)
    assert (stored.declared_draft, stored.declaration_notice) == (_declaration(threshold=5), "")

    # From here on the declaration is remembered: it may drop a key again.
    _declare(actor, _declaration())
    assert _config(workflow)[0] == {"model": "local-a"}


def test_a_kept_value_the_step_no_longer_accepts_gives_way_to_the_declaration(actor: Any, register_step: Any) -> None:
    workflow = _declare(actor, _declaration(threshold=3))
    _set(workflow, actor, threshold=3, model="local-a")

    register_step(StrictReader)
    _declare(actor, _declaration(threshold=4))
    assert _config(workflow) == ({"threshold": 4}, {"threshold": 4})
    assert _stored(workflow).declaration_notice == (
        "A re-applied declaration replaced configuration set here. Read mail: model (the step no longer accepts it)."
    )


def test_configuration_is_kept_on_a_mapping_steps_body_and_nothing_else_is() -> None:
    def document(body: dict[str, Any], **node: Any) -> dict[str, Any]:
        return {"nodes": {"items": {"step": "map", "body": {"step": "reader", "config": body}, **node}}}

    base = document({"threshold": 3})
    stored = document({"threshold": 3, "model": "local-a"}, label="Renamed here", next={"failed": "added"})
    stored["nodes"]["added"] = {"step": "echo"}
    kept = keep_operator_config(document({"threshold": 3}, label="Items"), stored=stored, base=base)

    # The graph, the labels and the operator's own node are the declaration's; the body's model is the operator's.
    assert kept.document == document({"threshold": 3, "model": "local-a"}, label="Items")
    assert (kept.kept, kept.replaced, kept.notice) == ((("items.body", "model"),), (), "")
