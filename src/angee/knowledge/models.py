"""Source models for the knowledge addon.

A :class:`Vault` is the permission and namespace boundary; every
addressable thing inside it is a :class:`Page`. A :class:`MarkdownPage`
is the concrete child for pages with a versioned markdown body; extension
addons contribute their own child models for other content shapes.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from itertools import batched
from typing import Any, ClassVar, Self, cast

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.signals import post_save
from django.utils import timezone
from django_compose.models import Composable
from rebac import (
    PermissionDenied,
    SubjectRef,
    check_new,
    current_actor,
    generic_target,
    system_context,
    to_subject_ref,
)
from rebac.actors import is_sudo
from rebac.errors import MissingActorError
from rebac.mixins import RebacModelBase
from rebac.resources import model_resource_type

from angee.base.expressions import TextSHA256
from angee.base.fields.implementation import ImplClassField
from angee.base.fields.state import StateField
from angee.base.lineage import concrete_child, concrete_child_accessor, concrete_child_models
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.hierarchy import HierarchyMixin, HierarchyQuerySet
from angee.base.models.identity import instances_from_public_ids, public_id_of
from angee.base.models.locks import OptimisticLockMixin
from angee.base.models.merge_references import MergePolicy
from angee.base.models.ownership import OwnerMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.models.trash import TrashMixin, TrashQuerySet
from angee.base.permissions import actor_user_id, require_save_allowed, scoped_relation_read
from angee.base.querysets import row_lock_paths, row_lock_queryset
from angee.base.signals import send_created_batch
from angee.knowledge.markdown import MARKDOWN, wikilink_url
from angee.knowledge.markdown import parse_wikilinks as parse_wikilinks
from angee.knowledge.retrieval import MAX_SEARCH_PAGE_SIZE, RetrievalBackend, RetrievalHit, RetrievalResult
from angee.messaging.models import ThreadedModelMixin
from angee.provenance.context import changeset, changeset_model, require_changeset, write_group
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.tags.models import TaggedModel

logger = logging.getLogger(__name__)

MAX_SEARCH_VAULTS = 100

# Slug shaping for heading anchors: drop punctuation, collapse whitespace/
# underscores to single hyphens (GitHub-ish). Anchors are advisory — section
# addressing keys on the heading path, not the slug.
_SLUG_DROP_RE = re.compile(r"[^\w\s-]")
_SLUG_DASH_RE = re.compile(r"[\s_]+")
_SLUG_SQUEEZE_RE = re.compile(r"-+")


@dataclass(frozen=True)
class OutlineEntry:
    """One ATX heading in a markdown body's outline.

    ``line`` is the 0-based source line of the heading in the CRLF-normalized
    body, the coordinate :meth:`MarkdownPage.section_range` slices on.
    """

    level: int
    text: str
    slug: str
    line: int


@dataclass(frozen=True)
class MarkdownSection:
    """One outline span in original characters, with its inclusive subtree lines."""

    start: int
    end: int
    heading_path: tuple[str, ...]
    line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class ContributionPageRevision:
    """Serializable page-owned acceptance token returned by the contribution owner."""

    page: str
    revision: int
    title: str
    source_vault: str

    def as_state(self) -> dict[str, str | int]:
        """Return the complete state the copy owner accepts later."""

        return {
            "page": self.page,
            "revision": self.revision,
            "title": self.title,
            "source_vault": self.source_vault,
        }

    @classmethod
    def from_state(cls, value: Mapping[str, Any]) -> Self:
        """Validate retained workflow state at the owner boundary."""

        try:
            page = value["page"]
            revision = value["revision"]
            title = value["title"]
            source_vault = value["source_vault"]
        except KeyError as error:
            raise ValidationError("The retained contribution is incomplete.") from error
        if (
            not isinstance(page, str)
            or not page
            or not isinstance(revision, int)
            or not isinstance(title, str)
            or not isinstance(source_vault, str)
            or not source_vault
        ):
            raise ValidationError("The retained contribution is invalid.")
        return cls(page=page, revision=revision, title=title, source_vault=source_vault)


class VaultQuerySet[VaultT: Vault](TrashQuerySet[VaultT], AngeeHistoryQuerySet[VaultT]):
    """Actor-scoped vault reads and search helpers."""

    def search_pages(self, query: str, *, first: int = 20) -> list[Any]:
        """Project ranked hits to the existing page-only search surface."""

        return [hit.page for hit in self.search_passages(query, first=first).hits]

    def search_passages(self, query: str, *, first: int = 20) -> RetrievalResult:
        """Search at most 100 readable vaults, once per selected backend class.

        Vault name/id order bounds the work set. Backend-key order is stable;
        each backend owns ranking within its group and the page budget is total.
        """
        limit = max(0, min(first, MAX_SEARCH_PAGE_SIZE))
        if not limit:
            return RetrievalResult()
        groups: dict[str, list[Any]] = {}
        for vault in self.untrashed().scoped().order_by("name", "sqid")[:MAX_SEARCH_VAULTS]:
            groups.setdefault(vault.retrieval_class, []).append(vault)
        field = self.model.retrieval_class.field
        hits: list[RetrievalHit] = []
        failures = []
        for key, vaults in sorted(groups.items()):
            remaining = limit - len(hits)
            implementation = field.resolve_class(key)
            result = implementation.search_many(vaults, query, first=remaining)
            hits.extend(result.hits[:remaining])
            failures.extend(result.failures)
            if len(hits) == limit:
                break
        return RetrievalResult(hits=[replace(hit, rank=rank) for rank, hit in enumerate(hits, 1)], failures=failures)


_VaultManagerBase = AngeeHistoryManager.from_queryset(VaultQuerySet)


class VaultManager[VaultT: Vault](_VaultManagerBase[VaultT]):
    """Factories for actor-owned vault writes."""

    def for_resource(self, reference: str) -> VaultT:
        """Resolve a declared resource identity to its current readable, live vault."""

        ledger = apps.get_model("resources", "Resource")
        target = ledger.objects.resolve(reference, model=self.model)
        vault = self.untrashed().filter(pk=target.pk).first()
        if vault is None:
            raise ValueError("The notes vault is unavailable.")
        return vault

    def create_for(self, owner: Any, **fields: Any) -> VaultT:
        """Create a vault owned by ``owner`` after the REBAC create preflight.

        ``owner`` must be the acting user — ownership on behalf of someone
        else is refused so the row the gate authorized is the row written.
        """

        actor = current_actor()
        resource_type = model_resource_type(self.model)
        if actor is None:
            raise MissingActorError(f"Creating {resource_type or self.model._meta.label_lower} requires an actor.")
        if resource_type is None or not check_new(
            subject=actor,
            action="create",
            resource_type=resource_type,
        ).allowed:
            raise PermissionDenied(f"Denied: {actor} cannot create {resource_type or self.model._meta.label_lower}")
        if owner is None or to_subject_ref(owner) != actor:
            raise PermissionDenied(f"Denied: {actor} cannot create a vault owned by {owner!r}")
        return self._create_for_actor(actor, **fields)

    def create_from(
        self,
        template: Vault,
        *,
        name: str,
        owned: bool = True,
        idempotency_key: str | None = None,
    ) -> VaultT:
        """Clone a readable vault's page tree and markdown bodies for the actor.

        Requires vault create and, for a new clone, template read. New identities and attribution
        belong to the actor; grants and record bindings are never copied. Unknown
        page kinds are refused rather than copied without their content.
        ``owned=False`` inserts the clone without an owner. An idempotency key
        belongs to the creating actor, even after ownership is transferred or
        cleared; changing template, name, or ownership intent conflicts. Template
        edits, loss of access, or deletion do not change a completed clone.
        """

        actor = current_actor()
        resource_type = model_resource_type(self.model)
        if actor is None or resource_type is None or not check_new(
            subject=actor,
            action="create",
            resource_type=resource_type,
        ).allowed:
            raise PermissionDenied(f"Denied: {actor} cannot create {resource_type or self.model._meta.label_lower}")
        user_id = actor_user_id(actor)
        if user_id is None:
            raise PermissionDenied("Cloning a vault requires a user actor.")
        claim_values = [template.pk, name, owned]

        def insert() -> VaultT:
            source = self.with_actor(actor).get(pk=template.pk)
            page_model = apps.get_model("knowledge", "Page")
            markdown_model = apps.get_model("knowledge", "MarkdownPage")
            pages = {
                page.pk: page
                for page in (
                    page_model._default_manager.with_actor(actor).filter(vault=source).untrashed().order_by(
                        "pk"
                    ).prefetch_related(
                        *(
                            models.Prefetch(
                                concrete_child_accessor(page_model, child_model),
                                queryset=child_model._base_manager.only(
                                    "pk", *("kind",) if child_model is markdown_model else (),
                                ),
                            )
                            for child_model in concrete_child_models(page_model)
                        )
                    )
                )
            }
            for page in pages.values():
                if page.kind not in (Page.PageKind.NOTE, Page.PageKind.TEMPLATE, Page.PageKind.FOLDER):
                    raise UnsupportedPageKindError(f"Cannot clone pages of kind {page.kind!r}.")
            bodies = list(markdown_model._default_manager.with_actor(actor).filter(pk__in=pages))
            if {body.pk for body in bodies} != {
                page.pk for page in pages.values() if page.kind != Page.PageKind.FOLDER
            }:
                raise UnsupportedPageKindError("Cannot clone a page whose content is unavailable.")
            vault = self._create_for_actor(
                actor,
                owned=owned,
                name=name,
                description=source.description,
                icon=source.icon,
                accent=source.accent,
                retrieval_class=source.retrieval_class,
            )
            copies = page_model._default_manager._copy_tree_in(vault, pages, actor=actor)
            markdown_model._default_manager._copy_bodies(bodies, copies, actor=actor)
            return vault

        claim_boundary = changeset(fresh=True) if idempotency_key is not None else nullcontext()
        with claim_boundary, transaction.atomic():
            if idempotency_key is not None:
                vault = changeset_model().objects.claim_created(
                    f"knowledge.vault.clone:{user_id}",
                    idempotency_key,
                    values=claim_values,
                    model=self.model,
                    unavailable=ValidationError(
                        {"idempotency_key": "The claimed clone result is unavailable."},
                    ),
                )
                if vault is not None:
                    return vault.with_actor(actor)
            vault = insert()
            if idempotency_key is not None:
                require_changeset().record_created(vault)
            return vault.with_actor(actor)

    def _create_for_actor(self, actor: SubjectRef, *, owned: bool = True, **fields: Any) -> VaultT:
        """Persist a vault after its caller's create preflight."""

        owner_id = actor_user_id(actor)
        if owner_id is None:
            raise PermissionDenied("An actor-owned vault requires a user actor.")
        vault = self.model(
            owner_id=owner_id if owned else None,
            created_by_id=owner_id,
            updated_by_id=owner_id,
            **fields,
        )
        vault.full_clean()
        if owned:
            vault.sudo(reason="knowledge.vault.create").save()
        else:
            # Native bulk insertion bypasses OwnerMixin's insert default.
            # Notify lifecycle subscribers within the captured write's group.
            with write_group():
                self.sudo(reason="knowledge.vault.clone").bulk_create([vault])
                post_save.send(
                    sender=self.model, instance=vault, created=True, raw=False, using=self.db, update_fields=None,
                )
        return vault.with_actor(actor)


