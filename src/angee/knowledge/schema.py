"""Strawberry-Django schema contributions for the knowledge addon."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db.models import Case, CharField, F, Prefetch, Value, When
from graphql import GraphQLObjectType, get_named_type
from rebac import current_actor, system_context
from rebac.resources import model_resource_type
from strawberry import auto
from strawberry_django.auth.utils import get_current_user
from strawberry_django.optimizer import _generate_selection_resolve_info, _get_selections, optimize
from strawberry_django.utils.requests import get_request

from angee.base.fields.identity import SqidField
from angee.base.models.identity import instance_from_public_id
from angee.base.models.locks import StaleRevisionError
from angee.base.prefetch import prefetched
from angee.base.refs import redacted_reference
from angee.graphql.actions import ActionResult, action_guard, session_user
from angee.graphql.capabilities import permission_expression, permissions_field
from angee.graphql.data.contracts import DataResourceSubtitleMetadata
from angee.graphql.data.hasura import (
    AngeeHasuraWriteBackend,
    CreationClaim,
    declared_hasura_resource_fields,
    declared_hasura_write_relation_fields,
    hasura_model_resource,
    public_pk_decoder,
)
from angee.graphql.field_types import ReferenceDisplayRead
from angee.graphql.ids import (
    PublicID,
    optional_public_id,
    public_id_field,
    require_instance_for_id,
    require_public_id,
)
from angee.graphql.node import NODE_DISPLAY_NAME_DESCRIPTION, AngeeNode
from angee.graphql.related_counts import RelatedCount
from angee.graphql.relations import actor_scoped_to_one
from angee.graphql.subscriptions import changes
from angee.iam.audit import AuthoredRefMixin, TrashedRefMixin, user_label_prefetch, user_relation_label
from angee.iam.identity import user_public_id
from angee.knowledge.models import (
    MAX_SEARCH_VAULTS,
    AmbiguousMatchError,
    PageQuerySet,
    RecordBindingManager,
    SectionNotFoundError,
    SectionOp,
    StaleBodyError,
    StructuredEditError,
    UnsupportedPageKindError,
)
from angee.knowledge.retrieval import RetrievalResult
from angee.tags.schema import TaggedNode, tags_input_extensions

if TYPE_CHECKING:
    from angee.knowledge.models import Page as PageModel

Vault = apps.get_model("knowledge", "Vault")
Page = apps.get_model("knowledge", "Page")
MarkdownPage = apps.get_model("knowledge", "MarkdownPage")
strawberry.enum(SectionOp)
Link = apps.get_model("knowledge", "Link")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
VaultContribution = apps.get_model("knowledge", "VaultContribution")


@strawberry_django.type(Vault)
class VaultType(TrashedRefMixin, AngeeNode):
    """GraphQL projection of a vault."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name, only=["name"], description=NODE_DISPLAY_NAME_DESCRIPTION
    )
    name: auto
    description: auto
    icon: auto
    accent: auto
    retrieval_class: auto
    created_at: auto
    updated_at: auto

    is_trashed: auto
    permissions = permissions_field(("write", "delete"))

    @strawberry_django.field(only=["owner_id"])
    def owner(self) -> strawberry.ID | None:
        """Return the owner's public id without exposing the user object."""

        return optional_public_id(user_public_id(cast(Any, self).owner_id))

    @strawberry_django.field(only=["owner_id"], prefetch_related=[partial(user_label_prefetch, "owner")])
    def owner_label(self, info: strawberry.Info) -> str | None:
        """Return the owner's display label — no user object exposed."""

        return user_relation_label(cast(Any, self), "owner", request=get_request(info))


@strawberry.type
class OutlineEntryType:
    """One ATX heading in a page body's outline."""

    level: int
    text: str
    slug: str


