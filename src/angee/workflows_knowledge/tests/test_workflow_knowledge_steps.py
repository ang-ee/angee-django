"""Knowledge page workflow steps and the shipped graph."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from django.apps import apps
from rebac import actor_context

from angee.base.models.identity import public_id_of
from angee.workflows.definition import Definition
from angee.workflows.testing.drivers import load_workflow, register_steps, run_until
from angee.workflows_agents.steps import Infer
from angee.workflows_knowledge.steps import (
    FileKnowledgePages,
    ReadKnowledgePage,
    RenameKnowledgePages,
)

MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
Page = apps.get_model("knowledge", "Page")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
Vault = apps.get_model("knowledge", "Vault")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def page_tree(execution: Any) -> tuple[Any, Any, Any, Any]:
    actor, _deliveries = execution
    with actor_context(actor):
        vault = Vault.objects.create_for(actor, name="Workflow step vault")
        folder = Page.objects.create_in(vault, title="Example folder", kind=Page.PageKind.FOLDER)
        page = Page.objects.create_in(vault, parent=folder, title="Abstract", body="A bounded abstract.")
        page = MarkdownPage.objects.get(pk=page.pk)
    return actor, vault, folder, page


def execute(
    step: type[Any],
    actor: Any,
    *,
    input: Any = None,
    config: dict[str, Any] | None = None,
    subject: Any = None,
) -> Any:
    node: dict[str, Any] = {"step": step.key}
    if config is not None:
        node["config"] = config
    workflow = load_workflow(
        {"nodes": {"entry": node}, "results": [{"from": "entry"}]},
        key=f"test-{step.key}",
        actor=actor,
        subject_model=step.subject or "",
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input=input, subject=subject)
    run_until(run)
    return WorkflowRun.system_queryset().get(pk=run.pk)


def assert_succeeded(run: Any) -> None:
    assert run.status == "succeeded", list(
        StepAttempt.system_queryset().filter(step_run__run=run).values_list("error", flat=True)
    )


def test_read_page_returns_markdown_and_records_its_folder(page_tree: tuple[Any, Any, Any, Any]) -> None:
    actor, _vault, folder, page = page_tree
    run = execute(ReadKnowledgePage, actor, subject=page)

    assert_succeeded(run)
    assert run.output == {
        "title": "Abstract",
        "body": "A bounded abstract.",
        "folder": public_id_of(folder),
        "folder_title": "Example folder",
    }
    record = StepRecord.system_queryset().get(step_run__run=run)
    assert (record.object_id, record.operation, record.label) == (folder.pk, "read", "Folder")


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
    assert run.failure_reason == "The workflow subject must be a Markdown page."


def test_file_pages_creates_ordered_markdown_from_complete_answers(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, _vault, folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "folder": public_id_of(folder),
            "prefix": "Example folder",
            "items": [{"title": " Context "}, {"title": "Checks"}],
            "answers": [
                {
                    "index": 0,
                    "outcome": "done",
                    "output": {"session": "ses_context", "turn": "trn_context", "text": "Context text."},
                },
                {
                    "index": 1,
                    "outcome": "done",
                    "output": {"session": "ses_checks", "turn": "trn_checks", "text": "Checks text."},
                },
            ],
        },
        config={"title": "{prefix}: {number}. {title} - DRAFT"},
    )

    assert_succeeded(run)
    assert run.output["folder"] == public_id_of(folder)
    with actor_context(actor):
        pages = {public_id_of(page): page for page in MarkdownPage.objects.filter(sqid__in=run.output["pages"])}
    ordered = [pages[identity] for identity in run.output["pages"]]
    assert [(page.title, page.body, page.parent_id) for page in ordered] == [
        ("Example folder: 1. Context - DRAFT", "Context text.", folder.pk),
        ("Example folder: 2. Checks - DRAFT", "Checks text.", folder.pk),
    ]
    assert list(
        StepRecord.system_queryset().filter(step_run__run=run).values_list("operation", flat=True)
    ) == ["created", "created"]


def test_file_pages_refuses_a_nonfolder_parent_before_creating_any_page(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, _vault, _folder, page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "folder": public_id_of(page),
            "prefix": "Abstract",
            "items": [{"title": "Context"}],
            "answers": [{
                "index": 0,
                "outcome": "done",
                "output": {"session": "ses", "turn": "trn", "text": "Body."},
            }],
        },
        config={"title": "{prefix}: {number}. {title} - DRAFT"},
    )

    assert run.status == "failed"
    assert run.failure_reason == "Knowledge pages can only be filed in a folder."
    with actor_context(actor):
        assert not MarkdownPage.objects.filter(parent=page).exists()


def test_file_pages_reports_a_failed_item_error_before_creating_any_page(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, _vault, folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "folder": public_id_of(folder),
            "prefix": "Abstract",
            "items": [{"title": " Context "}],
            "answers": [{"index": 0, "outcome": "error", "error": "Writer unavailable."}],
        },
        config={"title": "{prefix}: {number}. {title} - DRAFT"},
    )

    assert run.status == "failed"
    assert run.failure_reason == "Item 'Context' did not finish: Writer unavailable."
    with actor_context(actor):
        assert MarkdownPage.objects.filter(parent=folder).count() == 1


def test_file_pages_refuses_a_composed_title_over_the_page_limit(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, _vault, folder, _page = page_tree
    run = execute(
        FileKnowledgePages,
        actor,
        input={
            "folder": public_id_of(folder),
            "prefix": "x" * 512,
            "items": [{"title": "Overflow"}],
            "answers": [{
                "index": 0,
                "outcome": "done",
                "output": {"session": "ses", "turn": "trn", "text": "Body."},
            }],
        },
        config={"title": "{prefix}: {title}"},
    )

    assert run.status == "failed"
    assert run.failure_reason == "Item 1 produced a page title longer than 512 characters."


def test_rename_pages_changes_only_matching_titles_and_keeps_bodies(
    page_tree: tuple[Any, Any, Any, Any],
) -> None:
    actor, vault, folder, _page = page_tree
    with actor_context(actor):
        draft = Page.objects.create_in(
            vault, parent=folder, title="Example folder: 1. Context - DRAFT", body="Edited body.",
        )
        manual = Page.objects.create_in(
            vault, parent=folder, title="A person renamed this", body="Manual body.",
        )
    run = execute(
        RenameKnowledgePages,
        actor,
        input={"pages": [public_id_of(draft), public_id_of(manual)]},
        config={"old_suffix": " - DRAFT", "new_suffix": " - PUBLISHED"},
    )

    assert_succeeded(run)
    assert run.output == {"pages": [public_id_of(draft)], "unchanged": [public_id_of(manual)]}
    with actor_context(actor):
        saved_draft = MarkdownPage.objects.get(pk=draft.pk)
        saved_manual = MarkdownPage.objects.get(pk=manual.pk)
    assert (saved_draft.title, saved_draft.body) == (
        "Example folder: 1. Context - PUBLISHED",
        "Edited body.",
    )
    assert (saved_manual.title, saved_manual.body) == ("A person renamed this", "Manual body.")
    record = StepRecord.system_queryset().get(step_run__run=run)
    assert (record.object_id, record.operation) == (draft.pk, "changed")


def test_shipped_workflow_definition_has_no_issues_with_the_real_steps() -> None:
    resource = Path(__file__).parents[1] / "resources" / "demo" / "040_workflows.workflow.yaml"
    declaration = yaml.safe_load(resource.read_text())
    fields = declaration["rows"][0]["fields"]
    definition, issues = Definition.check(fields["draft"], subject_model=fields["subject_model"])

    assert definition is not None
    assert issues == []
    assert definition.step("plan") is Infer
    assert definition.step("read") is ReadKnowledgePage
    assert definition.step("draft") is FileKnowledgePages
    assert definition.step("publish") is RenameKnowledgePages
