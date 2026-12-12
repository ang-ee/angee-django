"""Notion's paginated, read-only replica over the shared stream protocol."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextvars import Context
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, ClassVar, Literal, Self, cast
from urllib.parse import quote, urlencode
from uuid import UUID

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from rebac import actor_context, evaluator_scope, system_context

from angee.base.implementations import resolve_impl_class
from angee.base.models.merge import MergeableMixin
from angee.base.models.trash import TrashMixin
from angee.base.serialization import canonical_json_sha256, json_equal
from angee.integrate.credentials import CredentialKind
from angee.integrate.discovery import ConnectionDiscovery
from angee.integrate.errors import MAPPING_REFUSED, IntegrationError
from angee.integrate.http import JSON_MAX_BYTES, HttpClientMixin, HttpRefusal
from angee.integrate.impl import BridgeImpl
from angee.integrate.mappings import FieldMapping
from angee.integrate.states import (
    LinkStatus,
    MappingContribution,
    StreamDefinition,
    StreamKind,
    StreamPhase,
    SyncFailureKind,
)
from angee.integrate.streams import ApplyResult, CursorInvalid, RecordChange, SemanticError, StreamPage
from angee.integrate.sync import sync_deadline
from angee.knowledge.models import Page
from angee.knowledge_integrate_notion.markdown import NotionMarkdownConverter
from angee.knowledge_integrate_notion.properties import (
    NotionText,
    normalize_property_value,
    notion_url,
    property_needs_items,
)
from angee.provenance.context import changeset


class NotionBot(BaseModel):
    """A bot user's details; a token's own bot names the workspace it belongs to."""

    workspace_id: str = ""


class NotionUser(BaseModel):
    """The public identity returned by Notion's GET /v1/users/me."""

    object: Literal["user"]
    id: UUID
    name: str | None = None
    bot: NotionBot | None = None


class NotionParent(BaseModel):
    """Only page and data-source parents have imported knowledge counterparts."""

    type: str
    page_id: UUID | None = None
    data_source_id: UUID | None = None

    @property
    def key(self) -> str:
        """Return the provider identity of the containing knowledge node."""
        return str(self.page_id or self.data_source_id or "")


class NotionNode(BaseModel):
    """Provider-owned page identity; data sources become knowledge folders."""

    object: Literal["page", "data_source"]
    id: UUID
    last_edited_time: datetime
    created_by: NotionUser | None = None
    last_edited_by: NotionUser | None = None
    parent: NotionParent
    database_parent: NotionParent | None = None
    title: list[NotionText] = Field(default_factory=list)
    properties: dict[str, dict[str, Any]] = Field(default_factory=dict)
    icon: dict[str, Any] | None = None
    archived: bool = False
    in_trash: bool = False

    @property
    def is_trashed(self) -> bool:
        """Normalize Notion's current and legacy deletion flags once."""
        return self.archived or self.in_trash

    def belongs_to(self, source: str) -> bool:
        """A mapped row must be a page directly inside the selected data source."""
        return self.object == "page" and self.parent.type == "data_source_id" and self.parent.key == source

    @property
    def label(self) -> str:
        """Read the declared title property without assuming its user-chosen name."""
        title = self.title
        if self.object == "page":
            title = [
                NotionText.model_validate(text)
                for value in self.properties.values()
                if value.get("type") == "title"
                for text in (value.get("title") or [])
            ]
        return "".join(text.plain_text for text in title).strip() or "Untitled"

    @property
    def parent_key(self) -> str:
        """Data sources inherit their database's containing page."""
        parent = self.database_parent if self.object == "data_source" else self.parent
        return parent.key if parent is not None else ""


class NotionPagination(BaseModel):
    """Continuation evidence shared by the Notion list endpoints."""

    has_more: bool
    next_cursor: str | None

    def continuation(self, previous: str | None) -> str | None:
        """Require forward progress whenever the provider says more results exist."""
        if not self.has_more:
            return None
        if not self.next_cursor or self.next_cursor == previous:
            raise IntegrationError("Notion did not advance its listing cursor.")
        return self.next_cursor


class NotionListing(NotionPagination):
    """Native pagination shared by search and data-source queries."""

    results: list[NotionNode]
    request_status: dict[str, str | None] | None = None


class NotionPropertyItems(NotionPagination):
    """The item list of one paginated page property."""

    results: list[dict[str, Any]]
    property_item: dict[str, Any]


class NotionMarkdown(BaseModel):
    """Preserve the native Markdown export and its completeness evidence."""

    object: Literal["page_markdown"]
    id: UUID
    markdown: str
    truncated: bool
    unknown_block_ids: list[UUID]


_MAX_MARKDOWN_SUBTREES = 32
_MAX_MARKDOWN_DEPTH = 8


_CONTENT_REFUSED = {
    "oversized": "Notion returned more content for this page than one sync reads.",
    "unreadable": "Notion returned content for this page that the sync cannot read.",
}
"""What an observation whose content integrate refused (``HttpRefusal.cause``) tells the operator."""


def _page_unavailable() -> SemanticError:
    return SemanticError(
        "notion_page_unavailable",
        details={"message": "Notion could not return this page. Check that it is shared with the connection."},
    )


