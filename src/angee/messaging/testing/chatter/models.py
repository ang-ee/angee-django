"""A REBAC-gated threaded record for the F-v messaging tests.

``ChatterDoc`` is a document that composes
:class:`~angee.messaging.models.ThreadedModelMixin`: a real REBAC resource whose
``read``/``write``/``comment`` permissions diverge, so the messaging tests can drive
the surface-isolation scenarios that ``ThreadedTicket`` (ungated — ``can_post``
always allows) cannot:

- **part 1** — an actor granted ``writer`` may change a tracked field (``write``)
  but may not post comments (``comment``); native history captures the edit
  without consulting ``can_post``.
- **part 3** — a user with no grant cannot read the record or its activities.
  Scheduling requires record comment; an assigned reader may act on their
  activity (``angee.projects.testing.chatter``) without gaining record access.

The native ``thread_post_access="comment"`` default diverges from the ``write``
that authorizes saving a tracked field; thread reads keep their ``read`` default.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Self

from django.conf import settings
from django.db import models

from angee.base.fields.state import StateField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeModel
from angee.base.models.identity import SqidMixin
from angee.base.models.transitions import StateTransitions, save_state, transition
from angee.messaging.models import ThreadedModelMixin
from angee.provenance.contrib.angee.history import HistoryMixin

if TYPE_CHECKING:
    from angee.provenance.contrib.angee.managers import AngeeHistoryManager, AngeeHistoryUnscopedManager


class _TrackedChatter(SqidMixin, AuditMixin, HistoryMixin, ThreadedModelMixin, AngeeModel):
    """Django binds both managers from the captured history owner on these records."""

    if TYPE_CHECKING:
        _base_manager: ClassVar[AngeeHistoryUnscopedManager[Self]]
        _default_manager: ClassVar[AngeeHistoryManager[Self]]

    class Meta:
        abstract = True


class ChatterDoc(_TrackedChatter):
    """A gated document that opts into record chatter with post-access divergence."""

    sqid_prefix = "cdc_"

    title = models.CharField(max_length=160)
    status = models.CharField(
        max_length=32,
        choices=(("open", "Open"), ("closed", "Closed")),
        default="open",
    )

    class Meta:
        """Django model options for the gated threaded test record."""

        abstract = False
        app_label = "chatterdemo"
        db_table = "test_chatterdemo_doc"
        rebac_resource_type = "chatterdemo/doc"

    def __str__(self) -> str:
        """Return the document title for the thread's title fragment."""

        return self.title


class TrackedRecordParent(_TrackedChatter):
    """Concrete threaded parent standing in for a materialized ``extends`` target.

    Keeps native history and guards ``status`` with a
    ``StateTransitions`` graph whose transition persists through ``save_state`` — so
    a transition creates a native version without a chatter callback. Its fixture policy admits authenticated actors,
    keeping the history scenario
    free of grant setup while retaining a canonical parent.
    """

    class Status(models.TextChoices):
        """Lifecycle for the tracked record."""

        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    sqid_prefix = "trp_"

    title = models.CharField(max_length=160)
    status = StateField(choices_enum=Status, default=Status.OPEN)
    status_transitions = StateTransitions(status, {Status.OPEN: [Status.CLOSED]})

    class Meta:
        """Django model options for the tracked threaded parent."""

        abstract = False
        app_label = "chatterdemo"
        db_table = "test_chatterdemo_tracked_parent"
        rebac_resource_type = "chatterdemo/tracked_parent"

    @transition(status, source=Status.OPEN, target=Status.CLOSED, on_success=save_state)
    def close(self) -> None:
        """Move ``status`` open -> closed and persist it (a ``save_state`` edge)."""

    def __str__(self) -> str:
        """Return the record title for the thread's title fragment."""

        return self.title


class _AbstractTrackedRecordChild(models.Model):
    """The abstract source a materialized child contributes over the parent."""

    note = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        """Django model options for the child's abstract source."""

        abstract = True
        app_label = "chatterdemo"


class TrackedRecordChild(_AbstractTrackedRecordChild, TrackedRecordParent):
    """A narrow abstract child before its concrete threaded parent.

    Native Django MTI inherits the parent's framework columns. A transition save
    traverses ``ThreadedModelMixin.save`` once and writes both tables, producing
    the native historical version for the state change.
    """

    class Meta:
        """Django model options for the materialized tracked child."""

        abstract = False
        app_label = "chatterdemo"
        db_table = "test_chatterdemo_tracked_child"


class ThreadedTicket(_TrackedChatter):
    """Concrete model that opts into record chatter for messaging tests."""

    sqid_prefix = "tkt_"
    thread_suggested_recipient_fields = ("assigned_user",)

    title = models.CharField(max_length=160)
    assigned_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    status = models.CharField(
        max_length=32,
        choices=(("open", "Open"), ("closed", "Closed")),
        default="open",
    )

    class Meta:
        """Django model options for the canonical threaded test record."""

        abstract = False
        app_label = "messaging"
        db_table = "test_messaging_threaded_ticket"
        rebac_resource_type = "chatterdemo/ticket"

    def __str__(self) -> str:
        """Return the ticket title for the thread's title fragment."""

        return self.title


class BroadcastRoom(_TrackedChatter):
    """A threaded host that opts its chatter into the ``changes(Thread)`` stream.

    Stands in for a chat room: ``thread_broadcasts_changes = True`` flips the F-stream
    opt-in, so a post on this host's thread emits a member-gated ``threadChanged``
    while every non-opted record thread (``ThreadedTicket``) stays silent.
    """

    sqid_prefix = "brm_"
    thread_broadcasts_changes = True

    title = models.CharField(max_length=160)

    class Meta:
        """Django model options for the broadcasting threaded test record."""

        abstract = False
        app_label = "messaging"
        db_table = "test_messaging_broadcast_room"
        rebac_resource_type = "chatterdemo/broadcast_room"

    def __str__(self) -> str:
        """Return the room title for the thread's title fragment."""

        return self.title