@strawberry_django.type(MarkdownPage)
class MarkdownPageType(AngeeNode):
    """GraphQL projection of a concrete markdown page."""

    revision: auto
    title: auto
    body: auto
    body_hash: auto
    word_count: auto
    created_at: auto
    updated_at: auto

    page = public_id_field("page_ptr")

    @strawberry_django.field(only=["body"])
    def excerpt(self) -> str:
        """Return the leading body characters used for list previews."""

        return cast(str, cast(Any, self).excerpt)

    @strawberry_django.field(only=["body"])
    def outline(self) -> list[OutlineEntryType]:
        """Return the body's heading outline, derived like :attr:`excerpt`.

        Parsed through the body's own structure owner
        (:meth:`MarkdownPage.parse_outline`) so the read field and the
        section-patch write share one markdown parser.
        """

        return [
            OutlineEntryType(level=entry.level, text=entry.text, slug=entry.slug)
            for entry in MarkdownPage.parse_outline(cast(Any, self).body)
        ]


@strawberry.type
class BacklinkType:
    """One resolved page that links to the page being viewed."""

    page: strawberry.ID
    title: str
    display_text: str


@strawberry.type
class WikilinkType:
    """An indexed title and its currently readable, live target."""

    title: str
    page: strawberry.ID | None


_ANCESTORS = "_knowledge_ancestors"
_WIKILINKS = "_knowledge_wikilinks"


def _ancestors_prefetch(info: strawberry.Info) -> Prefetch:
    """Optimize readable ancestors using the nested Page selection's native hints."""

    # The native optimizer clones the supplied queryset but declares its return
    # as QuerySet; retain Page's hierarchy API at that upstream type boundary.
    rows = cast("PageQuerySet[PageModel]", optimize(Page.objects.untrashed(), info))
    return rows.model.ancestors_prefetch(rows, to_attr=_ANCESTORS)


def _wikilinks_prefetch(_info: strawberry.Info) -> Prefetch:
    """Batch the source index and its independently readable live target pages."""

    return Prefetch(
        "outgoing_links",
        queryset=Link.objects.only("source_page_id", "target_text", "target_page_id").prefetch_related(Prefetch(
            "target_page", queryset=Page.objects.untrashed().only("id"),
        )),
        to_attr=_WIKILINKS,
    )


@strawberry_django.type(Page)
class PageType(AuthoredRefMixin, TrashedRefMixin, AngeeNode):
    """GraphQL projection of a page."""

    display_name: str = strawberry_django.field(
        resolver=AngeeNode.display_name, only=["title"], description=NODE_DISPLAY_NAME_DESCRIPTION
    )
    revision: auto
    title: auto
    icon: auto
    is_trashed: auto
    created_at: auto
    updated_at: auto
    permissions = permissions_field(("write", "delete"))

    @strawberry_django.field(annotate={"_has_children": lambda info: Page.objects.has_children_expression()})
    def has_children(self) -> bool:
        """Expandability follows readable, untrashed children."""

        return bool(cast(Any, self)._has_children)

    @strawberry_django.field(only=["path"], prefetch_related=[_ancestors_prefetch])
    def ancestors(self, info: strawberry.Info) -> list[PageType]:
        """Readable ancestors in path order; hidden containers contribute no label."""

        ancestors = prefetched(cast("PageModel", self), _ANCESTORS, lambda: _ancestors_prefetch(info))
        return cast("list[PageType]", ancestors)

    @strawberry_django.field(only=["id"], prefetch_related=[_wikilinks_prefetch])
    def wikilinks(self, info: strawberry.Info) -> list[WikilinkType]:
        """Project the index owner's resolution under the current target read scope."""

        return [
            WikilinkType(
                title=link.target_text,
                page=require_public_id(Page, link.target_page.pk) if link.target_page is not None else None,
            )
            for link in prefetched(cast("PageModel", self), _WIKILINKS, lambda: _wikilinks_prefetch(info))
        ]

    @strawberry_django.field(only=["id", "markdown__kind"], prefetch_related=["markdown"])
    def kind(self) -> str:
        """Return the concrete page kind."""

        return cast(str, cast(Any, self).kind)

    vault = public_id_field("vault")

    @strawberry_django.field(only=["vault_id"], annotate={"_vault_label": F("vault__name")})
    def vault_label(self) -> str | None:
        """Project the containing name with the page, without granting vault access."""

        page = cast(Any, self)
        if "_vault_label" in page.__dict__:
            return cast(str | None, page._vault_label)
        # Mutation resolvers return an instance rather than an annotated queryset.
        with system_context(reason="knowledge.graphql.vault_label"):
            return str(page.vault)

    parent = public_id_field("parent", nullable=True)
    copied_from: PageType | None = actor_scoped_to_one("copied_from")

    markdown: MarkdownPageType | None = actor_scoped_to_one("markdown")

    @strawberry_django.field(only=["id"])
    def backlinks(self) -> list[BacklinkType]:
        """Return resolved pages linking here, scoped to readable sources.

        The source title is annotated across the relation rather than
        ``select_related``-ed: ``source_page`` is REBAC-guarded, so
        materializing it inside an actor-scoped resolver would fail.
        """

        rows = (
            Link._default_manager.backlinks_to(self)
            .annotate(source_title=F("source_page__title"))
            .order_by("source_title", "sqid")
        )
        return [
            BacklinkType(
                page=require_public_id(Page, row.source_page_id),
                title=str(row.source_title),
                display_text=row.display_text,
            )
            for row in rows
        ]


