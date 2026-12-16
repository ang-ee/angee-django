"""Implementation descriptors owned by concrete integration capabilities."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.module_loading import import_string

from angee.base.implementations import ImplBase
from angee.base.locks import LockKey
from angee.base.querysets import row_lock_queryset
from angee.integrate.constants import RUN_SESSION_TASK, SESSION_START_EXPIRES
from angee.integrate.credentials import CredentialKind
from angee.integrate.discovery import ConnectionDiscovery
from angee.integrate.live import PairingProjection, PairingState, SessionLoggedOut
from angee.jobs.enqueue import enqueue_task

if TYPE_CHECKING:
    from angee.integrate.models import Credential, OAuthClient
    from angee.integrate.states import StreamDefinition
    from angee.integrate.streams import (
        ApplyResult,
        LocalChange,
        RecordChange,
        StreamPage,
        WriteBackResult,
    )


class AdapterContractError(TypeError):
    """A bridge implementation violated the record-sync contract."""


class OAuthConnectIntent:
    """How a capability's implementation connects and what it admits: its OAuth client, its scopes, its credentials.

    ``oauth_client`` is the client slug (``{vendor}`` expands to the integration's
    vendor; blank means no OAuth connect). ``oauth_scopes`` are the scopes needed
    beyond that client's default scopes; each must be in its ``scopes_catalogue``
    (``OAuthClient.requested_scopes``). Every capability implementation base
    composes this one declaration; :meth:`oauth_scopes_for` is where integrate
    reads it. Admission of any credential kind is :meth:`credential_blockers`, the
    batch answer ``Integration.admit_credential`` raises on every attachment and the
    connect picker shows; an implementation declares its own refusals in
    :meth:`credential_blocker`.
    """

    oauth_client: ClassVar[str] = ""
    oauth_scopes: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def oauth_scopes_for(cls, oauth_client: OAuthClient | None) -> tuple[str, ...] | None:
        """Return the scopes needed from ``oauth_client`` beyond its defaults, or ``None`` when it cannot serve.

        :attr:`oauth_scopes`, whatever the client, by default; ``oauth_client`` is
        ``None`` for a credential no OAuth client issued. A protocol capability whose
        scope is each provider's own (IMAP over XOAUTH2, which a provider declares
        as ``OAuthProviderType.imap_access``) reads it from the client's provider
        instead, and answers ``None`` for a client whose provider offers none.
        """

        del oauth_client
        return cls.oauth_scopes

    def credential_blocker(self, credential: Credential) -> str | None:
        """Return this implementation's own public-safe refusal of ``credential``, or ``None``; it reads no row.

        The implementation's own refusals, which :meth:`credential_blockers`
        composes. The base admits any credential; a capability whose reads need
        its OAuth client's grant refuses one it does not read with
        (``Integration.reads_with``).
        """

        del credential
        return None

    def credential_blockers(self, credentials: Sequence[Credential]) -> list[str | None]:
        """Return the capability's refusal of each of ``credentials``, in order, or ``None`` where it admits one.

        The capability's one admission answer (``Integration.credential_blockers``):
        integrate raises it on every attachment (:meth:`admit_credential`), and the
        connect picker shows it beside each account the user could choose, in one
        pass for all of them.
        """

        return [self.credential_blocker(credential) for credential in credentials]

    def admit_credential(self, credential: Credential) -> None:
        """Refuse ``credential`` before it attaches: :meth:`credential_blockers`' answer, as ``ValidationError``."""

        if (refusal := self.credential_blockers([credential])[0]) is not None:
            raise ValidationError({"credential": refusal})


