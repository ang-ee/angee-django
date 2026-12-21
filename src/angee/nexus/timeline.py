"""Cross-channel messages on the parties of their confirmed handles and on confirmed circles."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.db import models

from angee.base.permissions import relation_read_queryset
from angee.messaging.managers import MessageQuerySet
from angee.timeline.kinds import Presentation, RecordIdentity, TimelineKind

CORRESPONDENCE_KIND = "nexus.correspondence"


class CorrespondenceKind(TimelineKind):
    """One message pointer per concerned record, with messaging's read policy."""

    id = CORRESPONDENCE_KIND
    sequence = 60
    occurrence = "message"
    at = models.F("_order_at")
    source_models = {
        "messaging.Message": ("sender", "thread", "platform", "direction", "sent_at", "created_at",
                              "preview", "created_by", "is_trashed", "merged_into"),
        "messaging.Part": ("message", "role", "fragment"),
        "messaging.Recipient": ("message", "handle"),
        "messaging.Thread": ("merged_into", "kind"),
        "messaging.ThreadAttachment": ("thread",),
        "parties.Handle": ("party", "party_link_confirmed", "display_name"),
        "parties.Party": ("merged_into", "is_trashed"),
        "parties.Circle": ("parent", "path"),
        "parties.CircleMember": ("party", "circle", "is_confirmed", "is_dismissed"),
    }

    def eligible(self, model: type[models.Model]) -> bool:
        return issubclass(model, (apps.get_model("parties", "Party"), apps.get_model("parties", "Circle")))

    def occurrences(self, record: Any) -> models.QuerySet:
        """Probe membership without the reader-dependent canonical-message collapse.

        A readable redirect remains visible when its survivor is unreadable, so
        this actor-free probe deliberately includes all untrashed inbox copies. The
        eligibility sits inside each arm of the membership and the probe tests the
        arms' existence, so a record whose mail is all trashed or record chatter
        costs its own membership, never a scan of every message.
        """
        eligible = apps.get_model("messaging", "Message")._base_manager.filter(
            MessageQuerySet.inbox_q(), MessageQuerySet.untrashed_q(),
        )
        return self._record_messages(record, eligible)

    @staticmethod
    def _record_messages(record: Any, messages: models.QuerySet) -> models.QuerySet:
        """The ids of ``messages`` the record's parties sent or received (``MessageQuerySet.ids_involving_parties``).

        A party's messages are its confirmed handles', as the inbox selects a
        party's. The readable message owns its envelope, including private
        membership edges.
        """
        party = apps.get_model("parties", "Party")
        circle = apps.get_model("parties", "Circle")
        parties = party._base_manager.all().canonical().filter(party.objects.untrashed_q())
        if isinstance(record, circle):
            subtree = circle._base_manager.filter(circle.objects.subtree_filter(record))
            members = apps.get_model("parties", "CircleMember")._base_manager.filter(
                circle.objects.memberships_filter(subtree, confirmed_only=True),
            )
            parties = parties.filter(pk__in=members.order_by().values("party_id"))
        else:
            parties = parties.filter(pk=record.pk)
        return MessageQuerySet.ids_involving_parties(
            parties,
            handles=apps.get_model("parties", "Handle")._base_manager.all(),
            messages=messages,
            recipients=apps.get_model("messaging", "Recipient")._base_manager.all(),
        )

    def queryset(self, record: Any, actor: Any) -> models.QuerySet:
        message = apps.get_model("messaging", "Message")
        rows = message.objects.filter(pk__in=self._record_messages(record, message._base_manager.all()))
        rows = rows.with_actor(actor).inbox().canonical().scoped()
        return rows.annotate(
            _order_at=rows.chronological_time(),
        ).select_related("created_by").prefetch_related(models.Prefetch(
            "sender", queryset=relation_read_queryset(apps.get_model("parties", "Handle"), rows),
        )).with_title_text()

    def present(self, rows: Iterable[Any]) -> dict[int, Presentation]:
        return {message.pk: Presentation(message.title(), " · ".join(filter(None, (
            message.platform, message.direction, message.preview,
        ))), message.authorship()[1]) for message in rows}

    def records(self, row: Any) -> Iterable[RecordIdentity]:
        """Find concerned records with SQL membership, without hydrating a message fan-out.

        A message concerns the parties of the handles that sent or received it
        (:meth:`MessageQuerySet.involved_handle_ids`), each read through its merge
        redirect: the handle's own party and the party of the handle it merged into.
        Each step is an id union inside ``pk IN``, so no join multiplies rows. An
        unconfirmed link concerns its party too: confirming or withdrawing it
        changes that party's correspondence, which must be read again.
        """
        message = apps.get_model("messaging", "Message")
        handle = apps.get_model("parties", "Handle")
        party = apps.get_model("parties", "Party")
        label = row._meta.concrete_model._meta.label
        if label == "messaging.Message":
            messages = message.objects.filter(pk=row.pk)
        elif label in ("messaging.Recipient", "messaging.Part"):
            messages = message.objects.filter(pk=row.message_id)
        elif label == "parties.Handle":
            # A handle merge keeps messages on the retired handle; its survivor's group concerns them.
            group = handle._base_manager.redirect_groups([row.merged_into_id or row.pk]).values("pk")
            messages = message.objects.filter(pk__in=MessageQuerySet.ids_involving_handles(
                group,
                messages=message._base_manager.all(),
                recipients=apps.get_model("messaging", "Recipient")._base_manager.all(),
            ))
        elif label in ("messaging.Thread", "messaging.ThreadAttachment"):
            messages = message.objects.for_thread(row if label == "messaging.Thread" else row.thread)
        else:
            if label == "parties.Circle":
                parties = party.objects.in_circle(row, confirmed_only=True)
            elif label == "parties.CircleMember":
                parties = party.objects.filter(pk=row.party_id)
            else:
                parties = party.objects.filter(pk__in=(row.pk, row.canonical().pk))
            return self._records(parties)
        handles = handle._base_manager.filter(pk__in=MessageQuerySet.involved_handle_ids(messages)).order_by()
        return self._records(party.objects.canonical().filter(
            pk__in=handles.values("party_id").union(handles.values("merged_into__party_id"), all=True),
        ))

    @staticmethod
    def _records(parties: Iterable[models.Model]) -> list[RecordIdentity]:
        parties = list(parties)
        circle_model = apps.get_model("parties", "Circle")
        circles = list(circle_model.objects.containing_parties(parties, confirmed_only=True))
        return list(dict.fromkeys((type(row), row.pk) for row in (
            *parties, *circles, *circle_model.objects.ancestors_of(circles),
        )))


def timeline_kinds() -> tuple[TimelineKind, ...]:
    """Nexus's contribution to the shared record chronology."""

    return (CorrespondenceKind(),)