@strawberry_django.type(RecordBinding)
class RecordBindingType(AngeeNode):
    """Binding metadata visible only to readers of both knowledge and target."""

    role: auto
    created_at: auto
    updated_at: auto

    @strawberry_django.field(only=["page_id", "page__title"])
    def page_title(self) -> str | None:
        """Return a readable bound page's title, when this edge owns a page."""

        page = cast(Any, self).page
        return None if page is None else str(page.title)

    @strawberry_django.field(only=["page_id"])
    def page_detail(self) -> PageType | None:
        """Expose the readable page through its existing content and author projection."""

        return cast(PageType | None, cast(Any, self).page)

    @strawberry_django.field(only=["page_id"])
    def page_can_write(self) -> bool:
        """Expose the page end's write permission for binding controls."""

        page = cast(Any, self).page
        return page is not None and bool(page.has_access("write"))

    page = public_id_field("page", nullable=True)
    vault = public_id_field("vault", nullable=True)

    @strawberry_django.field(only=["content_type_id", "object_id"])
    def model_label(self) -> str:
        """Return the canonical target's ``app_label.ModelName`` label."""

        return cast(Any, self).record_model_label

    @strawberry_django.field(only=["content_type_id", "object_id"])
    def record_id(self) -> PublicID:
        """Return the canonical ancestor's public id, not the passed model level's."""

        return PublicID(cast(Any, self).record_public_id)


@strawberry_django.type(VaultContribution)
class VaultContributionType(AngeeNode):
    """A readable two-ended vault contribution."""

    source = public_id_field("source")
    destination = public_id_field("destination")
    created_at: auto
    updated_at: auto


@strawberry.input
class RecordBindingInput:
    """One Page/Vault-to-record role key used by bind and unbind."""

    model_label: str
    record_id: PublicID
    page: PublicID | None = None
    vault: PublicID | None = None
    role: str = RecordBindingManager.DEFAULT_ROLE


@strawberry.type
class PageBodyPayload:
    """Result of a markdown body write."""

    ok: bool
    markdown: MarkdownPageType | None = None
    error: str | None = None
    error_code: str | None = strawberry.field(name="error_code", default=None)


def _markdown_write_payload(write: Callable[[], Any]) -> PageBodyPayload:
    """Run a markdown body write and map its domain errors to a payload.

    The single owner of the knowledge body-write ``error -> error_code``
    mapping, shared by every body mutation (``update_page_body``,
    ``patch_page_section``, ``replace_page_text``). The structured-edit
    subclasses surface their own sub-codes before the structural base.
    """

    try:
        markdown = write()
    except StaleRevisionError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code=error.code)
    except ValidationError as error:
        return PageBodyPayload(ok=False, error="; ".join(error.messages), error_code="VALIDATION_ERROR")
    except StaleBodyError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code="STALE_BODY")
    except UnsupportedPageKindError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code="UNSUPPORTED_KIND")
    except SectionNotFoundError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code="SECTION_NOT_FOUND")
    except AmbiguousMatchError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code="AMBIGUOUS_MATCH")
    except StructuredEditError as error:
        return PageBodyPayload(ok=False, error=str(error), error_code="STRUCTURED_EDIT")
    return PageBodyPayload(ok=True, markdown=cast(MarkdownPageType, markdown))