class IntegrationImpl(OAuthConnectIntent, ImplBase):
    """Base descriptor for one row-selected integration implementation."""

    category = "none"
    label = "Integration"
    icon = ""
    requires_connection_discovery: ClassVar[bool] = False
    """Opt into the asynchronous discover/apply connection lifecycle."""
    one_integration_per_account: ClassVar[bool] = False
    """Whether a credential, or its external account, signs in at most one live integration of this implementation.

    Declared where two integrations of one account would read the same data
    twice (a Google calendar source, an IMAP mailbox): a credential another live
    (not disconnected) integration of this key signs in with, by the credential
    or by its external account, is refused "Already connected"
    (:meth:`credential_blockers`), under the credential's row lock on attachment
    (:meth:`admit_credential`), so two racing attachments of one account
    serialize. A row keeps its account binding after it signs in otherwise, so
    that account stays its own until it is disconnected or transferred.
    """

    def __init__(self, integration: Any) -> None:
        """Bind this implementation to its owning integration row."""

        self.integration = integration

    def credential_blockers(self, credentials: Sequence[Credential]) -> list[str | None]:
        """Add "Already connected" (:attr:`one_integration_per_account`) to the implementation's own refusals.

        One structural read answers every credential, however many the picker lists.
        """

        reasons = super().credential_blockers(credentials)
        if not self.one_integration_per_account or not credentials:
            return reasons
        taken_credentials, taken_accounts = self.signed_in_elsewhere(credentials)
        return [
            reason if reason is not None else (
                "Already connected"
                if credential.pk in taken_credentials or credential.external_account_id in taken_accounts
                else None
            )
            for credential, reason in zip(credentials, reasons, strict=True)
        ]

    def admit_credential(self, credential: Credential) -> None:
        """Admit ``credential``, under its row lock held to the caller's commit when one account is one integration."""

        if not self.one_integration_per_account or credential.pk is None:
            super().admit_credential(credential)
            return
        with transaction.atomic():
            row_lock_queryset(apps.get_model("integrate", "Credential")).filter(pk=credential.pk).exists()
            super().admit_credential(credential)

    def signed_in_elsewhere(self, credentials: Sequence[Credential]) -> tuple[set[int], set[int]]:
        """Return which of ``credentials``, and of their external accounts, other live integrations of this key use.

        One structural read (the concrete model's ``_base_manager``) of the rows
        naming those credentials or accounts alone: another row of this
        implementation key, not disconnected, by its credential or its bound
        account.
        """

        credential_ids = {credential.pk for credential in credentials if credential.pk is not None}
        account_ids = {
            credential.external_account_id for credential in credentials if credential.external_account_id is not None
        }
        if not credential_ids and not account_ids:
            return set(), set()
        row = self.integration
        model = row.declared_concrete_model() or type(row)
        selector = model.capability_impl_field()
        others = (
            model._base_manager.filter(**{selector.attname: self.key})
            .filter(Q(credential_id__in=credential_ids) | Q(account_id__in=account_ids))
            .exclude(lifecycle=model.Lifecycle.DISCONNECTED)
        )
        if row.pk is not None:
            others = others.exclude(pk=row.pk)
        pairs = list(others.values_list("credential_id", "account_id"))
        return {pk for pk, _ in pairs if pk is not None}, {pk for _, pk in pairs if pk is not None}

    def discover_connection(self, credential: Any) -> ConnectionDiscovery:
        """Read the provider outside transactions; return facts without writing rows."""

        return ConnectionDiscovery()

    def apply_discovery(self, discovery: ConnectionDiscovery) -> None:
        """Apply domain facts through ``self.integration`` using database work only.

        Integrate calls this on a freshly locked row after validating its task's
        credential and generation. The adapter never writes credential material.
        """

        if discovery.data:
            raise AdapterContractError("The adapter must implement apply_discovery for its returned facts.")


