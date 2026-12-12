"""Thin workflow dispatch to actor-scoped knowledge owners."""

from typing import Annotated, Any, cast

from django.apps import apps
from django.core.exceptions import ValidationError
from django.utils.text import Truncator
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from rebac import actor_context, to_object_ref

from angee.base.models.base import record_display_label
from angee.base.models.identity import instance_from_public_id, public_id_for, public_id_of
from angee.decisions.contracts import (
    DecisionContext,
    DecisionFact,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
)
from angee.provenance.evidence import FactAuthority
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.formatting import render_format_text
from angee.workflows.maps import MapItem
from angee.workflows.steps import Settlement, Step, StepMode
from angee.workflows.triggers import DelegationTarget

PageId = Annotated[
    str,
    Field(min_length=1, json_schema_extra={"relation": {"resource": "knowledge.Page"}}),
]
"""A knowledge page's public identity, shared by page-step inputs and outputs."""

VaultId = Annotated[
    str,
    Field(min_length=1, json_schema_extra={"relation": {"resource": "knowledge.Vault"}}),
]
"""A knowledge vault's public identity."""

DestinationFolderId = Annotated[
    str,
    Field(
        min_length=1,
        json_schema_extra={
            "relation": {
                "resource": "knowledge.Page",
                "filters": [
                    {"operator": "eq", "field": "is_trashed", "value": False},
                    {"operator": "eq", "field": "kind", "value": "folder"},
                ],
            }
        },
    ),
]
"""A live folder offered by the contribution destination picker."""


def _step_record_label(record: Any, role: str) -> str:
    """Name retained evidence by role and record within its owner's storage bound."""

    field = apps.get_model("workflows", "StepRecord")._meta.get_field("label")
    label = f"{role}: {record_display_label(record)}"
    return Truncator(label).chars(field.max_length) if field.max_length is not None else label


def _record_contribution_vaults(ctx: Any, destination: Any, sources: list[Any]) -> None:
    """Tell the run reader which contribution shares were established."""

    vault_model = apps.get_model("knowledge", "Vault")
    destination_vault = ctx.load(
        vault_model,
        public_id_for(vault_model, destination.vault_id),
    )
    for source in sources:
        ctx.record(
            source,
            _step_record_label(source, "Contributing vault"),
            operation="changed",
        )
        ctx.note(
            f"Current writers of {destination_vault.name!r} received viewer shares on {source.name!r}."
        )


class ReadPageOutput(BaseModel):
    """A Markdown page and its optional containing folder."""

    model_config = ConfigDict(extra="forbid")
    title: str
    body: str
    vault: VaultId
    folder: PageId | None
    folder_title: str | None


class ReadPageConfig(BaseModel):
    """Choose the page, or the run subject when unset, and bound how much text a run may copy."""

    model_config = ConfigDict(extra="forbid")
    page: PageId | None = None
    max_body_length: int = Field(default=20_000, ge=1)


class ReadKnowledgePage(Step[None, ReadPageOutput, ReadPageConfig]):
    """Read the configured or subject Markdown page and the place beside it where drafts belong."""

    key = "knowledge_read_page"
    icon = "file"
    label = "Read knowledge page"
    summary = "Read a knowledge page's text and where it is filed."
    subject = "knowledge.Page"
    mode = StepMode.DATABASE

    @classmethod
    def subject_for(cls, config: Any) -> str | None:
        """A configured page needs no run subject; otherwise the subject is the page."""
        return None if config is not None and config.page is not None else cls.subject

    @classmethod
    def grant_targets(cls, config: Any) -> tuple[DelegationTarget, ...]:
        """A configured page, which the principal reads."""
        if config is None or config.page is None:
            return ()
        model = apps.get_model("knowledge", "Page")
        page = instance_from_public_id(model, config.page, queryset=model.system_queryset())
        if page is None:
            raise ValidationError("The configured page does not exist.")
        return (DelegationTarget(to_object_ref(page), "viewer", grant_permission="read"),)

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        # The body is content: pin ``read`` so a step-wide admission permission never widens this load.
        page = ctx.load(page_model, ctx.config.page, permission="read") if ctx.config.page is not None else ctx.subject
        # A publisher-chosen page is read as the run's actor: its publisher must be able to read it too.
        ctx.run.version.require_publisher_access(self.grant_targets(ctx.config))
        if page is None:
            raise ValidationError("Choose a page, or start the workflow on a knowledge page.")
        page = page.require_markdown()
        if len(page.body) > ctx.config.max_body_length:
            raise ValidationError(
                f"The page body exceeds the workflow read limit of {ctx.config.max_body_length} characters."
            )
        vault = ctx.load(vault_model, public_id_for(vault_model, page.vault_id))
        folder = None
        if page.parent_id is not None:
            folder = ctx.load(page_model, public_id_for(page_model, page.parent_id))
            if folder.kind != page_model.PageKind.FOLDER:
                raise ValidationError("A Markdown page's parent must be a folder.")
            ctx.record(folder, _step_record_label(folder, "Containing folder"))
        ctx.record(vault, _step_record_label(vault, "Containing vault"))
        return ctx.done(ReadPageOutput(
            title=page.title,
            body=page.body,
            vault=public_id_of(vault),
            folder=None if folder is None else public_id_of(folder),
            folder_title=None if folder is None else folder.title,
        ))