class Vault(OwnerMixin, TrashMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """Top-level page container; the permission and namespace boundary.

    Trashing a vault withholds its pages while retaining their independent trash
    flags, so restoring the vault never restores a separately removed page. Ownership can be
    transferred or cleared without changing attribution; deleting a user clears
    ownership and retains their vaults. Whoever may ``share`` the vault manages
    direct viewer and contributor shares. Vault contributions are separate
    two-ended edges; editor and role reach stay administrative.
    """

    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}

    PEOPLE: ClassVar[str] = "knowledge.vault_people"
    """The resource handle of the people vault, provisioned by knowledge's install tier (``for_resource``).

    One unowned vault holds a folder page per person (:meth:`RecordBindingManager.party_folder`). Its readers and
    writers are a vault's own; nobody reads it until a deployment grants it, but its administrators.
    """

    sqid_prefix = "vlt_"
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    icon = models.CharField(max_length=64, blank=True, default="")
    accent = models.CharField(max_length=32, blank=True, default="")
    retrieval_class = ImplClassField(RetrievalBackend,
        default="lexical",
    )
    """Registry key for the retrieval backend this vault searches through."""

    objects = VaultManager()

    class Meta:
        """Django model options."""

        abstract = True
        ordering = ("name", "sqid")
        rebac_resource_type = "knowledge/vault"
        constraints: ClassVar[list[models.BaseConstraint] | tuple[models.BaseConstraint, ...]] = (
            models.UniqueConstraint(fields=("owner", "name"), name="uniq_knowledge_vault_owner_name"),
        )

    def __str__(self) -> str:
        """Return the vault name for Django displays."""

        return self.name

    @property
    def retrieval(self) -> RetrievalBackend:
        """Return the retrieval backend this vault's ``retrieval_class`` selects.

        The vault is both the search namespace and the per-namespace selection
        point: ``retrieval_class`` names the backend (default ``lexical``) and this
        binds it, mirroring ``InferenceProvider.backend``.
        """

        return type(self).retrieval_class.field.resolve_class(self.retrieval_class)(self)

    def clean(self) -> None:
        super().clean()
        self.retrieval.validate_selection(self)


class VaultContributionManager[ContributionT: VaultContribution](AngeeHistoryManager[ContributionT]):
    """Own two-ended vault contribution edges under their native permissions."""

    def offer_many(self, sources: Iterable[Vault], destination: Vault) -> tuple[ContributionT, ...]:
        """Create every source-to-destination edge atomically in primary-key lock order."""

        actor = current_actor()
        if actor is None:
            raise MissingActorError("Offering a vault contribution requires an actor.")
        proposed = tuple({source.pk: source for source in sources}.values())
        if destination.pk is None or any(source.pk is None for source in proposed):
            raise ValidationError("A vault contribution requires saved vaults.")
        if any(source.pk == destination.pk for source in proposed):
            raise ValidationError("A vault cannot contribute to itself.")
        vault_model = self.model._meta.apps.get_model("knowledge", "Vault")
        wanted = {destination.pk, *(source.pk for source in proposed)}
        with transaction.atomic():
            locked = {
                vault.pk: vault
                for vault in (
                    vault_model.objects.with_actor(actor)
                    .untrashed()
                    .select_for_update(no_key=True, of=row_lock_paths(vault_model))
                    .filter(pk__in=wanted)
                    .order_by("pk")
                )
            }
            if set(locked) != wanted:
                raise ValidationError("A source or destination vault is unavailable.")
            locked_destination = locked[destination.pk]
            try:
                locked_destination.with_actor(actor).require_access('write')
            except PermissionDenied as error:
                raise ValidationError("Choose a destination folder you may contribute to.") from error
            contributions = []
            for source in proposed:
                locked_source = locked[source.pk]
                try:
                    locked_source.with_actor(actor).require_access("share")
                except PermissionDenied as error:
                    raise ValidationError(
                        f"Sharing {locked_source.name!r} is required before its pages can be contributed."
                    ) from error
                contribution, _created = self.get_or_create(
                    source=locked_source,
                    destination=locked_destination,
                )
                contributions.append(contribution)
            return tuple(contributions)

    def end(self, *, source: Vault, destination: Vault) -> int:
        """End one edge through its own two-sided delete permission."""

        deleted, _by_model = self.filter(source=source, destination=destination).delete()
        return deleted


class VaultContribution(HistoryMixin, AuditMixin, AngeeDataModel, concrete=True):
    """Standing edge that lets a destination's active-person writers read a source vault."""

    history_revert_permission = "delete"
    sqid_prefix = "vcn_"
    source = models.ForeignKey(
        "knowledge.Vault",
        on_delete=models.CASCADE,
        related_name="outgoing_contributions",
    )
    destination = models.ForeignKey(
        "knowledge.Vault",
        on_delete=models.CASCADE,
        related_name="incoming_contributions",
    )

    objects = VaultContributionManager()

    class Meta:
        """Django model options for two-ended vault contributions."""

        abstract = True
        ordering = ("source", "destination", "sqid")
        rebac_resource_type = "knowledge/vault_contribution"
        constraints = (
            models.UniqueConstraint(
                fields=("source", "destination"),
                name="uq_knowledge_vault_contribution_ends",
            ),
            models.CheckConstraint(
                condition=~models.Q(source=models.F("destination")),
                name="ck_knowledge_vault_contribution_distinct",
            ),
        )

    def clean(self) -> None:
        """Refuse a self-edge before the database constraint does."""

        super().clean()
        if self.source_id == self.destination_id:
            raise ValidationError("A vault cannot contribute to itself.")

    def __str__(self) -> str:
        """Return the two stored endpoints without dereferencing a gated vault."""

        return f"{self.source_id} → {self.destination_id}"


class PageQuerySet[PageT: Page](HierarchyQuerySet[PageT], TrashQuerySet[PageT], AngeeHistoryQuerySet[PageT]):
    """Actor-scoped page reads; ``untrashed()`` is every page's default surface."""

    def navigation_root_expression(self, *, removed: bool = False) -> models.Expression:
        """A visible tree root has no readable parent in the same trash state."""

        parents = self._related_pages(trashed=removed)
        return ~models.Exists(parents.filter(pk=models.OuterRef("parent_id")))

    def has_children_expression(self) -> models.Exists:
        """Whether the actor can expand this page to an untrashed child."""

        children = self._related_pages(trashed=False)
        return models.Exists(children.filter(parent_id=models.OuterRef("pk")))

    def _related_pages(self, *, trashed: bool) -> Self:
        """Scoped pages in one trash state, read through the shared relation policy."""

        pages = cast(Self, scoped_relation_read(self.model, self))
        return pages.trashed() if trashed else pages.untrashed()

_PageManagerBase = AngeeHistoryManager.from_queryset(PageQuerySet)


