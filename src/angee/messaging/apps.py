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
        from django.apps import apps
        from django.db.models.signals import pre_delete

        from angee.base.models.base import record_access_revoked
        from angee.messaging.authorship import invalidate_removed_content
        from angee.messaging.checks import (
            check_error_mail,
            check_messaging_seals,
            check_transport_mailer,
        )
        from angee.messaging.events import end_unreadable_follows
        from angee.messaging.models import ThreadedModelMixin
        from angee.storage.signals import file_content_replacing

        checks.register(check_messaging_seals, checks.Tags.security)
        checks.register(check_transport_mailer, checks.Tags.mail, deploy=True)
        checks.register(check_error_mail, checks.Tags.mail)

        for model in apps.get_models():
            if issubclass(model, ThreadedModelMixin):
                record_access_revoked.connect(
                    end_unreadable_follows, sender=model, dispatch_uid="messaging.record_access_revoked",
                )

        file_model = apps.get_model("storage", "File")
        for model in (apps.get_model("messaging", "Part"), apps.get_model("messaging", "Fragment"), file_model):
            pre_delete.connect(
                invalidate_removed_content, sender=model,
                dispatch_uid="messaging.invalidate_authorship.removed_content",
            )
        file_content_replacing.connect(
            invalidate_removed_content, sender=file_model,
            dispatch_uid="messaging.invalidate_authorship.replaced_file",
        )
