"""The IMAP channel's verbs on the canonical Messaging Channel: its sign-in, new-mail starting point and imports."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django_compose.models import Composable
from rebac import actor_context, system_context

from angee.base.querysets import row_lock_queryset
from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError
from angee.integrate.streams import open_stream, reset_stream
from angee.messaging_integrate_imap.backend import (
    NEW_MAIL_DELIVERY_MODE,
    ImapChannelBackend,
    ImapDeliveryBoundary,
    ImapSampleImport,
    ImapSamplePreview,
    ImapSamplePreviewRequest,
)

if TYPE_CHECKING:
    from angee.integrate.models import Credential
    from angee.workflows.steps import NextPage
    from angee.workflows_integrate.archive_steps import ArchiveExecutionReporter


def _mailbox_or_none(backend: ImapChannelBackend, credential: Credential | None) -> tuple[str, str] | None:
    """Return the mailbox a sign-in with ``credential`` reads (``ImapChannelBackend.mailbox``), or ``None`` unknown."""

    if credential is None:
        return None
    try:
        return backend.mailbox(credential)
    except IntegrationError:
        return None


class ImapChannel(Composable, extends="messaging.Channel"):
    """An IMAP channel's own verbs: how it signs in, its new-mail starting point, and its historical imports.

    Imports land history without a second channel or live cursor.
    """

    class Meta:
        abstract = True

    def _require_paused_imap(self, actor: Any) -> ImapChannelBackend:
        """Require explicit write access to one paused IMAP channel."""

        self.require_access("write", actor)
        if self.lifecycle != self.Lifecycle.PAUSED:
            raise ValidationError("Pause this IMAP channel before importing history or changing its mailbox position.")
        backend = self.backend
        if not isinstance(backend, ImapChannelBackend):
            raise ValidationError("Mailbox positioning is available for IMAP channels.")
        return backend

    def import_imap_mbox(
        self, file: Any, *, reporter: ArchiveExecutionReporter,
    ) -> dict[str, Any] | NextPage:
        """Import one archive page under the same admission and sync lock as mailbox samples."""

        from angee.messaging_integrate_imap.extractor import import_mbox_page

        actor = reporter.context.actor
        file.require_access("read", actor)
        with actor_context(actor):
            current = type(self)._base_manager.get(pk=self.pk)
            current._require_paused_imap(actor)
            with current.sync_lock() as acquired:
                if not acquired:
                    raise ValidationError("The channel is busy. Retry when its current operation finishes.")
                current.refresh_from_db()
                backend = current._require_paused_imap(actor)
                return import_mbox_page(file, channel=current, own_addresses=backend.own_addresses(), reporter=reporter)

    def imap_delivery_boundary(self) -> dict[str, Any]:
        """Return this channel's retained future-only delivery intent, or ``{}`` when it syncs history."""

        return self.config if self.config.get("delivery_mode") == NEW_MAIL_DELIVERY_MODE else {}

    def select_imap_new_mail_boundary(
        self, snapshot: ImapDeliveryBoundary, backend: ImapChannelBackend,
    ) -> ImapDeliveryBoundary:
        """Keep committed same-epoch intent instead of moving the boundary past newer arrivals.

        A repeated starting-point action against the same account, mailbox
        selection and epochs returns the retained cursors unchanged: losing the
        first action's response can never make a retry skip mail that arrived
        after it committed. Each snapshot mailbox opens against its declaration
        without listing the server again.
        """

        streams = tuple(
            open_stream(self, "messages", name, backend, definition=backend.mailbox_stream(name))
            for name in sorted(snapshot.cursors)
        )
        retained = {stream.partition: stream.cursor for stream in streams}
        intent = self.imap_delivery_boundary()
        same_epochs = (
            intent.get("source_identity") == snapshot.source_identity
            and intent.get("mailbox_selection") == sorted(snapshot.cursors)
            and all(
                retained[name].get("uidvalidity") == value["uidvalidity"] for name, value in snapshot.cursors.items()
            )
        )
        return ImapDeliveryBoundary(
            snapshot.source_identity, retained if same_epochs else snapshot.cursors, streams, not same_epochs,
        )

    def install_imap_new_mail_boundary(self, boundary: ImapDeliveryBoundary) -> None:
        """Install each selected mailbox boundary through the stream and epoch owners."""

        for stream in boundary.streams:
            cursor = boundary.cursors[stream.partition]
            if stream.cursor != cursor:
                reset_stream(stream, cursor=cursor)

    def sign_in_with_password(self, *, username: str, password: str, actor: Any) -> None:
        """Sign this IMAP channel in with a username and password: re-entered in place, or switched to from an account.

        Its owner chooses, holding ``write`` (``Integration.require_choose_credential``),
        in this direction as in the other (:meth:`sign_in_with_account`). A channel
        signed in with a password keeps its row, config, cursor and credential
        identity; only the encrypted material is replaced, validated by the
        credential's own kind handler. A channel read with an OAuth account gets a
        new login of its owner's (``ImapChannelBackend.login_credential_name``) and
        the backend's vendor back (``ChannelManager.default_vendor``), which names no
        OAuth client; a channel that read its provider's server and typed none now
        types that server, which a password needs (:meth:`_switch_sign_in`). The
        account's credential stays the account's. A channel whose credential was
        detached has nothing to update and must be connected again.
        """

        self.require_choose_credential(actor)
        self._require_imap()
        material = {"username": str(username).strip(), "password": str(password)}
        with system_context(reason="messaging_integrate_imap.sign_in_with_password"), transaction.atomic():
            row = self._locked(actor)
            credential = row.credential
            if credential is None:
                raise ValidationError("This channel has no credential; connect it again.")
            if credential.kind == CredentialKind.BASIC_AUTH:
                credential.replace_material(material)
            else:
                login = type(credential).objects.create_local_credential(
                    actor,
                    kind=CredentialKind.BASIC_AUTH,
                    name=ImapChannelBackend.login_credential_name(
                        row.display_name or ImapChannelBackend(row).server(credential)[0], row.sqid,
                    ),
                    material=material,
                )
                row._switch_sign_in(login, vendor=type(row).objects.default_vendor(row.backend_class), type_server=True)
        self.refresh_from_db()

    def sign_in_with_account(self, credential: Credential, *, actor: Any) -> None:
        """Sign this IMAP channel in with one of its owner's OAuth accounts, read through the account's provider.

        Its owner chooses, holding ``write`` (``Integration.require_choose_credential``),
        and only one of their own connected accounts (``CredentialManager.connected_for``)
        whose provider declares IMAP access (``ImapChannelBackend.imap_access``).
        Integrate's attachment then applies the account binding and the backend's
        admission under the credential's lock (the provider's IMAP scope, and one
        mailbox per account, ``IntegrationImpl.one_integration_per_account``). The
        channel takes the provider's vendor, whose OAuth client it connects
        through, and reads the provider's server from then on
        (``ImapChannelBackend.server``); a typed host stays in its config, unread.
        The username/password credential it replaces is retired.
        """

        self.require_choose_credential(actor)
        self._require_imap()
        credential_model = apps.get_model("integrate", "Credential")
        with system_context(reason="messaging_integrate_imap.sign_in_with_account"):
            if not credential_model.objects.connected_for(actor).filter(pk=credential.pk).exists():
                raise ValidationError({"credential": "Choose one of your connected accounts."})
            oauth_client = credential.oauth_client if credential.kind == CredentialKind.OAUTH else None
            if oauth_client is None or ImapChannelBackend.imap_access(oauth_client) is None:
                label = "This account" if oauth_client is None else oauth_client.display_name or oauth_client.slug
                raise ValidationError(
                    {"credential": f"{label} offers no IMAP access. Choose an account of a provider that does."}
                )
            with transaction.atomic():
                row = self._locked(actor)
                vendor = type(row).objects.default_vendor(row.backend_class, oauth_client.slug)
                row._switch_sign_in(credential, vendor=vendor)
        self.refresh_from_db()

    def _require_imap(self) -> ImapChannelBackend:
        """Return this channel's IMAP backend, refusing a channel of another protocol."""

        backend = self.backend
        if not isinstance(backend, ImapChannelBackend):
            raise ValidationError("Only an IMAP channel signs in with a mailbox login or account.")
        return backend

    def _locked(self, actor: Any) -> Any:
        """Return this channel's row read under its lock, held to the caller's commit, its owner rule judged again.

        Read structurally (``row_lock_queryset``). The verbs check
        ``Integration.require_choose_credential`` early on the copy they were
        handed, for a fast refusal; the locked row decides, so an ownership
        transfer committed in between (which releases the previous owner's
        sign-in) is never undone by a switch read before it.
        """

        row = row_lock_queryset(type(self)).get(pk=self.pk)
        row.require_choose_credential(actor)
        return row

    def _switch_sign_in(self, credential: Credential, *, vendor: Any, type_server: bool = False) -> None:
        """Point this locked row at ``credential`` under ``vendor``; retire the credential it replaces.

        Runs on the row read under its lock (:meth:`_locked`), in the caller's
        transaction, so its config is the stored one, never a copy read before.
        ``type_server`` types the server the previous sign-in read when the config
        names none, which a password needs. A held new-mail starting point is kept
        only for the same mailbox (``ImapChannelBackend.mailbox``: the host and the
        login name): its boundary is rebound to the new sign-in. A switch to
        another mailbox keeps the old binding, so the next sync stops and asks for
        a new starting point. The attachment is integrate's
        (``Integration.attach_credential``); the credential it replaces goes
        through its owner (``CredentialManager.retire_unattached``), which keeps one
        anything else still holds, an account's among them.
        """

        previous = self.credential
        before = _mailbox_or_none(ImapChannelBackend(self), previous)
        config = dict(self.config)
        if type_server and previous is not None and not str(config.get("host") or "").strip():
            host, port, security = ImapChannelBackend(self).server(previous)
            config.update({"host": host, "security": security}, **({"port": port} if port else {}))
        self.vendor = vendor
        self.config = config
        backend = ImapChannelBackend(self)
        if self.imap_delivery_boundary() and before is not None and before == _mailbox_or_none(backend, credential):
            self.config = {**config, "source_identity": backend.source_identity(credential)}
        self.save(update_fields=["vendor", "config", "updated_at"])
        self.attach_credential(credential)
        if previous is not None and previous.pk != credential.pk:
            type(previous).objects.retire_unattached(previous)

    def prepare_imap_new_mail(self, *, actor: Any) -> tuple[int, bool]:
        """Atomically exclude the selected mailboxes' current contents from live sync.

        The transport snapshot happens under the bridge's normal sync lock but
        outside a database transaction. The locked row revalidates configuration
        and credential identity, then selects its retained intent and installs
        all boundaries atomically.
        """

        channel_model = type(self)
        with actor_context(actor):
            current = channel_model._base_manager.select_related(
                "credential__external_account",
                "credential__oauth_client",
            ).get(pk=self.pk)
            backend = current._require_paused_imap(actor)
            with current.sync_lock() as acquired:
                if not acquired:
                    raise ValidationError("The channel is busy. Retry when its current operation finishes.")
                snapshot = backend.prepare_new_mail_boundary()
                with transaction.atomic():
                    locked = (
                        channel_model.objects.sudo(
                            reason="messaging.imap.new_mail.lock",
                        )
                        .lock_if_supported(of=())
                        .get(pk=self.pk)
                    )
                    locked_backend = locked._require_paused_imap(actor)
                    if locked.config != current.config or locked.credential_id != current.credential_id:
                        raise ValidationError("The channel configuration changed. Set the starting point again.")
                    boundary = locked.select_imap_new_mail_boundary(snapshot, locked_backend)
                    locked.config = {
                        **locked.config,
                        "delivery_mode": NEW_MAIL_DELIVERY_MODE,
                        "source_identity": boundary.source_identity,
                        "mailbox_selection": sorted(boundary.cursors),
                    }
                    locked.save(update_fields=["config", "updated_at"])
                    locked.install_imap_new_mail_boundary(boundary)
            return len(boundary.cursors), boundary.changed

    def preview_imap_sample(
        self,
        request: ImapSamplePreviewRequest,
        *,
        actor: Any,
    ) -> ImapSamplePreview:
        """Read one frozen preview page; leave mailbox flags and the live cursor unchanged."""

        current = (
            type(self)
            ._base_manager.select_related(
                "credential__external_account",
                "credential__oauth_client",
            )
            .get(pk=self.pk)
        )
        backend = current._require_paused_imap(actor)
        return backend.preview_sample(request)

    def import_imap_sample(
        self,
        *,
        actor: Any,
        mailbox: str,
        uidvalidity: int,
        uids: list[int],
    ) -> ImapSampleImport:
        """Land selected messages as historical records with native live events suppressed.

        The shared bridge lock excludes normal sync. Network retrieval precedes
        the local transaction; paused state, access and transport configuration
        are rechecked before landing. Messaging owns idempotency and provenance.
        Neither this operation nor the backend writes the regular bridge cursor.
        """

        current = (
            type(self)
            ._base_manager.select_related(
                "credential__external_account",
                "credential__oauth_client",
            )
            .get(pk=self.pk)
        )
        backend = current._require_paused_imap(actor)
        with current.sync_lock() as acquired:
            if not acquired:
                raise ValidationError("The channel is busy. Retry when its current operation finishes.")
            parsed, imported_uids, flags_unchanged = backend.fetch_sample(
                mailbox=mailbox,
                uidvalidity=uidvalidity,
                uids=uids,
            )
            with transaction.atomic():
                locked = (
                    type(self)
                    .objects.sudo(
                        reason="messaging.imap.sample.lock",
                    )
                    .lock_if_supported(of=())
                    .get(pk=self.pk)
                )
                locked._require_paused_imap(actor)
                if locked.config != current.config or locked.credential_id != current.credential_id:
                    raise ValidationError("The channel configuration changed. Preview the sample again.")
                with system_context(reason="messaging_integrate_imap.historical_sample"):
                    messages = apps.get_model("messaging", "Message").objects.ingest(
                        parsed,
                        channel=locked,
                        historical=True,
                    )
            return ImapSampleImport(
                message_ids=[str(message.sqid) for message in messages],
                requested_uids=sorted(uids),
                imported_uids=imported_uids,
                missing_uids=sorted(set(uids) - set(imported_uids)),
                flags_unchanged=flags_unchanged,
            )