class PageManager[PageT: Page](_PageManagerBase[PageT]):
    """Factories for actor-scoped page writes."""

    def create_in(self, vault: Any, *, created_at: datetime | None = None, **fields: Any) -> PageT:
        """Create a page in ``vault`` after the REBAC create preflight.

        An owner that makes the page from a source's text passes ``created_at``,
        when the source says it was written, and the insert keeps it
        (``TimestampMixin.stamp_created_at``); a page made without one stamps
        its insert. The preflight evaluates the schema's
        ``create = vault->write`` with the relations the new row would carry, so only actors who can write
        the vault may add pages to it. Without an actor, inside a system
        context (an import), the page is system work: no preflight, and no
        author. A parent from another vault is
        refused — the vault is the permission boundary, and a foreign
        parent would extend ``parent->read``/``parent->write`` across it.
        """

        if "copied_from" in fields or "copied_from_id" in fields:
            raise ValueError("Page copy provenance is set only by the contribution copy owner.")
        return self._create_in(vault, created_at=created_at, **fields)

    def create_markdown_pages(
        self,
        vault: Vault,
        *,
        parent: Page | None,
        pages: Iterable[tuple[str, str]],
    ) -> tuple[PageT, ...]:
        """Validate and create one ordered Markdown batch, or create none."""

        actor = current_actor()
        if actor is None and not is_sudo():
            raise MissingActorError("Creating knowledge pages requires an actor.")
        prepared = tuple(pages)
        vault_model = self.model._meta.apps.get_model("knowledge", "Vault")
        vault_rows = vault_model.objects.with_actor(actor) if actor is not None else vault_model.system_queryset()
        page_rows = self.with_actor(actor) if actor is not None else self.all()
        with transaction.atomic():
            locked_vault = (
                vault_rows.untrashed()
                .select_for_update(no_key=True, of=row_lock_paths(vault_model))
                .filter(pk=vault.pk)
                .first()
            )
            if locked_vault is None:
                raise PermissionDenied("The destination vault is absent or inaccessible.")
            locked_parent = None
            if parent is not None:
                locked_parent = (
                    page_rows.untrashed()
                    .select_for_update(no_key=True, of=row_lock_paths(self.model))
                    .filter(pk=parent.pk)
                    .first()
                )
                if locked_parent is None:
                    raise PermissionDenied("The destination folder is absent or inaccessible.")
                if locked_parent.kind != self.model.PageKind.FOLDER:
                    raise ValidationError("Knowledge pages can only be filed in a folder.")
                if locked_parent.vault_id != locked_vault.pk:
                    raise ValidationError("The destination folder belongs to another vault.")
            title_field = self.model._meta.get_field("title")
            for title, _body in prepared:
                title_field.clean(title, None)
            self.require_titles_available(locked_vault, (title for title, _body in prepared))
            return tuple(
                self._create_in(
                    locked_vault,
                    parent=locked_parent,
                    title=title,
                    body=body,
                )
                for title, body in prepared
            )

    def _create_in(
        self,
        vault: Any,
        *,
        created_at: datetime | None = None,
        copied_from: Page | None = None,
        **fields: Any,
    ) -> PageT:
        """Persist one page after :meth:`create_in` or the contribution copy verb admits it."""

        parent = fields.get("parent")
        if parent is not None and parent.vault_id != vault.pk:
            raise ValueError("Page parent must belong to the same vault.")
        actor = current_actor()
        if actor is None and not is_sudo():
            raise MissingActorError("Creating a knowledge page requires an actor.")
        relationships = {"vault": (to_subject_ref(vault),)}
        if parent is not None:
            relationships["parent"] = (to_subject_ref(parent),)
        resource_type = model_resource_type(self.model)
        if actor is not None and (
            resource_type is None
            or not check_new(
                subject=to_subject_ref(actor),
                action="create",
                resource_type=resource_type,
                relationships=relationships,
            ).allowed
        ):
            raise PermissionDenied(f"Denied: {actor} cannot create {resource_type or 'knowledge/page'}")
        kind = fields.pop("kind", self.model.PageKind.NOTE)
        page_model: type[Page] = self.model
        if kind != self.model.PageKind.FOLDER:
            if kind not in (self.model.PageKind.NOTE, self.model.PageKind.TEMPLATE):
                raise ValueError(f"Unsupported page kind: {kind!r}")
            page_model = self.model._meta.apps.get_model("knowledge", "MarkdownPage")
            fields["kind"] = kind
        if copied_from is not None:
            fields["copied_from"] = copied_from
        # The create preflight above authorizes this instance. Carry that verdict
        # through native constraint validation as well as persistence.
        page = page_model(vault=vault, **fields).stamp_created_at(created_at).sudo(reason="knowledge.page.create")
        page.full_clean()
        try:
            # A concurrent insert decides the title race. Its savepoint keeps the
            # caller's contribution/file transaction usable for a readable refusal.
            with transaction.atomic():
                page.save()
        except IntegrityError as error:
            if self.model._base_manager.filter(
                vault=vault,
                title=page.title,
                is_trashed=False,
            ).exists():
                raise self._title_conflict_error() from error
            raise
        created = self.model._base_manager.get(pk=page.pk)
        return created.with_actor(actor) if actor is not None else created

    def require_titles_available(self, vault: Any, titles: Iterable[str]) -> None:
        """Refuse duplicate or live, actor-readable titles before a multi-page write.

        The database constraint remains authoritative for races. This preflight
        gives an actor who reads the vault one page-owned, reader-safe refusal
        before an orchestrator starts creating a batch.
        """

        actor = current_actor()
        if actor is None and not is_sudo():
            raise MissingActorError("Checking knowledge page titles requires an actor.")
        ordered = tuple(titles)
        seen: set[str] = set()
        repeated = None
        for title in ordered:
            if title in seen:
                repeated = title
                break
            seen.add(title)
        if repeated is not None:
            raise ValidationError(f"More than one page being added is titled {repeated!r}.")
        rows = self.with_actor(actor) if actor is not None else self.all()
        taken = set(
            rows.untrashed()
            .filter(vault=vault, title__in=ordered)
            .values_list("title", flat=True)
        )
        if taken:
            conflict = next(title for title in ordered if title in taken)
            raise self._title_conflict_error(title=conflict)

    def _title_conflict_error(self, *, title: str | None = None) -> ValidationError:
        """Return the page title constraint's reader-safe refusal, naming a known conflict."""

        constraint = next(
            constraint
            for constraint in self.model._meta.apps.get_model("knowledge", "Page")._meta.constraints
            if constraint.name == "uniq_knowledge_page_vault_title"
        )
        message = constraint.violation_error_message
        if message is None:
            raise RuntimeError("The knowledge page title constraint requires a refusal message.")
        if title is not None:
            message = f"A page titled {title!r} already exists in this vault."
        return ValidationError(message)

    def offer_contribution(
        self,
        destination: Page,
        pages: Iterable[Page] = (),
        *,
        contributing_vaults: Iterable[Vault] = (),
    ) -> tuple[ContributionPageRevision, ...]:
        """Validate and establish a proposed cross-vault contribution as the current actor.

        With pages, this owns every admission rule and returns their native
        optimistic revisions for later acceptance. With no pages it checks only
        the destination and source-vault conditions, so a workflow can
        refuse an inadmissible destination or unshareable source before doing
        expensive work. Every admitted source gains one idempotent, two-ended
        vault contribution edge to the destination.
        """

        actor = current_actor()
        if actor is None:
            raise MissingActorError("Checking a knowledge contribution requires an actor.")
        try:
            destination.with_actor(actor).require_access('write')
        except PermissionDenied as error:
            raise ValidationError("Choose a destination folder you may contribute to.") from error
        if destination.kind != self.model.PageKind.FOLDER:
            raise ValidationError("Knowledge pages can only be contributed to a folder.")

        vault_model = self.model._meta.apps.get_model("knowledge", "Vault")
        destination_vault = vault_model.objects.with_actor(actor).filter(pk=destination.vault_id).first()
        if destination_vault is None:
            raise ValidationError("The contribution destination vault is unavailable.")

        proposed = tuple(pages)
        identities = [page.pk for page in proposed]
        if None in identities or len(identities) != len(set(identities)):
            raise ValidationError("Contribute each saved page only once.")

        source_ids = {vault.pk for vault in contributing_vaults if vault.pk is not None}
        checked: list[ContributionPageRevision] = []
        for page in proposed:
            try:
                page.with_actor(actor).require_access("write")
            except PermissionDenied as error:
                raise ValidationError(
                    f"Page {page.public_id!r} must be a writable Markdown page."
                ) from error
            markdown = page.require_markdown()
            if markdown.vault_id == destination.vault_id:
                raise ValidationError(
                    f"Page {markdown.title!r} is already in the destination vault and needs no contribution."
                )
            source_ids.add(markdown.vault_id)
            checked.append(ContributionPageRevision(
                page=public_id_of(markdown),
                revision=markdown.revision,
                title=markdown.title,
                source_vault=vault_model.public_id_from_pk(markdown.vault_id),
            ))

        sources = {
            vault.pk: vault
            for vault in vault_model.objects.with_actor(actor).untrashed().filter(pk__in=source_ids).order_by("pk")
        }
        if set(sources) != source_ids:
            raise ValidationError("A contributing vault is unavailable.")
        if checked:
            self.require_titles_available(destination_vault, (item.title for item in checked))
        edge_model = self.model._meta.apps.get_model("knowledge", "VaultContribution")
        edge_model.objects.offer_many((sources[source_id] for source_id in sorted(source_ids)), destination_vault)
        return tuple(checked)

    def copy_contribution(
        self,
        destination: Page | str,
        expected: Iterable[ContributionPageRevision | Mapping[str, Any]],
    ) -> tuple[PageT, ...]:
        """Copy unchanged contributed pages into a locked destination folder.

        The current actor is the accepter. One transaction locks every involved
        page in primary-key order, compares the page-owned revision, and creates
        ordinary destination pages carrying their nullable ``copied_from`` origin.
        """

        actor = current_actor()
        if actor is None:
            raise MissingActorError("Copying a knowledge contribution requires an actor.")
        expected_pages = tuple(
            item if isinstance(item, ContributionPageRevision) else ContributionPageRevision.from_state(item)
            for item in expected
        )
        destination_id = public_id_of(destination) if isinstance(destination, models.Model) else destination
        wanted = (destination_id, *(item.page for item in expected_pages))
        with transaction.atomic():
            locked = instances_from_public_ids(
                self.model,
                wanted,
                queryset=(
                    self.with_actor(actor)
                    .untrashed()
                    .select_for_update(no_key=True, of=row_lock_paths(self.model))
                    .order_by("pk")
                ),
            )
            locked_destination = locked.get(destination_id)
            if locked_destination is None:
                raise PermissionDenied("The destination folder is absent or inaccessible to the answerer.")
            if locked_destination.kind != self.model.PageKind.FOLDER:
                raise ValidationError("The contribution destination is no longer a folder.")

            sources = []
            for item in expected_pages:
                source = locked.get(item.page)
                if source is None:
                    raise PermissionDenied(
                        f"Contributed page {item.title!r} is absent or inaccessible to the answerer."
                    )
                if source.revision != item.revision:
                    raise ValidationError(
                        f"Page {item.title!r} changed after the request; contribute it again."
                    )
                sources.append(source.require_markdown())

            vault_model = self.model._meta.apps.get_model("knowledge", "Vault")
            destination_vault = vault_model.objects.with_actor(actor).filter(
                pk=locked_destination.vault_id
            ).first()
            if destination_vault is None:
                raise PermissionDenied("The destination vault is absent or inaccessible to the answerer.")
            self.require_titles_available(destination_vault, (source.title for source in sources))
            return tuple(
                self._create_in(
                    destination_vault,
                    parent=locked_destination,
                    title=source.title,
                    icon=source.icon,
                    body=source.body,
                    kind=source.kind,
                    copied_from=source,
                )
                for source in sources
            )

    def _copy_tree_in(
        self, vault: Vault, pages: Mapping[Any, Page], *, actor: SubjectRef,
    ) -> dict[Any, PageT]:
        """Copy template pages within the authorized vault-cloning transaction.

        The clone owner supplies actor-readable source pages. Their unchanged
        scalar values retain source validation. The hierarchy owner inserts the
        tree level by level and derives each path (``create_forest``), recording
        each page's creation once; lifecycle subscribers then hear of each page.
        A cloned tree is a copy, not authored pages: nobody is made to follow them.
        """

        user_id = actor_user_id(actor)
        for page in pages.values():
            if page.parent_id is not None and page.parent_id not in pages:
                raise ValidationError("A template page's parent is unavailable or unreadable in this vault.")
        tree = TopologicalSorter({
            pk: (page.parent_id,) if page.parent_id is not None else ()
            for pk, page in pages.items()
        })
        try:
            order = tuple(tree.static_order())
        except CycleError as error:
            raise ValidationError("Template page parents must form a tree.") from error
        copies: dict[Any, PageT] = {}
        for pk in order:
            source = pages[pk]
            copies[pk] = self.model(
                vault=vault,
                parent=copies.get(source.parent_id),
                title=source.title,
                icon=source.icon,
                created_by_id=user_id,
                updated_by_id=user_id,
            )
        elevated = self.sudo(reason="knowledge.page.clone")
        with write_group():
            elevated.create_forest(list(copies.values()))
            apps.get_model("knowledge", "Link").objects.refresh_targets(copies.values())
            for page in copies.values():
                page.with_actor(actor)
            send_created_batch(
                sender=self.model, instances=copies.values(), using=self.db, knowledge_backlinks_rebuilt=True,
            )
        return copies