@strawberry.type
class RetrievalHitType:
    """A ranked page with optional passage evidence from its retrieval backend."""

    page: PageType = strawberry.field(metadata={ReferenceDisplayRead: True})
    rank: int
    heading_path: list[str]
    start: int | None
    end: int | None
    text: str | None
    score: float | None


@strawberry.type
class RetrievalFailureType:
    backend: str
    arm: str
    vaults: list[str]
    message: str


@strawberry.type
class RetrievalResultType:
    hits: list[RetrievalHitType]
    failures: list[RetrievalFailureType]

    @classmethod
    def project(cls, result: RetrievalResult, info: strawberry.Info) -> "RetrievalResultType":
        """Batch Page projections with native hints under the nested hit selection.

        Use the optimizer's own fragment/directive-aware selection traversal so
        aliases and page extensions get the same hints as a root Page list.
        """

        raw = info._raw_info
        for field_name in ("hits", "page"):
            parent = get_named_type(raw.return_type)
            assert isinstance(parent, GraphQLObjectType)
            selections = _get_selections(raw, parent)
            nodes = [node for group in selections.values() for node in group if node.name.value == field_name]
            if not nodes:
                return cast("RetrievalResultType", result)
            raw = _generate_selection_resolve_info(raw, nodes, parent.fields[field_name].type, parent)
        pages = {row.pk: row for row in optimize(Page.objects.filter(pk__in=[hit.page.pk for hit in result.hits]), raw)}
        return cast("RetrievalResultType", replace(result, hits=[
            replace(hit, page=pages[hit.page.pk]) if hit.page.pk in pages else replace(
                hit, page=redacted_reference(Page, hit.page.pk, actor=current_actor()),
                text=None, heading_path=(), start=None, end=None,
            ) for hit in result.hits
        ]))


class VaultWriteBackend(AngeeHasuraWriteBackend):
    """Write semantics for vaults: create belongs to the manager factory."""

    def _create_row(self, info: strawberry.Info, data: dict[str, Any], *, claim: CreationClaim | None = None) -> Any:
        """Create a vault owned by the requesting user, claimed before the factory decides."""

        if claim is not None and (replay := claim()) is not None:
            return replay
        user = get_current_user(info)
        fields = dict(data)
        # The factory stamps attribution; the shared backend already validated scope.
        fields.pop("created_by_id", None)
        return Vault._default_manager.create_for(user, **fields)


class PageWriteBackend(AngeeHasuraWriteBackend):
    """Write semantics for pages: create belongs to the manager factory."""

    def _create_row(self, info: strawberry.Info, data: dict[str, Any], *, claim: CreationClaim | None = None) -> Any:
        """Create a page in a vault the requesting user can write, claimed before the factory decides."""

        del info
        if claim is not None and (replay := claim()) is not None:
            return replay
        vault = require_instance_for_id(Vault, data["vault"])
        parent = None
        if data.get("parent") is not None:
            parent = require_instance_for_id(Page, data["parent"])
        payload = dict(data)
        payload.pop("vault", None)
        payload.pop("parent", None)
        return Page._default_manager.create_in(vault, parent=parent, **payload)


class VaultContributionWriteBackend(AngeeHasuraWriteBackend):
    """Expose no updates; resolve deletions through the edge's own two-ended authority."""

    def write_target_queryset(self) -> Any:
        """Use the delete permission because a vault contribution is immutable."""

        return cast(Any, self.model).objects.with_action("delete")


