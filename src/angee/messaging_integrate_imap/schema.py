"""GraphQL schema contributed by the optional IMAP messaging bridge."""

from __future__ import annotations

import copy
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any, cast

import strawberry
import strawberry.experimental.pydantic
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.views.decorators.debug import sensitive_variables
from graphql import GraphQLError

from angee.base.exceptions import exception_text
from angee.graphql.actions import (
    ActionResult,
    authorized_action_target,
    resolve_action_target,
    session_user,
)
from angee.graphql.ids import PublicID
from angee.iam.permissions import ADMIN_PERMISSION_CLASSES
from angee.integrate.errors import IntegrationError
from angee.integrate.schema import ConnectWithAccount
from angee.messaging.schema import ChannelType
from angee.messaging_integrate_imap.backend import (
    ImapChannelBackend,
    ImapError,
    ImapSampleImport,
    ImapSampleMessage,
    ImapSamplePreview,
    ImapSamplePreviewRequest,
)
from angee.messaging_integrate_imap.connect import (
    ImapConnectError,
    connect_imap_account,
    connect_imap_channel,
    imap_account_vendors,
)

Channel = apps.get_model("messaging", "Channel")
Credential = apps.get_model("integrate", "Credential")


@contextmanager
def _imap_errors() -> Generator[None]:
    """Expose only addon-owned safe IMAP failures with one GraphQL error code."""

    try:
        yield
    except ImapError as error:
        raise GraphQLError(error.public_message, extensions={"code": "BAD_USER_INPUT"}) from error
    except ImapConnectError as error:
        raise GraphQLError(str(error), extensions={"code": "BAD_USER_INPUT"}) from error


@contextmanager
def _connect_errors() -> Generator[None]:
    """Expose a connect's safe failures: the IMAP ones, any integration refusal's public text, a missing vendor row.

    An integration refusal (integrate's connect refusal, a resolver failure that
    left the host's existence unknown) reaches the operator as its public message.
    """

    try:
        with _imap_errors():
            yield
    except IntegrationError as error:
        raise GraphQLError(error.public_message, extensions={"code": "BAD_USER_INPUT"}) from error
    except ImproperlyConfigured as error:
        raise GraphQLError("IMAP integration is not configured.", extensions={"code": "BAD_USER_INPUT"}) from error


@strawberry.experimental.pydantic.type(model=ImapSampleMessage, all_fields=True, name="ImapSampleMessage")
class ImapSampleMessageType:
    pass


@strawberry.experimental.pydantic.type(model=ImapSamplePreview, all_fields=True, name="ImapSamplePreview")
class ImapSamplePreviewType:
    pass


@strawberry.experimental.pydantic.type(model=ImapSampleImport, all_fields=True, name="ImapSampleImport")
class ImapSampleImportType:
    pass


@strawberry.type
class ImapAccountProviderType(ConnectWithAccount):
    """What connecting a mailbox with an account of one provider asks for: the session user's accounts it reads with.

    ``vendor`` is the catalogue slug the mailbox's channel carries, which names
    the OAuth client it connects through; ``label`` is the vendor's name.
    """

    vendor: str
    label: str


@strawberry.type
class MessagingImapQuery:
    """Explicit read-only mailbox probes, admitted by the channel's write owner."""

    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES)
    def imap_account_providers(
        self, info: strawberry.Info, id: PublicID | None = None,
    ) -> list[ImapAccountProviderType]:
        """Describe signing a mailbox in with an account of each provider that reads mail over IMAP.

        One entry per vendor whose ready OAuth client's provider declares IMAP
        access (``imap_account_vendors``). Its accounts are the session user's that
        hold the provider's IMAP scope (``Integration.connectable_credentials``),
        and connecting another asks for it. Without ``id`` they are a new channel's,
        built unsaved. With ``id`` they are that IMAP channel's, which its writer
        reads: the channel as it would sign in through the vendor, so each account
        carries the channel's own refusal (``Integration.credential_blockers``: the
        account it stays bound to, an account another channel reads), which the
        switch would raise.
        """

        user = session_user(info)
        if id is None:
            return [
                ImapAccountProviderType.of(
                    Channel.objects.build(backend_class=ImapChannelBackend.key, vendor=vendor),
                    user,
                    vendor=vendor.slug,
                    label=vendor.display_name,
                )
                for vendor in imap_account_vendors()
            ]
        channel = authorized_action_target(info, Channel, id, "write")
        if channel.backend_class != ImapChannelBackend.key:
            raise GraphQLError(
                "Only an IMAP channel signs in with a mailbox account.", extensions={"code": "BAD_USER_INPUT"},
            )
        entries: list[ImapAccountProviderType] = []
        for vendor in imap_account_vendors():
            # The channel as the switch would leave it: a copy of the row, through the vendor's client; never saved.
            candidate = copy.copy(channel)
            candidate.vendor = vendor
            entries.append(ImapAccountProviderType.of(candidate, user, vendor=vendor.slug, label=vendor.display_name))
        return entries

    @strawberry.field(permission_classes=ADMIN_PERMISSION_CLASSES, graphql_type=ImapSamplePreviewType)
    def preview_imap_sample(
        self,
        info: strawberry.Info,
        id: PublicID,
        mailbox: str,
        since: date | None = None,
        before: date | None = None,
        all_dates: bool = False,
        uidvalidity: int | None = None,
        upper_uid: int | None = None,
        before_uid: int | None = None,
        total_count: int | None = None,
        limit: int = 20,
    ) -> ImapSamplePreview:
        """Preview one page from a frozen historical mailbox selection."""

        channel = authorized_action_target(info, Channel, id, "write")
        request = ImapSamplePreviewRequest(
            mailbox=mailbox,
            since=since,
            before=before,
            all_dates=all_dates,
            uidvalidity=uidvalidity,
            upper_uid=upper_uid,
            before_uid=before_uid,
            total_count=total_count,
            limit=limit,
        )
        with _imap_errors():
            return channel.preview_imap_sample(request, actor=session_user(info))


