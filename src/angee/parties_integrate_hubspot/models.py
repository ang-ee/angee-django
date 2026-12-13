"""A HubSpot receipt substantiates only its retained, landed contact associations."""

from typing import cast

from django.apps import apps
from django_compose.models import Composable

from angee.parties_integrate_hubspot.backends import HubSpotDirectoryBackend


class RecordLink(Composable, extends="integrate.RecordLink"):
    class Meta:
        abstract = True

    def statement_target_keys(self) -> set[tuple[int, str]]:
        targets = super().statement_target_keys()
        directory = apps.get_model("parties", "Directory")._base_manager.filter(
            pk=self.stream.integration_id, backend_class=HubSpotDirectoryBackend.key,
        ).first()
        if directory is not None:
            targets.update(cast(HubSpotDirectoryBackend, directory.backend).statement_target_keys(self))
        return targets