class Page(
    OptimisticLockMixin, TaggedModel, ThreadedModelMixin, HierarchyMixin, TrashMixin, AuditMixin, HistoryMixin,
    AngeeDataModel, concrete=True
):
    """Universal addressable content node inside a vault.

    A page owns title and hierarchy. A concrete child owns each content shape;
    a parent row without a child is a folder. Trashing a page trashes every
    page below it with the same stamp, so each stored flag is exact; restoring
    it brings back the pages trashed with it. Trashed pages are withheld from
    readers who cannot delete them and leave their titles free meanwhile.
    """

    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}

    sqid_prefix = "pg_"
    hierarchy_scope_fields = ("vault",)
    binding_fields = ("vault_id", "parent_id")
    binding_move_reasons = ("hierarchy.reparent",)

    class PageKind(models.TextChoices):
        """Built-in page kinds.

        Note and template share the markdown shape and differ only in intent.
        """

        NOTE = "note", "Note"
        FOLDER = "folder", "Folder"
        TEMPLATE = "template", "Template"

    vault = models.ForeignKey(
        "knowledge.Vault",
        on_delete=models.CASCADE,
        related_name="pages",
    )
    # A page's subtree is its content: deleting a folder page deletes the pages
    # below it, where the hierarchy's default protects a parent with children.
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, blank=True, related_name="children")
    copied_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )
    """The source of a contribution copy, cleared whenever that source is deleted."""
    title = models.CharField(max_length=512, db_index=True)
    icon = models.CharField(max_length=64, blank=True, default="")

    objects = PageManager()

    class Meta(HierarchyMixin.Meta):
        """Django model options."""

        abstract = True
        ordering = ("title", "sqid")
        rebac_resource_type = "knowledge/page"
        constraints = (
            models.UniqueConstraint(
                fields=("vault", "title"),
                condition=models.Q(is_trashed=False),
                name="uniq_knowledge_page_vault_title",
                violation_error_message="A page with this title already exists in this vault.",
            ),
        )

    def __str__(self) -> str:
        """Return the page title for Django displays."""

        return self.title

    def require_markdown(self) -> MarkdownPage:
        """Return this page's structural Markdown child or refuse another page kind.

        The caller owns access to the canonical ``Page`` row; the Markdown child
        delegates its permissions to that parent and adds only the content shape.
        """

        markdown_model = self._meta.apps.get_model("knowledge", "MarkdownPage")
        markdown = concrete_child(self, markdown_model)
        if markdown is None:
            raise UnsupportedPageKindError("This page is not a Markdown page.")
        return markdown

    @property
    def wikilink_url(self) -> str:
        """Portable Markdown destination for this page within its own vault."""

        return wikilink_url(self.title)

    @property
    def kind(self) -> str:
        """Project the page's kind from its concrete child."""

        for child_model in concrete_child_models(self._meta.apps.get_model("knowledge", "Page")):
            child = concrete_child(self, child_model)
            if child is not None:
                if child_model is self._meta.apps.get_model("knowledge", "MarkdownPage"):
                    return str(child.kind)
                model_name = child._meta.model_name
                assert model_name is not None
                return model_name
        return str(self.PageKind.FOLDER)

    def clean(self) -> None:
        """Keep live pages out of trashed folders."""

        super().clean()
        if self.parent_id is not None and not self.is_trashed and type(self)._base_manager.filter(
            pk=self.parent_id, is_trashed=True,
        ).exists():
            raise ValidationError({"parent": "Page parent is in the trash."})

    def trash(self, *, reason: str = "") -> None:
        """Trash this page and, with the same stamp, every untrashed page below it."""

        with transaction.atomic():
            super().trash(reason=reason)
            type(self).system_queryset().subtree_of(self).exclude(pk=self.pk).trash(
                reason=self.trash_reason, at=self.trashed_at,
            )

    def restore(self) -> None:
        """Restore this page and the pages below it that were trashed with it.

        Refuses while the containing folder is trashed, and when an untrashed
        page took a restored title meanwhile.
        """

        with transaction.atomic():
            pages = type(self).system_queryset(lock=("self",))
            if self.parent_id is not None and pages.filter(pk=self.parent_id, is_trashed=True).exists():
                raise ValidationError({"parent": "Restore the folder that contains this page first."})
            together = pages.subtree_of(self).exclude(pk=self.pk).filter(trashed_at=self.trashed_at).trashed()
            titles = [self.title, *together.values_list("title", flat=True)]
            if pages.filter(vault_id=self.vault_id, title__in=titles).untrashed().exists():
                raise ValidationError({"title": "Another page in this vault already uses a restored title."})
            super().restore()
            together.restore()


class MarkdownImportSource(Composable, models.Model, concrete=True):
    """Operator-named filesystem source; only the vault and source name are stored."""

    vault = models.ForeignKey("knowledge.Vault", on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=200)

    class Meta:
        abstract = True
        constraints = (
            models.UniqueConstraint(fields=("vault", "name"), name="uniq_knowledge_markdown_import_source"),
        )


class MarkdownImportEntry(Composable, models.Model, concrete=True):
    """Stable path binding and CAS baseline for a directory-imported page."""

    source = models.ForeignKey("knowledge.MarkdownImportSource", on_delete=models.CASCADE, related_name="entries")
    path = models.TextField()
    page = models.OneToOneField("knowledge.Page", on_delete=models.SET_NULL, null=True, related_name="+")
    body_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        abstract = True
        verbose_name_plural = "markdown import entries"
        constraints = (
            models.UniqueConstraint(fields=("source", "path"), name="uniq_knowledge_markdown_import_path"),
        )