_VAULT_EXTENSION_PUBLIC_ID_FIELDS = declared_hasura_write_relation_fields(Vault)
_VAULT_RESOURCE = hasura_model_resource(
    VaultType,
    model=Vault,
    name="vaults",
    filterable=[
        "id",
        "name",
        "is_trashed",
        "updated_at",
        *declared_hasura_resource_fields(Vault, "hasura_filterable_fields"),
    ],
    sortable=["name", "created_at", "updated_at", *declared_hasura_resource_fields(Vault, "hasura_sortable_fields")],
    aggregatable=["id", *declared_hasura_resource_fields(Vault, "hasura_aggregatable_fields")],
    groupable=["updated_at", *declared_hasura_resource_fields(Vault, "hasura_groupable_fields")],
    insertable=[
        "name",
        "description",
        "icon",
        "accent",
        "retrieval_class",
        *declared_hasura_resource_fields(Vault, "hasura_insertable_fields"),
    ],
    updatable=[
        "name",
        "description",
        "icon",
        "accent",
        "retrieval_class",
        *declared_hasura_resource_fields(Vault, "hasura_updatable_fields"),
    ],
    write_backend=VaultWriteBackend(Vault, public_id_fields=_VAULT_EXTENSION_PUBLIC_ID_FIELDS),
)
_PAGE_RESOURCE = hasura_model_resource(
    PageType,
    model=Page,
    name="pages",
    filterable=[
        "id", "vault", "parent", "title", "kind", "is_trashed", "updated_at",
        "navigation_root", "removed_root", "writable",
    ],
    filter_expressions={
        "kind": lambda _rows: Case(
            When(markdown__isnull=True, then=Value(Page.PageKind.FOLDER)),
            default=F("markdown__kind"),
            output_field=CharField(),
        ),
        "navigation_root": lambda rows: cast(PageQuerySet[Any], rows).navigation_root_expression(),
        "removed_root": lambda rows: cast(PageQuerySet[Any], rows).navigation_root_expression(removed=True),
        "writable": partial(permission_expression, name="write"),
    },
    sortable=["title", "created_at", "updated_at", "trashed_at"],
    aggregatable=["id"],
    groupable=["vault", "vault__name", "updated_at"],
    insertable=["vault", "parent", "title", "icon"],
    updatable=["title", "icon", "parent"],
    field_id_decode={
        "vault": public_pk_decoder(Vault),
        "parent": public_pk_decoder(Page),
    },
    write_backend=PageWriteBackend(Page, public_id_fields=("parent",)),
    subtitle=DataResourceSubtitleMetadata(word_count="markdown.word_count"),
)
_VAULT_CONTRIBUTION_RESOURCE = hasura_model_resource(
    VaultContributionType,
    model=VaultContribution,
    name="vault_contributions",
    filterable=["id", "source", "destination", "updated_at"],
    sortable=["created_at", "updated_at"],
    aggregatable=["id"],
    groupable=["source", "destination"],
    insertable=[],
    updatable=[],
    insert=False,
    update=False,
    field_id_decode={
        "source": public_pk_decoder(Vault),
        "destination": public_pk_decoder(Vault),
    },
    write_backend=VaultContributionWriteBackend(
        VaultContribution,
        public_id_fields=("source", "destination"),
    ),
)


def _record_for_binding(
    model_label: str,
    record_id: PublicID,
    *,
    write: bool = False,
) -> Any | None:
    """Resolve an arbitrary REBAC record through the ambient actor's row scope."""

    try:
        model = apps.get_model(str(model_label).strip())
    except LookupError, ValueError:
        return None
    if model_resource_type(model) is None:
        return None
    queryset = model.objects.for_write() if write else None
    return instance_from_public_id(model, str(record_id), queryset=queryset)


def _knowledge_for_binding(
    input: RecordBindingInput,
    *,
    write: bool = False,
) -> tuple[Any | None, Any | None]:
    """Resolve exactly one Page/Vault owner through the ambient actor's row scope."""

    if (input.page is None) == (input.vault is None):
        raise ValueError("Exactly one of page or vault is required.")
    if input.page is not None:
        queryset = Page.objects.for_write() if write else None
        return require_instance_for_id(Page, input.page, queryset=queryset), None
    vaults = Vault.objects.for_write() if write else None
    return None, require_instance_for_id(Vault, cast(PublicID, input.vault), queryset=vaults)


