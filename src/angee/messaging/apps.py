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
        from angee.integrate.signals import discovery_finished
        from angee.messaging.authorship import invalidate_removed_content
        from angee.messaging.checks import check_error_mail, check_messaging_seals, check_transport_mailer
        from angee.messaging.events import claim_channel_addresses, end_unreadable_follows
        from angee.messaging.models import Fragment, Part, ThreadedModelMixin
        from angee.storage.models import File
        from angee.storage.signals import file_content_replacing

        checks.register(check_messaging_seals, checks.Tags.security)
        checks.register(check_transport_mailer, checks.Tags.mail, deploy=True)
        checks.register(check_error_mail, checks.Tags.mail)

        discovery_finished.connect(claim_channel_addresses, dispatch_uid="messaging.channel.claim_own_addresses")
        connect_for_models(
            record_access_revoked,
            end_unreadable_follows,
            applies=lambda model: issubclass(model, ThreadedModelMixin),
            dispatch_uid="messaging.record_access_revoked",
        )

        connect_for_models(
            pre_delete, invalidate_removed_content,
            applies=lambda model: issubclass(model, (Part, Fragment, File)),
            dispatch_uid="messaging.invalidate_authorship.removed_content",
        )
        connect_for_models(
            file_content_replacing, invalidate_removed_content,
            applies=lambda model: issubclass(model, File),
            dispatch_uid="messaging.invalidate_authorship.replaced_file",
        )
