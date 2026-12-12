"""Knowledge page workflow steps, contribution review, and the shipped graphs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from django.apps import apps
from django.core.exceptions import PermissionDenied
from rebac import actor_context, system_context
from rebac.roles import revoke as revoke_role

from angee.base.models.identity import public_id_of
from angee.base.testing.permissions import grant_test_relation as _grant
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.testing import create_user
from angee.workflows.definition import Definition
from angee.workflows.testing.drivers import (
    decide,
    load_workflow,
    register_steps,
    replay_decision_wakes,
    run_until,
    start_run,
    step_notes,
)
from angee.workflows_knowledge.steps import (
    CheckKnowledgeContribution,
    ContributeKnowledgePages,
    FileKnowledgePages,
    ReadKnowledgePage,
)

Decision = apps.get_model("decisions", "Decision")
Agent = apps.get_model("agents", "Agent")
Group = apps.get_model("spaces", "Group")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Membership = apps.get_model("spaces", "Membership")
Page = apps.get_model("knowledge", "Page")
Person = apps.get_model("parties", "Person")
Resource = apps.get_model("resources", "Resource")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepRun = apps.get_model("workflows", "StepRun")
Vault = apps.get_model("knowledge", "Vault")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def page_tree(execution: Any) -> tuple[Any, Any, Any, Any]:
    actor, _deliveries = execution
    with actor_context(actor):
        vault = Vault.objects.create_for(actor, name="Workflow step vault")
        folder = Page.objects.create_in(vault, title="Example folder", kind=Page.PageKind.FOLDER)
        page = Page.objects.create_in(vault, parent=folder, title="Brief", body="A bounded brief.")
        page = MarkdownPage.objects.get(pk=page.pk)
    return actor, vault, folder, page


@pytest.fixture
def installed_workflows(execution: Any) -> tuple[Any, dict[str, Any]]:
    """Load the adapter's install tier with the agents alias its row references."""

    actor, _deliveries = execution
    Resource.objects.load_addons(
        (apps.get_app_config("agents"), apps.get_app_config("workflows_knowledge")),
        tiers=[Resource.Tier.INSTALL],
    )
    return actor, {
        workflow.key: workflow
        for workflow in Workflow.system_queryset().filter(
            key__in=("knowledge_research", "knowledge_contribution")
        )
    }


def execute(
    step: type[Any],
    actor: Any,
    *,
    input: Any = None,
    config: dict[str, Any] | None = None,
    subject: Any = None,
    workflow_owner: Any = None,
) -> Any:
    node: dict[str, Any] = {"step": step.key}
    if config is not None:
        node["config"] = config
    workflow = load_workflow(
        {"nodes": {"entry": node}, "results": [{"from": "entry"}]},
        key=f"test-{step.key}",
        actor=workflow_owner or actor,
        subject_model=step.subject or "",
    )
    if workflow_owner is not None:
        workflow.with_actor(workflow_owner).grant_record_access("commenter", actor)
    run = WorkflowRun.objects.start(workflow, actor=actor, input=input, subject=subject)
    run_until(run)
    return WorkflowRun.system_queryset().get(pk=run.pk)


def assert_succeeded(run: Any) -> None:
    assert run.status == "succeeded", list(
        StepAttempt.system_queryset().filter(step_run__run=run).values_list("step_run__node_key", "error")
    )


def contribution_graph() -> dict[str, Any]:
    return {
        "nodes": {
            "check": {
                "step": CheckKnowledgeContribution.key,
                "next": {"done": "contribute"},
            },
            "contribute": {
                "step": ContributeKnowledgePages.key,
                "input": {"destination": {"from": "input", "path": ["destination"]}},
            }
        },
        "results": [
            {"from": "contribute", "when": ["accepted"]},
            {"from": "contribute", "when": ["declined"], "reads_as": "neutral"},
        ],
    }


def contribution_workflow(admin: Any, starter: Any, *, key: str = "test-knowledge-contribution") -> Any:
    workflow = load_workflow(
        contribution_graph(),
        key=key,
        actor=admin,
        subject_model="knowledge.Page",
    )
    workflow.with_actor(admin).grant_record_access("commenter", starter)
    return workflow


