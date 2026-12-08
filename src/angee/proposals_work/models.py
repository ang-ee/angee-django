"""Compose proposal tracks with Work's native queue lifecycle."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django_compose.models import Composable
from rebac import system_context, to_object_ref, to_subject_ref
from rebac.backends import backend


class TaskTrackQueue(Composable, extends="projects.Task"):
    """Keep unpublished track work in a responder's or round manager's queue."""


    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate the persisted placement inside the same atomic write.

        Work infers queues from stages, cycles and personal defaults during save.
        Reading its final columns avoids duplicating that policy and respects
        partial/deferred saves. A rejected placement rolls the entire write back.
        """

        with transaction.atomic():
            super().save(*args, **kwargs)
            if self._state.adding:
                return
            with system_context(reason="proposals_work.task.track_queue"):
                placement = type(self)._base_manager.values("project_id", "queue_id").get(pk=self.pk)
                if placement["project_id"] is None or placement["queue_id"] is None:
                    return
                proposal = (
                    apps.get_model("proposals", "Proposal")
                    ._base_manager.filter(track_id=placement["project_id"], track_published_at__isnull=True)
                    .select_related("round")
                    .first()
                )
                if proposal is None:
                    return
                queue_model = apps.get_model("work", "Queue")
                queue = queue_model._base_manager.select_related("owner", "created_by").get(pk=placement["queue_id"])
                owner = queue.owner
                if queue.is_personal and owner is not None:
                    if queue.owner_id == proposal.responder_id or backend().check_access(
                        subject=to_subject_ref(owner), action="manage", resource=to_object_ref(proposal.round)
                    ).allowed:
                        return
                raise ValidationError(
                    {"queue": "Unpublished track tasks require a responder or round manager personal queue."}
                )
