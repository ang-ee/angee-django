"""Thin workflow dispatch to actor-scoped knowledge page owners."""

from typing import Annotated, Any, cast

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from pydantic import MISSING, BaseModel, ConfigDict, Field, JsonValue
from rebac import actor_context

from angee.base.models.identity import public_id_for, public_id_of
from angee.base.serialization import canonical_json_sha256
from angee.decisions.contracts import (
    DecisionContext,
    DecisionFact,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
)
from angee.provenance.evidence import FactAuthority
from angee.workflows.decision_steps import DecisionStep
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


class ContributePagesInput(BaseModel):
    """A destination folder and pages offered to it."""

    model_config = ConfigDict(extra="forbid")
    destination: PageId
    pages: list[PageId] = Field(default_factory=list)


class ContributePagesOutput(BaseModel):
    """The destination folder and copies accepted into it."""

    model_config = ConfigDict(extra="forbid")
    destination: PageId
    pages: list[PageId]


class ContributeKnowledgePages(DecisionStep[ContributePagesInput, ContributePagesOutput, None]):
    """Ask destination writers to copy contributed Markdown pages into their vault."""

    key = "knowledge_contribute_pages"
    label = "Contribute knowledge pages"
    subject = "knowledge.MarkdownPage"
    mode = StepMode.DATABASE
    kind = "knowledge_contribution"
    outcomes = {"accepted": "Accepted", "declined": "Declined"}

    @staticmethod
    def _digest(page: Any) -> str:
        """Bind a request to the source page title and body without retaining either body twice."""

        return canonical_json_sha256({"title": page.title, "body": page.body})

    def ask(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        markdown_model = apps.get_model("knowledge", "MarkdownPage")
        vault_model = apps.get_model("knowledge", "Vault")
        try:
            destination = ctx.load(page_model, ctx.input.destination, permission="contribute")
        except PermissionDenied as error:
            raise ValidationError("Choose a destination folder you may contribute to.") from error
        if destination.kind != page_model.PageKind.FOLDER:
            raise ValidationError("Knowledge pages can only be contributed to a folder.")
        destination_vault = ctx.load(vault_model, public_id_for(vault_model, destination.vault_id))

        identities = list(ctx.input.pages)
        if not identities:
            subject = ctx.subject
            if subject is None:
                raise ValidationError("Contribute at least one Markdown page.")
            identities = [public_id_of(subject)]
        if len(identities) != len(set(identities)):
            raise ValidationError("Contribute each page only once.")

        pages = []
        source_vaults: dict[Any, Any] = {}
        for identity in identities:
            try:
                page = ctx.load(markdown_model, identity, permission="write")
            except PermissionDenied as error:
                raise ValidationError(
                    f"Page {identity!r} must be a writable Markdown page."
                ) from error
            if page.vault_id == destination.vault_id:
                raise ValidationError(
                    f"Page {page.title!r} is already in the destination vault and needs no contribution."
                )
            pages.append(page)
            if page.vault_id not in source_vaults:
                source_vaults[page.vault_id] = ctx.load(
                    vault_model,
                    public_id_for(vault_model, page.vault_id),
                )

        page_model.objects.require_titles_available(
            destination_vault,
            (page.title for page in pages),
            actor=ctx.actor,
        )
        for source_vault in source_vaults.values():
            try:
                source_vault.with_actor(ctx.actor).grant_record_access(
                    "contributes_to",
                    destination_vault,
                )
            except PermissionDenied as error:
                raise ValidationError(
                    f"Sharing {source_vault.name!r} is required before its pages can be contributed."
                ) from error
            ctx.record(source_vault, "Contributing vault", operation="changed")
            ctx.note(
                f"Writers of {destination_vault.name!r} can now read {source_vault.name!r}."
            )

        state = {
            "destination": public_id_of(destination),
            "pages": [
                {
                    "page": public_id_of(page),
                    "title": page.title,
                    "digest": self._digest(page),
                }
                for page in pages
            ],
        }
        return ctx.ask(
            DecisionRequest(
                kind=self.kind,
                records=(destination,),
                requester=ctx.actor,
                proposal=DecisionProposal.model_validate(
                    {
                        "alternatives": (
                            {
                                "key": "accept",
                                "label": "Accept the contributed pages",
                                "outcome": "accepted",
                            },
                            {
                                "key": "decline",
                                "label": "Decline the contributed pages",
                                "outcome": "declined",
                            },
                        )
                    }
                ),
                context=DecisionContext(
                    reason=f"Review pages contributed to {destination.title}.",
                    facts=tuple(
                        DecisionFact(
                            pointer=f"/pages/{index}",
                            label=f"Page {index + 1}",
                            value=page.title,
                            authority=FactAuthority.SOURCE,
                            evidence=(DecisionRecordReference.of(page),),
                        )
                        for index, page in enumerate(pages)
                    ),
                ),
            ),
            state=state,
        )

    def apply(self, ctx: Any, decision: Any) -> str:
        verdict = tuple(decision.verdict or ())
        if not verdict or verdict == ("decline",):
            ctx.contributed_pages = []
            return "declined"
        if verdict != ("accept",):
            raise ValidationError("Choose whether to accept or decline the contribution.")

        answerer = (
            apps.get_model("iam", "User")
            .system_queryset()
            .active_people()
            .filter(pk=decision.answered_by_id)
            .first()
        )
        if answerer is None:
            raise ValidationError("Accepting a contribution requires an active person.")
        page_model = apps.get_model("knowledge", "Page")
        markdown_model = apps.get_model("knowledge", "MarkdownPage")
        vault_model = apps.get_model("knowledge", "Vault")
        derivation_model = apps.get_model("knowledge", "PageDerivation")
        with actor_context(answerer):
            destination = page_model.objects.from_public_id(ctx.state["destination"])
            if destination is None:
                raise PermissionDenied(
                    "The destination folder is absent or inaccessible to the answerer."
                )
            if destination.kind != page_model.PageKind.FOLDER:
                raise ValidationError("The contribution destination is no longer a folder.")
            destination_vault = vault_model.objects.from_public_id(
                public_id_for(vault_model, destination.vault_id)
            )
            if destination_vault is None:
                raise PermissionDenied(
                    "The destination vault is absent or inaccessible to the answerer."
                )

            sources = []
            for expected in ctx.state["pages"]:
                source = markdown_model.objects.from_public_id(expected["page"])
                if source is None:
                    raise PermissionDenied(
                        f"Contributed page {expected['title']!r} is absent or inaccessible to the answerer."
                    )
                if self._digest(source) != expected["digest"]:
                    raise ValidationError(
                        f"Page {expected['title']!r} changed after the request; contribute it again."
                    )
                sources.append(source)

            copies = []
            for source in sources:
                copy = page_model.objects.create_in(
                    destination_vault,
                    parent=destination,
                    title=source.title,
                    body=source.body,
                    kind=source.kind,
                )
                derivation_model.objects.retain(copy=copy, source=source)
                copies.append(copy)

        ctx.contributed_pages = [public_id_of(copy) for copy in copies]
        for copy in copies:
            ctx.record(copy, "Page", operation="created")
        return "accepted"

    def continue_with(self, ctx: Any, decision: Any, outcome: str) -> Settlement:
        return ctx.done(
            ContributePagesOutput(
                destination=ctx.input.destination,
                pages=ctx.contributed_pages,
            ),
            outcome=outcome,
        )