@pytest.fixture
def contribution_world(execution: Any) -> SimpleNamespace:
    admin, deliveries = execution
    contributor, destination_owner, editor, viewer = (
        create_user(name, audience="member")
        for name in (
            "contribution-contributor",
            "contribution-destination-owner",
            "contribution-editor",
            "contribution-viewer",
        )
    )
    with actor_context(contributor):
        source_vault = Vault.objects.create_for(contributor, name="Contributor's vault")
        source_folder = Page.objects.create_in(
            source_vault,
            title="Drafts",
            kind=Page.PageKind.FOLDER,
        )
        source = Page.objects.create_in(
            source_vault,
            parent=source_folder,
            title="Contributed page",
            icon="article",
            body="Grounded source text.",
        )
        source = MarkdownPage.objects.get(pk=source.pk)
    with actor_context(destination_owner):
        destination_vault = Vault.objects.create_for(destination_owner, name="Shared handbook")
        destination = Page.objects.create_in(
            destination_vault,
            title="Accepted pages",
            kind=Page.PageKind.FOLDER,
        )
    _grant(destination_vault, "commenter", contributor)
    _grant(destination_vault, "editor", editor)
    _grant(destination_vault, "viewer", viewer)
    workflow = contribution_workflow(admin, contributor)
    return SimpleNamespace(
        admin=admin,
        deliveries=deliveries,
        contributor=contributor,
        destination_owner=destination_owner,
        editor=editor,
        viewer=viewer,
        source_vault=source_vault,
        source_folder=source_folder,
        source=source,
        destination_vault=destination_vault,
        destination=destination,
        workflow=workflow,
    )


def start_contribution(world: SimpleNamespace) -> tuple[Any, Any, Any]:
    run = WorkflowRun.objects.start(
        world.workflow,
        actor=world.contributor,
        subject=world.source,
        input={"destination": public_id_of(world.destination)},
    )
    run_until(run)
    step = StepRun.system_queryset().get(run=run, node_key="contribute")
    decision = Decision.system_queryset().get(pk=step.decision_id)
    return run, step, decision


def test_read_page_returns_markdown_and_records_its_folder(page_tree: tuple[Any, Any, Any, Any]) -> None:
    actor, _vault, folder, page = page_tree
    run = execute(ReadKnowledgePage, actor, subject=page)

    assert_succeeded(run)
    assert run.output == {
        "title": "Brief",
        "body": "A bounded brief.",
        "vault": public_id_of(_vault),
        "folder": public_id_of(folder),
        "folder_title": "Example folder",
    }
    records = set(
        StepRecord.system_queryset()
        .filter(step_run__run=run)
        .values_list("object_id", "operation", "label")
    )
    assert records == {
        (folder.pk, "read", "Containing folder: Example folder"),
        (_vault.pk, "read", "Containing vault: Workflow step vault"),
    }