class SourcedWrite(StrEnum):
    """What :meth:`RecordBindingManager.write_sourced_page` did with a source's text."""

    WRITTEN = "written"
    UNCHANGED = "unchanged"
    EDITED = "edited"


SOURCED_TEXT_MARKER = "Newer text from the source, not written over this page's edits:"
"""The line that introduces a source's newer text appended below a person's edit of a sourced page."""


class RecordBindingQuerySet[BindingT: RecordBinding](AngeeHistoryQuerySet[BindingT]):
    """Binding selections that keep the selected population and its actor."""

    def for_record(self, record: models.Model, *, role: str | None = None) -> Self:
        """Return the selected bindings on one canonical record."""

        target = generic_target(self.model.require_saved(record, "record"))
        queryset = self.filter(**target.lookups(self.model, "target")).select_related("page", "vault")
        return queryset if role is None else queryset.filter(role=self.model.normalize_role(role))

    def pages_for_record(self, record: models.Model, *, role: str | None = None) -> Self:
        """Return page bindings on ``record`` without loading gated page content."""

        return self.for_record(record, role=role).filter(page__isnull=False)

    def for_knowledge(self, knowledge: models.Model, *, role: str | None = None) -> Self:
        """Return the selected bindings from one page or vault."""

        knowledge, owner_field = self.model.knowledge_owner_instance(knowledge)
        queryset = self.filter(**{owner_field: knowledge})
        return queryset if role is None else queryset.filter(role=self.model.normalize_role(role))


_RecordBindingManagerBase = AngeeHistoryManager.from_queryset(RecordBindingQuerySet)


class RecordBindingManager[BindingT: RecordBinding](_RecordBindingManagerBase[BindingT]):
    """Own polymorphic knowledge-to-record binding writes and reverse reads.

    Bindings are stored at :func:`rebac.generic_target` and written under the
    actor: ``permissions.zed`` requires both ends, through the target relation
    the record's app declares, for reads in either direction and for writes.
    """

    DEFAULT_ROLE = "related"
    FOLDER_ROLE = "folder"
    """The role a party's folder page is bound under (:meth:`party_folder`); like every role, it grants nothing."""

    def party_folder(self, party: models.Model, *, vault: Vault, title: str) -> Any:
        """Return ``party``'s folder page in ``vault``: the oldest live page bound to it under :attr:`FOLDER_ROLE`.

        When it has none, create a folder page titled ``title`` (a title is unique
        in its vault) and bind it under that role. The party's row is locked
        before its folders are read, as :meth:`upsert` locks a target, so two
        requests for one party serialize and the second finds the first's
        folder. A merge moves every folder of the merged party to the survivor:
        the oldest is its folder, none is made, and a person tidies the others.
        A person makes it by the vault's own permissions and the binding's (write
        on the page and on the party); an import, in a system context, as
        system work. The folder's pages read and write through the vault alone.
        """

        page_model = self.model._meta.apps.get_model("knowledge", "Page")
        with transaction.atomic():
            found = self._oldest_bound_page(party, vault=vault, role=self.FOLDER_ROLE)
            if found is None:
                created = page_model.objects.create_in(vault, title=title, kind=page_model.PageKind.FOLDER)
                self.upsert(target=party, page=created, role=self.FOLDER_ROLE)
                return created
            return self._readable(page_model, found)

    def write_sourced_page(
        self, party: models.Model, *, vault: Vault, role: str, folder_title: str, title: str, body: str,
        written: str | None, created_at: datetime | None = None,
    ) -> SourcedWrite:
        """Write a source's text ``body`` into ``party``'s note bound to it under ``role``, never over a person's edit.

        The note is the oldest live markdown page of ``vault`` bound to the party
        under ``role`` (normalized as every role is: stripped, a slug; knowledge's
        own :attr:`DEFAULT_ROLE` and :attr:`FOLDER_ROLE` are refused), so a person
        may rename or move it and it stays the source's; after a merge the
        survivor's oldest is it, and none is made. When there is none, a note
        titled ``title`` is made under the party's folder (:meth:`party_folder`,
        ``folder_title``) and bound under ``role``: the title must be free in the
        vault. ``written`` is the text this source last wrote there, ``None`` for
        none (a directory mapping reads it from its link:
        ``DirectoryMapping.applied``): the compare-and-set token below, never a
        time. ``created_at`` is when the source says it wrote ``body``: a note this
        call makes takes it as its creation time (:meth:`PageManager.create_in`), and
        an existing note and the party's folder keep their own. The same text again,
        or an empty first one, writes nothing, not even the folder (``UNCHANGED``). A new note, or one
        that still holds ``written`` (an empty one when there is none), takes
        ``body``, compare-and-set on the hash it holds (``WRITTEN``). A note a
        person has edited since keeps their text, and the newer text is appended
        below it under a marker, quoted, so it is neither applied over theirs nor
        lost (``EDITED``); the source's record history keeps it too. A concurrent
        edit refuses the write (``StaleBodyError``). An import calls it as system
        work. The binding shows the note in the party's Pages group, by its title.
        """

        role = self.model.normalize_role(role)
        if role in (self.DEFAULT_ROLE, self.FOLDER_ROLE):
            raise ValidationError({"role": f"{role!r} is a role of knowledge's own: name the source's text."})
        if body == (written or ""):
            return SourcedWrite.UNCHANGED
        apps_ = self.model._meta.apps
        page_model, markdown_model = apps_.get_model("knowledge", "Page"), apps_.get_model("knowledge", "MarkdownPage")
        bodies = markdown_model.objects
        with transaction.atomic():
            found = self._oldest_bound_page(party, vault=vault, role=role, page__markdown__isnull=False)
            if found is None:
                page_model.objects.require_titles_available(vault, (title,))
                folder = self.party_folder(party, vault=vault, title=folder_title)
                note = page_model.objects.create_in(vault, parent=folder, title=title, body=body, created_at=created_at)
                self.upsert(target=party, page=note, role=role)
                return SourcedWrite.WRITTEN
            markdown = self._readable(markdown_model, found)
            if markdown.body_hash == markdown.hash_body(written or ""):
                bodies.write_body(markdown, body, expected_hash=markdown.body_hash)
                return SourcedWrite.WRITTEN
            quoted = "\n".join(f"> {line}" if line else ">" for line in body.splitlines())
            bodies.append(markdown, f"{SOURCED_TEXT_MARKER}\n\n{quoted}", expected_hash=markdown.body_hash)
            return SourcedWrite.EDITED

    def _oldest_bound_page(self, party: models.Model, *, vault: Vault, role: str, **filters: Any) -> Any | None:
        """Lock ``party``'s row, then return the id of its oldest live page of ``vault`` bound under ``role``.

        The lock is the one :meth:`upsert` takes on a target, so two requests for
        one party's page serialize and the second reads the first's binding.
        """

        party_model = apps.get_model("parties", "Party")
        reference = generic_target(self.model.require_saved(party, "party"))
        if reference.content_type.model_class() is not party_model:
            raise ValidationError("A person's pages belong to a person or an organization.")
        with system_context(reason="knowledge.party_page"):
            row_lock_queryset(party_model, no_key=True).get(pk=reference.object_id)
            return (
                self.model._base_manager.filter(
                    **reference.lookups(self.model, "target"),
                    role=role,
                    page__vault=vault,
                    page__is_trashed=False,
                    **filters,
                )
                .order_by("page_id")
                .values_list("page_id", flat=True)
                .first()
            )

    @staticmethod
    def _readable(model: type[models.Model], pk: Any) -> Any:
        """Return the row ``pk`` as the caller reads it; refuse one the caller cannot read."""

        row = model._default_manager.filter(pk=pk).first()
        if row is None:
            raise PermissionDenied("The page is not readable.")
        return row

    def create_note(
        self, *, target: models.Model, vault: Vault, body: str,
        role: str = DEFAULT_ROLE, idempotency_key: str | None = None,
    ) -> BindingT:
        """Atomically create and bind a markdown note, replaying the actor's receipt."""

        actor = current_actor()
        user_id = actor_user_id(actor)
        if user_id is None:
            raise PermissionDenied("Creating a note requires a user actor.")
        body = body.strip()
        if not body:
            raise ValidationError("Write a note before posting.")
        role = self.model.normalize_role(role)
        target = self.model.require_saved(target, "target")
        boundary = changeset(fresh=True) if idempotency_key is not None else nullcontext()
        with boundary, transaction.atomic():
            reference = generic_target(target)
            claim_values = [reference.content_type.pk, reference.object_id, vault.pk, role, body]
            if idempotency_key is not None:
                binding = changeset_model().objects.claim_created(
                    f"knowledge.record_note:{user_id}",
                    idempotency_key,
                    values=claim_values,
                    model=self.model,
                    unavailable=ValidationError("The claimed note is unavailable."),
                )
                if binding is not None:
                    return binding.with_actor(actor)
            page_model = self.model._meta.apps.get_model("knowledge", "Page")
            title = f"{body.splitlines()[0][:100]} · {timezone.now().isoformat()}"
            page = page_model.objects.create_in(vault, title=title, body=body)
            binding = self.upsert(target=target, page=page, role=role)
            if idempotency_key is not None:
                require_changeset().record_created(binding)
            return binding

    def create(self, **kwargs: Any) -> BindingT:
        """Create through the idempotent role-keyed upsert contract."""

        try:
            target = kwargs.pop("target")
        except KeyError as error:
            raise TypeError("RecordBinding.objects.create() requires target.") from error
        role = kwargs.pop("role", self.DEFAULT_ROLE)
        page = kwargs.pop("page", None)
        vault = kwargs.pop("vault", None)
        if kwargs:
            unexpected = ", ".join(sorted(kwargs))
            raise TypeError(f"Unexpected RecordBinding fields: {unexpected}")
        return self.upsert(page=page, vault=vault, target=target, role=role)

    def upsert(
        self,
        *,
        target: models.Model,
        page: models.Model | None = None,
        vault: models.Model | None = None,
        role: str = DEFAULT_ROLE,
    ) -> BindingT:
        """Return one binding per knowledge owner, canonical target, and role.

        Lock and recheck the canonical target before every write. If target
        deletion wins, the locked lookup refuses the now-absent target.
        """

        target = self.model.require_saved(target, "target")
        with transaction.atomic():
            reference = generic_target(target)
            with system_context(reason="knowledge.record_binding.lock"):
                canonical = reference.content_type.model_class()
                if canonical is None:
                    raise ValueError("Knowledge binding target model is unavailable.")
                row_lock_queryset(canonical, no_key=True).get(pk=reference.object_id)
            owner = page
            if owner is not None:
                # Serialize binding admission with page trash.
                with system_context(reason="knowledge.record_binding.page_lock"):
                    owner = row_lock_queryset(type(owner), no_key=True).get(pk=owner.pk)
                    assert isinstance(owner, TrashMixin)
                    if owner.is_trashed:
                        raise ValidationError("Cannot bind a page in the trash.")
            binding, _created = self.get_or_create(**self._key(target, page=owner, vault=vault, role=role))
            return binding

    def unbind(
        self,
        *,
        target: models.Model,
        page: models.Model | None = None,
        vault: models.Model | None = None,
        role: str = DEFAULT_ROLE,
    ) -> int:
        """Delete one role-keyed binding; its ``delete`` requires write on both ends."""

        deleted, _by_model = self.filter(**self._key(target, page=page, vault=vault, role=role)).delete()
        return deleted

    def _key(
        self,
        target: models.Model,
        *,
        page: models.Model | None,
        vault: models.Model | None,
        role: str,
    ) -> dict[str, Any]:
        """Return a binding's unique key; ``ValueError`` for a target without a REBAC type."""

        knowledge, owner_field = self.model.knowledge_owner(page=page, vault=vault)
        canonical = generic_target(self.model.require_saved(target, "target"))
        return {
            owner_field: knowledge,
            **canonical.lookups(self.model, "target"),
            "role": self.model.normalize_role(role),
        }