class PageMarkdown(BaseModel):
    """One page's Markdown, as a writer answers it."""

    model_config = ConfigDict(extra="ignore")
    markdown: str

    @field_validator("markdown")
    @classmethod
    def non_blank(cls, value: str) -> str:
        """Refuse an empty page without changing authored Markdown whitespace."""

        if not value.strip():
            raise ValueError("Page Markdown must not be blank.")
        return value


class PageText(BaseModel):
    """Text ready to file as one Markdown page, the shape writers answered before ``{markdown}``."""

    model_config = ConfigDict(extra="forbid")
    text: str

    @field_validator("text")
    @classmethod
    def non_blank(cls, value: str) -> str:
        """Refuse an empty page without changing authored Markdown whitespace."""
        if not value.strip():
            raise ValueError("Page text must not be blank.")
        return value


class SelectFilePageText(Step[PageText, PageText, None]):
    """Retired: writers now answer ``{markdown}`` and bind to the filing step directly.

    Kept registered and internal so a version published before that still runs.
    ``workflows.W003`` lists the versions that still name it.
    """

    key = "knowledge_file_page_text"
    label = "Select page text"
    mode = StepMode.DATABASE
    internal = True

    def run(self, ctx: Any) -> Settlement:
        return ctx.done(ctx.input)


class FilePageText(BaseModel):
    """A writer's answer, ``output.markdown``, filed as one Markdown page.

    Other fields of the producer's output are ignored, so an agent step whose output
    schema has ``markdown`` binds here directly; this addon never imports an agent adapter's output type.
    A version published before writers answered ``{markdown}`` files the retired step's ``text`` instead.
    """

    model_config = ConfigDict(extra="ignore")
    output: PageMarkdown | None = None
    text: str | None = None

    @model_validator(mode="after")
    def one_text(self) -> FilePageText:
        """Require the writer's Markdown, or a retired version's text."""
        if (self.output is None) == (self.text is None) or (self.text is not None and not self.text.strip()):
            raise ValueError("A filed page needs the writer's output.markdown.")
        return self

    @property
    def markdown(self) -> str:
        return self.output.markdown if self.output is not None else str(self.text)


class FilePagesInput(BaseModel):
    """A vault, optional folder, ordered declarations and projected page text."""

    model_config = ConfigDict(extra="forbid")
    vault: VaultId
    folder: PageId | None = None
    prefix: str
    items: JsonValue
    texts: list[MapItem[FilePageText]]


class FilePagesConfig(BaseModel):
    """Template for each created page title."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)


class FilePagesOutput(BaseModel):
    """The containing place and newly created pages in input order."""

    model_config = ConfigDict(extra="forbid")
    vault: VaultId
    folder: PageId | None
    pages: list[PageId]


class FileKnowledgePages(Step[FilePagesInput, FilePagesOutput, FilePagesConfig]):
    """Render ordered titles, then dispatch one all-or-none Markdown batch."""

    key = "knowledge_file_pages"
    icon = "files"
    label = "File knowledge pages"
    summary = "Create the written pages in a vault, all or none."
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        vault = ctx.load(vault_model, ctx.input.vault)
        folder = ctx.load(page_model, ctx.input.folder) if ctx.input.folder is not None else None
        items = cast(list[dict[str, Any]], ctx.input.items)
        prepared = []
        for number, (item, mapped) in enumerate(zip(items, ctx.input.texts), start=1):
            answer = cast(FilePageText, mapped.output)
            prepared.append((
                render_format_text(
                    ctx.config.title,
                    values={
                        "prefix": ctx.input.prefix,
                        "number": number,
                        "title": str(item["title"]).strip(),
                    },
                    label="page title template",
                ),
                answer.markdown,
            ))
        created = page_model.objects.create_markdown_pages(
            vault,
            parent=folder,
            pages=prepared,
        )
        for page in created:
            ctx.record(page, _step_record_label(page, "Draft page"), operation="created")
        return ctx.done(FilePagesOutput(
            vault=public_id_of(vault),
            folder=None if folder is None else public_id_of(folder),
            pages=[public_id_of(page) for page in created],
        ))


class ContributePagesInput(BaseModel):
    """A destination folder and pages offered to it."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId
    pages: list[PageId] = Field(default_factory=list)