def test_read_page_carries_a_top_level_brief_without_a_folder(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, _folder, _page = page_tree
    with actor_context(actor):
        top_level = Page.objects.create_in(vault, title="Top-level brief", body="A brief at the vault root.")

    run = execute(ReadKnowledgePage, actor, subject=top_level)

    assert_succeeded(run)
    assert run.output == {
        "title": "Top-level brief",
        "body": "A brief at the vault root.",
        "vault": public_id_of(vault),
        "folder": None,
        "folder_title": None,
    }


def test_read_page_refuses_a_body_over_its_configured_retention_bound(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, _vault, _folder, page = page_tree
    run = execute(ReadKnowledgePage, actor, subject=page, config={"max_body_length": 5})

    assert run.status == "failed"
    assert run.failure_reason == "The page body exceeds the workflow read limit of 5 characters."


def test_read_page_refuses_a_missing_run_subject_readably(execution: Any) -> None:
    actor, _deliveries = execution

    class SubjectlessReadKnowledgePage(ReadKnowledgePage):
        key = "test_knowledge_read_page_without_subject"
        subject = None

    with register_steps(SubjectlessReadKnowledgePage):
        run = execute(SubjectlessReadKnowledgePage, actor)

    assert run.status == "failed"
    assert run.failure_reason == "Choose a page, or start the workflow on a knowledge page."


def test_read_page_reads_its_configured_page_without_a_run_subject(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, folder, page = page_tree

    class SubjectlessReadKnowledgePage(ReadKnowledgePage):
        key = "test_knowledge_read_configured_page"
        subject = None

    with register_steps(SubjectlessReadKnowledgePage):
        run = execute(SubjectlessReadKnowledgePage, actor, config={"page": public_id_of(page)})

    assert_succeeded(run)
    assert run.output["title"] == "Brief"
    assert run.output["vault"] == public_id_of(vault)
    assert run.output["folder"] == public_id_of(folder)


def test_a_configured_page_needs_no_workflow_subject_but_an_unconfigured_read_does() -> None:
    configured = {"nodes": {"read": {"step": "knowledge_read_page", "config": {"page": "pg_invented"}}}}
    unconfigured = {"nodes": {"read": {"step": "knowledge_read_page"}}}

    assert Definition.check(configured, subject_model="")[1] == []
    assert any(issue.code == "subject" for issue in Definition.check(unconfigured, subject_model="")[1])


def test_read_page_refuses_a_configured_page_the_actor_cannot_read(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    owner, _vault, _folder, page = page_tree
    stranger = create_user("read-page-stranger@example.com")

    class SubjectlessReadKnowledgePage(ReadKnowledgePage):
        key = "test_knowledge_read_unreadable_page"
        subject = None

    with register_steps(SubjectlessReadKnowledgePage):
        run = execute(
            SubjectlessReadKnowledgePage, stranger, config={"page": public_id_of(page)}, workflow_owner=owner,
        )

    assert run.status == "failed"


def test_read_page_refuses_a_configured_page_its_publisher_can_no_longer_read(execution: Any) -> None:
    """The run's actor can read the page, but the publisher who chose it lost access: refuse the read."""
    publisher, _deliveries = execution
    reader = create_user("read-page-reader@example.com")
    with actor_context(reader):
        vault = Vault.objects.create_for(reader, name="Reader-only vault")
        page = Page.objects.create_in(vault, title="Private brief", body="Only the reader sees this.")

    class SubjectlessReadKnowledgePage(ReadKnowledgePage):
        key = "test_knowledge_read_unpublishable_page"
        subject = None

    with register_steps(SubjectlessReadKnowledgePage):
        workflow = load_workflow(
            {"nodes": {"entry": {"step": SubjectlessReadKnowledgePage.key, "config": {"page": public_id_of(page)}}},
             "results": [{"from": "entry"}]},
            key="test-read-unpublishable-page", actor=publisher, subject_model="",
        )
        workflow.with_actor(publisher).grant_record_access("commenter", reader)
        with system_context(reason="tests.knowledge.publisher_loses_admin"):
            revoke_role(actor=publisher, role="angee/role:admin")
        run = run_until(WorkflowRun.objects.start(workflow, actor=reader, input={}))
        run = WorkflowRun.system_queryset().get(pk=run.pk)

    assert run.status == "failed"
    assert "cannot run as the workflow principal" in (run.failure_reason or "")


def test_shipped_workflows_start_on_the_console_base_page_subject(
    page_tree: tuple[Any, Any, Any, Any],
    installed_workflows: tuple[Any, dict[str, Any]],
) -> None:
    actor, _vault, folder, markdown = page_tree
    install_actor, workflows = installed_workflows
    assert install_actor.pk == actor.pk
    with actor_context(actor):
        subject = Page.objects.get(pk=markdown.pk)
    assert type(subject) is Page
    assert set(workflows) == {"knowledge_research", "knowledge_contribution"}
    assert Agent.system_queryset().get(name="Knowledge writer").owner_id is None
    assert {workflow.owner_id for workflow in workflows.values()} == {None}

    ready_nodes = {}
    for key, workflow in workflows.items():
        run = start_run(
            workflow,
            actor=actor,
            subject=subject,
            input={"destination": public_id_of(folder)},
        )
        ready_nodes[key] = list(
            StepRun.system_queryset().filter(run=run).values_list("node_key", flat=True)
        )
        assert run.status == "running"
        assert run.subject_content_type.model_class() is Page
        assert workflow.subject_model == "knowledge.Page"

    assert ready_nodes == {
        "knowledge_research": ["check"],
        "knowledge_contribution": ["check"],
    }


def test_human_starter_requires_the_agent_comment_permission(
    installed_workflows: tuple[Any, dict[str, Any]],
) -> None:
    administrator, workflows = installed_workflows
    starter = create_user("installed-knowledge-workflow-starter", audience="member")
    with actor_context(starter):
        source_vault = Vault.objects.create_for(starter, name="Starter source")
        subject = Page.objects.create_in(source_vault, title="Question", body="What should we know?")
        destination_vault = Vault.objects.create_for(starter, name="Starter destination")
        destination = Page.objects.create_in(
            destination_vault,
            title="Answers",
            kind=Page.PageKind.FOLDER,
        )
    workflow = workflows["knowledge_research"]
    workflow.with_actor(administrator).grant_record_access("commenter", starter)

    run = WorkflowRun.objects.start(
        workflow,
        actor=starter,
        subject=subject,
        input={"destination": public_id_of(destination)},
    )
    run_until(run)

    run.refresh_from_db()
    assert run.status == "failed"
    with actor_context(administrator):
        writer = apps.get_model("resources", "Resource").objects.resolve("workflows_knowledge.knowledge_writer")
    writer.with_actor(administrator).grant_record_access("commenter", starter)
    run = WorkflowRun.objects.start(
        workflow, actor=starter, subject=subject, input={"destination": public_id_of(destination)},
    )
    run_until(run)
    assert_succeeded(run)
    run.refresh_from_db()
    assert (run.outcome, run.outcome_reads_as, run.output) == (
        "no_plan",
        "neutral",
        {"message": "No plan was produced."},
    )
    plan = StepRun.system_queryset().get(run=run, node_key="plan")
    assert plan.outcome == "no_answer"
    assert step_notes(plan) == [{
        "tone": "warning",
        "message": "Agent is not running — provision it first. The fallback was used.",
    }]
    assert not Page.system_queryset().filter(vault=source_vault, title__startswith="Question:").exists()


def test_shipped_workflows_publish_only_the_filtered_destination_picker_input(
    installed_workflows: tuple[Any, dict[str, Any]],
) -> None:
    _actor, workflows = installed_workflows
    relation = {
        "resource": "knowledge.Page",
        "filters": [{"operator": "eq", "field": "is_trashed", "value": False}],
    }
    relation["filters"].append({"operator": "eq", "field": "kind", "value": "folder"})

    for workflow in workflows.values():
        assert workflow.published is not None
        definition = workflow.published.definition
        schema = definition.input_schema
        assert definition.entry == "check"
        assert schema["required"] == ["destination"]
        assert set(schema["properties"]) == {"destination"}
        destination = schema["properties"]["destination"]
        assert (destination["type"], destination["minLength"]) == ("string", 1)
        assert destination["relation"] == relation


def test_shipped_workflows_refuse_a_folder_subject_readably(
    page_tree: tuple[Any, Any, Any, Any],
    installed_workflows: tuple[Any, dict[str, Any]],
) -> None:
    actor, _vault, folder, _markdown = page_tree
    _install_actor, workflows = installed_workflows
    with actor_context(actor):
        destination_vault = Vault.objects.create_for(actor, name="Folder refusal destination")
        destination = Page.objects.create_in(
            destination_vault,
            title="Destination",
            kind=Page.PageKind.FOLDER,
        )

    refusals = {}
    for key, workflow in workflows.items():
        run = start_run(
            workflow,
            actor=actor,
            subject=folder,
            input={"destination": public_id_of(destination)},
        )
        run_until(run)
        refusals[key] = (run.status, run.failure_reason)

    assert refusals == {
        "knowledge_research": ("failed", "This page is not a Markdown page."),
        "knowledge_contribution": ("failed", "This page is not a Markdown page."),
    }


def test_file_pages_creates_ordered_markdown_from_projected_text(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "vault": public_id_of(vault),
            "folder": public_id_of(folder),
            "prefix": "Example folder",
            "items": [{"title": " Context "}, {"title": "Checks"}],
            "texts": [
                {
                    "index": 0,
                    "outcome": "done",
                    "output": {"output": {"markdown": "Context text."}},
                },
                {
                    "index": 1,
                    "outcome": "done",
                    "output": {"output": {"markdown": "Checks text."}},
                },
            ],
        },
        config={"title": "{prefix}: {number}. {title}"},
    )

    assert_succeeded(run)
    assert run.output["folder"] == public_id_of(folder)
    with actor_context(actor):
        pages = {public_id_of(page): page for page in MarkdownPage.objects.filter(sqid__in=run.output["pages"])}
    ordered = [pages[identity] for identity in run.output["pages"]]
    assert [(page.title, page.body, page.parent_id) for page in ordered] == [
        ("Example folder: 1. Context", "Context text.", folder.pk),
        ("Example folder: 2. Checks", "Checks text.", folder.pk),
    ]
    assert list(
        StepRecord.system_queryset().filter(step_run__run=run).values_list("operation", flat=True)
    ) == ["created", "created"]


def test_file_pages_creates_top_level_markdown_beside_a_top_level_brief(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, _folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "vault": public_id_of(vault),
            "folder": None,
            "prefix": "Top-level brief",
            "items": [{"title": "Answer"}],
            "texts": [{"index": 0, "outcome": "done", "output": {"output": {"markdown": "Answer body."}}}],
        },
        config={"title": "{prefix}: {title}"},
    )

    assert_succeeded(run)
    created = Page.system_queryset().from_public_id(run.output["pages"][0])
    assert created is not None
    assert (created.title, created.parent_id, run.output["folder"]) == (
        "Top-level brief: Answer",
        None,
        None,
    )


def test_file_pages_refuses_a_nonfolder_parent_before_creating_any_page(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, _folder, page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "vault": public_id_of(vault),
            "folder": public_id_of(page),
            "prefix": "Brief",
            "items": [{"title": "Context"}],
            "texts": [{
                "index": 0,
                "outcome": "done",
                "output": {"output": {"markdown": "Body."}},
            }],
        },
        config={"title": "{prefix}: {number}. {title}"},
    )

    assert run.status == "failed"
    assert run.failure_reason == "Knowledge pages can only be filed in a folder."
    with actor_context(actor):
        assert not MarkdownPage.objects.filter(parent=page).exists()


def test_file_pages_refuses_a_composed_title_over_the_page_limit(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "vault": public_id_of(vault),
            "folder": public_id_of(folder),
            "prefix": "x" * 512,
            "items": [{"title": "Overflow"}],
            "texts": [{
                "index": 0,
                "outcome": "done",
                "output": {"output": {"markdown": "Body."}},
            }],
        },
        config={"title": "{prefix}: {title}"},
    )

    assert run.status == "failed"
    assert "Ensure this value has at most 512 characters" in run.failure_reason
    assert not Page.system_queryset().filter(vault=vault, title__startswith="x").exists()