class RecordBinding(AuditMixin, RecordRefMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """Role-keyed edge from a knowledge Page/Vault to any REBAC record.

    The target is canonicalized to its topmost REBAC-typed MTI ancestor. The
    edge grants access to neither side. Its REBAC permissions require both the
    knowledge row and the target, through the relation the target's app
    declares; a target type without one has unreadable bindings, including for
    administrators, and cannot be bound under an actor.
    """

    history_revert_permission = "delete"
    merge_policy = MergePolicy.MOVE
    on_target_delete = models.CASCADE
    merge_identity = (("page", "content_type", "object_id", "role"), ("vault", "content_type", "object_id", "role"))
    sqid_prefix = "krb_"
    KNOWLEDGE_MODELS = frozenset({"knowledge.page", "knowledge.vault"})
    """Model labels a binding may originate from."""

    page = models.ForeignKey(
        "knowledge.Page",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="record_bindings",
    )
    vault = models.ForeignKey(
        "knowledge.Vault",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="record_bindings",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")
    role = models.SlugField(max_length=64, default=RecordBindingManager.DEFAULT_ROLE)

    objects = RecordBindingManager()

    class Meta:
        """Django model options for knowledge record bindings."""

        abstract = True
        ordering = ("role", "sqid")
        rebac_resource_type = "knowledge/record_binding"
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(page__isnull=False, vault__isnull=True) | models.Q(page__isnull=True, vault__isnull=False)
                ),
                name="ck_knowledge_record_binding_owner",
            ),
            models.UniqueConstraint(
                fields=("page", "content_type", "object_id", "role"),
                condition=models.Q(page__isnull=False),
                name="uq_knowledge_record_binding_page_target_role",
            ),
            models.UniqueConstraint(
                fields=("vault", "content_type", "object_id", "role"),
                condition=models.Q(vault__isnull=False),
                name="uq_knowledge_record_binding_vault_target_role",
            ),
        )
        indexes = (models.Index(fields=("content_type", "object_id", "role")),)

    @classmethod
    def knowledge_owner(cls, *, page: models.Model | None, vault: models.Model | None) -> tuple[models.Model, str]:
        """Return the one saved page or vault a binding originates from, with its field name."""

        if (page is None) == (vault is None):
            raise ValidationError("Exactly one of page or vault is required.")
        return cls.knowledge_owner_instance(page if page is not None else cast(models.Model, vault))

    @classmethod
    def knowledge_owner_instance(cls, knowledge: models.Model) -> tuple[models.Model, str]:
        """Return a saved page or vault and the binding field that points at it."""

        knowledge = cls.require_saved(knowledge, "knowledge owner")
        label = knowledge._meta.label_lower
        if label not in cls.KNOWLEDGE_MODELS:
            raise ValidationError("Knowledge bindings may originate only from a Page or Vault.")
        return knowledge, "page" if label == "knowledge.page" else "vault"

    @staticmethod
    def require_saved(instance: models.Model, name: str) -> models.Model:
        """Return ``instance`` when it is saved; refuse an unsaved binding end."""

        if instance is None or instance.pk is None:
            raise ValidationError(f"A saved {name} is required.")
        return instance

    @classmethod
    def normalize_role(cls, role: str) -> str:
        """Return the stripped role after the role field's own validators accept it."""

        value = str(role or "").strip()
        if not value:
            raise ValidationError("A non-empty binding role is required.")
        cls._meta.get_field("role").run_validators(value)
        return value

    def clean(self) -> None:
        """Require exactly one knowledge owner."""

        super().clean()
        if (self.page_id is None) == (self.vault_id is None):
            raise ValidationError("Exactly one of page or vault is required.")

    def __str__(self) -> str:
        """Return a readable knowledge-to-record edge label."""

        owner = f"page:{self.page_id}" if self.page_id is not None else f"vault:{self.vault_id}"
        return f"{owner}->{self.record_model_label}:{self.record_public_id}#{self.role}"


class StaleBodyError(ValueError):
    """Raised when a body write expects a hash the stored body no longer has."""


class UnsupportedPageKindError(ValueError):
    """Raised when an operation requires a page's absent Markdown child."""


class StructuredEditError(ValueError):
    """Base for a structure-aware markdown edit that cannot be applied."""


class SectionNotFoundError(StructuredEditError):
    """Raised when a heading path (or replace target) matches nothing."""


class AmbiguousMatchError(StructuredEditError):
    """Raised when a heading path (or replace target) matches more than once."""


class MarkdownBodyWritesQuerySet(models.QuerySet[Any]):
    """Keep the canonical body hash current even for native bulk writes.

    A following queryset base, so hierarchy path rewrites stay ahead of it.
    """

    def update(self, **kwargs: Any) -> int:
        if "body" in kwargs:
            kwargs.setdefault("updated_at", timezone.now())
            body = kwargs["body"]
            if isinstance(body, str):
                kwargs["body_hash"] = self.model.hash_body(body)
                kwargs["word_count"] = len(body.split())
            else:
                # Expressions (including bulk_update's CASE) still derive the
                # canonical hash in the same UPDATE as the body.
                kwargs["body_hash"] = TextSHA256(body)
        return super().update(**kwargs)


class MarkdownPageQuerySet(PageQuerySet, MarkdownBodyWritesQuerySet):
    """Markdown page reads; body writes derive the canonical hash."""


_MarkdownPageManager = PageManager.from_queryset(MarkdownPageQuerySet)


