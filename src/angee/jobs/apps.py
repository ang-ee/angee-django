"""Native Django dependencies for angee.jobs."""

from django.apps import AppConfig
from django.core import checks


class JobsConfig(AppConfig):
    name = 'angee.jobs'
    requires_apps = ('django_celery_beat',)

    def ready(self) -> None:
        """Register routing checks and the task evaluator scope."""
        from angee.jobs.lanes import check_lanes
        from angee.jobs.signals import connect

        checks.register(check_lanes, "jobs")
        connect()
