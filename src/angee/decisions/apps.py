"""Django identity for decisions; ``ready()`` registers the check of its kinds setting."""

from django.apps import AppConfig
from django.core import checks


class DecisionsConfig(AppConfig):
    default = True
    name = "angee.decisions"
    requires_apps = ('django.contrib.contenttypes',)

    def ready(self) -> None:
        super().ready()
        from angee.decisions.checks import check_kinds

        checks.register(check_kinds, checks.Tags.compatibility)