class BridgeImpl(IntegrationImpl):
    """Base descriptor for a bridge that exchanges data with an external system.

    Bridges run through the queued due scheduler over ``Bridge.next_sync_at`` and
    keep their sync state on a concrete ``Bridge`` child model.
    """

    category = "bridge"
    label = "Bridge"
    icon = "plug"
    oauth_client: ClassVar[str] = "{vendor}"
    sync_parallelism: ClassVar[int | None] = None
    """Optional protocol cap; direct sync config and database may lower it.

    Workflow IO uses the shared bridge lock for an exact-one cap. Other workflow
    caps retain native map concurrency, without a separate protocol semaphore.
    """
    supports_identity_reads: ClassVar[bool] = False
    """Declare identity reads; otherwise retries request a fresh baseline."""
    reconciles_on_pull: ClassVar[bool] = False
    """Extraction owns interval inventories and completes them with StreamPage.reconciled.

    Such adapters resume native inventory pagination in their ordinary cursor;
    the driver does not also schedule a separate key enumeration. Retirement
    still uses the driver's bounded absence passes.
    """

    def source_url(self, link: Any) -> str | None:
        """Return the provider URL for ``link``, or none when it has no web view."""

        del link
        return None

    def source_label(self, link: Any) -> str:
        """Human source identity; connectors may project their typed observation's title."""

        return str(link.external_key)

    def streams(self, *, deadline: float | None = None) -> Iterable[StreamDefinition]:
        """Declare each independently ordered partition exactly once.

        An adapter that holds containers declares from local state and writes
        nothing: a partition held by a record of another stream names that
        record's link as its ``container`` and is declared only while the link is
        a live container (``RecordLinkQuerySet.containers_of``); the row the
        container targets is created on the parent stream's apply path. Adapters
        without containers may declare by discovery: IMAP and Slack list their
        mailboxes and conversations over transport.
        The generic sync declares at the start of a cycle and again after a wave in
        which container links appeared. A workflow cycle declares once per drained
        partition (``workflows_integrate.StreamStage``), so an adapter synced through
        one declares from local state, without transport.
        """
        raise AdapterContractError("Stream adapters must declare their partitions.")


    def extract(self, stream: Any, page_bound: int, *, deadline: float | None = None) -> StreamPage:
        """Fetch at most page_bound records outside transactions within the deadline.

        ``deadline`` is the driver's; code nested under any adapter call (a parse,
        an identity read) reads the same one through
        :func:`~angee.integrate.sync.sync_deadline`, which every driver given a
        deadline, and the bridge sync, enter.
        """
        raise AdapterContractError("Stream adapters must extract bounded pages.")

    def read_keys(self, stream: Any, keys: Sequence[str]) -> Iterable[RecordChange]:
        """Read every requested identity exactly once, including missing-key tombstones."""
        raise AdapterContractError("This adapter does not support identity reads.")

    def record_key(self, record: Any) -> str:
        """Return an operator-safe event identity for quarantine diagnostics.

        Replica identity is already declared by RecordChange. Event adapters
        expose their domain key here without serializing the record payload.
        """
        return ""

    def apply_record(self, stream: Any, record: Any) -> ApplyResult:
        """Apply one record using database work only; return its applied evidence.

        Local and remote mapped projections must be JSON-native and comparable.
        The driver normalizes them with the canonical JSON serializer.
        The driver owns primary link promotion. Record-local refusals raise
        SemanticError, ValidationError or DataError; infrastructure failures propagate.
        """
        raise AdapterContractError("Stream adapters must apply individual records.")

    def close(self) -> None:
        """Release any transport resources after the caller finishes the cycle."""

    @property
    def bridge(self) -> Any:
        """Return the concrete bridge child this implementation is bound to."""

        return self.integration

    def enumerate_keys(self, stream: Any, *, after: str | None = None) -> Iterable[str]:
        """Yield unique remote identities in stable order, resuming after a key.

        Seek directly past ``after`` instead of materializing the inventory or
        replaying its prefix. The adapter owns its identity ordering.
        """

        raise AdapterContractError("Replica adapters must enumerate remote keys.")

    def prepare_page(self, stream: Any, page: StreamPage) -> None:
        """Lock the page's complete identity/target set before record savepoints.

        This optional hook runs inside the page transaction: database work only,
        in a canonical order. Fetch all remote facts during extraction.
        """

    def on_revalidated(self, stream: Any, links: Sequence[Any]) -> None:
        """Act on links whose re-read records the driver settled as unchanged; by default nothing.

        The driver calls it inside the record's savepoint, after observing the
        record, so each link's ``source_payload`` is the payload just read. The
        first case is restoring native projection visibility after unchanged-row
        revalidation. An adapter may also project, from that stored payload, a
        fact its change comparison deliberately leaves out of the mapped payload,
        provided the projection is idempotent, never applies the record (the
        applied base stays as it is) and writes nothing when the fact adds nothing.
        """

    def on_absent(self, stream: Any, links: Sequence[Any]) -> Mapping[Any, ApplyResult] | None:
        """Withdraw native projection visibility when absence changes link status.

        Return the applied evidence of each tombstoned link whose local projection
        the withdrawal changed, by link primary key: the driver records it as that
        link's applied base with the tombstone, as it records a page tombstone's
        ``ApplyResult``, so a record that returns reads as a remote change, never as a
        local one. ``None`` (the default) records nothing.
        """

        return None

    def finish_page(self, stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult]) -> None:
        """Finish domain batch relationships before the page cursor commits.

        Runs once per page inside the page transaction, after the driver has decided
        every record of the page; each applied record's link is already promoted.
        ``outcomes`` are the applied records' results in page order. The cursor has
        not advanced yet, so a raise here rolls the whole page back.
        """

    def local_changes(self, stream: Any, *, keys: frozenset[str] | None = None) -> Iterable[LocalChange]:
        """Project only selected local identities, or all candidates when keys is None.

        The driver writes only a projection that differs from its link's base. On a
        PUSH stream, given ``keys``, yield each selected key's current row under that
        key with its ``target``, changed or not: a push binds the row it wrote only
        while this keyed read, under the row's lock, still yields it under the key it
        was written to (``streams._lock_written``). A row it no longer yields there
        (deleted, or moved to another key) binds nothing, and its removal follows.

        An adapter whose projection reads only what one exact version names yields
        it as ``LocalChange.local_version``, read with the projection; without
        ``keys`` it may then read only the rows changed since their link's base
        (``RecordLinkManager.changed_since_base``), which reads every row while the
        stream's sweep is due, so its stream declares a ``reconcile_interval``. Its
        stream's ``mapping_version`` names the projection: raise it with any change
        to what the projection returns for an unchanged row.
        """

        raise AdapterContractError("Push adapters must project local changes.")

    def write_back(self, link: Any, projection: Any, *, expected_version: str) -> WriteBackResult:
        """Conditionally write a remote record or raise RemoteRejected.

        ``projection`` is ``None`` for a removal: on a PUSH stream, a link whose row
        went (released by its deletion, ``RecordLinkManager.release_pushes``) is
        written as ``write_back(link, None)``, and a result with ``tombstone=True``
        tombstones the link. An adapter's :meth:`local_changes` may yield a ``None``
        projection too, for a record it removes itself.
        """

        raise AdapterContractError("Push adapters must implement conditional write-back.")


