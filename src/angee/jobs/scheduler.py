"""Beat scheduler: django-celery-beat's database schedule, owned by code."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import TYPE_CHECKING, Any

from celery.utils.time import maybe_make_aware
from django.db import close_old_connections
from django.db.utils import DatabaseError, InterfaceError
from django.utils import timezone
from django_celery_beat.schedulers import DatabaseScheduler as NativeDatabaseScheduler
from django_celery_beat.schedulers import ModelEntry

if TYPE_CHECKING:
    from celery import Celery
    from django_celery_beat.models import PeriodicTask

logger = logging.getLogger(__name__)


def periodic_now(timestamp: int | None) -> datetime:
    """Return the instant a periodic task runs for: the injected Unix ``timestamp``, else now.

    Static beat ticks call without it; tests and scheduler backends may inject one.
    """

    return timezone.now() if timestamp is None else datetime.fromtimestamp(timestamp, tz=UTC)


class _ModelEntry(ModelEntry):
    """Persist Celery's ``options.expires`` on the periodic task.

    Delete the mapping when the pinned django-celery-beat includes
    celery/django-celery-beat#1018.
    """

    @classmethod
    def _unpack_options(cls, *, expires: float | timedelta | datetime | None = None, **options: Any) -> dict[str, Any]:
        fields = super()._unpack_options(**options)
        # Write both columns so removing or changing an expiry clears the old value.
        fields["expires"] = None
        if expires is None:
            return fields
        if fields["expire_seconds"] is not None:
            raise ValueError("Set only one of expires and expire_seconds.")
        if isinstance(expires, datetime):
            fields["expires"] = maybe_make_aware(expires)
        else:
            seconds = expires.total_seconds() if isinstance(expires, timedelta) else expires
            fields["expire_seconds"] = max(0, ceil(seconds))
        return fields

    def __init__(self, model: PeriodicTask, app: Celery | None = None) -> None:
        super().__init__(model, app=app)
        # The native reader skips zero, which means immediate expiry in Celery.
        if model.expire_seconds == 0:
            self.options["expires"] = 0


class DatabaseScheduler(NativeDatabaseScheduler):
    """Keep beat's schedule in ``PeriodicTask`` rows while code stays its owner.

    Addons declare entries in ``CELERY_BEAT_SCHEDULE``; the native scheduler
    only adds and updates rows at startup, so an entry removed or renamed in
    code would keep firing. Setup therefore deletes every row that neither code
    nor the library's own defaults declared: rows hold run state, not a second
    place to author schedules (user-authored schedules are workflow Triggers).

    Beat runs embedded in the shared worker, where nothing restarts it, so a
    database error during the periodic full re-read keeps the last schedule
    instead of ending beat.
    """

    Entry = _ModelEntry
    _declared: set[str] | None = None

    def setup_schedule(self) -> None:
        """Install declared entries, then prune rows code no longer declares."""

        self._declared = set()
        super().setup_schedule()
        stale = self.Model.objects.exclude(name__in=self._declared)
        names = sorted(stale.values_list("name", flat=True))
        if names:
            stale.delete()
            logger.info("Beat removed schedule entries no longer declared in code: %s", ", ".join(names))

    def update_from_dict(self, mapping: Mapping[str, Any]) -> None:
        """Record every entry name setup declares (code entries and library defaults)."""

        if self._declared is not None:
            self._declared.update(mapping)
        super().update_from_dict(mapping)

    def all_as_schedule(self) -> dict[str, Any]:
        """Re-read enabled rows; on a database error keep the last known schedule."""

        try:
            return super().all_as_schedule()
        except DatabaseError, InterfaceError:
            logger.warning("Beat could not re-read its schedule; keeping the last one.", exc_info=True)
            close_old_connections()
            return dict(self._schedule or {})