@strawberry.type
class KnowledgeQuery:
    """Knowledge content queries that span the page/body join."""

    @strawberry.field(name="knowledge_vault_for_resource")
    def vault_for_resource(self, reference: str) -> VaultType:
        """Resolve a declared notes destination through the resource ledger."""

        return cast(VaultType, Vault.objects.for_resource(reference))

    @strawberry.field(description=(
        "Return each matching page's best passage where its backend supplies one. "
        f"Without a vault, search the first {MAX_SEARCH_VAULTS} readable vaults in name and id order."
    ))
    def search_passages(
        self,
        info: strawberry.Info,
        query: str,
        vault: PublicID | None = None,
        first: int = 20,
    ) -> RetrievalResultType:
        rows = Vault.objects.all()
        if vault is not None:
            target = require_instance_for_id(Vault, vault)
            rows = rows.filter(pk=target.pk)
        return RetrievalResultType.project(rows.search_passages(query, first=first), info)

    @strawberry.field(description=(
        "Search a selected readable vault. "
        f"Without a vault, search the first {MAX_SEARCH_VAULTS} readable vaults in name and id order."
    ))
    def search_pages(
        self,
        info: strawberry.Info,
        query: str,
        vault: PublicID | None = None,
        first: int = 20,
    ) -> list[PageType]:
        rows = Vault.objects.all()
        if vault is not None:
            target = require_instance_for_id(Vault, vault)
            rows = rows.filter(pk=target.pk)
        ranked = rows.search_pages(query, first=first)
        # Backends own ranking; the selected Page projection owns native hints.
        selected = optimize(Page.objects.filter(pk__in=[page.pk for page in ranked]), info)
        pages = {page.pk: page for page in selected}
        return cast("list[PageType]", [
            pages[page.pk] if page.pk in pages else redacted_reference(Page, page.pk, actor=current_actor())
            for page in ranked
        ])

    @strawberry.field(name="record_knowledge_bindings")
    def record_knowledge_bindings(
        self,
        model_label: str,
        record_id: PublicID,
        role: str | None = None,
    ) -> list[RecordBindingType]:
        """Return Page/Vault references bound to one actor-readable record."""

        record = _record_for_binding(model_label, record_id)
        if record is None:
            return []
        return cast(
            "list[RecordBindingType]",
            list(RecordBinding._default_manager.for_record(record, role=role)),
        )

    @strawberry.field(name="record_knowledge_can_bind")
    def record_knowledge_can_bind(self, model_label: str, record_id: PublicID) -> bool:
        """Report whether the record's type carries bindings and the actor writes it.

        Page writes remain independent.
        """

        record = _record_for_binding(model_label, record_id)
        return record is not None and RecordBinding.declares_target(type(record)) and bool(record.has_access("write"))

    @strawberry.field(name="page_record_bindings")
    def page_record_bindings(
        self,
        page: PublicID,
        role: str | None = None,
    ) -> list[RecordBindingType]:
        """Return actor-readable target references bound from one readable page."""

        source = require_instance_for_id(Page, page)
        return cast(
            "list[RecordBindingType]",
            list(RecordBinding._default_manager.for_knowledge(source, role=role)),
        )

    @strawberry.field(name="vault_record_bindings")
    def vault_record_bindings(
        self,
        vault: PublicID,
        role: str | None = None,
    ) -> list[RecordBindingType]:
        """Return actor-readable target references bound from one readable vault."""

        source = require_instance_for_id(Vault, vault)
        return cast(
            "list[RecordBindingType]",
            list(RecordBinding._default_manager.for_knowledge(source, role=role)),
        )


