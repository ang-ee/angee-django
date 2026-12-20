"""Server-paged navigator identities and their covered message activity."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    FilteredRelation,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from pydantic import BaseModel, ConfigDict

from angee.base.expressions import WindowSum
from angee.base.querysets import MergeableQuerySet
from angee.messaging.inbox import InboxCoverage, InboxPage, MessageInbox
from angee.messaging.inbox_groups import InboxGroup, InboxGroupPage, InboxGroups, InboxGroupScope
from angee.messaging.managers import MESSAGE_ORDER


@dataclass(frozen=True)
class InboxNavigatorRow:
    """One readable navigator identity with activity measured inside its current scope.

    A tree lens row stands for a membership ``bucket``; the circles lens's rows
    also carry it as their ``circle``.
    """

    id: str
    label: str
    count: int
    latest: datetime | None
    first: datetime | None
    preview: str
    handle: Any | None = None
    party: Any | None = None
    thread: Any | None = None
    circle: Any | None = None
    parent_id: str | None = None
    has_children: bool = False
    bucket: Any | None = None


@dataclass(frozen=True)
class InboxMembershipSource:
    """Readable buckets and the readable membership rows that place parties in them.

    Each ``memberships`` row carries ``party_id`` and the foreign key ``bucket`` to
    a row of ``buckets``; both querysets are already scoped to the reader. A
    bucket's public ID comes from ``buckets`` and its ``label`` column names and
    orders it. Identities in no membership form the final ``unassigned`` bucket.
    A ``tree`` source's buckets compose
    :class:`~angee.base.models.hierarchy.HierarchyMixin`: a bucket holds the
    members of its whole subtree, and a tree lens pages buckets by ``parent``.
    """

    buckets: Any
    memberships: Any
    bucket: str
    label: str
    unassigned: str
    tree: bool = False


class InboxNavigatorOptions(BaseModel):
    """Finder predicates and order, independent of matching-message filters."""

    model_config = ConfigDict(frozen=True)
    lens: str = "senders"
    text: str = ""
    include_sent: bool = False
    sort: str = "recent"
    link: str = ""

    @property
    def recipient_activity(self) -> bool:
        """Whether one message can contribute multiple recipient identities."""

        return self.lens != "groups" and (self.include_sent or self.lens in ("recipients", "circles"))


class InboxNavigator(MessageInbox):
    """Project canonical people or exact handles from explicit covered activity.

    A subclass groups identities by its own memberships by declaring a source:
    it names, in :attr:`membership_axes`, a method returning the axis's
    :class:`InboxMembershipSource`, and maps a tree lens over such an axis in
    :attr:`tree_lenses`. Header pages, scoped identity pages and the tree's rows
    follow from the source.
    """

    membership_axes: ClassVar[Mapping[str, str]] = {
        "circle": "circle_membership_source",
        "organization": "organization_membership_source",
    }
    """Axes grouping identities by party membership: the axis, then the method returning its source."""

    tree_lenses: ClassVar[Mapping[str, str]] = {"circles": "circle"}
    """Lenses paging a tree source's buckets as rows: the lens, then its axis in :attr:`membership_axes`.

    A tree lens counts its members' sent and received activity, and its text
    search matches bucket labels; its rows' IDs are ``<axis>:<public ID>``.
    """

    def __init__(self, queryset: Any, coverage: InboxCoverage, options: InboxNavigatorOptions) -> None:
        super().__init__(queryset)
        self.coverage_input = coverage
        self.options = options

    def circle_membership_source(self) -> InboxMembershipSource:
        """Readable circles; a circle holds the confirmed members of its subtree."""

        circles = self.collection("parties", "Circle")
        return InboxMembershipSource(
            circles, circles.memberships(confirmed_only=True),
            bucket="circle", label="name", unassigned="No circle", tree=True,
        )

    def organization_membership_source(self) -> InboxMembershipSource:
        """Readable organisations and the current readable relationships to them."""

        return InboxMembershipSource(
            self.collection("parties", "Organization"), self.parties.organization_memberships(),
            bucket="other_party", label="display_name", unassigned="No organisation",
        )

    def membership_groups(self, axis: str) -> InboxMembershipGroups:
        """Bind a declared membership axis to the source its method returns (:attr:`membership_axes`)."""

        return InboxMembershipGroups(self, axis, getattr(self, self.membership_axes[axis])())

    @staticmethod
    def _resolved_handle(name: str, through: str) -> dict[str, Any]:
        """Alias the handle reached through ``through`` as its merge survivor, with its party link.

        A handle merge keeps messages and recipients on the retired handle; the
        navigator reads them as the survivor's activity.
        """

        return {
            name: MergeableQuerySet.survivor_id(through),
            f"{name}_party": MergeableQuerySet.survivor_field(through, "party_id"),
            f"{name}_confirmed": MergeableQuerySet.survivor_field(through, "party_link_confirmed"),
        }

    def activity(self) -> Any:
        """One row per eligible author/recipient, with authorized canonical identity."""

        if self.options.lens == "groups":
            threads = self.threads.filter(modality="group")
            if self.options.text.strip():
                threads = threads.filter(title__text__icontains=self.options.text.strip())
            return (
                self.coverage(self.coverage_input)
                .filter(thread_id__in=Subquery(threads.values("pk")))
                .annotate(
                    _identity=F("thread_id"),
                    _candidate=F("thread_id"),
                    _party=Value(None, output_field=models.BigIntegerField()),
                )
            )
        tree = self.options.lens in self.tree_lenses
        handles = self.handles.excluding_identity_of(self.user_id)
        party_ids = Subquery(self.parties.order_by().values("pk"))
        activity = self.coverage(self.coverage_input)
        if self.options.recipient_activity or tree:
            activity = activity.annotate(
                _recipient=FilteredRelation("recipients", condition=Q(direction="outbound")),
            ).annotate(
                _recipient_readable=Exists(self.recipients.filter(pk=OuterRef("_recipient__pk"))),
            ).filter(
                Q(direction="inbound") | Q(direction="outbound", _recipient_readable=True)
            ).alias(
                **self._resolved_handle("_sender", "sender__"),
                **self._resolved_handle("_recipient_handle", "_recipient__handle__"),
            ).annotate(
                _candidate=Case(When(direction="inbound", then=F("_sender")), default=F("_recipient_handle")),
                _party=Case(
                    When(
                        direction="inbound",
                        _sender_confirmed=True,
                        _sender_party__in=party_ids,
                        then=F("_sender_party"),
                    ),
                    When(
                        direction="outbound",
                        _recipient_handle_confirmed=True,
                        _recipient_handle_party__in=party_ids,
                        then=F("_recipient_handle_party"),
                    ),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                ),
            )
        else:
            activity = activity.filter(direction="inbound").alias(**self._resolved_handle("_sender", "sender__"))
            activity = activity.annotate(
                _candidate=F("_sender"),
                _party=Case(
                    When(_sender_confirmed=True, _sender_party__in=party_ids, then=F("_sender_party")),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                ),
            )
        activity = activity.filter(_candidate__in=Subquery(handles.order_by().values("pk"))).annotate(
            _identity=Coalesce("_party", -F("_candidate")),
        )
        if self.options.lens == "recipients":
            activity = activity.filter(direction="outbound")
        if self.options.lens == "handles":
            activity = activity.annotate(_identity=-F("_candidate"))
        text, link = ("", "") if tree else (self.options.text, self.options.link)
        if text.strip():
            found = handles.filter(
                Q(_sender_name__icontains=text.strip())
                | Q(value__icontains=text.strip())
                | Q(normalized_value__icontains=text.strip())
            )
            activity = activity.filter(
                Q(_candidate__in=Subquery(found.order_by().values("pk")))
                | Q(_party__in=Subquery(found.filter(party_link_confirmed=True).order_by().values("party_id")))
            )
        if link == "confirmed":
            activity = activity.filter(_party__isnull=False)
        elif link in ("suggested", "unlinked"):
            candidates = (
                handles.filter(party_id__in=party_ids)
                if link == "suggested"
                else handles.exclude(party_id__in=party_ids)
            )
            activity = activity.filter(_party__isnull=True, _candidate__in=Subquery(candidates.order_by().values("pk")))
        elif link:
            raise ValueError("Unknown identity link state.")
        return activity

    def groups(self, axis: str) -> InboxGroups | InboxMembershipGroups:
        """Bind a navigator axis to its covered activity and readable identities."""

        if self.options.lens == "groups" and axis not in ("platform", "account", "recency"):
            raise ValueError("This grouping does not apply to group chats.")
        if axis in self.membership_axes:
            return self.membership_groups(axis)
        activity = self.activity()
        if axis == "platform":
            return InboxGroups(
                activity.annotate(_bucket=F("platform")), identity="_identity", empty_label="Unknown platform"
            )
        if axis == "account":
            accounts = self.collection("integrate", "Integration")
            activity = activity.annotate(
                _bucket=Case(
                    When(channel_id__in=Subquery(accounts.values("pk")), then=F("channel_id")),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                )
            )
            return InboxGroups(
                activity, identity="_identity", objects=accounts, scope_field="channel_id", empty_label="No account"
            )
        if axis == "group":
            total_rows = activity
            threads = self.threads.filter(modality="group")
            group_activity = activity.filter(thread_id__in=Subquery(threads.values("pk")))
            activity = activity.annotate(
                _bucket=Case(
                    When(thread_id__in=Subquery(threads.values("pk")), then=F("thread_id")),
                    default=Value(None),
                    output_field=models.BigIntegerField(),
                )
            ).filter(Q(_bucket__isnull=False) | ~Exists(group_activity.filter(_identity=OuterRef("_identity"))))
            return InboxGroups(
                activity,
                identity="_identity",
                total_rows=total_rows,
                objects=threads,
                label_field="title__text",
                scope_field="thread_id",
                empty_label="Direct only",
            )
        if axis == "link":
            suggested = self.handles.filter(party_id__in=Subquery(self.parties.values("pk")))
            activity = activity.annotate(
                _bucket=Case(
                    When(_party__isnull=False, then=Value("confirmed")),
                    When(_candidate__in=Subquery(suggested.values("pk")), then=Value("suggested")),
                    default=Value("unlinked"),
                    output_field=models.TextField(),
                )
            )
            return InboxGroups(
                activity,
                identity="_identity",
                choices=(
                    ("confirmed", "Confirmed"),
                    ("suggested", "Suggested"),
                    ("unlinked", "Unlinked"),
                ),
            )
        if axis == "recency":
            zone = ZoneInfo(self.coverage_input.timezone)
            today = timezone.now().astimezone(zone).date()
            total_rows = activity
            starts = (
                ("today", today),
                ("yesterday", today - timedelta(days=1)),
                ("week", today - timedelta(days=today.weekday())),
                ("month", today.replace(day=1)),
            )
            # Latest activity >= a boundary iff at least one covered message
            # reaches it. Filter by the indexed time before projecting identities,
            # then retain their full history inside the first matching bucket.
            activity = activity.annotate(
                _bucket=Case(
                    *(
                        When(
                            _identity__in=Subquery(
                                activity.filter(_order_at__gte=datetime.combine(start, time.min, zone))
                                .order_by().values("_identity")
                            ),
                            then=Value(key),
                        )
                        for key, start in starts
                    ),
                    default=Value("older"),
                    output_field=models.TextField(),
                )
            )
            return InboxGroups(
                activity,
                identity="_identity",
                total_rows=total_rows,
                choices=(
                    ("today", "Today"),
                    ("yesterday", "Yesterday"),
                    ("week", "This week"),
                    ("month", "This month"),
                    ("older", "Older"),
                ),
            )
        raise ValueError("Unknown navigator grouping.")

    def group_page(self, axis: str, *, page: int = 1, size: int = 25, leaf_size: int = 0) -> InboxGroupPage:
        """Page headers; with ``leaf_size`` each carries its first identity page.

        Identity rows aggregate inside their bucket and membership buckets overlap,
        so each header pages through :meth:`page` within the one request.
        """

        header = self.groups(axis).page(page=page, size=size)
        if leaf_size < 1:
            return header
        carried, _ = header.carry(axis, leaf_size, lambda scope, size: self.page(scope=scope, size=size))
        return carried

    def page(
        self, *, scope: InboxGroupScope | None = None, parent: str | None = None, page: int = 1, size: int = 25
    ) -> InboxPage:
        """Select identities in SQL before fetching their bounded previews."""

        if self.options.lens in self.tree_lenses:
            return self.membership_groups(self.tree_lenses[self.options.lens]).tree(parent=parent, page=page, size=size)
        if self.options.lens not in ("senders", "recipients", "handles", "groups"):
            raise ValueError("Unknown navigator lens.")
        is_group = self.options.lens == "groups"
        records = self.threads if is_group else self.handles
        activity = self.groups(scope.axis).scope(scope.value) if scope else self.activity()
        message_count = Count("pk", distinct=self.options.recipient_activity)
        groups = (
            activity.scoped_for_aggregate()
            .order_by()
            .values("_identity")
            .annotate(
                total=message_count,
                latest=Max("_order_at"),
                first=Min("_order_at"),
                handle_pk=Min("_candidate"),
            )
        )
        order = {"recent": "-latest", "name": "_name", "count": "-total", "first": "first"}.get(self.options.sort)
        if order is None:
            raise ValueError("Unknown sender order.")
        name = F("thread__title__text") if is_group else self.handles.sender_name_expression("sender__")
        if self.options.recipient_activity:
            name = Case(
                When(direction="inbound", then=name),
                default=self.handles.sender_name_expression("_recipient__handle__"),
            )
        groups = groups.annotate(_name=Min(name), _group_count=Window(Count("*")))
        if not self.options.recipient_activity:
            groups = groups.annotate(_message_count=WindowSum(message_count))
        selected = list(
            groups.order_by(order, "_name", "_identity")[InboxPage.window(page, size)]
        )
        count = selected[0]["_group_count"] if selected else groups.count() if page > 1 else 0
        keys = [row["_identity"] for row in selected]
        previews = (
            activity.filter(_identity__in=keys)
            .first_per_group("_identity", order_by=[F("_order_at").desc(), F("pk").desc()], limit=1)
            .values_list("_identity", "preview")
        )
        preview_by_identity = dict(previews)
        parties = {
            party.pk: party for party in self.parties.filter(pk__in=[key for key in keys if key > 0 and not is_group])
        }
        if not is_group:
            # A row shows its handle's identity: load each handle's party and the
            # avatars once per page, scoped to the actor, never one row at a time.
            party_model = apps.get_model("parties", "Party")
            file_model = apps.get_model("storage", "File")
            party_rows = (
                party_model.objects.none()
                if self.actor is None
                else party_model.objects.with_actor(self.actor).with_action("read")
            )
            file_rows = (
                file_model.objects.none()
                if self.actor is None
                else file_model.objects.with_actor(self.actor).with_action("read")
            )
            records = records.prefetch_related(
                Prefetch("party", queryset=party_rows.with_display_avatars(self.actor)),
                Prefetch("avatar", queryset=file_rows),
            )
        selected_records = {
            record.pk: record for record in records.filter(pk__in=[row["handle_pk"] for row in selected])
        }
        group_labels = records.filter(pk__in=list(selected_records)).conversation_labels() if is_group else {}
        return InboxPage(
            [
                InboxNavigatorRow(
                    id=f"thread:{record.sqid}"
                    if is_group
                    else f"party:{parties[key].sqid}"
                    if key in parties
                    else f"handle:{record.sqid}",
                    label=group_labels[record.pk] if is_group else row["_name"],
                    handle=None if is_group else record,
                    party=parties.get(key),
                    thread=record if is_group else None,
                    count=row["total"],
                    latest=row["latest"],
                    first=row["first"],
                    preview=preview_by_identity.get(key, ""),
                )
                for row in selected
                for key in [row["_identity"]]
                for record in [selected_records[row["handle_pk"]]]
            ],
            count,
            selected[0]["_message_count"]
            if selected and not self.options.recipient_activity
            else activity.order_by().values("pk").distinct().count(),
        )


class InboxMembershipGroups:
    """Overlapping readable buckets of one membership axis, counted before pagination."""

    def __init__(self, navigator: InboxNavigator, axis: str, source: InboxMembershipSource) -> None:
        self.navigator = navigator
        self.axis = axis
        self.source = source
        self.activity = navigator.activity()

    def members(self, record: Any | None = None) -> Any:
        """Membership rows of one bucket, or of the bucket an enclosing header query correlates.

        A tree bucket holds its subtree's rows: their buckets' paths start with its
        path, and they share its ``hierarchy_scope_fields``, which narrow the scan.
        """

        def value(field: str) -> Any:
            return getattr(record, field) if record is not None else OuterRef(OuterRef(field))

        bucket, memberships = self.source.bucket, self.source.memberships
        if not self.source.tree:
            return memberships.filter(**{bucket: value("pk")})
        model = self.source.buckets.model
        scope = [model._meta.get_field(name).attname for name in model.hierarchy_scope_fields]
        return memberships.filter(
            **{f"{bucket}__path__startswith": value("path")}, **{f"{bucket}__{field}": value(field) for field in scope}
        )

    def scope(self, value: str | None) -> Any:
        """Select all activity of a bucket's members, preserving each identity once."""

        if value is None:
            return self.activity.exclude(_party__in=Subquery(self.source.memberships.order_by().values("party_id")))
        record = self.source.buckets.from_public_id(value)
        if record is None:
            raise ValueError("Group unavailable.")
        return self.activity.filter(_party__in=Subquery(self.members(record).order_by().values("party_id")))

    def annotated(self) -> Any:
        """SQL-correlated counts retain overlap without loading the message corpus."""

        activity = self.activity.filter(_party__in=Subquery(self.members().order_by().values("party_id")))
        aggregate = (
            activity.scoped_for_aggregate()
            .order_by()
            .annotate(_all=Value(0))
            .values("_all")
            .annotate(records=Count("_identity", distinct=True), messages=Count("pk", distinct=True))
        )
        return self.source.buckets.annotate(
            _records=Coalesce(Subquery(aggregate.values("records")[:1]), Value(0)),
            _messages=Coalesce(Subquery(aggregate.values("messages")[:1]), Value(0)),
            _latest=Subquery(activity.order_by(*MESSAGE_ORDER.ordering()).values("_order_at")[:1]),
            _first=Subquery(activity.order_by(*MESSAGE_ORDER.ordering(oldest_first=True)).values("_order_at")[:1]),
            _preview=Subquery(activity.order_by(*MESSAGE_ORDER.ordering()).values("preview")[:1]),
        )

    def page(self, *, page: int = 1, size: int = 25) -> InboxGroupPage:
        """Page nonempty membership headers and one final unassigned bucket."""

        window = InboxPage.window(page, size)
        label = self.source.label
        objects = self.annotated().filter(_records__gt=0).order_by(label, "pk")
        unassigned = (
            self.scope(None)
            .scoped_for_aggregate()
            .order_by()
            .aggregate(records=Count("_identity", distinct=True), messages=Count("pk", distinct=True))
        )
        object_count = objects.count()
        rows = [
            InboxGroup(str(record.sqid), getattr(record, label), record._records, record._messages)
            for record in objects[window]
        ]
        if unassigned["records"] and window.start <= object_count < window.stop:
            rows.append(InboxGroup(None, self.source.unassigned, unassigned["records"], unassigned["messages"]))
        totals = (
            self.activity.scoped_for_aggregate()
            .order_by()
            .aggregate(records=Count("_identity", distinct=True), messages=Count("pk", distinct=True))
        )
        return InboxGroupPage(rows, object_count + bool(unassigned["records"]), totals["records"], totals["messages"])

    def tree(self, *, parent: str | None, page: int, size: int) -> InboxPage:
        """Page a tree source's readable sibling buckets; empty buckets remain selectable and expandable."""

        if not self.source.tree:
            raise ImproperlyConfigured(f"The {self.axis!r} membership source has no tree to page.")
        buckets, label, text = self.source.buckets, self.source.label, self.navigator.options.text.strip()
        objects = self.annotated()
        if text:
            objects = objects.filter(**{f"{label}__icontains": text})
        elif parent:
            selected = buckets.from_public_id(parent)
            if selected is None:
                raise ValueError("Group unavailable.")
            objects = objects.filter(parent=selected)
        else:
            objects = objects.exclude(parent_id__in=Subquery(buckets.order_by().values("pk")))
        order = {"name": label, "recent": "-_latest", "count": "-_messages", "first": "_first"}.get(
            self.navigator.options.sort
        )
        if order is None:
            raise ValueError("Unknown group order.")
        objects = objects.annotate(_children=Exists(buckets.filter(parent_id=OuterRef("pk"))))
        rows = list(
            objects.order_by(
                F(order.lstrip("-")).desc(nulls_last=True) if order.startswith("-") else F(order).asc(nulls_last=True),
                label,
                "pk",
            )[InboxPage.window(page, size)]
        )
        parents = {record.pk: str(record.sqid) for record in buckets.filter(pk__in=[row.parent_id for row in rows])}
        return InboxPage(
            [
                InboxNavigatorRow(
                    id=f"{self.axis}:{record.sqid}",
                    label=getattr(record, label),
                    bucket=record,
                    circle=record if self.axis == "circle" else None,
                    count=record._messages,
                    latest=record._latest,
                    first=record._first,
                    preview=record._preview or "",
                    parent_id=f"{self.axis}:{parents[record.parent_id]}" if record.parent_id in parents else None,
                    has_children=record._children and not text,
                )
                for record in rows
            ],
            objects.count(),
            self.activity.order_by().values("pk").distinct().count(),
        )