@pytest.mark.parametrize("standing", [False, True])
@pytest.mark.parametrize("end", ["cancel", "delete"])
def test_contribution_shares_end_with_the_run_and_do_not_follow_later_writers(contribution_world, standing, end):
    world = contribution_world
    if standing:
        world.source_vault.with_actor(world.contributor).grant_record_access("viewer", world.editor)
    run, _step, _decision = start_contribution(world)
    late = create_user("late-contribution-editor")
    world.destination_vault.with_actor(world.destination_owner).grant_record_access("editor", late)
    assert MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists()
    assert not MarkdownPage.objects.with_actor(late).filter(pk=world.source.pk).exists()
    if end == "cancel":
        WorkflowRun.objects.cancel(run, actor=world.admin)
        run.refresh_from_db()
        assert run.status == "canceled"
    else:
        run.with_actor(world.admin).delete()
    assert MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists() is standing


def test_contribution_grants_source_read_then_the_editor_accepts_and_owns_the_copy(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    assert not world.destination_vault.with_actor(world.contributor).has_access("write")
    assert not MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists()

    run, step, decision = start_contribution(world)

    assert (run.status, step.status, decision.kind) == ("waiting", "waiting", "knowledge_contribution")
    assert decision.requester_id == world.contributor.pk
    assert list(decision.records.with_actor(world.editor).values_list("object_id", flat=True)) == [
        world.destination.pk
    ]
    assert MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists()
    context = decision.context_for(world.editor)
    assert [(fact.value, fact.evidence[0].id) for fact in context.facts] == [
        (world.source.title, public_id_of(world.source))
    ]
    assert not decision.with_actor(world.contributor).has_access("write")
    assert not Decision.objects.with_actor(world.viewer).filter(pk=decision.pk).exists()
    with pytest.raises(PermissionDenied):
        decide(decision, actor=world.contributor, chosen=["accept"])

    answered = decide(decision, actor=world.editor, chosen=["accept"])
    assert answered.answered_by_id == world.editor.pk
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert_succeeded(run)
    assert (run.outcome, run.output["destination"]) == ("accepted", public_id_of(world.destination))
    assert len(run.output["copies"]) == 1
    copy = MarkdownPage.objects.with_actor(world.viewer).from_public_id(run.output["copies"][0])
    assert copy is not None
    assert (copy.title, copy.icon, copy.body, copy.kind, copy.parent_id, copy.created_by_id) == (
        world.source.title,
        world.source.icon,
        world.source.body,
        world.source.kind,
        world.destination.pk,
        world.editor.pk,
    )
    assert copy.copied_from_id == world.source.pk
    records = list(
        StepRecord.system_queryset()
        .filter(step_run=step)
        .select_related("content_type")
    )
    assert {
        (record.content_type.model_class(), record.object_id, record.operation): record.label
        for record in records
    } == {
        (Page, world.destination.pk, "read"): "Destination folder: Accepted pages",
        (Vault, world.source_vault.pk, "changed"): "Contributing vault: Contributor's vault",
        (Page, copy.pk, "created"): "Accepted copy: Contributed page",
    }
    assert StepRecord.objects.with_actor(world.contributor).filter(
        step_run=step,
        object_id=copy.pk,
        operation="created",
    ).exists()
    step.refresh_from_db()
    assert step_notes(step) == [{
        "tone": "info",
        "message": (
            "Current writers of 'Shared handbook' received viewer shares on "
            '"Contributor\'s vault".'
        ),
    }]


def test_declined_contribution_creates_no_copy_and_reads_as_neutral(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    before = Page.system_queryset().filter(vault=world.destination_vault).count()
    run, step, decision = start_contribution(world)

    decide(decision, actor=world.editor, chosen=["decline"])
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert_succeeded(run)
    assert (run.outcome, run.outcome_reads_as, run.output) == (
        "declined",
        "neutral",
        {"destination": public_id_of(world.destination), "copies": []},
    )
    assert Page.system_queryset().filter(vault=world.destination_vault).count() == before
    assert not StepRecord.system_queryset().filter(step_run=step, operation="created").exists()
    assert not MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists()


def test_withdrawn_contribution_creates_no_copy_and_reads_as_declined(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    before = Page.system_queryset().filter(vault=world.destination_vault).count()
    run, _step, decision = start_contribution(world)

    with system_context(reason="test.workflows_knowledge.withdraw"):
        decision.withdraw(actor=world.contributor, reason="No longer offered.")
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert_succeeded(run)
    assert (run.outcome, run.outcome_reads_as, run.output) == (
        "declined",
        "neutral",
        {"destination": public_id_of(world.destination), "copies": []},
    )
    assert Page.system_queryset().filter(vault=world.destination_vault).count() == before


def test_contribution_from_two_vaults_links_and_copies_both_in_input_order(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    with actor_context(world.contributor):
        second_vault = Vault.objects.create_for(world.contributor, name="Contributor's second vault")
        second_folder = Page.objects.create_in(
            second_vault,
            title="Second drafts",
            kind=Page.PageKind.FOLDER,
        )
        second = Page.objects.create_in(
            second_vault,
            parent=second_folder,
            title="Second contributed page",
            body="Second grounded text.",
        )
    graph = contribution_graph()
    graph["nodes"]["contribute"]["input"]["pages"] = {
        "from": "input",
        "path": ["pages"],
    }
    workflow = load_workflow(
        graph,
        key="test-two-vault-contribution",
        actor=world.admin,
        subject_model="knowledge.Page",
    )
    workflow.with_actor(world.admin).grant_record_access("commenter", world.contributor)
    run = WorkflowRun.objects.start(
        workflow,
        actor=world.contributor,
        subject=world.source,
        input={
            "destination": public_id_of(world.destination),
            "pages": [public_id_of(world.source), public_id_of(second)],
        },
    )
    run_until(run)
    step = StepRun.system_queryset().get(run=run, node_key="contribute")
    decision = Decision.system_queryset().get(pk=step.decision_id)

    assert MarkdownPage.objects.with_actor(world.editor).filter(
        pk__in=(world.source.pk, second.pk)
    ).count() == 2
    decide(decision, actor=world.editor, chosen=["accept"])
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert_succeeded(run)
    copies = [Page.system_queryset().from_public_id(identity) for identity in run.output["copies"]]
    assert all(copy is not None for copy in copies)
    assert [(copy.title, copy.copied_from_id) for copy in copies] == [
        (world.source.title, world.source.pk),
        (second.title, second.pk),
    ]
    assert set(
        StepRecord.system_queryset()
        .filter(step_run=step, operation="changed")
        .values_list("object_id", flat=True)
    ) == {world.source_vault.pk, second_vault.pk}


def test_acceptance_survives_when_the_run_actor_can_no_longer_read_the_copies(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    run, step, decision = start_contribution(world)
    decide(decision, actor=world.editor, chosen=["accept"])
    with actor_context(world.destination_owner):
        world.destination_vault.with_actor(world.destination_owner).revoke_record_access(
            'commenter',
            world.contributor,
        )
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert_succeeded(run)
    assert len(run.output["copies"]) == 1
    assert not StepRecord.system_queryset().filter(step_run=step, operation="created").exists()
    assert Page.system_queryset().from_public_id(run.output["copies"][0]) is not None


def test_contribution_preflight_refuses_an_actor_who_cannot_share_the_source_vault(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    source_editor = create_user("contribution-source-editor", audience="member")
    _grant(world.source_vault, "editor", source_editor)
    _grant(world.destination_vault, "commenter", source_editor)

    run = execute(
        CheckKnowledgeContribution,
        source_editor,
        input={"destination": public_id_of(world.destination)},
        subject=world.source,
        workflow_owner=world.admin,
    )

    assert run.status == "failed"
    assert run.failure_reason == (
        "Sharing \"Contributor's vault\" is required before its pages can be contributed."
    )


def test_contribution_preflight_refuses_a_readable_destination_without_contribute(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    with actor_context(world.destination_owner):
        viewer_vault = Vault.objects.create_for(world.destination_owner, name="Viewer destination")
        viewer_destination = Page.objects.create_in(
            viewer_vault,
            title="Viewer folder",
            kind=Page.PageKind.FOLDER,
        )
    _grant(viewer_vault, "viewer", world.contributor)

    run = execute(
        CheckKnowledgeContribution,
        world.contributor,
        input={"destination": public_id_of(viewer_destination)},
        subject=world.source,
        workflow_owner=world.admin,
    )

    assert run.status == "failed"
    assert run.failure_reason == "Choose a destination folder you may contribute to."


def test_changed_then_restored_contributed_page_is_refused_by_its_revision(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    run, _step, decision = start_contribution(world)
    with actor_context(world.contributor):
        current = MarkdownPage.objects.get(pk=world.source.pk)
        original = current.body
        MarkdownPage.objects.write_body(current, "Changed after asking.", expected_hash=current.body_hash)
        changed = MarkdownPage.objects.get(pk=world.source.pk)
        MarkdownPage.objects.write_body(changed, original, expected_hash=changed.body_hash)

    decide(decision, actor=world.editor, chosen=["accept"])
    assert replay_decision_wakes(world.deliveries, decision.pk) == [1]
    run_until(run)

    assert run.status == "failed"
    assert run.failure_reason == "Page 'Contributed page' changed after the request; contribute it again."
    assert not Page.system_queryset().filter(
        vault=world.destination_vault,
        title=world.source.title,
    ).exists()


def test_page_already_in_the_destination_vault_is_refused(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    with actor_context(world.destination_owner):
        local = Page.objects.create_in(
            world.destination_vault,
            parent=world.destination,
            title="Already here",
            body="Local text.",
        )
        local = MarkdownPage.objects.get(pk=local.pk)
    workflow = contribution_workflow(
        world.admin,
        world.destination_owner,
        key="test-same-vault-contribution",
    )
    run = WorkflowRun.objects.start(
        workflow,
        actor=world.destination_owner,
        subject=local,
        input={"destination": public_id_of(world.destination)},
    )
    run_until(run)

    assert run.status == "failed"
    assert run.failure_reason == "A vault cannot contribute to itself."
    assert not StepRun.system_queryset().filter(run=run, decision__isnull=False).exists()


def test_taken_destination_title_is_refused_before_a_question_is_opened(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    with actor_context(world.destination_owner):
        Page.objects.create_in(
            world.destination_vault,
            parent=world.destination,
            title=world.source.title,
            body="Existing destination text.",
        )
    run = WorkflowRun.objects.start(
        world.workflow,
        actor=world.contributor,
        subject=world.source,
        input={"destination": public_id_of(world.destination)},
    )
    run_until(run)

    assert run.status == "failed"
    assert run.failure_reason == "A page titled 'Contributed page' already exists in this vault."
    assert not StepRun.system_queryset().filter(run=run, decision__isnull=False).exists()
    assert not MarkdownPage.objects.with_actor(world.editor).filter(pk=world.source.pk).exists()


def test_destination_writers_do_not_gain_unassigned_decisions(
    contribution_world: SimpleNamespace,
) -> None:
    world = contribution_world
    question = Decision.objects.ask(
        DecisionRequest(
            kind="another_kind",
            records=(world.destination,),
            requester=world.destination_owner,
            proposal=DecisionProposal(
                alternatives=[{"key": "keep", "label": "Keep", "outcome": "kept"}]
            ),
        ),
        actor=world.destination_owner,
    )

    assert not question.with_actor(world.editor).has_access("read")
    assert not question.with_actor(world.editor).has_access("write")
    assert not Decision.objects.put_to(world.editor).filter(pk=question.pk).exists()


def test_both_shipped_workflow_definitions_have_no_issues_with_the_real_steps() -> None:
    resource = Path(__file__).parents[1] / "resources" / "install" / "040_workflows.workflow.yaml"
    rows = yaml.safe_load(resource.read_text())["rows"]
    definitions = {}
    for row in rows:
        fields = row["fields"]
        definition, issues = Definition.check(fields["draft"], subject_model=fields["subject_model"])
        assert definition is not None
        assert issues == []
        definitions[fields["key"]] = definition

    composed = definitions["knowledge_research"]
    contribution = definitions["knowledge_contribution"]
    assert composed.published_document()["outcome_reads_as"] == {
        "no_plan": "neutral",
        "declined": "neutral",
    }
    assert contribution.published_document()["outcome_reads_as"] == {"declined": "neutral"}


def test_shipped_workflows_pass_their_declaration_checks() -> None:
    """The mapped writers' ``output.markdown`` fits the filing step: no shipped workflow is refused."""

    from django.core import checks

    refused = [message.msg for message in checks.run_checks() if message.id == "workflows.E003"]
    assert refused == []


def test_a_version_published_before_markdown_answers_still_files_its_text() -> None:
    """``knowledge_file_page_text`` stays registered (internal), and the filing step takes its ``{text}``."""
    from angee.workflows.steps import resolve_step
    from angee.workflows_knowledge.steps import FilePageText

    assert resolve_step("knowledge_file_page_text").internal is True
    assert FilePageText.model_validate({"text": "# Old"}).markdown == "# Old"
    assert FilePageText.model_validate({"output": {"markdown": "# New"}, "session": "s"}).markdown == "# New"
    with pytest.raises(ValueError, match="output.markdown"):
        FilePageText.model_validate({"other": "x"})