class NotionSnapshot(BaseModel):
    """One source observation retained by RecordLink, including database properties."""

    node: NotionNode
    content: NotionMarkdown | None = None
    unavailable: bool = False
    recovered_subtrees: dict[UUID, str] = Field(default_factory=dict, exclude_if=lambda value: not value)
    unresolved_blocks: list[UUID] | None = Field(default=None, exclude_if=lambda value: value is None)
    unavailable_blocks: dict[UUID, int] = Field(default_factory=dict, exclude_if=lambda value: not value)
    content_refused: Literal["oversized", "unreadable"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """Why integrate refused Notion's answer for this page's content; left out of an observation without it."""

    @property
    def markdown(self) -> str:
        """Replay the original export and its placed continuations."""
        assert self.content is not None
        return NotionMarkdownConverter().splice_unknowns(self.content.markdown, self.recovered_subtrees)[0]

    @property
    def failure(self) -> SemanticError | None:
        """Incomplete, inaccessible, oversized or unreadable observations must never replace a good body."""
        if self.unavailable:
            return _page_unavailable()
        if self.content_refused is not None:
            return SemanticError(
                f"notion_page_{self.content_refused}", details={"message": _CONTENT_REFUSED[self.content_refused]}
            )
        if self.content is not None:
            unresolved = self.unresolved_blocks
            incomplete = bool(unresolved) if unresolved is not None else (
                self.content.truncated or bool(self.content.unknown_block_ids)
            )
            if incomplete:
                missing = unresolved if unresolved is not None else self.content.unknown_block_ids
                details: dict[str, Any] = {
                    "message": "Notion returned incomplete Markdown. Check source access for the omitted blocks.",
                    "truncated": self.content.truncated,
                    "unknown_blocks": [str(value) for value in missing],
                }
                if self.unavailable_blocks:
                    details["unavailable_blocks"] = {
                        str(key): status for key, status in self.unavailable_blocks.items()
                    }
                return SemanticError("notion_incomplete_markdown", details=details)
        return None


class NotionMappedSnapshot(BaseModel):
    """Retain only the source identity and selected inputs needed for replay."""

    id: UUID
    label: str
    parent_key: str
    last_edited_time: datetime
    values: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_node(cls, node: NotionNode) -> NotionMappedSnapshot:
        return cls(id=node.id, label=node.label, parent_key=node.parent_key, last_edited_time=node.last_edited_time)


class NotionSyncCursor(BaseModel):
    """Keep a fixed overlap boundary throughout a resumable delta or full inventory.

    Old cursors without a watermark finish their full pass. Completed passes keep
    only the watermark; the next starts a new observation window. Never advance
    past the pass's start, since an edit can arrive while a listing is paginated.
    """

    watermark: datetime | None = None
    started_at: datetime = Field(default_factory=timezone.now)
    inventory: bool = True
    latest: datetime | None = None

    @classmethod
    def for_stream(cls, stream: Any) -> Self:
        cursor = cls.model_validate(stream.cursor)
        if "started_at" not in stream.cursor:
            cursor.inventory = cursor.watermark is None or stream.sweep_due()
        return cursor

    @property
    def edited_since(self) -> datetime | None:
        """Re-read the whole boundary minute, including edits sharing its timestamp."""
        if self.inventory or self.watermark is None:
            return None
        return self.watermark.replace(second=0, microsecond=0)

    def observe(self, nodes: Sequence[NotionNode]) -> None:
        times = [node.last_edited_time for node in nodes]
        self.latest = max([value for value in (self.latest, self.watermark, *times) if value is not None], default=None)

    def completed(self) -> dict[str, Any]:
        return {"watermark": min(self.latest or self.watermark or self.started_at, self.started_at).isoformat()}


class NotionCursor(NotionSyncCursor):
    """Resume a bounded inventory, then resolve parents and links between known identities."""

    phase: Literal["search", "sources", "hierarchy"] = "search"
    start_cursor: str | None = None
    after_source: str = ""
    pending: list[NotionNode] = Field(default_factory=list)
    after: str = ""


_MAPPED_STREAM_PREFIX = "mapped:"
_MARKDOWN_PROPERTY = "$body"


class NotionMapping(BaseModel):
    """One registered mapping and the immutable partition order of its data source."""

    model_config = ConfigDict(extra="forbid")

    data_source_id: str
    mapping: str
    field_map: dict[str, str]
    translator_config: dict[str, Any] = Field(default_factory=dict)
    sequence: int = Field(default=100, ge=0, le=9999, strict=True)
    enabled: bool = True
    bind_knowledge: bool = Field(
        default=False, title="Bind Knowledge source page", exclude_if=lambda value: not value,
    )

    @field_validator("data_source_id")
    @classmethod
    def canonical_source_id(cls, value: str) -> str:
        """Expose a string to the native form and keep a single UUID spelling."""
        return str(UUID(value))

    @model_validator(mode="after")
    def check_mapping(self) -> NotionMapping:
        """Validate configured slots and normalize the translator's typed settings."""
        try:
            mapper = self.mapper_class()
        except ImproperlyConfigured as error:
            raise ValueError(f"Unknown field mapping {self.mapping!r}.") from error
        try:
            mapper.validate_field_map(self.field_map)
            self.translator_config = mapper.normalize_config(self.translator_config)
        except ValidationError as error:
            raise ValueError(" ".join(error.messages)) from error
        return self

    @property
    def stream_key(self) -> str:
        """Stable sequence preference among equally serviced partitions of this serial bridge."""
        return f"{_MAPPED_STREAM_PREFIX}{self.sequence:04d}"

    @property
    def identity(self) -> dict[str, str]:
        """Persist the destination owner needed to verify and withdraw existing sources."""
        return {"mapping": self.mapping, "target_model": self.mapper_class().target_model}

    def mapper_class(self) -> type[FieldMapping]:
        """Resolve this binding through the trusted shared registry."""
        return resolve_impl_class(FieldMapping, self.mapping)


class NotionConfig(BaseModel):
    """The Notion-specific part of the bridge's config, alongside generic sync limits."""

    model_config = ConfigDict(extra="allow")

    mappings: list[NotionMapping] = Field(default_factory=list, title="Data source mappings")

    @field_validator("mappings")
    @classmethod
    def one_mapping_per_source(cls, mappings: list[NotionMapping]) -> list[NotionMapping]:
        if len({mapping.data_source_id for mapping in mappings}) != len(mappings):
            raise ValueError("Configure at most one mapping per Notion data source.")
        return mappings


class NotionMappingCursor(NotionSyncCursor):
    """Finish a current inventory before bounded absence and reference passes."""

    phase: Literal["inventory", "absence", "confirm_empty", "references", "withdraw"] = "inventory"
    start_cursor: str | None = None
    pending: list[NotionNode] = Field(default_factory=list)
    after: str = ""
    listed: bool = False


_PUBLIC_MESSAGES = {
    401: "Notion rejected this credential. Reconnect Notion or check that the API token has not been revoked.",
    403: "The Notion connection needs read-content capability and access to the source pages.",
    404: "The Notion page is unavailable or is no longer shared with this connection.",
}
"""The statuses Notion's error words itself; every other refusal takes integrate's public message."""


class NotionResponseError(IntegrationError):
    """A Notion refusal whose ``refusal`` keeps the facts of its answer; its message never repeats the answer."""

    refusal: HttpRefusal

    @classmethod
    def of(cls, refusal: HttpRefusal) -> NotionResponseError:
        """Return Notion's error for ``refusal``, in Notion's words for a refused credential, grant or page."""

        error = refusal.as_error(cls, "Notion", public_message=_PUBLIC_MESSAGES.get(refusal.status or 0))
        error.refusal = refusal
        return error


class NotionBackend(BridgeImpl, HttpClientMixin):
    """Map source pages into Knowledge; Integrate owns identity, retries and conflicts."""

    registry_setting = "ANGEE_NOTION_BACKEND_CLASSES"
    key = "notion"
    label = "Notion"
    icon = "integration"
    defaults = {"vendor": "notion"}
    requires_connection_discovery = True
    supports_identity_reads = True
    reconciles_on_pull = True
    sync_parallelism = 1
    mapping_version: ClassVar[int] = 5
    mapped_version: ClassVar[int] = 2
    reconcile_interval: ClassVar[timedelta] = timedelta(days=1)
    config_model = NotionConfig
    config_form_spec_json_fields = True

    def _request[T: BaseModel](
        self,
        model: type[T],
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        credential: Any = None,
    ) -> T:
        credential = credential or self.bridge.fresh_credential()
        # Notion's OAuth connect and an internal integration's API token are both bearer tokens.
        if credential is None or credential.kind not in (CredentialKind.OAUTH, CredentialKind.STATIC_TOKEN):
            raise IntegrationError("Connect Notion or attach a Notion API token credential.")
        if not credential.secret_value():
            raise IntegrationError("The Notion credential has no token.")
        return self.http.request_model(
            "GET" if payload is None else "POST",
            f"https://api.notion.com/v1/{path}",
            headers={**credential.auth_headers(), "Notion-Version": "2026-03-11"},
            json=payload,
            model=model,
            error=NotionResponseError.of,
        )

    def probe(self, credential: Any) -> NotionUser:
        """Authenticate using the same transport and error policy as synchronization."""
        return self._request(NotionUser, "users/me", credential=credential)

    def discover_connection(self, credential: Any) -> ConnectionDiscovery:
        """Read the workspace the token's bot belongs to; :meth:`apply_discovery` judges it."""
        bot = self.probe(credential).bot
        return ConnectionDiscovery(data={"workspace_id": bot.workspace_id if bot is not None else ""})

    def apply_discovery(self, discovery: ConnectionDiscovery) -> None:
        """Keep the connection's workspace; refuse a token of another, or one that names none.

        The kept workspace is the first one discovery recorded or, before that,
        the one the connection's Notion account was authorized for: Notion's OAuth
        token answer names it, and connect keeps it in the account's
        ``identity_claims``. A connection with neither (an API token connected
        before discovery kept a workspace) records the workspace it reads.
        """
        workspace = discovery.data.get("workspace_id")
        if not workspace:
            raise IntegrationError(
                "Notion did not say which workspace this token belongs to; "
                "reconnect Notion or attach an internal integration's API token."
            )
        recorded = self.bridge.subscription_state.get("workspace_id")
        account = None if recorded else self.bridge.account
        kept = recorded or (account.identity_claims.get("workspace_id") if account is not None else None)
        if kept and kept != workspace:
            raise IntegrationError("This connection belongs to another Notion workspace; create a separate connection.")
        if not recorded:
            self.bridge.merge_subscription_state(workspace_id=workspace)
        self.bridge.prepare_sync_vault()

    def streams(self, *, deadline: float | None = None) -> Iterable[StreamDefinition]:
        """Keep Knowledge's page namespace and declare independent mapped data sources."""
        self.bridge.require_sync_vault()
        # A workflow can resolve its bridge before taking the advisory lock.
        # Read configuration behind a concurrent save's row lock.
        with transaction.atomic():
            self.bridge.config = self.bridge.lock_capability().config
        yield StreamDefinition(
            "pages", kind=StreamKind.RECORD_REPLICA, mapping_version=self.mapping_version,
            reconcile_interval=self.reconcile_interval,
        )
        retained, bindings = self._validated_bindings()
        for partition, binding in bindings.items():
            retained.pop(partition, None)
            yield self._mapping_stream(binding.stream_key, partition, binding.identity, binding)
        for partition, stream in sorted(retained.items()):
            yield self._mapping_stream(stream.key, partition, stream.config, None)

    def validate_mapping_identities(self) -> None:
        """Refuse a config change that would orphan existing mapping partitions."""
        try:
            self._validated_bindings()
        except IntegrationError as error:
            raise ValidationError({"config": error.public_message}) from None

    def _validated_bindings(self) -> tuple[dict[str, Any], dict[str, NotionMapping]]:
        retained = {
            stream.partition: stream
            for stream in self.bridge.sync_streams.current_for_bridge(self.bridge)
            if stream.key.startswith(_MAPPED_STREAM_PREFIX)
        }
        bindings = self._configured_mappings
        for partition, binding in bindings.items():
            if (prior := retained.get(partition)) is not None:
                self._check_binding_identity(prior, binding)
        return retained, bindings

    @property
    def _configured_mappings(self) -> dict[str, NotionMapping]:
        config = cast(NotionConfig, self.parse_config(self.bridge.config))
        return {binding.data_source_id: binding for binding in config.mappings}

    @staticmethod
    def _check_binding_identity(stream: Any, binding: NotionMapping) -> None:
        if stream.key != binding.stream_key or stream.config != binding.identity:
            raise IntegrationError("An existing Notion data source mapping cannot change its order or target.")

    def _active_binding(self, stream: Any) -> NotionMapping | None:
        binding = self._configured_mappings.get(stream.partition)
        if binding is None or stream.snapshot or not binding.enabled:
            return None
        self._check_binding_identity(stream, binding)
        return binding

    def _mapping_stream(
        self, key: str, partition: str, identity: dict[str, str], binding: NotionMapping | None,
    ) -> StreamDefinition:
        enabled = binding is not None and binding.enabled
        if binding is not None and enabled:
            digest = canonical_json_sha256(binding.model_dump(mode="json"))
            mapper_version = binding.mapper_class().version
        else:
            digest = "withdraw"
            mapper_version = 1
        return StreamDefinition(
            key, partition=partition, kind=StreamKind.RECORD_REPLICA, config=identity,
            mapping_contributions=(
                MappingContribution("notion", self.mapped_version, sequence=0),
                MappingContribution(digest, mapper_version, sequence=1),
            ),
            snapshot=not enabled,
            reconcile_interval=self.reconcile_interval if enabled else None,
        )

    def _listing(
        self, path: str, *, bound: int, after: str | None, edited_since: datetime | None = None,
    ) -> NotionListing:
        payload: dict[str, Any] = {"page_size": bound}
        if after is not None:
            payload["start_cursor"] = after
        if path == "search":
            # Search has no timestamp filter. Read its newest prefix through the
            # boundary minute; inventories keep reading to the end.
            payload["sort"] = {"timestamp": "last_edited_time", "direction": "descending"}
        else:
            payload["sorts"] = [{"timestamp": "last_edited_time", "direction": "ascending"}]
            if edited_since is not None:
                payload["filter"] = {
                    "timestamp": "last_edited_time", "last_edited_time": {"on_or_after": edited_since.isoformat()},
                }
        try:
            listing = self._request(NotionListing, path, payload=payload)
        except NotionResponseError as error:
            if error.refusal.status == 400 and after:
                raise CursorInvalid() from error
            raise
        if path == "search" and edited_since is not None:
            recent = [node for node in listing.results if node.last_edited_time >= edited_since]
            if len(recent) < len(listing.results):
                listing = listing.model_copy(update={"results": recent, "has_more": False, "next_cursor": None})
        return listing

    def extract(self, stream: Any, page_bound: int, *, deadline: float | None = None) -> StreamPage:
        """Commit each bounded batch with its continuation."""
        if stream.key.startswith(_MAPPED_STREAM_PREFIX):
            return self._extract_mapping(stream, min(page_bound, 100), deadline=deadline)
        cursor = NotionCursor.for_stream(stream)
        bound = min(page_bound, 10)
        snapshots: list[NotionSnapshot] = []
        if cursor.phase == "hierarchy" and not cursor.pending:
            links = list(stream.links.filter(external_key__gt=cursor.after).order_by("external_key")[:bound])
            records = self._changes(stream, [NotionSnapshot.model_validate(link.source_payload) for link in links])
            cursor.after = links[-1].external_key if links else ""
            exhausted = len(links) < bound
            return StreamPage(
                records, cursor.completed() if exhausted else cursor.model_dump(mode="json"),
                exhausted=exhausted, reconciled=exhausted and cursor.inventory,
            )

        if not cursor.pending:
            source = None
            if cursor.phase == "sources":
                source = (
                    stream.links.filter(
                        source_payload__node__object="data_source", external_key__gt=cursor.after_source
                    )
                    .order_by("external_key")
                    .first()
                )
                if source is None:
                    cursor.phase = "hierarchy"
                    return StreamPage((), cursor.model_dump(mode="json"), exhausted=False)
            path = "search" if source is None else f"data_sources/{source.external_key}/query"
            try:
                listing = self._listing(path, bound=bound, after=cursor.start_cursor, edited_since=cursor.edited_since)
            except NotionResponseError as error:
                if source is None or error.refusal.status not in {403, 404}:
                    raise
                source_snapshot = NotionSnapshot.model_validate(source.source_payload)
                snapshots.append(NotionSnapshot(node=source_snapshot.node, unavailable=True))
                listing = NotionListing(results=[], has_more=False, next_cursor=None)
            cursor.pending = listing.results
            cursor.observe(listing.results)
            cursor.start_cursor = listing.continuation(cursor.start_cursor)
            if not listing.has_more:
                if source is not None:
                    cursor.after_source = source.external_key
                cursor.phase = "sources"

        while cursor.pending and len(snapshots) < bound:
            if snapshots and deadline is not None and monotonic() >= deadline:
                break
            try:
                node = cursor.pending[0]
                link = stream.links.filter(external_key=str(node.id)).first()
                previous = NotionSnapshot.model_validate(link.source_payload) if link is not None else None
                snapshot = self._snapshot(node, previous=previous)
            except IntegrationError as error:
                if not snapshots or not error.transient:
                    raise
                break
            snapshots.append(snapshot)
            cursor.pending.pop(0)
        return StreamPage(self._changes(stream, snapshots), cursor.model_dump(mode="json"), exhausted=False)

    def _extract_mapping(self, stream: Any, bound: int, *, deadline: float | None) -> StreamPage:
        binding = self._active_binding(stream)
        cursor = NotionMappingCursor.for_stream(stream)
        if binding is None:
            cursor.phase = "withdraw"
            rows = stream.links.exclude(status=LinkStatus.TOMBSTONE)
        elif cursor.phase == "inventory":
            if not stream.cursor and stream.phase == StreamPhase.BASELINE:
                self._verify_source_fields(binding)
            if not cursor.pending:
                listing = self._listing(
                    f"data_sources/{stream.partition}/query", bound=bound, after=cursor.start_cursor,
                    edited_since=cursor.edited_since,
                )
                if listing.request_status is not None and listing.request_status.get("type") != "complete":
                    raise IntegrationError("Notion returned an incomplete data source inventory.")
                if any(not node.belongs_to(stream.partition) for node in listing.results):
                    raise IntegrationError("Notion returned a row outside the selected data source.")
                cursor.pending = listing.results
                cursor.observe(listing.results)
                cursor.start_cursor = listing.continuation(cursor.start_cursor)
                cursor.listed |= bool(listing.results)
            previous = {
                link.external_key: link
                for link in stream.links.filter(external_key__in=[str(node.id) for node in cursor.pending[:bound]])
            }
            records: list[RecordChange] = []
            for node in cursor.pending[:bound]:
                if records and deadline is not None and monotonic() >= deadline:
                    break
                link = previous.get(str(node.id))
                try:
                    snapshot, failure = self._mapped_snapshot(node, binding, previous=self._retained_mapping(link))
                except IntegrationError as error:
                    if not records or not error.transient:
                        raise
                    break
                records.append(self._mapped_change(
                    snapshot, binding, link, tombstone=node.is_trashed, failure=failure,
                ))
            del cursor.pending[:len(records)]
            if not cursor.pending and cursor.start_cursor is None:
                # An empty listing cannot establish absence for retained links.
                cursor.phase = ("absence" if cursor.listed else "confirm_empty") if cursor.inventory else "references"
            return StreamPage(records, cursor.model_dump(mode="json"), exhausted=False)
        elif cursor.phase == "absence":
            rows = stream.links.absence_candidates(started=cursor.started_at, children=False)
        elif cursor.phase == "confirm_empty":
            rows = stream.links.absence_eligible()
        else:
            # Only rows resolve references: a mapping's compound children carry its own payloads.
            rows = stream.links.filter(
                parent__isnull=True,
                status=LinkStatus.CURRENT,
                last_seen_at__gte=cursor.started_at,
            )

        if cursor.phase in {"absence", "confirm_empty"}:
            # These pages may verify exact identities over Notion's per-request API.
            bound = min(bound, 10)
        links = tuple(rows.filter(external_key__gt=cursor.after).order_by("external_key")[:bound])
        if links:
            cursor.after = links[-1].external_key
        exhausted = len(links) < bound
        if cursor.phase == "absence":
            # Native absences preserve failures. A failed identity can still have
            # its membership resolved by a conclusive exact read.
            failed = [link.external_key for link in links if link.status == LinkStatus.FAILED]
            absent = [link.external_key for link in links if link.status != LinkStatus.FAILED]
            records = self._confirm_absent(stream, failed)
            if exhausted:
                cursor.phase, cursor.after = "references", ""
            return StreamPage(records, cursor.model_dump(mode="json"), exhausted=False, absent=absent)
        if cursor.phase == "withdraw":
            records = [self._mapped_tombstone(link) for link in links]
        elif cursor.phase == "confirm_empty":
            records = self._confirm_absent(stream, [link.external_key for link in links])
        else:
            assert binding is not None
            records = [
                self._mapped_change(NotionMappedSnapshot.model_validate(link.source_payload), binding, link)
                for link in links
            ]
        return StreamPage(
            records, ({} if binding is None else cursor.completed()) if exhausted else cursor.model_dump(mode="json"),
            exhausted=exhausted, reconciled=exhausted and cursor.inventory and binding is not None,
        )

    def _verify_source_fields(self, binding: NotionMapping) -> None:
        source = self._read_node("data_source", binding.data_source_id)
        available = {prop.get("id") for prop in source.properties.values()} | {_MARKDOWN_PROPERTY}
        missing = sorted(slot for slot, source_id in binding.field_map.items() if source_id not in available)
        if missing:
            raise IntegrationError(f"Notion data source is missing mapped properties for {', '.join(missing)}.")

    def _confirm_absent(self, stream: Any, keys: Sequence[str]) -> list[RecordChange]:
        return [
            record if record.tombstone or record.failure is not None else replace(
                record,
                failure=SemanticError(
                    "notion_inconsistent_inventory",
                    details={"message": "Notion returned a page omitted from its data source inventory."},
                ),
            )
            for record in self.read_keys(stream, keys)
        ]

    @staticmethod
    def _retained_snapshot(link: Any) -> NotionSnapshot | None:
        if link is None or not link.source_payload:
            return None
        return NotionSnapshot.model_validate(link.source_payload)

    @staticmethod
    def _retained_mapping(link: Any) -> NotionMappedSnapshot | None:
        if link is None or not link.source_payload:
            return None
        payload = link.source_payload
        if "node" in payload:
            # Earlier mapped evidence used the Knowledge envelope.
            previous = NotionNode.model_validate(payload["node"])
            return NotionMappedSnapshot.from_node(previous)
        return NotionMappedSnapshot.model_validate(payload)

    def _mapped_snapshot(
        self, node: NotionNode, binding: NotionMapping, *, previous: NotionMappedSnapshot | None = None,
    ) -> tuple[NotionMappedSnapshot, SemanticError | None]:
        snapshot = NotionMappedSnapshot.from_node(node)
        if node.is_trashed:
            return snapshot, None
        selected = set(binding.field_map.values())
        if _MARKDOWN_PROPERTY in selected:
            body = None
            if previous is not None and previous.last_edited_time == node.last_edited_time:
                body = previous.values.get(_MARKDOWN_PROPERTY)
            if body is None:
                exported = self._snapshot(node)
                if (failure := exported.failure) is not None:
                    return snapshot, failure
                assert exported.content is not None
                body = exported.markdown
            snapshot.values[_MARKDOWN_PROPERTY] = body
        for prop in node.properties.values():
            identity = prop.get("id")
            if identity not in selected:
                continue
            try:
                snapshot.values[identity] = self._property_value(node, identity, prop)
            except NotionResponseError as error:
                if error.refusal.status not in {403, 404}:
                    raise
                return snapshot, _page_unavailable()
            except (KeyError, TypeError, ValueError):
                # The projection will report this selected property as unavailable for this record.
                continue
        return snapshot, None

    def _property_value(self, node: NotionNode, identity: str, prop: Mapping[str, Any]) -> Any:
        kind = prop["type"]
        value = prop[kind]
        if property_needs_items(kind, value, prop):
            value = self._property_items(node, identity, kind)
        return normalize_property_value(kind, value)

    def _property_items(self, node: NotionNode, identity: str, kind: str) -> list[Any]:
        path = f"pages/{node.id}/properties/{quote(identity, safe='%')}"
        values: list[Any] = []
        after = None
        while True:
            query = {"page_size": "100"}
            if after:
                query["start_cursor"] = after
            listing = self._request(NotionPropertyItems, f"{path}?{urlencode(query)}")
            if listing.property_item.get("id") != identity or listing.property_item.get("type") != kind:
                raise ValueError("Notion returned a different property.")
            for item in listing.results:
                if item["id"] != identity or item["type"] != kind:
                    raise ValueError("Notion returned a different property item.")
                values.append(item[kind])
            after = listing.continuation(after)
            if after is None:
                return values

    def _mapped_change(
        self, snapshot: NotionMappedSnapshot, binding: NotionMapping, link: Any, *,
        tombstone: bool = False, failure: SemanticError | None = None,
    ) -> RecordChange:
        projection = None
        if not tombstone and failure is None:
            mapper = binding.mapper_class()()
            config = mapper.parse_config(binding.translator_config)
            try:
                row = mapper.clean(snapshot.values, binding.field_map, config=config)
                projection = mapper.project(
                    row, integration=self.bridge, external_key=str(snapshot.id), config=config,
                )
            except (TypeError, ValueError, ValidationError):
                failure = SemanticError(
                    MAPPING_REFUSED,
                    details={"message": "The configured mapping could not read one or more Notion property values."},
                )
        payload = snapshot.model_dump(mode="json")
        if link is not None and "inventory_started_at" in link.source_payload:
            # Compatibility without a mass rewrite: ignore the retired marker
            # when comparing, and drop it only alongside a real payload change.
            prior = {key: value for key, value in link.source_payload.items() if key != "inventory_started_at"}
            if json_equal(prior, payload):
                payload = link.source_payload
        return RecordChange(
            external_key=str(snapshot.id), source_payload=payload,
            source_hash="" if tombstone else canonical_json_sha256(snapshot.values),
            remote_version=snapshot.last_edited_time.isoformat(),
            # The mapping's own applied evidence is the comparable local projection.
            # Independent user assertions are composed by the destination model.
            projection=link.mapped_payload if link is not None and link.applied_at is not None else None,
            mapped_payload=projection.values if projection is not None else None,
            dependency_digest=projection.dependency_digest if projection is not None else "",
            tombstone=tombstone, failure=failure if not tombstone else None,
            metadata={"label": snapshot.label},
        )

    @staticmethod
    def _mapped_tombstone(link: Any) -> RecordChange:
        return RecordChange(
            external_key=link.external_key, source_payload=link.source_payload, source_hash="",
            projection=link.mapped_payload if link.applied_at is not None else None,
            tombstone=True,
        )

    @staticmethod
    def _stream_mapper(stream: Any) -> FieldMapping:
        mapper = resolve_impl_class(FieldMapping, stream.config["mapping"])
        if mapper.target_model != stream.config["target_model"]:
            raise IntegrationError("An existing Notion data source mapping cannot change its target.")
        return mapper()

    @staticmethod
    def _withdraw_mapping(mapper: FieldMapping, link: Any) -> ApplyResult:
        mapper.withdraw_record(link)
        return ApplyResult(mapped_payload=None)

    def prepare_page(self, stream: Any, page: StreamPage) -> None:
        """Let the destination acquire its page-wide locks in its own order."""
        if not stream.key.startswith(_MAPPED_STREAM_PREFIX):
            return
        changes = [
            (record.external_key, None if record.tombstone else record.mapped_payload)
            for record in page.records if record.failure is None
        ]
        changes.extend((key, None) for key in page.absent)
        if changes:
            links = {
                link.external_key: link
                for link in stream.links.filter(external_key__in={key for key, _ in changes})
                .prefetch_related("target")
            }
            self._stream_mapper(stream).prepare_records(stream, ((links.get(key), values) for key, values in changes))

    def on_absent(self, stream: Any, links: Sequence[Any]) -> Mapping[Any, ApplyResult] | None:
        """Withdraw source assertions when native absence reconciliation confirms a tombstone."""
        if not stream.key.startswith(_MAPPED_STREAM_PREFIX):
            return None
        tombstones = [link for link in links if link.status == LinkStatus.TOMBSTONE]
        if not tombstones:
            return None
        mapper = self._stream_mapper(stream)
        mapper.prepare_records(stream, ((link, None) for link in tombstones))
        return {link.pk: self._withdraw_mapping(mapper, link) for link in tombstones}

    def finish_page(self, stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult]) -> None:
        """Keep a withdrawal snapshot open when the native driver honors a link hold."""
        if stream.key == "pages":
            self._record_partial_pages(stream, page, outcomes)
            self._schedule_knowledge_bindings(stream, page)
            return
        if (
            stream.snapshot and stream.key.startswith(_MAPPED_STREAM_PREFIX)
            and stream.links.filter(external_key__in=[record.external_key for record in page.records])
            .exclude(status=LinkStatus.TOMBSTONE)
            .exists()
        ):
            raise IntegrationError(
                "A Notion link is held. Unpin or resolve held links to finish withdrawing the data source mapping."
            )

        if stream.key.startswith(_MAPPED_STREAM_PREFIX) and not stream.snapshot:
            self._schedule_knowledge_bindings(stream, page)

    @staticmethod
    def _binding_partitions(bindings: Iterable[NotionMapping]) -> set[tuple[str, str]]:
        return {(item.stream_key, item.data_source_id) for item in bindings if item.enabled and item.bind_knowledge}

    def _schedule_knowledge_bindings(self, stream: Any, page: StreamPage) -> None:
        if not page.records:
            return
        eligible = self._binding_partitions(self._configured_mappings.values())
        if not eligible or (stream.key != "pages" and (stream.key, stream.partition) not in eligible):
            return
        records = {
            record.external_key: record for record in page.records if record.failure is None and not record.tombstone
        }
        if not records:
            return
        current = stream.links.filter(
            external_key__in=records, status=LinkStatus.CURRENT, pinned=False,
            mapping_version=stream.mapping_version, target_object_id__isnull=False,
        )
        candidates = {}
        parents = set()
        for key, target_type, target_id, source_hash in current.values_list(
            "external_key", "target_content_type_id", "target_object_id", "source_hash",
        ):
            record = records[key]
            if record.source_hash == source_hash:
                candidates[key] = (target_type, target_id)
                if stream.key == "pages" and (parent := record.mapped_payload.get("parent")):
                    parents.add(parent)
        if parents:
            candidates.update({
                key: (target_type, target_id)
                for key, target_type, target_id in stream.links.filter(
                    target_object_id__in=parents, status=LinkStatus.CURRENT, pinned=False,
                ).values_list("external_key", "target_content_type_id", "target_object_id")
            })
        if candidates:
            # Commit releases Integrate's target/Page locks. Django invokes the
            # callback in the worker's context, so enter a fresh actor context;
            # the binding pass opens the evaluator scope the empty context lacks.
            transaction.on_commit(
                lambda: Context().run(self._bind_current_knowledge, stream.pk, candidates),
            )

    @staticmethod
    def _live_binding_target(target: Any) -> bool:
        return target is not None and not (
            (isinstance(target, TrashMixin) and target.is_trashed)
            or (isinstance(target, MergeableMixin) and target.merged_into_id is not None)
        )

    @evaluator_scope()
    def _bind_current_knowledge(self, stream_id: int, candidates: Mapping[str, tuple[int, str]]) -> None:
        with system_context(reason="notion.knowledge_bindings.identities"):
            bridge = type(self.bridge)._base_manager.get(pk=self.bridge.pk)
            owner = bridge.sync_owner()
            eligible = self._binding_partitions(NotionConfig.model_validate(bridge.config).mappings)
            current = list(bridge.sync_streams.current_for_bridge(bridge))
            stream = next((row for row in current if row.pk == stream_id), None)
            pages_stream = next((row for row in current if row.key == "pages"), None)
            mapped_streams = {
                row.pk: row for row in current
                if not row.snapshot and (row.key, row.partition) in eligible
            }
            if stream is None or pages_stream is None or not mapped_streams:
                return
            editions = {**mapped_streams, pages_stream.pk: pages_stream}
            if stream.pk not in editions:
                return
            links = [
                link for link in stream.links.model.objects.filter(
                    stream_id__in=editions, external_key__in=candidates,
                    status=LinkStatus.CURRENT, pinned=False, target_object_id__isnull=False,
                ).prefetch_related("target").order_by("pk")
                if link.mapping_version == editions[link.stream_id].mapping_version
            ]
            settled = {
                link.external_key for link in links
                if link.stream_id == stream.pk
                and (link.target_content_type_id, link.target_object_id) == candidates[link.external_key]
            }
            page_links = {
                link.external_key: link
                for link in links if link.stream_id == pages_stream.pk and link.external_key in settled
            }
            mapped_targets = []
            for link in links:
                mapped_stream = mapped_streams.get(link.stream_id)
                page_link = page_links.get(link.external_key)
                if mapped_stream is None or page_link is None:
                    continue
                page_source = NotionNode.model_validate(page_link.source_payload["node"])
                if (
                    page_source.belongs_to(mapped_stream.partition)
                    and link.source_payload.get("parent_key") == mapped_stream.partition
                ):
                    mapped_targets.append((link.external_key, link.target))

        if not mapped_targets:
            return
        page_targets = {key: link.target for key, link in page_links.items()}
        page_model = apps.get_model("knowledge", "Page")
        pages = page_model.objects.with_actor(owner).untrashed()
        page_ids = {
            page.pk for page in page_targets.values()
            if isinstance(page, page_model) and page.vault_id == bridge.vault_id and not page.is_trashed
        }
        readable = {
            item.pk: item
            for item in pages.filter(pk__in=page_ids, vault_id=bridge.vault_id)
            .annotate(binding_has_children=pages.has_children_expression()).select_related("markdown")
        }
        bindings = apps.get_model("knowledge", "RecordBinding").objects
        denied = False
        with actor_context(owner), changeset(fresh=True, activity="pull", origin=stream):
            for key, target in mapped_targets:
                original = page_targets.get(key)
                if not isinstance(original, page_model) or original.pk not in page_ids:
                    continue
                if not self._live_binding_target(target):
                    continue
                page = readable.get(original.pk)
                try:
                    if page is None:
                        original.require_access("write", actor=owner)
                        continue
                    if not page.binding_has_children and (
                        page.kind == Page.PageKind.FOLDER or not page.markdown.body.strip()
                    ):
                        continue
                    if not bindings.model.declares_target(type(target)):
                        raise ValidationError("The mapped target does not accept Knowledge bindings.")
                    if bindings.with_actor(owner).for_knowledge(page).for_record(target, role="related").exists():
                        continue
                    page.require_access("write", actor=owner)
                    target.require_access("write", actor=owner)
                    with transaction.atomic():
                        bindings.upsert(page=page, target=target, role="related")
                        target.refresh_from_db()
                        if not self._live_binding_target(target):
                            transaction.set_rollback(True)
                except (PermissionDenied, ValidationError):
                    denied = True
                except ObjectDoesNotExist:
                    # A local deletion won the race to the native target/Page lock.
                    continue
        if denied:
            raise IntegrationError(
                "Notion data was imported, but a Knowledge binding was refused. "
                "Check that the connection owner can edit both records."
            )

    @staticmethod
    def _record_partial_pages(stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult]) -> None:
        promoted = {result.bound_target.pk for result in outcomes if result.bound_target is not None}
        candidates = {
            record.external_key: record for record in page.records
            if record.failure is None and record.target is None and not record.tombstone
            and ((content := record.source_payload.get("content")) and
                 (content.get("truncated") or content.get("unknown_block_ids")))
        }
        if not promoted or not candidates:
            return
        links = stream.links.filter(external_key__in=candidates, target_object_id__in=map(str, promoted))
        for link in links:
            record = candidates[link.external_key]
            if link.source_hash != record.source_hash or link.mapping_version != stream.mapping_version:
                continue
            snapshot = NotionSnapshot.model_validate(link.source_payload)
            failure = snapshot.failure
            if failure is not None and failure.code == "notion_incomplete_markdown":
                link.record_failure(
                    kind=failure.kind, code=failure.code, source_hash=record.source_hash,
                    mapping_version=stream.mapping_version, details=failure.details,
                )

    def _recover_markdown(self, snapshot: NotionSnapshot) -> None:
        root = snapshot.content
        assert root is not None
        if not root.unknown_block_ids:
            return
        visited = {root.id}
        remaining = JSON_MAX_BYTES - len(root.markdown.encode())

        def recover(content: NotionMarkdown, depth: int) -> tuple[dict[UUID, str], set[UUID]]:
            nonlocal remaining
            fragments: dict[UUID, str] = {}
            unresolved: set[UUID] = set()
            unresolved_children: dict[UUID, set[UUID]] = {}
            for block_id in dict.fromkeys(content.unknown_block_ids):
                if (
                    block_id in visited or depth >= _MAX_MARKDOWN_DEPTH
                    or len(visited) > _MAX_MARKDOWN_SUBTREES or remaining <= 0
                ):
                    unresolved.add(block_id)
                    continue
                deadline = sync_deadline()
                if deadline is not None and monotonic() >= deadline:
                    raise IntegrationError("Notion Markdown continuation reached the sync deadline.", transient=True)
                visited.add(block_id)
                try:
                    child = self._request(NotionMarkdown, f"pages/{block_id}/markdown")
                except NotionResponseError as error:
                    if (status := error.refusal.status) is not None and status in {403, 404}:
                        snapshot.unavailable_blocks[block_id] = status
                    elif error.refusal.cause not in {"oversized", "unreadable"}:
                        raise
                    unresolved.add(block_id)
                    continue
                remaining -= len(child.markdown.encode())
                if remaining < 0 or child.id != block_id or (child.truncated and not child.unknown_block_ids):
                    unresolved.add(block_id)
                    continue
                nested, missing = recover(child, depth + 1)
                fragments[block_id] = NotionMarkdownConverter().splice_unknowns(child.markdown, nested)[0]
                unresolved_children[block_id] = missing

            assembled, placed = NotionMarkdownConverter().splice_unknowns(content.markdown, fragments)
            if len(assembled.encode()) > JSON_MAX_BYTES:
                return {}, set(content.unknown_block_ids)
            unresolved.update(fragments.keys() - placed)
            for block_id in placed:
                unresolved.update(unresolved_children[block_id])
            return {block_id: text for block_id, text in fragments.items() if block_id in placed}, unresolved

        snapshot.recovered_subtrees, unresolved = recover(root, 0)
        snapshot.unresolved_blocks = sorted(unresolved)
        snapshot.unavailable_blocks = {
            block_id: status for block_id, status in snapshot.unavailable_blocks.items() if block_id in unresolved
        }

    def _snapshot(self, node: NotionNode, *, previous: NotionSnapshot | None = None) -> NotionSnapshot:
        content = None
        if (
            previous is not None and previous.node == node
            and previous.content is not None and previous.failure is None and not node.is_trashed
        ):
            return previous.model_copy(update={"node": node})
        if node.object == "page" and not node.is_trashed:
            try:
                content = self._request(NotionMarkdown, f"pages/{node.id}/markdown")
            except NotionResponseError as error:
                # A page whose content is refused, like an unavailable one, is its own refusal: its neighbours go on.
                if (cause := error.refusal.cause) in ("oversized", "unreadable"):
                    return NotionSnapshot(node=node, content_refused=cause)
                if error.refusal.status not in {403, 404}:
                    raise
                return NotionSnapshot(node=node, unavailable=True)
            if content.id != node.id:
                raise IntegrationError("Notion returned content for a different page.")
        snapshot = NotionSnapshot(node=node, content=content)
        if content is not None:
            self._recover_markdown(snapshot)
        return snapshot

    def read_keys(self, stream: Any, keys: Sequence[str]) -> Iterable[RecordChange]:
        """Read requested records, distinguishing denied access from confirmed movement or trash."""
        mapped = stream.key.startswith(_MAPPED_STREAM_PREFIX)
        binding = self._active_binding(stream) if mapped else None
        if keys and binding is not None and not stream.cursor and stream.phase == StreamPhase.BASELINE:
            self._verify_source_fields(binding)
        links = {link.external_key: link for link in stream.links.filter(external_key__in=keys)}
        for key in keys:
            link = links[key]
            if mapped:
                yield self._read_mapped_key(stream, binding, link)
                continue
            previous = self._retained_snapshot(link)
            kind = previous.node.object if previous is not None else "page"
            try:
                node = self._read_node(kind, key)
            except NotionResponseError as error:
                if error.refusal.status not in {403, 404} or previous is None:
                    raise
                yield from self._changes(stream, [NotionSnapshot(node=previous.node, unavailable=True)])
                continue
            yield from self._changes(stream, [self._snapshot(node)])

    def _read_node(self, kind: Literal["page", "data_source"], key: str) -> NotionNode:
        node = self._request(NotionNode, f"{kind}s/{key}")
        if str(node.id) != key or node.object != kind:
            raise IntegrationError("Notion returned a different record identity.")
        return node

    def _read_mapped_key(self, stream: Any, binding: NotionMapping | None, link: Any) -> RecordChange:
        if binding is None:
            return self._mapped_tombstone(link)
        previous = self._retained_mapping(link)
        try:
            node = self._read_node("page", link.external_key)
        except NotionResponseError as error:
            if error.refusal.status not in {403, 404}:
                raise
            unavailable = _page_unavailable()
            if previous is None:
                return RecordChange(
                    link.external_key, link.source_payload, link.source_hash,
                    remote_version=link.remote_version, failure=unavailable,
                )
            return self._mapped_change(previous, binding, link, failure=unavailable)
        if node.is_trashed or not node.belongs_to(stream.partition):
            return self._mapped_change(NotionMappedSnapshot.from_node(node), binding, link, tombstone=True)
        snapshot, failure = self._mapped_snapshot(node, binding, previous=previous)
        return self._mapped_change(snapshot, binding, link, failure=failure)

    def _changes(self, stream: Any, snapshots: Sequence[NotionSnapshot]) -> list[RecordChange]:
        keys = {key for snapshot in snapshots for key in (str(snapshot.node.id), snapshot.node.parent_key) if key}
        incomplete = {
            str(snapshot.node.id) for snapshot in snapshots
            if (failure := snapshot.failure) is not None and failure.code == "notion_incomplete_markdown"
        }
        bound = set(stream.links.filter(external_key__in=incomplete, target_object_id__isnull=False)
                    .values_list("external_key", flat=True))
        prepared = []
        for snapshot in snapshots:
            key = str(snapshot.node.id)
            body, failure, source = None, snapshot.failure, None
            partial = key in incomplete and key not in bound
            references: set[str] = set()
            if snapshot.content is not None and (failure is None or partial):
                source = snapshot.markdown
                converter = NotionMarkdownConverter()
                try:
                    body = converter.convert(source)
                    failure = None
                except ValueError as error:
                    failure = SemanticError("notion_unsupported_markup", details={"message": str(error)})
                if self.bridge.rewrite_page_links:
                    references = converter.page_ids - {key}
                    keys.update(references)
            prepared.append((snapshot, body, failure, references, source, partial))
        pages = apps.get_model("knowledge", "Page")
        page_type = ContentType.objects.get_for_model(pages)
        links = {
            link.external_key: link
            for link in stream.links.filter(external_key__in=keys, target_content_type=page_type)
        }
        targets = {
            str(page.pk): page
            for page in pages.objects.filter(
                vault_id=self.bridge.vault_id,
                pk__in=[link.target_object_id for link in links.values()],
            ).select_related("markdown")
        }
        page_links = {
            key: target.wikilink_url
            for key, link in links.items()
            if (target := targets.get(link.target_object_id)) is not None and not target.is_trashed
        } if self.bridge.rewrite_page_links else {}
        title_limit = cast(int, pages._meta.get_field("title").max_length)
        titles = [snapshot.node.label[:title_limit] for snapshot in snapshots]
        occupied: dict[str, int | str] = dict(
            pages.objects.filter(vault_id=self.bridge.vault_id, title__in=titles).untrashed().values_list("title", "pk")
        )
        records = []
        for (snapshot, body, failure, references, source, partial), title in zip(prepared, titles, strict=True):
            node = snapshot.node
            resolved_links = {key: page_links[key] for key in references if key in page_links}
            if body is not None and resolved_links and failure is None:
                assert source is not None
                try:
                    body = NotionMarkdownConverter(resolved_links).convert(source)
                except ValueError as error:
                    body = None
                    failure = SemanticError("notion_unsupported_markup", details={"message": str(error)})
            if body is not None and partial:
                body = (
                    "> **Incomplete Notion import.** Some blocks are unavailable in this copy. "
                    f"[View the source in Notion](https://www.notion.so/{node.id.hex})\n\n{body}"
                )
            link = links.get(str(node.id))
            target = targets.get(link.target_object_id) if link else None
            parent_link = links.get(node.parent_key)
            parent = targets.get(parent_link.target_object_id) if parent_link else None
            if title in occupied and (target is None or occupied[title] != target.pk):
                suffix = f" [{node.id}]"
                title = title[: title_limit - len(suffix)] + suffix
            occupied[title] = target.pk if target is not None else str(node.id)
            mapped = {
                "title": title,
                "parent": str(parent.pk) if parent is not None else None,
                "icon": (node.icon or {}).get("emoji", ""),
                "body": body,
                "kind": Page.PageKind.NOTE if node.object == "page" else Page.PageKind.FOLDER,
            }
            payload = snapshot.model_dump(mode="json")
            records.append(
                RecordChange(
                    str(node.id),
                    payload,
                    "" if node.is_trashed else canonical_json_sha256(payload),
                    node.last_edited_time.isoformat(),
                    target=target,
                    projection=self._projection(target),
                    mapped_payload=mapped,
                    dependency_digest=canonical_json_sha256([mapped["parent"], resolved_links]),
                    tombstone=node.is_trashed,
                    failure=failure,
                )
            )
        return records

    @staticmethod
    def _projection(page: Any) -> dict[str, Any] | None:
        if page is None or page.is_trashed:
            return None
        return {
            "title": page.title,
            "parent": str(page.parent_id) if page.parent_id else None,
            "icon": page.icon,
            "body": page.markdown.body if page.kind != Page.PageKind.FOLDER else None,
            "kind": str(page.kind),
        }

    def apply_record(self, stream: Any, record: RecordChange) -> ApplyResult:
        """Use Knowledge's factories and compare-and-set body writer under the owner's permissions."""
        if stream.key.startswith(_MAPPED_STREAM_PREFIX):
            link = stream.links.get(external_key=record.external_key)
            if record.tombstone:
                return self._withdraw_mapping(self._stream_mapper(stream), link)
            binding = self._active_binding(stream)
            if binding is None:
                raise IntegrationError("The Notion data source mapping was disabled before apply.")
            mapper = binding.mapper_class()()
            config = mapper.parse_config(binding.translator_config)
            owner = self.bridge.sync_owner()
            try:
                with actor_context(owner):
                    mapped_target = mapper.apply_record(record.mapped_payload, link=link, owner=owner, config=config)
            except ValueError as error:
                raise SemanticError(
                    MAPPING_REFUSED, details={"message": "The destination mapping refused this Notion row."},
                ) from error
            if not isinstance(mapped_target, apps.get_model(mapper.target_model)):
                raise SemanticError(MAPPING_REFUSED, details={"message": "Mapping returned a different target kind."})
            return ApplyResult(
                target=mapped_target, mapped_payload=record.mapped_payload, dependency_digest=record.dependency_digest,
            )
        vault = self.bridge.require_sync_vault()
        owner = self.bridge.sync_owner()
        with actor_context(owner):
            pages = apps.get_model("knowledge", "Page").objects
            target = None
            if record.target is not None:
                try:
                    target = (
                        pages.with_actor(owner)
                        .lock_if_supported()
                        .select_related("markdown")
                        .get(pk=record.target.pk, vault=vault)
                    )
                except ObjectDoesNotExist as error:
                    raise SemanticError("local_page_unavailable", kind=SyncFailureKind.CONFLICT) from error
                if self._projection(target) != record.projection:
                    raise SemanticError("local_page_changed", kind=SyncFailureKind.CONFLICT)
            if record.tombstone:
                return ApplyResult(
                    target=target,
                    mapped_payload=self._projection(target),
                    dependency_digest=record.dependency_digest,
                )
            mapped = record.mapped_payload
            parent = pages.with_actor(owner).get(pk=mapped["parent"], vault=vault) if mapped["parent"] else None
            fields = {"title": mapped["title"], "icon": mapped["icon"], "parent": parent}
            if target is None:
                target = pages.create_in(
                    vault,
                    kind=mapped["kind"],
                    **fields,
                    **({"body": mapped["body"]} if mapped["kind"] == Page.PageKind.NOTE else {}),
                )
            else:
                if target.parent_id != (parent.pk if parent else None):
                    target.reparent(parent)
                fields.pop("parent")
                for name, value in fields.items():
                    setattr(target, name, value)
                target.full_clean()
                target.save(update_fields=[*fields, "updated_at"])
                if mapped["kind"] == Page.PageKind.NOTE and target.markdown.body != mapped["body"]:
                    apps.get_model("knowledge", "MarkdownPage").objects.write_body(
                        target,
                        mapped["body"],
                        expected_hash=target.markdown.body_hash,
                    )
            return ApplyResult(
                target=target,
                mapped_payload=mapped,
                dependency_digest=record.dependency_digest,
            )

    def source_url(self, link: Any) -> str:
        """Use Notion's immutable page identity: a child link's is its root's page."""
        return notion_url(UUID(link.root_link.external_key))

    def source_label(self, link: Any) -> str:
        """Project the retained Notion title; a child link without one of its own reads as its root's page."""

        mapped = link.stream.key.startswith(_MAPPED_STREAM_PREFIX)
        root = link.root_link
        for candidate in (link,) if root is link else (link, root):
            if not mapped and candidate.source_payload:
                return NotionSnapshot.model_validate(candidate.source_payload).node.label
            if label := candidate.metadata.get("label"):
                return str(label)
        return super().source_label(root)
