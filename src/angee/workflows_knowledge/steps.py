"""Thin workflow dispatch to actor-scoped knowledge page owners."""

from typing import Annotated, Any, cast

from django.apps import apps
from django.core.exceptions import ValidationError
from pydantic import MISSING, BaseModel, ConfigDict, Field, JsonValue

from angee.base.models.identity import public_id_for, public_id_of
from angee.workflows.maps import MapItem
from angee.workflows.steps import Settlement, Step, StepMode
from angee.workflows_agents.steps import ConversationOutput, render_template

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


class ReadPageConfig(BaseModel):
    """Bound how much retained page text a run may copy."""

    model_config = ConfigDict(extra="forbid")
    max_body_length: int = Field(default=20_000, ge=1)


class ReadKnowledgePage(Step[None, ReadPageOutput, ReadPageConfig]):
    """Read the subject Markdown page and its containing folder."""

    key = "knowledge_read_page"
    label = "Read knowledge page"
    subject = "knowledge.MarkdownPage"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        page = ctx.subject
        if page is None:
            raise ValidationError("The workflow subject must be a Markdown page.")
        if page.parent_id is None:
            raise ValidationError("Put the page in a folder first.")
        if len(page.body) > ctx.config.max_body_length:
            raise ValidationError(
                f"The page body exceeds the workflow read limit of {ctx.config.max_body_length} characters."
            )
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
    """A folder, ordered item declarations and their mapped agent answers."""

    model_config = ConfigDict(extra="forbid")
    folder: PageId
    prefix: str
    items: JsonValue
    answers: list[MapItem[ConversationOutput]]


class FilePagesConfig(BaseModel):
    """Template for each created page title."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)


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
    def _item_titles(value: Any) -> list[str]:
        if not isinstance(value, list):
            raise ValidationError("Items must be a list of objects with non-blank titles.")
        titles: list[str] = []
        for index, item in enumerate(value, start=1):
            title = item.get("title") if isinstance(item, dict) else None
            if not isinstance(title, str) or not title.strip():
                raise ValidationError(f"Item {index} must have a non-blank title.")
            titles.append(title.strip())
        return titles

    @classmethod
    def _completed_answers(
        cls, items: Any, answers: list[MapItem[ConversationOutput]],
    ) -> list[tuple[str, str]]:
        titles = cls._item_titles(items)
        if len(answers) != len(titles):
            if len(answers) < len(titles):
                raise ValidationError(
                    f"Item {titles[len(answers)]!r} has no answer; item and answer counts must match."
                )
            raise ValidationError(
                f"Item {len(titles) + 1} has no declaration; item and answer counts must match."
            )
        completed: list[tuple[str, str]] = []
        for index, (title, answer) in enumerate(zip(titles, answers, strict=True)):
            if answer.index != index:
                raise ValidationError(
                    f"Item {title!r} has answer index {answer.index}; expected {index}."
                )
            if answer.outcome != "done":
                reason = answer.error if answer.error is not MISSING else f"outcome {answer.outcome}"
                raise ValidationError(f"Item {title!r} did not finish: {reason}")
            output = cast(ConversationOutput, answer.output)
            if not output.text.strip():
                raise ValidationError(f"Item {title!r} has no non-blank answer text.")
            completed.append((title, output.text))
        return completed

    def run(self, ctx: Any) -> Settlement:
        completed = self._completed_answers(ctx.input.items, ctx.input.answers)
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        title_limit = page_model._meta.get_field("title").max_length
        prepared: list[tuple[str, str]] = []
        for number, (item_title, body) in enumerate(completed, start=1):
            page_title = render_template(
                ctx.config.title,
                values={"prefix": ctx.input.prefix, "number": number, "title": item_title},
            )
            if not page_title.strip():
                raise ValidationError(f"Item {number} produced a blank page title.")
            if title_limit is not None and len(page_title) > title_limit:
                raise ValidationError(
                    f"Item {number} produced a page title longer than {title_limit} characters."
                )
            prepared.append((page_title, body))
        folder = ctx.load(page_model, ctx.input.folder, lock=True)
        if folder.kind != page_model.PageKind.FOLDER:
            raise ValidationError("Knowledge pages can only be filed in a folder.")
        vault = ctx.load(vault_model, public_id_for(vault_model, folder.vault_id))
        created = []
        for title, body in prepared:
            page = page_model.objects.create_in(
                vault,
                parent=folder,
                title=title,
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
            page = ctx.load(page_model, identity, lock=True)
            if not page.title.endswith(ctx.config.old_suffix):
                unchanged.append(public_id_of(page))
                continue
            title = f"{page.title[:-len(ctx.config.old_suffix)]}{ctx.config.new_suffix}"
            page = page_model.objects.rename(page, title, expected_revision=page.revision)
            ctx.record(page, "Page", operation="changed")
            renamed.append(public_id_of(page))
        return ctx.done(RenamePagesOutput(pages=renamed, unchanged=unchanged))
