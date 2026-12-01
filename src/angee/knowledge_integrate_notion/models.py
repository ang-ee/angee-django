"""Notion's concrete connection over the shared Integration and Bridge owners."""

from __future__ import annotations

from typing import Any, ClassVar, cast

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from rebac import actor_context

from angee.base.fields.implementation import ImplClassField
from angee.base.serialization import json_equal
from angee.integrate.models import Bridge, IntegrationCreateMode
from angee.integrate.sync import SyncDispatch
from angee.knowledge_integrate_notion.backend import NotionBackend
from angee.provenance.statements import SourceKind


class NotionConnection(Bridge, inherits="integrate.Integration"):
    """A Notion connection with a private Knowledge vault and optional model mappings."""

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM
    backend_class = ImplClassField(NotionBackend, default="notion", create_only=True)
    rewrite_page_links = models.BooleanField(
        default=True,
        help_text="Link to imported Knowledge pages. Unimported pages and Notion block links keep their source URL.",
    )
    vault = models.ForeignKey(
        "knowledge.Vault",
        null=True,
        blank=True,
        editable=False,
        on_delete=models.PROTECT,
        related_name="notion_connections",
    )

    class Meta:
        """Compose a native integration child with inherited access and lifecycle."""

        abstract = True
        verbose_name = "Notion connection"
        rebac_resource_type = "knowledge_integrate_notion/notion_connection"

    def test_connection(self) -> str:
        """Perform the vendor handshake for the shared Test connection action."""

        backend = cast(NotionBackend, self.capability_impl)
        identity = backend.probe(backend.integration.credential)
        return f"Connected to Notion as {identity.name or identity.id}."

    def sync_owner(self) -> Any:
        """Require a live owner before reading or writing the private replica vault."""

        owner = self.owner
        if owner is None or not owner.is_active:
            raise PermissionDenied("Notion synchronization requires an active connection owner.")
        return owner

    @property
    def source_kind(self) -> SourceKind:
        """Mapped Notion assertions are import evidence."""
        return cast(SourceKind, SourceKind.IMPORT)

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate config against persisted streams in their capability lock order."""
        update_fields = kwargs.get("update_fields")
        writes_config = "config" in update_fields if update_fields is not None else (
            "config" not in self.get_deferred_fields()
        )
        if self._state.adding or not writes_config:
            super().save(*args, **kwargs)
            return
        with transaction.atomic(using=kwargs.get("using") or self._state.db):
            retained = self.lock_capability()
            if isinstance(self.config, dict) and not json_equal(
                retained.config.get("mappings", []), self.config.get("mappings", []),
            ):
                # The worker reads config under this same row lock. The advisory
                # lock also refuses edits while a worker holds a declaration.
                with self.sync_lock() as acquired:
                    if not acquired:
                        raise ValidationError({
                            "config": "Notion is busy. Retry the mapping change after synchronization finishes.",
                        })
                    backend = cast(NotionBackend, self.capability_impl)
                    backend.validate_mapping_identities()
                    super().save(*args, **kwargs)
                return
            super().save(*args, **kwargs)

    def sync(self) -> int | SyncDispatch:
        """Prepare the vault for previously discovered connections before opening streams."""
        if self.vault_id is None:
            self.require_discovery_ready()
            self.prepare_sync_vault()
        return super().sync()

    def prepare_sync_vault(self) -> None:
        """Allocate the private destination before stream epochs or records are locked."""
        if self.vault_id is None:
            vaults = apps.get_model("knowledge", "Vault").objects
            with transaction.atomic():
                row = self.lock_capability()
                if row.vault_id is None:
                    owner = row.sync_owner()
                    with actor_context(owner):
                        row.vault = vaults.create_for(owner, name=f"Notion {row.public_id}", icon="integration")
                        row.save(update_fields=["vault", "updated_at"])
                self.vault_id = row.vault_id

    def require_sync_vault(self) -> Any:
        """Read the authorized destination during record apply without acquiring integration locks."""
        vaults = apps.get_model("knowledge", "Vault").objects
        self.refresh_from_db(fields=["owner", "vault"])
        if self.vault_id is None:
            raise PermissionDenied("Prepare the Notion vault before synchronizing.")
        vault = vaults.with_actor(self.sync_owner()).get(pk=self.vault_id)
        vault.require_access("write")
        if vault.is_trashed:
            raise PermissionDenied("Restore the Notion vault before synchronizing.")
        self.vault = vault
        return vault
