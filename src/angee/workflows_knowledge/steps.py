"""Thin workflow dispatch to actor-scoped knowledge page owners."""

from typing import Annotated, Any, cast

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.text import Truncator
from pydantic import MISSING, BaseModel, ConfigDict, Field, JsonValue
from rebac import actor_context

from angee.base.models.base import record_display_label
from angee.base.models.identity import public_id_for, public_id_of
from angee.decisions.contracts import (
    DecisionContext,
    DecisionFact,
    DecisionProposal,
    DecisionRecordReference,
    DecisionRequest,
)
from angee.knowledge.models import ContributionPageRevision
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

DestinationFolderId = Annotated[
    str,
    Field(
        min_length=1,
        json_schema_extra={
            "relation": {
                "resource": "knowledge.Page",
                "filters": [{"operator": "eq", "field": "is_trashed", "value": False}],
            }
        },
    ),
]
"""A live contribution destination; the knowledge owner still requires a folder."""


def _step_record_label(record: Any, role: str) -> str:
    """Name retained evidence by role and record within its owner's storage bound."""

    field = apps.get_model("workflows", "StepRecord")._meta.get_field("label")
    label = f"{role}: {record_display_label(record)}"
    return Truncator(label).chars(field.max_length) if field.max_length is not None else label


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
    subject = "knowledge.Page"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        page = ctx.subject
        if page is None:
            raise ValidationError("The workflow subject must be a knowledge page.")
        page = page.require_markdown()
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
    destination: DestinationFolderId
    pages: list[PageId] = Field(default_factory=list)


class CheckContributionInput(BaseModel):
    """A destination folder for an eventual contribution."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId


class CheckContributionOutput(BaseModel):
    """The destination admitted before expensive workflow work begins."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId


class CheckKnowledgeContribution(Step[CheckContributionInput, CheckContributionOutput, None]):
    """Preflight the destination and subject vault through the knowledge owner."""

    key = "knowledge_check_contribution"
    label = "Check knowledge contribution"
    subject = "knowledge.Page"
    mode = StepMode.DATABASE

    def run(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        subject = ctx.subject
        if subject is None:
            raise ValidationError("The workflow subject must be a knowledge page.")
        destination = ctx.load(page_model, ctx.input.destination)
        source_vault = ctx.load(vault_model, public_id_for(vault_model, subject.vault_id))
        page_model.objects.check_contribution(
            destination,
            contributing_vaults=(source_vault,),
        )
        return ctx.done(CheckContributionOutput(destination=public_id_of(destination)))


class ContributePagesOutput(BaseModel):
    """The destination folder and copies accepted into it."""

    model_config = ConfigDict(extra="forbid")
    destination: DestinationFolderId
    copies: list[PageId]


class ContributeKnowledgePages(DecisionStep[ContributePagesInput, ContributePagesOutput, None]):
    """Ask destination writers to copy contributed Markdown pages into their vault."""

    key = "knowledge_contribute_pages"
    label = "Contribute knowledge pages"
    subject = "knowledge.Page"
    mode = StepMode.DATABASE
    kind = "knowledge_contribution"
    outcomes = {"accepted": "Accepted", "declined": "Declined"}

    def ask(self, ctx: Any) -> Settlement:
        page_model = apps.get_model("knowledge", "Page")
        vault_model = apps.get_model("knowledge", "Vault")
        destination = ctx.load(page_model, ctx.input.destination)
        destination_vault = ctx.load(vault_model, public_id_for(vault_model, destination.vault_id))

        identities = list(ctx.input.pages)
        if not identities:
            subject = ctx.subject
            if subject is None:
                raise ValidationError("Contribute at least one Markdown page.")
            identities = [public_id_of(subject)]
        pages = []
        for identity in identities:
            pages.append(ctx.load(page_model, identity))

        checked = page_model.objects.check_contribution(destination, pages)
        source_vaults = {
            item.page.vault_id: ctx.load(
                vault_model,
                public_id_for(vault_model, item.page.vault_id),
            )
            for item in checked
        }
        # Each grant locks its source vault. Primary-key order is the one lock
        # order for two simultaneous contributions spanning the same vaults.
        for source_vault in sorted(source_vaults.values(), key=lambda vault: vault.pk):
            try:
                source_vault.with_actor(ctx.actor).grant_record_access(
                    "contributes_to",
                    destination_vault,
                )
            except PermissionDenied as error:
                raise ValidationError(
                    f"Sharing {source_vault.name!r} is required before its pages can be contributed."
                ) from error
            ctx.record(
                source_vault,
                _step_record_label(source_vault, "Contributing vault"),
                operation="changed",
            )
            ctx.note(
                f"Active person writers of {destination_vault.name!r} can now read and clone all of "
                f"{source_vault.name!r}."
            )

        state = {
            "destination": public_id_of(destination),
            "pages": [
                {
                    "page": public_id_of(page),
                    "title": page.title,
                    "revision": page.revision,
                }
                for page in (item.page for item in checked)
            ],
        }
        # Ask records every concern with no authored label. Stage the same
        # concern first so settlement keeps the destination's role and name.
        ctx.record(destination, _step_record_label(destination, "Destination folder"))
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
                        for index, page in enumerate(item.page for item in checked)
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
            destination = page_model.objects.from_public_id(ctx.state["destination"])
            if destination is None:
                raise PermissionDenied(
                    "The destination folder is absent or inaccessible to the answerer."
                )
            expected_pages = []
            for expected in ctx.state["pages"]:
                source = page_model.objects.from_public_id(expected["page"])
                if source is None:
                    raise PermissionDenied(
                        f"Contributed page {expected['title']!r} is absent or inaccessible to the answerer."
                    )
                expected_pages.append(ContributionPageRevision(
                    page=source,
                    revision=expected["revision"],
                    title=expected["title"],
                ))
            copies = page_model.objects.copy_contribution(destination, expected_pages)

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