@strawberry.type
class MessagingImapMutation:
    """Console actions for connecting IMAP-backed message channels."""

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def prepare_imap_new_mail(self, info: strawberry.Info, id: PublicID) -> ActionResult:
        """Set a paused IMAP channel's future-only delivery boundary."""

        channel = authorized_action_target(info, Channel, id, "write")
        with _imap_errors():
            try:
                mailbox_count, changed = channel.prepare_imap_new_mail(actor=session_user(info))
            except ValidationError as error:
                return ActionResult(ok=False, message=exception_text(error))
        if not changed:
            return ActionResult(
                ok=True,
                message=f"New-mail starting point already retained for {mailbox_count} mailbox(es).",
            )
        return ActionResult(
            ok=True,
            message=f"Set the new-mail starting point for {mailbox_count} mailbox(es). Resume to begin delivery.",
        )

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES, graphql_type=ImapSampleImportType)
    def import_imap_sample(
        self,
        info: strawberry.Info,
        id: PublicID,
        mailbox: str,
        uidvalidity: int,
        uids: list[int],
    ) -> ImapSampleImport:
        """Import the explicit selection without activating live message triggers."""

        channel = authorized_action_target(info, Channel, id, "write")
        with _imap_errors():
            return channel.import_imap_sample(
                actor=session_user(info),
                mailbox=mailbox,
                uidvalidity=uidvalidity,
                uids=uids,
            )

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def connect_imap_channel(
        self,
        info: strawberry.Info,
        name: str,
        host: str,
        username: str,
        password: str,
        security: str = "ssl",
        port: int | None = None,
        mailboxes: list[str] | None = None,
        own_addresses: Annotated[
            list[str] | None,
            strawberry.argument(name="own_addresses"),
        ] = None,
    ) -> ChannelType:
        """Create a Basic-auth credential and active IMAP channel for sync, once the server took the login."""

        with _connect_errors():
            channel = connect_imap_channel(
                session_user(info),
                name=name,
                host=host,
                username=username,
                password=password,
                security=security,
                port=port,
                mailboxes=mailboxes,
                own_addresses=own_addresses,
            )
        return cast(ChannelType, channel)

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def connect_imap_account(self, info: strawberry.Info, credential_id: PublicID) -> ChannelType:
        """Create a mailbox channel read with one of the session user's OAuth accounts, through its provider.

        The account is one of the session user's own connected accounts: an
        unknown id and another user's fail alike (``connect_imap_account`` checks
        it again). The provider's server and scope are used; nothing is typed.
        """

        user = session_user(info)
        credential = _own_account(user, credential_id)
        with _connect_errors():
            return cast(ChannelType, connect_imap_account(user, credential))

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    def update_imap_channel_account(self, info: strawberry.Info, id: PublicID, credential_id: PublicID) -> ActionResult:
        """Sign an IMAP channel in with one of the session user's OAuth accounts instead (``sign_in_with_account``).

        The record verb behind the channel's "Sign in with an account": its owner,
        who may write it, points it at their own account, read at the account
        provider's server. Its mailboxes and cursors stay.
        """

        user = session_user(info)
        channel = authorized_action_target(info, Channel, id, "write")
        credential = _own_account(user, credential_id)
        with _connect_errors():
            channel.sign_in_with_account(credential, actor=user)
        return ActionResult(ok=True, message=f"Signed in with {credential.connected_display_name}.")

    @strawberry.mutation(permission_classes=ADMIN_PERMISSION_CLASSES)
    @sensitive_variables("password")
    def update_imap_channel_credential(
        self, info: strawberry.Info, id: PublicID, username: str, password: str,
    ) -> ActionResult:
        """Sign an IMAP channel in with a username and password (``sign_in_with_password``).

        The record verb behind the channel page's "Update credential" form: its
        owner, who may write it, re-enters the login in place, or signs a channel
        read with an account in with a password again. Follow it with "Test
        connection" to prove the new login.
        """

        user = session_user(info)
        channel = authorized_action_target(info, Channel, id, "write")
        with _imap_errors():
            channel.sign_in_with_password(username=username, password=password, actor=user)
        return ActionResult(ok=True, message="Credential updated.")


def _own_account(user: object, credential_id: PublicID) -> Any:
    """Find one of ``user``'s own connected accounts: an unknown id and another user's fail alike."""

    return resolve_action_target(
        Credential,
        credential_id,
        reason="messaging_integrate_imap.own_account",
        queryset=Credential.objects.connected_for(user),
    )


schemas = {
    "console": {
        "query": [MessagingImapQuery],
        "mutation": [MessagingImapMutation],
    },
}
