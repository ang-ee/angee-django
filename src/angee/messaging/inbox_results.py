"""Message and exact-content result lenses over one authorized matching population."""

from __future__ import annotations

import operator
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import reduce
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.core.exceptions import BadRequest, ObjectDoesNotExist
from django.db import models
from django.db.models import Case, Count, Exists, F, Max, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Cast, TruncDate
from pydantic import BaseModel, ConfigDict, Field

from angee.base.pagination import valid_page_size
from angee.base.querysets import MergeableQuerySet
from angee.messaging.inbox import InboxPage, MessageInbox
from angee.messaging.inbox_groups import InboxGroupPage, InboxGroups, InboxGroupScope
from angee.messaging.managers import MESSAGE_ORDER


class InboxResultOptions(BaseModel):
    """Row unit, text roles and order; grouping never changes message inclusion."""

    model_config = ConfigDict(frozen=True)
    lens: str = "conversations"
    roles: list[str] = Field(default_factory=list)
    oldest: bool = False
    timezone: str = "UTC"


@dataclass(frozen=True)
class InboxResultRow:
    """One message, exact file/fragment, or unavailable attachment use.

    ``message_id`` names the row's message by public ID; the page carries it.
    """

    id: str
    latest: datetime
    count: int
    part_count: int
    message_id: str
    part: Any | None = None
    file: Any | None = None
    fragment: Any | None = None


