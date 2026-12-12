"""Consumer audience and narrow source admission in the messaging test host."""

from django.apps import apps
from django_compose.models import Composable

from angee.messaging.models import AudienceMember, NotificationPolicy


class PartFileMessageReader(Composable, extends="messaging.Message"):
    """A source reader can hold an envelope without its access parent."""

    class Meta:
        abstract = True

    direct_permissions = {"read": "part_file_reader"}


class PartFileReader(Composable, extends="messaging.Part"):
    """The same source admission grants parts independently of their files."""

    class Meta:
        abstract = True

    direct_permissions = {"read": "part_file_reader"}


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