@strawberry.type
class KnowledgeMutation:
    """Vault, binding and markdown writes owned by knowledge."""

    @strawberry.mutation(name="create_vault_from")
    @action_guard("Could not create the vault from this template.", errors=(UnsupportedPageKindError,))
    def create_vault_from(
        self,
        info: strawberry.Info,
        template: PublicID,
        name: str,
        owned: bool = True,
        idempotency_key: str | None = None,
    ) -> ActionResult:
        """Clone a readable template, optionally ownerless and replay-safe."""

        session_user(info)
        # Decode only identity: the manager resolves replay before reading the template.
        field = cast(SqidField, Vault._meta.get_field("sqid"))
        source = Vault(pk=field.public_id_to_value(template))
        vault = Vault._default_manager.create_from(
            source,
            name=name,
            owned=owned,
            idempotency_key=idempotency_key,
        )
        return ActionResult(ok=True, message="Vault created.", id=require_public_id(Vault, vault.pk))

    @strawberry.mutation(name="create_page")
    def create_page(self, vault: PublicID, title: str, kind: str = "note", parent: PublicID | None = None) -> PageType:
        """Create the requested concrete page through its vault-owned preflight."""

        vault_row = require_instance_for_id(Vault, vault)
        parent_row = require_instance_for_id(Page, parent) if parent is not None else None
        return cast(PageType, Page._default_manager.create_in(vault_row, title=title, kind=kind, parent=parent_row))

    @strawberry.mutation(name="bind_knowledge_record")
    def bind_knowledge_record(self, input: RecordBindingInput) -> RecordBindingType:
        """Idempotently bind one writable Page/Vault to one writable record."""

        page, vault = _knowledge_for_binding(input, write=True)
        target = _record_for_binding(input.model_label, input.record_id, write=True)
        if target is None:
            raise ValueError("Record not found.")
        return cast(
            RecordBindingType,
            RecordBinding._default_manager.upsert(
                page=page,
                vault=vault,
                target=target,
                role=input.role,
            ),
        )

    @strawberry.mutation(name="create_record_note")
    def create_record_note(
        self, model_label: str, record_id: PublicID, vault: PublicID, body: str,
        role: str = RecordBindingManager.DEFAULT_ROLE, idempotency_key: str | None = None,
    ) -> RecordBindingType:
        """Create the page, body and binding through one transactional owner."""

        target = _record_for_binding(model_label, record_id, write=True)
        if target is None:
            raise ValueError("Record not found.")
        return cast(RecordBindingType, RecordBinding.objects.create_note(
            target=target, vault=require_instance_for_id(Vault, vault), body=body,
            role=role, idempotency_key=idempotency_key,
        ))

    @strawberry.mutation(name="unbind_knowledge_record")
    def unbind_knowledge_record(self, input: RecordBindingInput) -> bool:
        """Remove one Page/Vault-to-record role key if it exists."""

        page, vault = _knowledge_for_binding(input, write=True)
        target = _record_for_binding(input.model_label, input.record_id, write=True)
        if target is None:
            raise ValueError("Record not found.")
        RecordBinding._default_manager.unbind(
            page=page,
            vault=vault,
            target=target,
            role=input.role,
        )
        return True

    @strawberry.mutation(name="update_page_body")
    def update_page_body(
        self,
        page: PublicID,
        body: str,
        expected_hash: Annotated[
            str | None,
            strawberry.argument(name="expected_hash"),
        ] = None,
        title: str | None = None,
        expected_revision: Annotated[
            int | None, strawberry.argument(name="expected_revision"),
        ] = None,
    ) -> PageBodyPayload:
        """Write a markdown body and optional title atomically with a stale guard."""

        target = require_instance_for_id(Page, page)
        return _markdown_write_payload(
            lambda: MarkdownPage._default_manager.write_body(
                target, body, expected_hash=expected_hash, title=title, expected_revision=expected_revision,
            )
        )

    @strawberry.mutation(name="patch_page_section")
    def patch_page_section(
        self,
        page: PublicID,
        heading_path: list[str],
        op: SectionOp,
        content: str,
        expected_hash: Annotated[
            str | None,
            strawberry.argument(name="expected_hash"),
        ] = None,
    ) -> PageBodyPayload:
        """Replace/append/prepend the section at ``heading_path`` in a page body.

        Mirrors :meth:`update_page_body`: same ``PublicID`` resolution, same
        :class:`PageBodyPayload`, same CAS via ``expected_hash``; the splice is
        a fail-fast structured edit (``SECTION_NOT_FOUND``/``AMBIGUOUS_MATCH``).
        """

        target = require_instance_for_id(Page, page)
        return _markdown_write_payload(
            lambda: MarkdownPage._default_manager.patch_section(
                target, heading_path, op.value, content, expected_hash=expected_hash
            )
        )

    @strawberry.mutation(name="replace_page_text")
    def replace_page_text(
        self,
        page: PublicID,
        old: str,
        new: str,
        expected_hash: Annotated[
            str | None,
            strawberry.argument(name="expected_hash"),
        ] = None,
    ) -> PageBodyPayload:
        """Replace the single occurrence of ``old`` with ``new`` in a page body.

        Mirrors :meth:`update_page_body`; uniqueness is enforced by the markdown
        owner, so a non-unique or absent target fails fast with
        ``AMBIGUOUS_MATCH``/``SECTION_NOT_FOUND`` before any write.
        """

        target = require_instance_for_id(Page, page)
        return _markdown_write_payload(
            lambda: MarkdownPage._default_manager.replace_unique(target, old, new, expected_hash=expected_hash)
        )

    @strawberry.mutation(name="append_to_page")
    def append_to_page(
        self,
        page: PublicID,
        content: str,
        expected_hash: Annotated[
            str | None,
            strawberry.argument(name="expected_hash"),
        ] = None,
    ) -> PageBodyPayload:
        """Append ``content`` to the end of a page body.

        Mirrors :meth:`update_page_body`: same ``PublicID`` resolution, same
        :class:`PageBodyPayload`, same CAS via ``expected_hash``; the markdown
        owner joins ``content`` one blank line after the body (no markdown
        re-rendered), so the section seam stays consistent.
        """

        target = require_instance_for_id(Page, page)
        return _markdown_write_payload(
            lambda: MarkdownPage._default_manager.append(target, content, expected_hash=expected_hash)
        )