class MarkdownPageManager[MarkdownT: MarkdownPage](_MarkdownPageManager[MarkdownT]):
    """Factories for actor-scoped markdown body writes."""

    def _copy_bodies(
        self,
        bodies: Iterable[MarkdownPage],
        pages: Mapping[Any, Page],
        *,
        actor: SubjectRef,
    ) -> None:
        """Insert child bodies for pages admitted by the vault clone preflight.

        One INSERT per body: Django's ``bulk_create`` refuses multi-table children.
        """

        copies = []
        with write_group():
            with system_context(reason="resources.import"):
                for source in bodies:
                    page = pages[source.pk]
                    body = self.model(
                        **{field.attname: getattr(page, field.attname) for field in page._meta.concrete_fields},
                        page_ptr=page,
                        kind=source.kind,
                        body=source.body,
                        body_hash=source.body_hash,
                        word_count=source.word_count,
                    )
                    copies.append(body)
                with self.model.import_bodies(copies, using=self.db):
                    for body in copies:
                        body.save_base(raw=True, force_insert=True)
                        body.with_actor(actor)
            apps.get_model("knowledge", "Link").objects.rebuild_many(copies)
            send_created_batch(
                sender=self.model, instances=copies, using=self.db, knowledge_backlinks_rebuilt=True,
            )

    def write_body(
        self, page: Any, body: str, *, expected_hash: str | None = None, title: str | None = None,
        expected_revision: int | None = None,
    ) -> MarkdownT:
        """Update the markdown body and optional page title in one transaction.

        ``expected_hash`` is an optimistic-concurrency token: when supplied
        and the stored ``body_hash`` differs, the write is rejected with
        :class:`StaleBodyError` so the caller can reload and retry. The native
        Page revision also covers metadata edits; callers saving a title pass
        ``expected_revision`` from the same loaded page.
        """

        if page.kind == Page.PageKind.FOLDER:
            raise UnsupportedPageKindError(f"Pages of kind {page.kind!r} carry no markdown body.")
        actor = current_actor()
        rows = self.with_actor(actor) if actor is not None else self.all()
        locked = rows.select_for_update()
        with transaction.atomic():
            markdown = locked.get(pk=page.pk)
            if expected_hash is not None and expected_hash != markdown.body_hash:
                raise StaleBodyError("Body hash is stale; reload the page and retry.")
            markdown.body = body
            fields = {"body"}
            if title is not None:
                markdown.title = title
                fields.add("title")
                # Decided first: a caller who may not write the page runs none of its field validators.
                require_save_allowed(markdown, update_fields=fields)
                markdown.full_clean()
            markdown.save(update_fields=fields, expected_revision=expected_revision)
            return markdown

    # -- structure-aware edits --------------------------------------------
    # Thin write-orchestrators: read the current body (actor-scoped), splice it
    # through the body's own structure staticmethods (the single markdown owner),
    # then persist through :meth:`write_body`. ``expected_hash`` is threaded
    # **unchanged** so the locked CAS in ``write_body`` stays authoritative — the
    # local read here only computes candidate text, never the hash that is checked.
    # Each inherits CAS, revision recording, and backlink rebuild from ``write_body``.

    def patch_section(
        self,
        page: Any,
        heading_path: str | list[str],
        op: str,
        content: str,
        *,
        expected_hash: str | None = None,
    ) -> MarkdownT:
        """Replace/append/prepend the section at ``heading_path`` and write the body.

        Splices through :meth:`MarkdownPage.spliced_section`, which fails fast with
        :class:`SectionNotFoundError`/:class:`AmbiguousMatchError` before any write.
        """

        new_body = self.model.spliced_section(self._current_body(page), heading_path, op, content)
        return self.write_body(page, new_body, expected_hash=expected_hash)

    def replace_unique(
        self,
        page: Any,
        old: str,
        new: str,
        *,
        expected_hash: str | None = None,
    ) -> MarkdownT:
        """Replace the single occurrence of ``old`` with ``new`` and write the body.

        Splices through :meth:`MarkdownPage.spliced_unique` (exact-string, uniqueness
        enforced), so a non-unique or absent target fails fast before any write.
        """

        new_body = self.model.spliced_unique(self._current_body(page), old, new)
        return self.write_body(page, new_body, expected_hash=expected_hash)

    def append(self, page: Any, content: str, *, expected_hash: str | None = None) -> MarkdownT:
        """Append ``content`` to the end of ``page``'s body and write it."""

        new_body = self.model.appended(self._current_body(page), content)
        return self.write_body(page, new_body, expected_hash=expected_hash)

    def prepend(self, page: Any, content: str, *, expected_hash: str | None = None) -> MarkdownT:
        """Prepend ``content`` to the start of ``page``'s body and write it."""

        new_body = self.model.prepended(self._current_body(page), content)
        return self.write_body(page, new_body, expected_hash=expected_hash)

    def _current_body(self, page: Any) -> str:
        """Return ``page``'s current body as the actor can read it, or ``""``.

        This read is unlocked, so the splice is computed against a body the locking
        ``write_body`` does not pin: with ``expected_hash`` the CAS still rejects any
        concurrent change (the stored hash differs); with ``expected_hash=None`` the
        edit is last-write-wins by design. The CAS in ``write_body`` stays the single
        authority — this read only computes candidate text, never the checked hash.
        """

        markdown = self.filter(pk=page.pk).first()
        return "" if markdown is None else markdown.body


class SectionOp(StrEnum):
    """How a markdown section is spliced; member names are GraphQL wire values."""

    REPLACE = "replace"
    APPEND = "append"
    PREPEND = "prepend"