class LiveBridgeImpl(BridgeImpl):
    """Base descriptor for a bridge backed by a long-lived live session task."""

    session_queue: ClassVar[str] = ""
    session_isolation: ClassVar[Literal["thread", "process"]] = "thread"
    """Use a fresh interpreter per session when the vendor can abort its host."""
    session_class: ClassVar[type[Any] | str | None] = None
    state_identity_key: ClassVar[str] = "own_id"
    transient_material_keys: ClassVar[tuple[str, ...]] = ("password",)

    def session_class_resolved(self) -> type[Any]:
        """Return the worker-only live session class for this backend."""

        if self.session_class is None:
            raise NotImplementedError(f"{type(self).__name__} must define session_class.")
        if isinstance(self.session_class, str):
            resolved = import_string(self.session_class)
        else:
            resolved = self.session_class
        if not isinstance(resolved, type):
            raise TypeError(f"{type(self).__name__}.session_class must resolve to a class.")
        return resolved

    def start_live(self) -> None:
        """Dispatch this bridge's live session to its dedicated queue.

        Safe to repeat: the session task's non-blocking advisory-lock acquire
        makes a duplicate start exit immediately, and ``expires`` keeps an
        undelivered start from outliving the next reconciler tick.
        """

        if not self.session_queue.strip():
            raise ImproperlyConfigured(
                f"{type(self).__name__} must define session_queue; a long-lived session on the "
                "shared prefork queue is killed by the global time limit and starves the pool."
            )
        enqueue_task(
            RUN_SESSION_TASK,
            kwargs={"model_label": self.bridge._meta.label_lower, "pk": self.bridge.pk},
            queue=self.session_queue,
            expires=SESSION_START_EXPIRES,
        )

    def account_lock_key(self, external_id: str) -> LockKey:
        """Return the cross-worker ownership key for one normalized account id."""

        return self.bridge.live_account_lock_key(self.key, self.normalize_account_id(external_id))

    @contextmanager
    def account_lock(self, external_id: str) -> Iterator[bool]:
        """Try to hold the account-scoped ownership lock."""

        with self.bridge.live_account_lock(self.key, self.normalize_account_id(external_id)) as acquired:
            yield acquired

    def claim_account(self, external_id: str) -> bool:
        """Record ``external_id`` as this bridge's durable account identity.

        Returns whether the claim landed: ``False`` means another bridge already
        holds the account (:attr:`CLAIMING_LIFECYCLES`) and this one must not
        ingest it. The claim records identity and nothing else; it never moves
        lifecycle, because connection intent is the operator's to declare.

        One-owner-per-account is serialized by the account-scoped advisory lock
        the live session holds around this call, not by the database:
        ``lock_if_supported()`` locks the *claiming* row, so two bridges claiming
        one account lock two different rows and never serialize against each
        other. The row below is the durable record of the claim, not its
        enforcement point - there is no database constraint behind it, and on
        the process-local lock floor two workers can both pass the ``SELECT``.
        """

        return self.bridge.claim_live_account(
            self.key,
            self.normalize_account_id(external_id),
            identity_key=self.state_identity_key,
        )

    def mark_disconnected(self, *, clear_identity: bool) -> None:
        """Record the operator's disconnect: lifecycle released, identity optional.

        The operator declares the lifecycle, so this write moves it through the
        Integration's own idempotent ``set_lifecycle``. ``clear_identity`` drops
        the claimed account and pairing report when the operator chose a wipe.
        """

        self.bridge.disconnect_live_account(identity_key=self.state_identity_key, clear_identity=clear_identity)

    def release_account(self, *, desired: Any) -> None:
        """Record a void claim: drop account identity and live desire, never lifecycle.

        The worker's release. A runtime handshake that proved this row's account
        claim void drops that claim, but the operator declared lifecycle and a
        handshake outcome does not get to revoke it. ``desired`` is the stop
        signal the live task and reconciler both read.
        """

        self.bridge.release_live_account(identity_key=self.state_identity_key, desired=desired)

    def pairing(self) -> PairingProjection:
        """Project durable identity plus the latest transient pairing report."""

        return self.bridge.live_pairing(self)

    def pairing_state(self) -> PairingState:
        """The same state for list rows, without loading the detail dialog's duplicate-account link."""

        return self.bridge.live_pairing(self, include_duplicate=False).state

    def normalize_account_id(self, raw: str) -> str:
        """Return the durable account id stored on ``subscription_state``."""

        return str(raw or "").strip()

    def account_label(self, own_id: str) -> str:
        """Return a human label for ``own_id``."""

        return own_id

    def pairing_report_identity(self, own_id: str) -> dict[str, str]:
        """Return identity fields added to a transient pairing report."""

        return {"own_id": own_id, "account_label": self.account_label(own_id)}

    def duplicate_account_error(self) -> Exception:
        """Return the runtime error recorded for a duplicate account rejection."""

        return RuntimeError("Another bridge already owns this account.")

    def logged_out_error(self) -> SessionLoggedOut:
        """Return the runtime error raised when the linked account removes this session."""

        return SessionLoggedOut("The linked account removed this session.")


class HttpApiImpl(IntegrationImpl):
    """A plain HTTP API: no sync, no streams and no discovery; workflow requests read its connection."""

    key = "http_api"
    registry_setting = "ANGEE_HTTP_API_CONNECTION_CLASSES"
    label = "HTTP API"
    icon = "link"
    defaults = {"vendor": "http_api"}

    def credential_blocker(self, credential: Any) -> str | None:
        """Admit the credentials a request can send: a static token, OAuth or basic auth."""

        if credential.kind not in (CredentialKind.STATIC_TOKEN, CredentialKind.OAUTH, CredentialKind.BASIC_AUTH):
            return "An HTTP API connection signs in with a static token, OAuth or basic auth."
        if credential.is_reconnect_required:
            return "This credential must be reconnected before an HTTP API connection can use it."
        return None