class InboxResults:
    """Project and page a MessageInbox result queryset without regrouping client pages."""

    def __init__(self, inbox: MessageInbox, messages: Any, options: InboxResultOptions) -> None:
        if options.lens not in ("conversations", "timeline", "attachments", "text"):
            raise BadRequest("Unknown result lens.")
        self.inbox = inbox
        self.messages = messages
        self.options = options
        self.zone = ZoneInfo(options.timezone)
        self.is_content = options.lens in ("attachments", "text")

    def activity(self, *, require_shared: bool = True) -> Any:
        """A readable matching-use population; known shared keys can skip requalification."""

        if not self.is_content:
            return self.messages.annotate(_identity=F("pk"), _message=F("pk"))
        parts = self.inbox.parts_for(self.messages)
        parts = parts.annotate(
            _message=F("message_id"),
            _order_at=self.messages.chronological_time("message__"),
        )
        if self.options.lens == "attachments":
            files = self.inbox.collection("storage", "File")
            return parts.filter(disposition="attachment").annotate(
                _identity=Case(
                    When(file_id__in=Subquery(files.order_by().values("pk")), then=F("file_id")),
                    default=-F("pk"),
                    output_field=models.BigIntegerField(),
                )
            )
        if set(self.options.roles) - {"title", "body", "quoted", "signature", "attachment"}:
            raise BadRequest("Unknown shared-text part role.")
        # Eligibility needs a second distinct readable message, not the full use
        # count. EXISTS can stop at the first other use of a ubiquitous fragment.
        # The inbox's parts check each candidate use's message through the part's
        # own read and joined eligibility, not a broad message-ID subquery that is
        # aggregated again for every fragment (MessageInbox.parts_for names the
        # scoped fallback while the part's contextual read is unproved).
        other_message = self.inbox.parts.filter(fragment_id=OuterRef("fragment_id")).exclude(
            message_id=OuterRef("message_id")
        )
        parts = parts.filter(fragment_id__isnull=False)
        if require_shared:
            parts = parts.filter(Exists(other_message))
        if self.options.roles:
            parts = parts.filter(role__in=self.options.roles)
        return parts.annotate(_identity=F("fragment_id"))

    def groups(self, axis: str, *, require_shared: bool = True) -> InboxGroups:
        """Declare each applicable axis over the full matching-use population."""

        allowed = (
            {"account", "platform", "conversation", "sender"}
            if self.is_content
            else {"account", "platform", "conversation", "day"}
        )
        if axis not in allowed:
            raise BadRequest("This grouping does not apply to the result lens.")
        rows = self.activity(require_shared=require_shared)
        prefix = "message__" if self.is_content else ""
        kwargs: dict[str, Any] = {
            "identity": "_identity", "message": "_message", "partitioned_messages": not self.is_content,
        }
        if axis == "day":
            rows = rows.annotate(_bucket=Cast(TruncDate("_order_at", tzinfo=self.zone), models.TextField()))
            kwargs.update(timestamp="_order_at", oldest=self.options.oldest)
        elif axis == "platform":
            rows = rows.annotate(_bucket=F(f"{prefix}platform"))
            kwargs.update(empty_label="Unknown platform")
        elif axis == "account":
            accounts = self.inbox.collection("integrate", "Integration")
            rows = rows.annotate(
                _bucket=Case(
                    When(**{f"{prefix}channel_id__in": Subquery(accounts.values("pk"))}, then=F(f"{prefix}channel_id")),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                )
            )
            kwargs.update(objects=accounts, scope_field=f"{prefix}channel_id", empty_label="No account")
        elif axis == "sender":
            # A handle merge keeps messages on the handle they were sent from; they
            # group under its survivor, the identity a reader resolves the redirect to.
            handles = self.inbox.handles
            rows = rows.alias(_sender=MergeableQuerySet.survivor_id(f"{prefix}sender__")).annotate(
                _bucket=Case(
                    When(_sender__in=Subquery(handles.values("pk")), then=F("_sender")),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                )
            )
            kwargs.update(
                objects=handles, scope_field=f"{prefix}sender_id",
                label_field="_sender_name", empty_label="Unknown sender",
            )
            return InboxSenderGroups(rows, **kwargs)
        elif axis == "conversation":
            # A conversation groups under the readable survivor of its thread's
            # redirect: readers resolve a merged record to its canonical one. An
            # unreadable thread is not an exposed grouping identity: a readable
            # message in it groups under its readable survivor, else stands alone.
            # Redirects are flattened to one hop, so the survivor is a column of
            # the row's own thread.
            readable = Subquery(self.inbox.threads.values("pk"))
            rows = rows.alias(_survivor=MergeableQuerySet.survivor_id(f"{prefix}thread__")).annotate(
                _bucket=Case(
                    When(_survivor__in=readable, then=F("_survivor")),
                    When(**{f"{prefix}thread_id__in": readable}, then=F(f"{prefix}thread_id")),
                    default=-F("_message"),
                    output_field=models.BigIntegerField(),
                ),
            )
            kwargs.update(
                label_expression=Value("Standalone message"), scope_field=f"{prefix}thread_id",
                timestamp="_order_at", oldest=self.options.oldest,
            )
            return InboxConversationGroups(rows, inbox=self.inbox, **kwargs)
        return InboxGroups(rows, **kwargs)

    def scoped(self, scope: InboxGroupScope | None, *, require_shared: bool = True) -> Any:
        """Use indexed local-day bounds for leaf pages rather than filtering a date cast."""

        if scope is None:
            return self.activity(require_shared=require_shared)
        if scope.axis == "day":
            if self.is_content or scope.value is None:
                raise BadRequest("Invalid day grouping.")
            day = date.fromisoformat(scope.value)
            return self.activity(require_shared=require_shared).filter(
                _order_at__gte=datetime.combine(day, time.min, self.zone),
                _order_at__lt=datetime.combine(day + timedelta(days=1), time.min, self.zone),
            )
        return self.groups(scope.axis, require_shared=require_shared).scope(scope.value)

    def group_page(self, axis: str, *, page: int = 1, size: int = 25, leaf_size: int = 0) -> InboxGroupPage:
        """Page headers; with ``leaf_size`` each carries its first page, and the page their messages.

        Message rows of every header come from one ranked window over the headers'
        buckets. A content row is a distinct identity, not a message, so each
        content header still pages through :meth:`page`.
        """

        groups = self.groups(axis)
        header = groups.page(page=page, size=size)
        if leaf_size < 1 or not header.rows:
            return replace(header, messages=self.inbox.messages.none())
        if self.is_content:
            carried, pages = header.carry(axis, leaf_size, lambda scope, size: self.page(scope=scope, size=size))
            return replace(
                carried,
                messages=self.inbox.page_messages([row.part.message_id for leaf in pages for row in leaf.rows]),
            )
        keys = [row.key for row in header.rows]
        members = groups.bucket_rows(keys)
        if axis == "day":
            # Local days narrow by their indexed time span before the date cast.
            days = sorted(date.fromisoformat(key) for key in keys)
            members = members.filter(
                _order_at__gte=datetime.combine(days[0], time.min, self.zone),
                _order_at__lt=datetime.combine(days[-1] + timedelta(days=1), time.min, self.zone),
            )
        order = MESSAGE_ORDER.ordering(oldest_first=self.options.oldest)
        kept = members.first_per_group("_bucket", order_by=order, limit=valid_page_size(leaf_size)).order_by(*order)
        carried_rows: dict[Any, list[InboxResultRow]] = defaultdict(list)
        ids = []
        for bucket, pk, sqid, order_at in kept.values_list("_bucket", "pk", "sqid", "_order_at"):
            carried_rows[bucket].append(InboxResultRow(f"message:{sqid}", order_at, 1, 0, str(sqid)))
            ids.append(pk)
        return replace(
            header,
            rows=[replace(row, rows=carried_rows.get(row.key, [])) for row in header.rows],
            messages=self.inbox.page_messages(ids),
        )

    def page(self, *, scope: InboxGroupScope | None = None, page: int = 1, size: int = 25) -> InboxPage:
        """Page distinct content first, then fetch one bounded source use per row."""

        activity = self.scoped(scope)
        if not self.is_content:
            count = activity.count()
            selected = list(
                activity.chronological(oldest_first=self.options.oldest)
                .values_list("pk", "sqid", "_order_at")[InboxPage.window(page, size)]
            )
            return InboxPage(
                [InboxResultRow(f"message:{sqid}", order_at, 1, 0, str(sqid)) for _, sqid, order_at in selected],
                count,
                count,
                self.inbox.page_messages([pk for pk, _, _ in selected]),
            )
        groups = (
            activity.scoped_for_aggregate()
            .order_by()
            .values("_identity")
            .annotate(
                latest=Max("_order_at"), messages=Count("message_id", distinct=True), parts=Count("pk", distinct=True)
            )
        )
        selected = list(
            groups.order_by("latest" if self.options.oldest else "-latest", "_identity")[InboxPage.window(page, size)]
        )
        keys = [row["_identity"] for row in selected]
        latest = {row["_identity"]: row["latest"] for row in selected}
        # The header page already knows each content identity's latest time.
        # Resolve the deterministic part tie-break only at those bounded points;
        # ranking every historical use repeats expensive content predicates.
        # One identity term per row would repeat the identity's permission
        # subquery: two key sets bound the read, then the exact pairs are kept.
        bounded = (
            self.scoped(scope, require_shared=False)
            .filter(_identity__in=keys, _order_at__in=list(latest.values()))
            .order_by()
            .values("_identity", "_order_at")
            .annotate(source_id=Max("pk"))
            .values_list("_identity", "_order_at", "source_id")
            if selected
            else []
        )
        source_ids = {key: pk for key, order_at, pk in bounded if order_at == latest[key]}
        parts = {
            part.pk: part for part in self.inbox.parts.filter(pk__in=source_ids.values()).select_related("fragment")
        }
        sources = {key: parts[pk] for key, pk in source_ids.items()}
        files = (
            {record.pk: record for record in self.inbox.collection("storage", "File").filter(pk__in=keys)}
            if self.options.lens == "attachments"
            else {}
        )
        message_model = self.inbox.messages.model
        rows = []
        for group in selected:
            key = group["_identity"]
            part = sources[key]
            file = files.get(key)
            fragment = part.fragment if self.options.lens == "text" else None
            target = f"file:{file.sqid}" if file else f"fragment:{fragment.sqid}" if fragment else f"part:{part.sqid}"
            rows.append(
                InboxResultRow(
                    target,
                    group["latest"],
                    group["messages"],
                    group["parts"],
                    message_model.public_id_from_pk(part.message_id),
                    part,
                    file,
                    fragment,
                )
            )
        totals = (
            activity.order_by()
            .values("_identity", "message_id")
            .aggregate(records=Count("_identity", distinct=True), messages=Count("message_id", distinct=True))
        )
        return InboxPage(
            rows,
            totals["records"],
            totals["messages"],
            self.inbox.page_messages([part.message_id for part in sources.values()]),
        )