@strawberry_django.type(Page, name="PageType", extend=True)
class PageTags(TaggedNode):
    """Console-only tags on a page; the public page node stays unchanged."""


_KNOWLEDGE_SCHEMA_BUCKET = {
    "query": [
        KnowledgeQuery,
        _VAULT_RESOURCE.query,
        _PAGE_RESOURCE.query,
        _VAULT_CONTRIBUTION_RESOURCE.query,
    ],
    "mutation": [
        KnowledgeMutation,
        _VAULT_RESOURCE.mutation,
        _PAGE_RESOURCE.mutation,
        _VAULT_CONTRIBUTION_RESOURCE.mutation,
    ],
    "types": [
        VaultType,
        PageType,
        VaultContributionType,
        RecordBindingType,
        RecordBindingInput,
        MarkdownPageType,
        OutlineEntryType,
        BacklinkType,
        PageBodyPayload,
        *_VAULT_RESOURCE.types,
        *_PAGE_RESOURCE.types,
        *_VAULT_CONTRIBUTION_RESOURCE.types,
    ],
}


def related_counts() -> tuple[RelatedCount, ...]:
    """A record's bound pages, and a page's bound records and backlinks, as their groups list them."""

    return (
        RelatedCount("knowledge.pages", RecordBinding._default_manager.pages_for_record),
        RelatedCount("knowledge.bound-to", RecordBinding._default_manager.for_knowledge, target="knowledge.Page"),
        RelatedCount("knowledge.backlinks", Link._default_manager.backlinks_to, target="knowledge.Page"),
    )


schemas = {
    "public": {
        **_KNOWLEDGE_SCHEMA_BUCKET,
    },
    "console": {
        **_KNOWLEDGE_SCHEMA_BUCKET,
        "subscription": [
            changes(Page, field="pageChanged"),
            changes(MarkdownPage, field="markdownPageChanged"),
            changes(RecordBinding, field="knowledgeRecordBindingChanged"),
            changes(VaultContribution, field="knowledgeVaultContributionChanged"),
        ],
        "type_extensions": [PageTags],
        "input_extensions": tags_input_extensions(_PAGE_RESOURCE),
    },
}