class MarkdownPage(HistoryMixin, Composable, metaclass=RebacModelBase, inherits="knowledge.Page"):
    """Concrete page with a versioned markdown body.

    ``body`` is the canonical content store; ``body_hash`` and
    ``word_count`` are derived on save. The child declares its own ``history``
    so snapshots include the body alongside inherited page metadata.
    """


    excerpt_chars: ClassVar[int] = 180
    """Number of body characters surfaced by :attr:`excerpt`."""

    kind = StateField(choices_enum=Page.PageKind, default=Page.PageKind.NOTE)
    body = models.TextField(blank=True, default="")
    body_hash = models.CharField(max_length=64, blank=True, default="", editable=False)
    word_count = models.PositiveIntegerField(default=0, db_index=True)

    objects = MarkdownPageManager()

    class Meta:
        """Django model options."""

        abstract = True
        # Django creates the concrete MTI page_ptr; preserve Page.markdown.
        default_related_name = "markdown"
        rebac_resource_type = "knowledge/markdown_page"
        constraints = (
            models.CheckConstraint(condition=~models.Q(kind=Page.PageKind.FOLDER), name="ck_markdown_page_not_folder"),
        )

    def __str__(self) -> str:
        """Return the inherited page title for Django displays."""

        return self.title

    @staticmethod
    def hash_body(body: str) -> str:
        """Return the canonical content hash for one body text."""

        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    @property
    def excerpt(self) -> str:
        """Return the leading body characters used for list previews."""

        if len(self.body) <= self.excerpt_chars:
            return self.body
        return self.body[: self.excerpt_chars].rstrip() + "…"

    # -- markdown structure ------------------------------------------------
    # The body lives here, so its structure behaviour lives here too: the
    # heading outline, a section's line range, and section/exact-string
    # splices that never re-render (non-heading markdown round-trips
    # byte-for-byte). markdown-it-py supplies the block tokens' source line
    # spans; everything else is raw line-buffer slicing.

    @property
    def outline(self) -> list[OutlineEntry]:
        """Return this body's heading outline (see :meth:`parse_outline`)."""

        return self.parse_outline(self.body)

    @staticmethod
    def parse_outline(body: str) -> list[OutlineEntry]:
        """Return the ordered ATX headings in ``body`` as :class:`OutlineEntry`.

        Heading levels and source lines come straight from markdown-it-py's
        ``heading_open`` block tokens (``.tag`` → level, ``.map[0]`` → line);
        the text is the following inline token's ``.content``. Setext (underline)
        headings are skipped — section addressing keys on single-line ATX
        headings.
        """

        tokens = MARKDOWN.parse(MarkdownPage._normalize_newlines(body))
        return [
            OutlineEntry(
                level=int(token.tag[1:]),
                text=tokens[index + 1].content,
                slug=MarkdownPage._slug(tokens[index + 1].content),
                line=token_map[0],
            )
            for index, token in enumerate(tokens)
            if token.type == "heading_open" and token.markup.startswith("#") and (token_map := token.map) is not None
        ]

    @staticmethod
    def sections(body: str) -> list[MarkdownSection]:
        """Partition the original body by outline headings, preserving CR/LF offsets.

        Character spans stop at the next heading; line ranges include child
        headings so section edits and passage indexing share one outline owner.
        """

        offsets = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", body))]
        entries = MarkdownPage.parse_outline(body)
        sections = []
        if not entries or entries[0].line:
            sections.append(MarkdownSection(0, offsets[entries[0].line] if entries else len(body), (), 0, len(offsets)))
        ancestry: list[OutlineEntry] = []
        for index, entry in enumerate(entries):
            while ancestry and ancestry[-1].level >= entry.level:
                ancestry.pop()
            ancestry.append(entry)
            end = offsets[entries[index + 1].line] if index + 1 < len(entries) else len(body)
            end_line = next((later.line for later in entries[index + 1:] if later.level <= entry.level), len(offsets))
            sections.append(MarkdownSection(
                offsets[entry.line], end, tuple(ancestor.text for ancestor in ancestry), entry.line, end_line,
            ))
        return sections

    @staticmethod
    def section_range(body: str, heading_path: str | list[str]) -> tuple[int, int]:
        """Resolve ``heading_path`` to its ``[start, end)`` line range in ``body``.

        ``heading_path`` is a single heading text or an ancestor chain
        (``["Usage", "CLI"]``); it tail-matches each heading's ancestor path,
        case-insensitively, so ``["CLI"]`` and the qualified path both resolve.
        Lines are 0-based into the CRLF-normalized body. The range runs from the
        heading line to the next heading of the same-or-higher level (children
        included), or end-of-body. Fail-fast: :class:`SectionNotFoundError` when
        nothing matches, :class:`AmbiguousMatchError` when more than one does.
        """

        want = [text.strip().lower() for text in ([heading_path] if isinstance(heading_path, str) else heading_path)]
        matches = [
            (section.line, section.end_line)
            for section in MarkdownPage.sections(body)
            if section.heading_path and [text.strip().lower() for text in section.heading_path][-len(want):] == want
        ]
        if not matches:
            raise SectionNotFoundError(f"No section matches heading path {heading_path!r}.")
        if len(matches) > 1:
            raise AmbiguousMatchError(f"Heading path {heading_path!r} is ambiguous ({len(matches)} matches).")
        return matches[0]

    @staticmethod
    def spliced_section(body: str, heading_path: str | list[str], op: SectionOp | str, content: str) -> str:
        """Return ``body`` with one section's content spliced, never re-rendered.

        ``op`` is a :class:`SectionOp`: ``replace`` swaps the section body,
        ``append``/``prepend`` add ``content`` after/before it (after nested
        children for ``append`` — the range is section-inclusive). The heading
        line and everything outside the section are byte-identical (after CRLF
        normalization). One blank line separates the section from the next
        heading (or terminates the body); blank lines inside the preserved body
        — e.g. inside a code block — are untouched.
        """

        try:
            op = SectionOp(op)
        except ValueError as error:
            raise StructuredEditError(f"Unknown section op {op!r}; expected one of {tuple(SectionOp)}.") from error
        normalized = MarkdownPage._normalize_newlines(body)
        start, end = MarkdownPage.section_range(normalized, heading_path)
        lines = normalized.split("\n")
        existing = lines[start + 1 : end]
        addition = MarkdownPage._normalize_newlines(content).split("\n")
        blocks = {
            SectionOp.REPLACE: [addition],
            SectionOp.PREPEND: [addition, existing],
            SectionOp.APPEND: [existing, addition],
        }[op]
        section_body = MarkdownPage._join_blocks(blocks)
        spliced = [lines[start]]
        if section_body:
            spliced.append("")
            spliced.extend(section_body)
        if lines[end:] or normalized.endswith("\n"):
            spliced.append("")
        return "\n".join([*lines[:start], *spliced, *lines[end:]])

    @staticmethod
    def spliced_unique(body: str, old: str, new: str) -> str:
        """Return ``body`` with the single occurrence of ``old`` replaced by ``new``.

        Exact-string match, uniqueness enforced: :class:`SectionNotFoundError`
        when ``old`` is absent, :class:`AmbiguousMatchError` when it occurs more
        than once, so an edit can never silently land on the wrong span.
        """

        count = body.count(old)
        if count == 0:
            raise SectionNotFoundError(f"Text to replace not found: {old!r}.")
        if count > 1:
            raise AmbiguousMatchError(f"Text to replace is not unique ({count} occurrences): {old!r}.")
        return body.replace(old, new, 1)

    @staticmethod
    def appended(body: str, content: str) -> str:
        """Return ``body`` with ``content`` joined after it, one blank line apart.

        Whole-body assembly counterpart to :meth:`spliced_section`: ``content`` lands
        after the existing text with the same single-blank seam :meth:`_join_blocks`
        gives a section splice — no markdown is parsed or re-rendered.
        """

        return MarkdownPage._joined(body, content, prepend=False)

    @staticmethod
    def prepended(body: str, content: str) -> str:
        """Return ``body`` with ``content`` joined before it, one blank line apart.

        The prepend counterpart to :meth:`appended` (same single-blank seam).
        """

        return MarkdownPage._joined(body, content, prepend=True)

    @staticmethod
    def _joined(body: str, content: str, *, prepend: bool) -> str:
        """Join ``body`` and ``content`` at one end, one blank line apart (no parse)."""

        base = MarkdownPage._normalize_newlines(body).split("\n")
        added = MarkdownPage._normalize_newlines(content).split("\n")
        blocks = [added, base] if prepend else [base, added]
        return "\n".join(MarkdownPage._join_blocks(blocks))

    @staticmethod
    def _normalize_newlines(text: str) -> str:
        """Return ``text`` with CRLF/CR line endings collapsed to ``\\n``."""

        return text.replace("\r\n", "\n").replace("\r", "\n")

    @staticmethod
    def _slug(text: str) -> str:
        """Return a GitHub-ish anchor slug for one heading's text."""

        lowered = _SLUG_DROP_RE.sub("", text.strip().lower())
        return _SLUG_SQUEEZE_RE.sub("-", _SLUG_DASH_RE.sub("-", lowered)).strip("-")

    @staticmethod
    def _join_blocks(blocks: list[list[str]]) -> list[str]:
        """Join line-blocks with exactly one blank line between non-empty blocks.

        Each block's own leading/trailing blank lines are trimmed so the seam
        carries a single separator; blank lines *inside* a block (e.g. inside a
        fenced or indented code block) are preserved verbatim.
        """

        trimmed: list[list[str]] = []
        for block in blocks:
            lines = list(block)
            while lines and lines[0] == "":
                lines.pop(0)
            while lines and lines[-1] == "":
                lines.pop()
            if lines:
                trimmed.append(lines)
        joined: list[str] = []
        for index, block in enumerate(trimmed):
            if index:
                joined.append("")
            joined.extend(block)
        return joined

    def refresh_body_metadata(self) -> None:
        """Derive hash and word count for both single and batch body writes."""

        self.body_hash = self.hash_body(self.body)
        self.word_count = len(self.body.split())

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Persist the body together with its derived hash and word count."""

        self.refresh_body_metadata()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            field_names = set(update_fields)
            if "body" in field_names:
                field_names |= {"body_hash", "word_count", "updated_at"}
                kwargs["update_fields"] = field_names
        super().save(*args, **kwargs)


# ---------------------------------------------------------------------------
# Backlink index
# ---------------------------------------------------------------------------


class LinkQuerySet[LinkT: Link](AngeeHistoryQuerySet[LinkT]):
    """Backlink selections over the wikilink edge set."""

    def backlinks_to(self, page: Any) -> Self:
        """Resolved links into ``page`` from untrashed source pages the actor reads."""

        return self.filter(target_page_id=page.pk, is_resolved=True, source_page__is_trashed=False).scoped()


_LinkManagerBase = AngeeHistoryManager.from_queryset(LinkQuerySet)


class LinkManager[LinkT: Link](_LinkManagerBase[LinkT]):
    """Owns the wikilink edge set derived from page bodies."""

    def rebuild_for(self, markdown: Any) -> None:
        """Replace the source page's outgoing links from its current body.

        The indexer is the author: it resolves ``[[title]]`` targets against
        the page's own vault and DELETE+INSERTs the edge set under
        ``system_context``. There is no per-link gate — backlink reads
        inherit the source page's permissions through the schema. Target
        lifecycle changes also refresh the affected incoming links.
        """

        self.rebuild_many((markdown,))

    def rebuild_many(self, bodies: Iterable[MarkdownPage]) -> None:
        """Replace a batch's wikilinks, resolving titles once per source vault."""

        page_model = self.model._meta.apps.get_model("knowledge", "Page")
        pages = page_model._base_manager.using(self.db)
        links = self.model._base_manager.using(self.db)
        with system_context(reason="knowledge.backlinks"), transaction.atomic(using=self.db):
            for batch in batched(bodies, 256):
                outgoing = [(body, parse_wikilinks(body.body)) for body in batch]
                titles_by_vault: dict[Any, set[str]] = {}
                for body, references in outgoing:
                    titles_by_vault.setdefault(body.vault_id, set()).update(references)
                resolved = {
                    (vault_id, title): pk
                    for vault_id, titles in titles_by_vault.items()
                    for title_batch in batched(sorted(titles), 256)
                    for title, pk in pages.filter(
                        vault_id=vault_id, is_trashed=False, title__in=title_batch,
                    ).values_list("title", "pk")
                }
                links.filter(source_page_id__in=[body.pk for body in batch]).delete()
                rows = []
                for body, references in outgoing:
                    for target, display in references.items():
                        target_id = resolved.get((body.vault_id, target))
                        if target_id == body.pk:
                            target_id = None
                        rows.append(self.model(
                            source_page_id=body.pk,
                            target_page_id=target_id,
                            target_text=target,
                            display_text=display,
                            is_resolved=target_id is not None,
                        ))
                links.bulk_create(rows, batch_size=256)

    def refresh_targets(self, pages: Iterable[Page]) -> None:
        """Re-resolve incoming titles after target creation, rename or trash changes."""

        batch = list(pages)
        if not batch:
            return
        markdown = self.model._meta.apps.get_model("knowledge", "MarkdownPage")
        affected = models.Q(outgoing_links__target_page_id__in=[page.pk for page in batch])
        for page in batch:
            affected |= models.Q(vault_id=page.vault_id, outgoing_links__target_text=page.title)
        with system_context(reason="knowledge.backlinks.targets"):
            self.rebuild_many(markdown._base_manager.filter(affected).distinct())


class Link(AngeeDataModel, concrete=True):
    """Wikilink edge from one page to another, derived from the source body.

    Indexer-authored (see :class:`LinkManager`) — no user-facing mutation,
    no audit author. REBAC read/write inherit through ``source_page``.
    """


    sqid_prefix = "lnk_"
    source_page = models.ForeignKey(
        "knowledge.Page",
        on_delete=models.CASCADE,
        related_name="outgoing_links",
    )
    target_page = models.ForeignKey(
        "knowledge.Page",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="incoming_links",
    )
    target_text = models.CharField(max_length=512)
    display_text = models.CharField(max_length=512, blank=True, default="")
    is_resolved = models.BooleanField(default=False, db_index=True)

    objects = LinkManager()

    class Meta:
        """Django model options."""

        abstract = True
        ordering = ("target_text", "sqid")
        rebac_resource_type = "knowledge/link"

    def __str__(self) -> str:
        """Return the link target text for Django displays."""

        return self.target_text
