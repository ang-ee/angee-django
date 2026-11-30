"""Audience declarations composed into the project model in the messaging test host."""

from django.apps import apps
from django_compose.models import Composable

from angee.messaging.models import AudienceMember, NotificationPolicy


class CampaignProjectAudience(Composable, extends="projects.Project"):
    """Prove a consumer can name a roster field and an explicitly addressed lead."""

    class Meta:
        abstract = True

    thread_team_field = "team"

    def thread_audience_members(self) -> tuple[AudienceMember, ...]:
        if self.lead_id is None:
            return ()
        person_model = apps.get_model("parties", "Person")
        person = person_model._base_manager.get(user_id=self.lead_id)
        return (AudienceMember(party_id=person.pk, notification_policy=NotificationPolicy.INBOX),)
