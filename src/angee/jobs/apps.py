"""Native Django dependencies for angee.jobs."""

from django.apps import AppConfig


class JobsConfig(AppConfig):
    name = 'angee.jobs'
    requires_apps = ('django_celery_beat',)

    def ready(self) -> None:
        """Wrap every task body in the evaluator scope a request has."""
        from angee.jobs.signals import connect

        connect()