class CheckContributionInput(BaseModel):
    """A destination folder for an eventual contribution."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId


class CheckKnowledgeContribution(Step[CheckContributionInput, None, None]):
    """Offer the subject vault before later workflow work begins."""

    key = "knowledge_check_contribution"
    icon = "circle-check"
    label = "Check knowledge contribution"
    summary = "Check that the page's vault can be offered before work starts."
    subject = "knowledge.Page"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        subject = ctx.subject
        if subject is None:
            raise ValidationError("The workflow subject must be a knowledge page.")
        subject = subject.require_markdown()
        destination = ctx.load(page_model, ctx.input.destination)
        source_vault = ctx.load(vault_model, public_id_for(vault_model, subject.vault_id))
        page_model.objects.offer_contribution(
            destination,
            grant_origin=ctx.run.contribution_grant_origin,
            contributing_vaults=(source_vault,),
        )
        _record_contribution_vaults(ctx, destination, [source_vault])
        return ctx.done()


class ContributePagesOutput(BaseModel):
    """The destination folder and copies accepted into it."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId
    copies: list[PageId]


class ContributeKnowledgePages(DecisionStep[ContributePagesInput, ContributePagesOutput, None]):
    """Ask destination writers to copy contributed Markdown pages into their vault."""

    key = "knowledge_contribute_pages"
    icon = "help"
    label = "Contribute knowledge pages"
    summary = "Ask the destination's writers to accept the new pages."
    subject = "knowledge.Page"
    mode = StepMode.DATABASE
    kind = "knowledge_contribution"
    outcomes = {"accepted": "Accepted", "declined": "Declined"}

    def ask(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        destination = ctx.load(page_model, ctx.input.destination)
        identities = list(ctx.input.pages)
        if not identities:
            subject = ctx.subject
            if subject is None:
                raise ValidationError("Contribute at least one Markdown page.")
            identities = [public_id_of(subject)]
        pages = [ctx.load(page_model, identity) for identity in identities]

        offered = page_model.objects.offer_contribution(
            destination, pages, grant_origin=ctx.run.contribution_grant_origin,
        )
        source_vaults = {
            item.source_vault: ctx.load(vault_model, item.source_vault)
            for item in offered.pages
        }
        _record_contribution_vaults(ctx, destination, list(source_vaults.values()))
        state = {
            "destination": public_id_of(destination),
            "pages": [item.as_state() for item in offered.pages],
        }
        ctx.record(destination, _step_record_label(destination, "Destination folder"))
        return ctx.ask(
            DecisionRequest(
                kind=self.kind,
                records=(destination,),
                requester=ctx.actor,
                assignees=offered.reviewers,
                assigned_only=True,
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
        if not verdict:
            ctx.contribution_copies = []
            return "declined"
        selected = DecisionProposal.model_validate(decision.proposal).choose(
            verdict,
            values=decision.verdict_values,
        )
        outcome = selected[0].outcome
        if outcome == "declined":
            ctx.contribution_copies = []
            return outcome
        if outcome != "accepted":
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
        with actor_context(answerer):
            copies = page_model.objects.copy_contribution(
                ctx.state["destination"],
                ctx.state["pages"],
            )

        ctx.contribution_copies = [public_id_of(copy) for copy in copies]
        readable = {
            copy.pk: copy
            for copy in page_model.objects.with_actor(ctx.actor).filter(
                pk__in=[copy.pk for copy in copies]
            )
        }
        for copy in copies:
            if record := readable.get(copy.pk):
                ctx.record(record, _step_record_label(record, "Accepted copy"), operation="created")
        return outcome

    def continue_with(self, ctx: Any, decision: Any, outcome: str) -> Settlement:
        return ctx.done(
            ContributePagesOutput(
                destination=ctx.input.destination,
                copies=ctx.contribution_copies,
            ),
            outcome=outcome,
        )
