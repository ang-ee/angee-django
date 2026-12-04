"""Thin workflow dispatch to actor-scoped knowledge page owners."""

from typing import Annotated, Any

from django.apps import apps
from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field

from angee.base.models.identity import public_id_for, public_id_of
from angee.workflows.maps import MapItem
from angee.workflows.steps import Settlement, Step, StepMode
from angee.workflows_agents.steps import BoundJSON, ConversationOutput

PageId = Annotated[
    str,
    Field(min_length=1, json_schema_extra={"relation": {"resource": "knowledge.Page"}}),
]
"""A knowledge page's public identity, shared by page-step inputs and outputs."""


class ReadPageOutput(BaseModel):
    """A Markdown page and the folder that contains it."""

    model_config = ConfigDict(extra="forbid")
    title: str
    body: str
    folder: PageId
    folder_title: str


class ReadKnowledgePage(Step[None, ReadPageOutput, None]):
    """Read the subject Markdown page and its containing folder."""

    key = "knowledge_read_page"
    label = "Read knowledge page"
    subject = "knowledge.MarkdownPage"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        markdown_model = apps.get_model("knowledge", "MarkdownPage")
        page_model = apps.get_model("knowledge", "Page")
        page = ctx.subject
        if not isinstance(page, markdown_model):
            raise ValidationError("The workflow subject must be a Markdown page.")
        if page.parent_id is None:
            raise ValidationError("Put the page in a folder first.")
        folder = ctx.load(page_model, public_id_for(page_model, page.parent_id))
        if folder.kind != page_model.PageKind.FOLDER:
            raise ValidationError("Put the page in a folder first.")
        ctx.record(folder, "Folder")
        return ctx.done(ReadPageOutput(
            title=page.title,
            body=page.body,
            folder=public_id_of(folder),
            folder_title=folder.title,
        ))


class FilePagesInput(BaseModel):
    """A folder, ordered section declarations and their mapped agent answers."""

    model_config = ConfigDict(extra="forbid")
    folder: PageId
    prefix: str
    sections: BoundJSON
    answers: list[MapItem[ConversationOutput]]


class FilePagesConfig(BaseModel):
    """Text appended to each created page title."""

    model_config = ConfigDict(extra="forbid")
    suffix: str = ""


class FilePagesOutput(BaseModel):
    """The containing folder and newly created pages in input order."""

    model_config = ConfigDict(extra="forbid")
    folder: PageId
    pages: list[PageId]


class FileKnowledgePages(Step[FilePagesInput, FilePagesOutput, FilePagesConfig]):
    """Validate a complete mapped result, then file one Markdown page per item."""

    key = "knowledge_file_pages"
    label = "File knowledge pages"
    mode = StepMode.DATABASE

    @staticmethod
    def _sections(value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValidationError("Sections must be a list of objects with non-blank titles.")
        titles: list[str] = []
        for index, section in enumerate(value, start=1):
            title = section.get("title") if isinstance(section, dict) else None
            if not isinstance(title, str) or not title.strip():
                raise ValidationError(f"Section {index} must have a non-blank title.")
            titles.append(title)
        return titles

    @classmethod
    def _completed_answers(
        cls, sections: Any, answers: list[MapItem[ConversationOutput]],
    ) -> list[tuple[str, str]]:
        titles = cls._sections(sections)
        if len(answers) != len(titles):
            if len(answers) < len(titles):
                raise ValidationError(
                    f"Section {titles[len(answers)]!r} has no answer; section and answer counts must match."
                )
            raise ValidationError(
                f"Answer {len(titles) + 1} has no section; section and answer counts must match."
            )
        completed: list[tuple[str, str]] = []
        for index, (title, answer) in enumerate(zip(titles, answers, strict=True)):
            if answer.index != index:
                raise ValidationError(
                    f"Section {title!r} has answer index {answer.index}; expected {index}."
                )
            if answer.outcome != "done":
                raise ValidationError(f"Section {title!r} did not finish with the done outcome.")
            if not isinstance(answer.output, ConversationOutput) or not answer.output.text.strip():
                raise ValidationError(f"Section {title!r} has no non-blank answer text.")
            completed.append((title, answer.output.text))
        return completed

    def run(self, ctx: Any) -> Settlement:
        completed = self._completed_answers(ctx.input.sections, ctx.input.answers)
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        folder = ctx.load(page_model, ctx.input.folder, permission="write")
        if folder.kind != page_model.PageKind.FOLDER:
            raise ValidationError("Knowledge pages can only be filed in a folder.")
        vault = ctx.load(
            vault_model, public_id_for(vault_model, folder.vault_id), permission="write",
        )
        created = []
        for number, (title, body) in enumerate(completed, start=1):
            page = page_model.objects.create_in(
                vault,
                parent=folder,
                title=f"{ctx.input.prefix}: {number}. {title}{ctx.config.suffix}",
                body=body,
            )
            ctx.record(page, "Page", operation="created")
            created.append(public_id_of(page))
        return ctx.done(FilePagesOutput(folder=public_id_of(folder), pages=created))


class RenamePagesInput(BaseModel):
    """Pages considered for one configured suffix replacement."""

    model_config = ConfigDict(extra="forbid")
    pages: list[PageId]


class RenamePagesConfig(BaseModel):
    """The exact old title suffix and its replacement."""

    model_config = ConfigDict(extra="forbid")
    old_suffix: str = Field(min_length=1)
    new_suffix: str = ""


class RenamePagesOutput(BaseModel):
    """Renamed and untouched page identities, each in input order."""

    model_config = ConfigDict(extra="forbid")
    pages: list[PageId]
    unchanged: list[PageId]


class RenameKnowledgePages(Step[RenamePagesInput, RenamePagesOutput, RenamePagesConfig]):
    """Replace one title suffix through the page owner's title-only write verb."""

    key = "knowledge_rename_pages"
    label = "Rename knowledge pages"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        renamed: list[str] = []
        unchanged: list[str] = []
        for identity in ctx.input.pages:
            page = ctx.load(page_model, identity, permission="write")
            if not page.title.endswith(ctx.config.old_suffix):
                unchanged.append(public_id_of(page))
                continue
            title = f"{page.title[:-len(ctx.config.old_suffix)]}{ctx.config.new_suffix}"
            page = page_model.objects.rename(page, title, expected_revision=page.revision)
            ctx.record(page, "Page", operation="changed")
            renamed.append(public_id_of(page))
        return ctx.done(RenamePagesOutput(pages=renamed, unchanged=unchanged))
