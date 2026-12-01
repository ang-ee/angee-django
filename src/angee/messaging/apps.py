"""Django config for Angee's messaging addon."""

from __future__ import annotations

from django.apps import AppConfig
from django.core import checks


class MessagingConfig(AppConfig):
    """Source app manifest for threads, messages, and channel bridges."""

    default = True
    name = "angee.messaging"
    requires_apps = ('django.contrib.contenttypes', 'django.contrib.postgres')

    def ready(self) -> None:
        from django.db.models.signals import pre_delete

        from angee.base.signals import connect_for_models, record_access_revoked
        from angee.messaging.authorship import invalidate_removed_content
        from angee.messaging.checks import check_error_mail, check_messaging_seals, check_transport_mailer
        from angee.messaging.events import end_unreadable_follows
        from angee.messaging.models import ThreadedModelMixin
        from angee.storage.signals import file_content_replacing

        checks.register(check_messaging_seals, checks.Tags.security)
        checks.register(check_transport_mailer, checks.Tags.mail, deploy=True)
        checks.register(check_error_mail, checks.Tags.mail)

        connect_for_models(
            record_access_revoked,
            end_unreadable_follows,
            applies=lambda model: issubclass(model, ThreadedModelMixin),
            dispatch_uid="messaging.record_access_revoked",
        )

        part = self.apps.get_model("messaging", "Part")
        fragment = self.apps.get_model("messaging", "Fragment")
        file = self.apps.get_model("storage", "File")
        connect_for_models(
            pre_delete, invalidate_removed_content,
            applies=lambda model: issubclass(model, (part, fragment, file)),
            dispatch_uid="messaging.invalidate_authorship.removed_content",
        )
        connect_for_models(
            file_content_replacing, invalidate_removed_content,
            applies=lambda model: issubclass(model, file),
            dispatch_uid="messaging.invalidate_authorship.replaced_file",
        )