class InboxSenderGroups(InboxGroups):
    """Senders grouped under their merge survivor; a drill-down selects the group on the sender index."""

    def bucket_rows(self, keys: Sequence[Any]) -> Any:
        """Select each survivor's redirect group by ``sender_id``, never a scan of the bucket CASE."""

        present = [key for key in keys if key is not None]
        assert self.objects is not None
        group = self.objects.model._base_manager.redirect_groups(present).values("pk")
        predicate = Q(**{f"{self.scope_field}__in": Subquery(group)})
        if len(present) < len(keys):
            predicate |= Q(_bucket__isnull=True)
        return self.rows.filter(predicate)


class InboxConversationGroups(InboxGroups):
    """A mixed survivor-thread/standalone axis; model owners encode and resolve public IDs."""

    def __init__(self, rows: Any, *, inbox: MessageInbox, **kwargs: Any) -> None:
        super().__init__(rows, **kwargs)
        self.inbox = inbox

    def page(self, *, page: int = 1, size: int = 25) -> InboxGroupPage:
        result = super().page(page=page, size=size)
        keys = [int(cast(str, row.value)) for row in result.rows]
        threads = self.inbox.threads.filter(pk__in=[key for key in keys if key > 0])
        titles = threads.conversation_labels()
        context = {thread.pk: thread for thread in threads.only("pk", "platform", "channel_id", "modality")}
        accounts = dict(self.inbox.collection("integrate", "Integration").filter(
            pk__in=[thread.channel_id for thread in context.values() if thread.channel_id],
        ).values_list("pk", "display_name"))
        rows = []
        for row in result.rows:
            key = int(cast(str, row.value))
            owner = self.inbox.threads.model if key > 0 else self.inbox.messages.model
            kind = "thread" if key > 0 else "message"
            thread = context.get(key)
            rows.append(replace(
                row,
                value=f"{kind}:{owner.public_id_from_pk(abs(key))}",
                label=titles.get(key, "") if key > 0 else "Standalone message",
                platform=thread.platform if thread else "",
                account=accounts.get(thread.channel_id, "") if thread else "",
                modality=thread.modality if thread else "",
            ))
        return replace(result, rows=rows)

    def scope(self, value: str | None) -> Any:
        """Select one bucket by its public ID; a redirect under a readable survivor is not a key."""

        kind, _, public_id = (value or "").partition(":")
        if kind == "thread":
            record = self.inbox.threads.from_public_id(public_id)
            if record is None or (
                record.merged_into_id is not None
                and self.inbox.threads.filter(pk=record.merged_into_id).exists()
            ):
                raise ObjectDoesNotExist("Conversation unavailable.")
            return self.bucket_rows([record.pk])
        if kind != "message":
            raise BadRequest("Unknown conversation selection.")
        record = self.inbox.messages.from_public_id(public_id)
        if record is None:
            raise ObjectDoesNotExist("Conversation unavailable.")
        return self.bucket_rows([-record.pk]).filter(_bucket=-record.pk)

    def bucket_rows(self, keys: Sequence[Any]) -> Any:
        """Select buckets through member threads and message keys, never a scan of the bucket CASE.

        A survivor's bucket spans :meth:`Thread.member_threads`, readable or not: a
        redirect is identity, not content, while every message stays gated by the
        rows. A redirect key (its survivor unreadable) and a standalone message are
        their own buckets.
        """

        threads = list(self.inbox.threads.filter(pk__in=[key for key in keys if key > 0]).only("pk", "merged_into_id"))
        redirects = [thread.pk for thread in threads if thread.merged_into_id is not None]
        predicate = Q(**{f"{self.scope_field}__in": redirects}) | Q(
            **{f"{self.message}__in": [-key for key in keys if key < 0]}
        )
        survivors = [thread.member_threads() for thread in threads if thread.merged_into_id is None]
        if survivors:
            members = reduce(operator.or_, survivors)
            predicate |= Q(**{f"{self.scope_field}__in": Subquery(members.values("pk"))})
        return self.rows.filter(predicate)
