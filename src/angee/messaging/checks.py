"""Messaging's system checks: its seals (``messaging.E003``), its transport (``E004``) and its error mail (``W001``)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from functools import partial

from django.apps import AppConfig
from django.core import checks
from django.core.checks.mail import NON_PRODUCTION_EMAIL_BACKENDS
from django.core.mail import mailers
from django.core.mail.handler import DEFAULT_MAILER_ALIAS, DEFAULT_MAILER_BACKEND
from django.utils.log import AdminEmailHandler

from angee.base.checks import check_sealed_permissions
from angee.messaging.constants import SYSTEM_MAILER_BACKEND, TRANSPORT_MAILER_ALIAS

SEALED = {"messaging/thread": ("share", "delete")}
"""Sharing and deletion remain derived from the thread's management permission.

Home and root fragments extend the closed ladder directly. Inbox selection and
row state belong to their querysets, rather than separate permission names.
"""

check_messaging_seals = partial(
    check_sealed_permissions, "messaging", SEALED, "messaging.E003",
    "Extend the thread's home ladder; sharing and deletion derive from manage.",
)


def check_transport_mailer(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """``messaging.E004``: the transport mailer is a development-only backend, so messaging's mail is never sent.

    Django's ``mail.E001`` inspects only ``MAILERS["default"]``, which is messaging's
    system mailer. A deployment with no transport mailer is not refused here: its
    mail is refused where it is sent.
    """

    del app_configs, kwargs
    transport = mailers.settings.get(TRANSPORT_MAILER_ALIAS)
    if transport is None:
        return []
    backend = transport.get("BACKEND", DEFAULT_MAILER_BACKEND)
    if backend not in NON_PRODUCTION_EMAIL_BACKENDS:
        return []
    return [checks.Error(
        f'MAILERS["transport"] is a development-only email backend ({backend}), so messaging\'s mail is not sent.',
        hint="Point MAILERS.transport at a production backend, such as Django's SMTP backend or an Anymail backend.",
        id="messaging.E004",
    )]


def check_error_mail(app_configs: Sequence[AppConfig] | None = None, **kwargs: object) -> list[checks.CheckMessage]:
    """``messaging.W001``: a configured logger's error-mail handler sends through the system mailer.

    Where messaging's system mailer is Django's default mailer, an ``AdminEmailHandler``
    that names no ``using`` (or the default) records each error report in the database
    the error may be about. Django applies its ``DEFAULT_LOGGING`` first and the host's
    ``LOGGING`` over it, so a host block that leaves the ``django`` logger alone keeps
    Django's own handler there. The check reads the loggers ``django.setup()`` built:
    the root logger and every named one. Messaging's own ``LOGGING`` names the transport.
    """

    del app_configs, kwargs
    default = mailers.settings.get(DEFAULT_MAILER_ALIAS) or {}
    if default.get("BACKEND") != SYSTEM_MAILER_BACKEND:
        return []
    loggers = [logging.getLogger(), *(
        logger for logger in list(logging.root.manager.loggerDict.values()) if isinstance(logger, logging.Logger)
    )]
    # django-stubs omits the handler's ``using``, which Django keeps from its constructor argument.
    recorded = sorted({
        logger.name for logger in loggers for handler in logger.handlers
        if isinstance(handler, AdminEmailHandler)
        and handler.using in (None, "", DEFAULT_MAILER_ALIAS)  # type: ignore[attr-defined]
    })
    if not recorded:
        return []
    return [checks.Warning(
        f"An AdminEmailHandler on the {', '.join(repr(name) for name in recorded)} logger sends error mail through "
        "Django's default mailer, messaging's system mailer, which records it in the database the error may be about.",
        hint='Name "using: transport" on it; a host LOGGING restates the django logger with it (messaging\'s '
             "README, Mailers).",
        id="messaging.W001",
    )]
