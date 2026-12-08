"""Django identity for Celery delivery of decision reminders."""

from django.apps import AppConfig


class DecisionsCeleryConfig(AppConfig):
    name = "angee.decisions_celery"
    default = True
