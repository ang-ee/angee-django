"""Source models for the storage addon.

The file domain in seven models: :class:`Backend` (credentialed backend
instance), :class:`Drive` (addressable volume with its own key prefix),
:class:`Folder` (tree node or per-user smart folder), :class:`MimeType`
(reference taxonomy), :class:`Blob` (verified byte identity), :class:`File`
(one occurrence per canonical home, soft-deleted to Trash), and
:class:`FileAttachment` (a record's attachment edge).

A File is created as a DRAFT targeting a backend key, then bytes arrive from
some source and :meth:`File.finalize` verifies and publishes them. Two byte
sources converge on that one ``finalize``: a client upload (``File.objects.draft``
reserves the row, :meth:`File.issue_upload_token` hands the client a one-shot URL,
:meth:`File.receive_bytes` lands the bytes) and a server-side ingest of bytes
already in hand (:meth:`FileManager.ingest_bytes` — what a sync fetching message
attachments uses — and :meth:`FileManager.ingest_image` for avatars, which
keeps them on their own drive). A presigned backend or adopting bytes
already on the backend are further siblings on the same path. Renditions, virus
scanning,
extraction, and search belong to downstream addons that subscribe to
``storage.signals.file_finalized`` or attach rows through ``FileAttachment``.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import posixpath
import re
import secrets
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from io import Reader
from pathlib import Path
from typing import IO, Any, ClassVar, NoReturn, Self, cast
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.exceptions import (
    ObjectDoesNotExist,
    SuspiciousFileOperation,
    ValidationError,
)
from django.core.files.base import ContentFile
from django.core.files.base import File as DjangoFile
from django.db import IntegrityError, models, router, transaction
from django.db.models import ProtectedError, Q
from django.db.models.signals import post_save
from django.urls import reverse
from django.utils import timezone
from django.utils.text import get_valid_filename
from rebac import (
    ActorLike,
    GenericTarget,
    NoActorResolvedError,
    PermissionDenied,
    current_actor,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
)
from rebac.actors import current_sudo_reason
from rebac.backends import backend as rebac_backend

from angee.base.fields.implementation import ImplClassField
from angee.base.fields.state import StateField
from angee.base.identity import canonical_subject_ref, public_subject_ref
from angee.base.models.audit import AuditMixin, retained_set_null
from angee.base.models.base import AngeeDataModel, AngeeModel
from angee.base.models.hierarchy import HierarchyMixin, HierarchyQuerySet
from angee.base.models.merge_references import MergePolicy
from angee.base.models.ownership import ItemOwnershipMixin, OwnerMixin, OwnerQuerySet
from angee.base.models.refs import RecordRefMixin
from angee.base.models.rules import lock_binding_targets
from angee.base.models.trash import ArchiveMixin, ArchiveQuerySet, TrashMixin, TrashQuerySet
from angee.base.permissions import actor_user_id, candidate_relationships
from angee.base.querysets import row_lock_queryset
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.provenance.contrib.angee.managers import AngeeHistoryManager, AngeeHistoryUnscopedManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet, AngeeHistoryUnscopedQuerySet
from angee.resources.mixins import ResourceLoadMixin
from angee.storage import exceptions
from angee.storage.backends import DOWNLOAD_URL_TTL_SECONDS, StorageBackend
from angee.storage.signals import file_content_replacing, file_finalized
from angee.storage.uploads import (
    DOWNLOAD_TOKEN_MAX_AGE,
    DOWNLOAD_TOKEN_SALT,
    FALLBACK_MIME,
    MIME_SNIFF_BYTES,
    UPLOAD_TOKEN_MAX_AGE,
    UPLOAD_TOKEN_SALT,
    BodyTooLarge,
    CappedReader,
    DownloadTokenSigner,
    attachment_extension,
    detect_mime,
    require_image,
    require_image_size,
    require_image_type,
    sha256_stream,
    truncate_filename,
)
from angee.tags.models import TaggedModel

logger = logging.getLogger(__name__)

_SHA256_HEX = re.compile(r"[a-f0-9]{64}")
_STORAGE_CACHE_MAX_SIZE = 128
_OBJECT_KEY_LEAF_MAX_BYTES = 240


class UploadState(models.TextChoices):
    """File byte lifecycle.

    DRAFT rows hold a reserved ``storage_path`` whose backend bytes may not
    exist yet; READY rows have verified bytes, so ``content_hash`` and
    ``size_bytes`` are authoritative; FAILED rows are retained for audit and
    user feedback after a rejected upload.

    Module-scoped (not nested on :class:`File`) because :class:`FileManager`
    is defined before the model and the ``storage_prune`` command consumes
    it without loading a concrete model.
    """

    DRAFT = "draft", "Draft"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"


class StorageMasterQuerySet[StorageT: models.Model](ArchiveQuerySet[StorageT], AngeeHistoryQuerySet[StorageT]):
    """AngeeHistoryQuerySet plus the archive read vocabulary for storage master rows.

    Shared by the archivable admin/infra rows (:class:`Backend`, :class:`Drive`)
    so ``.archived()`` / ``.unarchived()`` compose over the REBAC row scope.
    """


StorageMasterManager = AngeeHistoryManager.from_queryset(StorageMasterQuerySet)
"""Default manager for the archivable storage master rows (Backend, Drive)."""


class Backend(AuditMixin, ArchiveMixin, AngeeDataModel, concrete=True):
    """Credentialed storage backend instance.

    One row names a :class:`~angee.storage.backends.StorageBackend` subclass by
    a key in ``ANGEE_STORAGE_BACKEND_CLASSES`` and carries its constructor
    config. Many drives can share one backend; credentials are written once,
    here, never on the drive.
    """


    sqid_prefix = "bkd_"
    slug = models.SlugField(unique=True)
    label = models.CharField(max_length=200)
    backend_class = ImplClassField(StorageBackend)
    backend_config = models.JSONField(default=dict, blank=True)

    objects = StorageMasterManager()

    _storage_cache: ClassVar[OrderedDict[tuple[Any, ...], StorageBackend]] = OrderedDict()
    """Resolved backend instances keyed by row, selected class and resolved config."""

    class Meta:
        """Django model options for storage backends."""

        abstract = True
        ordering = ("slug",)
        rebac_resource_type = "storage/backend"
        rebac_display_fields = ('id',)

    def __str__(self) -> str:
        """Return the operator-facing backend label."""

        return self.label or self.slug

    def resolved_config(self) -> dict[str, Any]:
        """Return ``backend_config`` with ``{"env": "VAR"}`` placeholders expanded.

        Credentials stay out of the database row; env references resolve
        against the process environment each time an instance is built.
        """

        def expand(value: Any) -> Any:
            if isinstance(value, dict):
                if set(value) == {"env"} and isinstance(value["env"], str):
                    return os.environ.get(value["env"], "")
                return {key: expand(item) for key, item in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            return value

        return {key: expand(item) for key, item in dict(self.backend_config or {}).items()}

    @property
    def writable(self) -> bool:
        """Whether new objects may be stored here: the selected ``StorageBackend`` class's ``writable``.

        Read from the class, so answering builds no backend instance.
        """

        return bool(self.get_backend_class_impl().writable)

    @property
    def storage(self) -> StorageBackend:
        """Return the resolved backend instance, cached per row, implementation and config.

        The cache key includes the resolved config, so rotating an env-backed
        credential takes effect on the next lookup without a worker restart.
        The instance carries this row's identity (``StorageBackend.backend_row``).
        """

        config = self.resolved_config()
        backend_class = self.get_backend_class_impl()
        key = (self.pk, backend_class, _frozen(config))
        cached = self._storage_cache.pop(key, None)
        if cached is not None:
            self._storage_cache[key] = cached
            return cached
        instance = backend_class(backend_config=config)
        # The cache outlives this row instance: hand the backend the row's identity only.
        instance.backend_row = cast("Backend", type(self).from_db(self._state.db, [self._meta.pk.attname], [self.pk]))
        self._storage_cache[key] = instance
        while len(self._storage_cache) > _STORAGE_CACHE_MAX_SIZE:
            self._storage_cache.popitem(last=False)
        return instance


class DriveQuerySet[DriveT: Drive](OwnerQuerySet[DriveT], StorageMasterQuerySet[DriveT]):
    """Archive reads and protected ownership writes for storage volumes."""

    def browsable(self) -> Self:
        """Return the drives listings offer: all but the image drive, as with ``File.objects.browsable``."""

        return self.exclude(slug=settings.ANGEE_STORAGE_IMAGE_DRIVE)


_DriveManagerBase = AngeeHistoryManager.from_queryset(DriveQuerySet)


class DriveManager[DriveT: Drive](_DriveManagerBase[DriveT]):
    """Provision independent volumes on the configured default backend."""

    def configured_default(self) -> DriveT | None:
        """Return the drive ``ANGEE_STORAGE_DEFAULT_DRIVE`` names, with its backend, or ``None`` while absent.

        The infrastructure read is elevated; it grants the caller nothing for
        what it then creates.
        """

        return (
            self.model.system_queryset()
            .filter(slug=settings.ANGEE_STORAGE_DEFAULT_DRIVE)
            .select_related("backend")
            .first()
        )

    def create_on_default_backend(self, *, slug: str, name: str, owns_items: bool = False) -> DriveT:
        """Create an ownerless drive with its own key namespace.

        The caller must hold native drive creation authority. Reading the
        infrastructure backend is elevated, while insertion retains its caller's
        permissions and attribution.
        """

        default = self.configured_default()
        if default is None:
            raise ValidationError({"drive": "Configure an existing default drive before creating a volume."})
        drive = self.model(
            slug=slug,
            name=name,
            backend_id=default.backend_id,
            prefix=f"drives/{slug}",
            owns_items=owns_items,
        )
        try:
            with transaction.atomic():
                drive.save(ownerless=True)
        except IntegrityError as error:
            raise ValidationError({"slug": "This drive slug or key namespace is already in use."}) from error
        return drive

    def image_drive(self) -> DriveT | None:
        """Return the image drive (``ANGEE_STORAGE_IMAGE_DRIVE``), creating it at first use.

        An ownerless volume on the default backend (:meth:`create_on_default_backend`),
        so images land wherever the deployment keeps its files, apart from any user
        file. It owns its items, so an image stays ownerless whoever ingests it: an
        acting user never becomes its owner. Its signed_in visibility permits every
        signed-in account to read images without wildcard grants. A drive
        already holding the slug serves only while it owns its items and has
        no direct grants or owned files; a conflicting drive is refused and logged.
        ``None`` then, and while there is no default drive to
        provision it beside (a fresh database before resources load).
        """

        slug = str(settings.ANGEE_STORAGE_IMAGE_DRIVE)
        with system_context(reason="storage.drive.image_drive"):
            drive = self.model.system_queryset().filter(slug=slug).first()
            if drive is None:
                try:
                    drive = self.create_on_default_backend(slug=slug, name="Images", owns_items=True)
                except ValidationError:
                    # A concurrent first use created it, or no default drive exists yet.
                    drive = self.model.system_queryset().filter(slug=slug).first()
            if drive is None:
                return None
            grants = set(drive.system_direct_record_access())
            if grants or drive.owner_id is not None or drive.files.exclude(owner=None).exists():
                logger.error("Drive %r holds grants or owned files, so it cannot serve as the image drive.", slug)
                return None
            if not drive.owns_items or drive.visibility != self.model.DriveVisibility.SIGNED_IN:
                drive.owns_items = True
                drive.visibility = self.model.DriveVisibility.SIGNED_IN
                drive.save(update_fields=["owns_items", "visibility", "updated_at"])
            return drive


class Drive(OwnerMixin, ItemOwnershipMixin, ArchiveMixin, AngeeDataModel, concrete=True):
    """Addressable storage volume on top of a backend.

    Object keys live under ``{prefix}/…`` inside the parent backend's
    namespace, so two drives can share one bucket as long as their prefixes
    differ. Drive rows are the unit of access control: per-row ``editor`` /
    ``viewer`` grants (see ``permissions.zed``) scope every folder and file
    underneath.
    """

    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}

    class DriveVisibility(models.TextChoices):
        """Private grants, workspace members, or every signed-in account."""

        PRIVATE = "private", "Private"
        WORKSPACE = "workspace", "Workspace"
        SIGNED_IN = "signed_in", "Signed in"

    visibility = StateField(
        choices_enum=DriveVisibility, default=DriveVisibility.PRIVATE, db_default=DriveVisibility.PRIVATE,
    )

    sqid_prefix = "drv_"
    backend = models.ForeignKey(
        "storage.Backend",
        on_delete=models.PROTECT,
        related_name="drives",
    )
    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    prefix = models.CharField(max_length=512, blank=True)

    objects = DriveManager()
    unscoped_objects = AngeeHistoryUnscopedManager()

    class Meta:
        """Django model options for drives."""

        abstract = True
        base_manager_name = "unscoped_objects"
        ordering = ("slug",)
        rebac_resource_type = "storage/drive"
        constraints = (
            # Two drives on one backend must not share a key space — purge in
            # one drive could delete bytes a row in the other references.
            models.UniqueConstraint(
                fields=("backend", "prefix"),
                name="uniq_storage_drive_backend_prefix",
            ),
        )

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        super().validate_persistence(previous, fields=fields, reason=reason)
        if self.visibility not in self.DriveVisibility.values:
            raise ValidationError({"visibility": "Invalid drive visibility."})
        # Native field gates cover updates. An insert must also authorize a
        # non-private disclosure against this candidate's own manager relation.
        if previous is None and self.visibility != self.DriveVisibility.PRIVATE and reason is None:
            actor, _elevated = self.effective_actor()
            candidate = candidate_relationships(self, "manage")
            if actor is None or candidate is None or not candidate.allows(actor, "manage"):
                raise PermissionDenied("Drive disclosure requires manage on the drive.")

    def __str__(self) -> str:
        """Return the drive display name."""

        return self.name or self.slug

    @property
    def storage(self) -> StorageBackend:
        """Return the resolved backend instance for this drive.

        Backend rows are admin-gated infrastructure; the fetch runs elevated
        so any actor allowed to use the drive can perform storage IO without
        read access to the backend row itself. Cached relations need no
        additional elevation or audit event.
        """

        if type(self).backend.field.is_cached(self):
            return self.backend.storage
        with system_context(reason="storage.drive.storage"):
            return self.backend.storage

    def local_file_path(self, filename: str) -> Path | None:
        """Resolve the first readable live file of this name to its local path.

        Deterministic storage-path order chooses among repeated leaf names.
        Object-store files and missing local bytes have no on-disk location.
        """
        actor = self.require_access("read")
        rows = (self.files.with_actor(actor) if actor is not None else
                self.files.system_context(reason="storage.drive.local_file_path"))
        file = rows.filter(filename=filename, is_trashed=False).order_by("storage_path", "pk").first()
        path = file.local_path() if file is not None else None
        return path if path is not None and path.is_file() else None

    def object_key(self, content_hash: str, filename: str) -> str:
        """Return the deterministic backend key for one digest and filename.

        ``{prefix}/{hash[:2]}/{hash[2:4]}/{hash}/{safe_filename}`` — the
        two-level digest sharding keeps any single directory small.
        """

        digest = str(content_hash).lower()
        parts = [digest[:2], digest[2:4], digest, _object_key_leaf(filename)]
        prefix = str(self.prefix or "").strip("/")
        if prefix:
            parts.insert(0, prefix)
        return posixpath.join(*parts)


class FolderQuerySet[FolderT: Folder](HierarchyQuerySet[FolderT], AngeeHistoryQuerySet[FolderT]):
    """Actor-scoped folder trees with paths maintained by HierarchyMixin."""

    def prune_missing(self, drive: Any, present: Collection[Sequence[str]]) -> int:
        """Delete this selection's real folders whose source directory vanished and that hold no rows.

        The folder mirror of ``File.objects.trash_missing_external``: a
        directory removed from an external source must not linger in the tree.
        Only an empty leaf goes: a folder that parents a file (live, or trashed
        and kept for history) or a surviving subfolder stays, so the reconcile
        never orphans a row. ``File.folder`` is ``SET_NULL``, so deleting a
        folder that parents a file would silently detach it; each candidate is
        therefore rechecked under its own row lock, one folder per transaction,
        deepest first. Source paths come from the native hierarchy
        (:meth:`ancestors_of`), so a narrowed selection still names its folders
        by their full path. ``present`` is the set of drive-relative directory
        paths the current sync mirrored.
        """

        present_paths = {tuple(parts) for parts in present}
        file_model = self.model._meta.get_field("files").related_model
        assert file_model is not None
        with system_context(reason="storage.folder.prune_missing"):
            candidates = self.filter(drive=drive, is_virtual=False)
            folders = list(candidates.only("pk", "parent_id", "name", "path"))
            ancestors = self.model.objects.ancestors_of(folders).only("path", "name")
            names = {folder.path: folder.name for folder in (*ancestors, *folders)}
            selected = [folder.pk for folder in folders]
            child_counts = dict(
                self.model._base_manager.filter(parent_id__in=selected)
                .order_by()
                .values("parent_id")
                .annotate(count=models.Count("pk"))
                .values_list("parent_id", "count")
            )
            folders_with_files = set(
                file_model._base_manager.filter(folder_id__in=selected)
                .order_by()  # a distinct values_list must clear Meta.ordering
                .values_list("folder_id", flat=True)
                .distinct()
            )
            pruned = 0
            for folder in sorted(folders, key=lambda row: len(row.ancestor_paths()), reverse=True):
                if tuple(names[path] for path in (*folder.ancestor_paths(), folder.path)) in present_paths:
                    continue
                if folder.pk in folders_with_files or child_counts.get(folder.pk, 0):
                    continue
                with transaction.atomic():
                    current = candidates.filter(pk=folder.pk, path=folder.path, name=folder.name)
                    if (
                        current.lock_if_supported().first() is None
                        or self.model._base_manager.filter(parent_id=folder.pk).exists()
                        or file_model._base_manager.filter(folder_id=folder.pk).exists()
                    ):
                        continue
                    current.delete()
                pruned += 1
                if folder.parent_id is not None:
                    child_counts[folder.parent_id] = child_counts.get(folder.parent_id, 1) - 1
            return pruned


_FolderManagerBase = AngeeHistoryManager.from_queryset(FolderQuerySet)


class FolderManager[FolderT: Folder](_FolderManagerBase[FolderT]):
    """Manager owning gated folder creation."""

    def create_in_drive(self, *, drive_id: str, name: str, parent_id: str = "", description: str = "") -> FolderT:
        """Create a real folder after checking ``write`` on its drive.

        The drive-write check is this factory's create gate. Its existing
        per-instance ``sudo`` covers cross-row validation and insertion,
        while the ambient actor stamps ``created_by``. Mirrors
        :meth:`FileManager.draft`.
        """

        drive_model = self.model.drive.field.related_model
        drive = drive_model._default_manager.all().from_public_id(str(drive_id))
        if drive is None:
            raise exceptions.UploadTargetNotFound("drive not found")
        if not drive.storage.writable:
            raise exceptions.UploadConflict("drive is read-only")
        if not drive.has_access("write"):
            raise exceptions.UploadDenied("write access to the drive is required")
        parent = None
        if parent_id:
            parent = self.all().from_public_id(str(parent_id))
            if parent is None or parent.is_virtual:
                raise exceptions.UploadTargetNotFound("parent folder not found")
        actor = current_actor()
        folder = self.model(
            drive_id=drive.pk, parent_id=parent.pk if parent is not None else None, name=name, description=description
        )
        folder.sudo(reason="storage.folder.create")
        try:
            folder.full_clean()
        except ValidationError as error:
            raise exceptions.UploadError(f"invalid folder request: {error}") from error
        folder.save()
        if actor is not None:
            folder.with_actor(actor)
        return folder

    def ensure_path(
        self, drive: Any, parts: Sequence[str], *, cache: dict[tuple[str, ...], Any | None] | None = None
    ) -> FolderT | None:
        """Return the real folder at ``parts``, creating missing segments.

        External indexers already own a drive and need idempotent tree
        materialization rather than the actor-gated GraphQL creation path.
        The database uniqueness constraints serialize concurrent attempts. A
        caller-owned prefix cache lets a tree walk resolve each directory once.
        """

        prefixes: dict[tuple[str, ...], Any | None] = cache if cache is not None else {(): None}
        prefixes.setdefault((), None)
        prefix: tuple[str, ...] = ()
        parent = prefixes[()]
        with system_context(reason="storage.folder.ensure_path"):
            for raw_part in parts:
                name = str(raw_part).strip()
                if not name or name in {".", ".."} or "/" in name or "\\" in name:
                    raise exceptions.UploadError(f"invalid folder path segment: {raw_part!r}")
                prefix = (*prefix, name)
                if prefix in prefixes:
                    parent = prefixes[prefix]
                    continue
                parent, _created = self.get_or_create(
                    drive_id=drive.pk,
                    parent_id=parent.pk if parent is not None else None,
                    name=name,
                    defaults={"is_virtual": False},
                )
                prefixes[prefix] = parent
        return parent


class Folder(HierarchyMixin, OwnerMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """Tree node inside a drive, or a per-user smart folder.

    A real folder has a ``drive`` and filesystem-style uniqueness on
    ``(drive, parent, name)``. A smart folder has no drive: it belongs to one
    ``owner``, is flagged ``is_virtual``, and surfaces files through a backing
    query — Trash lists ``File.objects.trashed()`` — so it stores no edges.
    """


    sqid_prefix = "fld_"
    hierarchy_scope_fields = ("drive",)
    binding_fields = ("drive_id", "parent_id", "owner_id")
    binding_move_reasons = ("hierarchy.reparent", "ownership.transfer", "ownership.release")
    owner_container = "drive"

    objects = FolderManager()

    def insert_owner_default(self) -> Any:
        """A folder in a drive belongs to the drive; only a smart folder is a user's own."""

        if self.drive_id is not None:
            return None
        return super().insert_owner_default()

    class SmartKind(models.TextChoices):
        """Backing queries a smart folder can surface."""

        TRASH = "trash", "Trash"

    drive = models.ForeignKey(
        "storage.Drive",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="folders",
    )
    # A single path segment, mirrored from an external source; one observed iOS
    # backup cache-directory segment exceeded 200 characters. Match File.filename.
    name = models.CharField(max_length=512)
    description = models.TextField(blank=True)
    is_virtual = models.BooleanField(default=False, db_index=True, editable=False)
    smart_kind = StateField(
        choices_enum=SmartKind,
        null=True,
        blank=True,
        editable=False,
    )

    class Meta(HierarchyMixin.Meta):
        """Django model options for folders."""

        abstract = True
        ordering = ("name", "sqid")
        rebac_resource_type = "storage/folder"
        constraints = (
            models.UniqueConstraint(
                fields=("drive", "parent", "name"),
                condition=Q(is_virtual=False),
                name="uniq_storage_folder_drive_parent_name",
            ),
            # SQL unique treats NULLs as distinct, so root folders (NULL
            # parent) need their own uniqueness arm.
            models.UniqueConstraint(
                fields=("drive", "name"),
                condition=Q(is_virtual=False) & Q(parent__isnull=True),
                name="uniq_storage_folder_drive_root_name",
            ),
            models.UniqueConstraint(
                fields=("owner", "smart_kind"),
                condition=Q(is_virtual=True, smart_kind__isnull=False),
                name="uniq_storage_folder_owner_smart_kind",
            ),
            models.CheckConstraint(
                condition=Q(is_virtual=True) | Q(drive__isnull=False),
                name="storage_folder_real_requires_drive",
            ),
        )

    def __str__(self) -> str:
        """Return the folder name."""

        return self.name

    def clean(self) -> None:
        """Validate the drive boundary and native hierarchy before a form save."""

        super().clean()
        self._validate_drive()
        self.validate_hierarchy_parent()

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Validate folder kinds; native hierarchy owns parent and drive moves."""

        update_fields = kwargs.get("update_fields")
        if update_fields is None or {
            "drive",
            "drive_id",
            "parent",
            "parent_id",
            "is_virtual",
        }.intersection(update_fields):
            self._validate_drive()
        super().save(*args, **kwargs)

    def _validate_drive(self) -> None:
        if self.is_virtual:
            if self.parent_id is not None:
                raise ValidationError({"parent": "A smart folder must be a root."})
        elif self.drive_id is None:
            raise ValidationError({"drive": "A folder requires a drive."})


class MimeType(ResourceLoadMixin, AngeeDataModel, concrete=True):
    """Reference row for one MIME type.

    The master-tier taxonomy seed is the source of truth; rows are read-only
    at runtime and deliberately carry no REBAC type, like the resource
    ledger, so any caller may read the catalogue.
    """

    catalogue = True
    catalogue_tier = "master"

    sqid_prefix = "mim_"
    mime_type = models.CharField(max_length=200, unique=True)
    category = models.CharField(max_length=32, db_index=True)
    label = models.CharField(max_length=200)
    icon_key = models.CharField(max_length=64, blank=True)

    class Meta:
        """Django model options for MIME types."""

        abstract = True
        ordering = ("mime_type",)
        verbose_name = "MIME type"

    def __str__(self) -> str:
        """Return the canonical MIME string."""

        return self.mime_type


_EXTERNAL_FILE_CONTENT_WRITE = "storage.file.index_external"
_READY_CONTENT_FIELDS = {
    "content_hash": "content_hash", "size_bytes": "size_bytes", "storage_path": "storage_path",
    "drive": "drive_id", "drive_id": "drive_id", "upload_state": "upload_state",
}


class _ReadyFileContentWrites[RowT: File](models.QuerySet[RowT]):
    """Keep finalized byte identity stable on both File collections."""

    def update(self, **kwargs: Any) -> int:
        if _READY_CONTENT_FIELDS.keys().isdisjoint(kwargs):
            return super().update(**kwargs)
        with transaction.atomic(using=self.db):
            locked = list(
                self.select_for_update(of=("self",)).order_by("pk").values_list("pk", "upload_state")
            )
            if any(state == UploadState.READY for _, state in locked):
                raise ValidationError("Ready file content identity is immutable.")
            selection = self.filter(pk__in=[key for key, _ in locked])
            return super(_ReadyFileContentWrites, selection).update(**kwargs)

    def bulk_create(
        self,
        objs: Iterable[RowT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[RowT]:
        update_fields = tuple(update_fields) if update_fields is not None else None
        unique_fields = tuple(unique_fields) if unique_fields is not None else None
        if update_conflicts and not _READY_CONTENT_FIELDS.keys().isdisjoint(update_fields or ()):
            raise ValidationError("Replace draft content through file finalization.")
        return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields)


class FileUnscopedQuerySet[FileT: File](_ReadyFileContentWrites[FileT], AngeeHistoryUnscopedQuerySet[FileT]):
    """Django's native File base manager also preserves finalized byte identity."""


_FileUnscopedManager = AngeeHistoryUnscopedManager.from_queryset(FileUnscopedQuerySet)


class FileQuerySet[FileT: File](
    _ReadyFileContentWrites[FileT], TrashQuerySet[FileT], OwnerQuerySet[FileT], AngeeHistoryQuerySet[FileT],
):
    """REBAC-scoped reads for file rows; ``trashed()`` backs the Trash smart folder."""

    def trash_missing_external(self, drive: Any, present_paths: Collection[str]) -> int:
        """Soft-trash this selection's live rows in ``drive`` whose backend key the external source no longer lists."""

        present = {str(path) for path in present_paths}
        with system_context(reason="storage.file.trash_missing_external"):
            rows = self.filter(drive=drive).untrashed().values_list("pk", "storage_path")
            missing = [pk for pk, storage_path in rows.iterator(chunk_size=2000) if str(storage_path) not in present]
            if not missing:
                return 0
            return int(self.filter(pk__in=missing).trash())

    def purge(self, *, chunk_size: int = 500, on_error: Callable[[Any, Exception], None] | None = None) -> int:
        """Purge each row still selected, one row per transaction, and return how many went.

        Each row is reread under its lock against this selection's predicate just
        before :meth:`File.purge`, so a row that left the selection meanwhile
        (finalized, restored) is skipped. A row that fails is reported to
        ``on_error``, or logged without one, and the rest continue.
        """

        purged = 0
        for pk in self.values_list("pk", flat=True).iterator(chunk_size=max(1, chunk_size)):
            try:
                with transaction.atomic():
                    row = self.filter(pk=pk).lock_if_supported().first()
                    if row is None:
                        continue
                    row.purge()
            except Exception as error:
                if on_error is None:
                    logger.exception("storage.file.purge failed for pk=%s", pk)
                else:
                    on_error(pk, error)
                continue
            purged += 1
        return purged

    def stale_drafts(self, cutoff: datetime) -> Self:
        """Return unfinished DRAFT/FAILED rows reserved before ``cutoff``."""

        return self.filter(upload_state__in=(UploadState.DRAFT, UploadState.FAILED), created_at__lt=cutoff)

    def expired_trash(self, cutoff: datetime) -> Self:
        """Return rows whose trash stay lapsed before ``cutoff``."""

        return self.trashed().filter(trashed_at__lt=cutoff)

    def images(self) -> Self:
        """Return the live images on the image drive (:meth:`FileManager.ingest_image`)."""

        return self.untrashed().filter(drive__slug=settings.ANGEE_STORAGE_IMAGE_DRIVE, upload_state=UploadState.READY)

    def browsable(self) -> Self:
        """Return the files listings and pickers offer: all but the image drive's.

        Every signed-in user reads the image drive, so its images reach a reader
        only through the records that show them, never as a browsable gallery.
        """

        return self.exclude(drive__slug=settings.ANGEE_STORAGE_IMAGE_DRIVE)

    def delete(self) -> tuple[int, dict[str, int]]:
        """Refuse bulk delete: it bypasses soft-trash and orphans backend bytes.

        ``QuerySet.delete()`` issues SQL without calling :meth:`File.delete`, so
        callers must iterate and soft-delete, or :meth:`purge` to hard-delete.
        """

        raise NotImplementedError(
            "Bulk File delete is disabled; call File.delete() per row to trash, or purge() to hard-delete."
        )


_FileManagerBase = AngeeHistoryManager.from_queryset(FileQuerySet)


class FileManager[FileT: File](_FileManagerBase[FileT]):
    """Manager owning File creation and the proxy-token lookup.

    :meth:`draft` reserves the row; the byte intake and publish verbs live on
    the row (see the module docstring for the source model).
    """

    def draft(
        self,
        *,
        filename: str,
        mime_type: str = "",
        size_bytes: int = 0,
        drive_id: str = "",
        drive_slug: str = "",
        folder_id: str = "",
        content_hash: str = "",
        record: models.Model | None = None,
        owner_id: Any = None,
        ownerless: bool = False,
    ) -> FileT:
        """Reserve a DRAFT File targeting a backend key, or return the dedup hit.

        Verified bytes deduplicate within this home. Another home's occurrence
        remains a separate row, sharing its Blob after finalization. New drafts
        reserve unique backend keys. The actor needs drive write and, for a
        record upload, write on the canonical record. The record upload and its
        attachment commit together; record files are always ownerless.
        """

        drive = self._drive_for(drive_id=drive_id, drive_slug=drive_slug, folder_id=folder_id)
        if not drive.storage.writable:
            raise exceptions.UploadConflict("drive is read-only")
        folder = self._folder_for(folder_id, drive=drive)
        if not drive.has_access("write"):
            raise exceptions.UploadDenied("write access to the drive is required")

        if record is not None and owner_id is not None:
            raise exceptions.UploadError("Record files must be ownerless.")
        attachment_model = self.model._meta.get_field("attachments").related_model
        assert attachment_model is not None and issubclass(attachment_model, FileAttachment)
        attachments = attachment_model._default_manager
        try:
            if record is not None:
                self.model.validate_target(record)
            target = generic_target(record) if record is not None else None
        except (ValueError, ValidationError) as error:
            raise exceptions.UploadRecordDenied() from error

        digest = _normalized_hash(content_hash) if content_hash else ""
        actor = current_actor()
        # The checked factory owns both writes; attribution keeps the real actor.
        with transaction.atomic():
            if target is not None:
                try:
                    attachments._lock_target(target)
                except ObjectDoesNotExist as error:
                    raise exceptions.UploadRecordDenied() from error
                actor, elevated = self.effective_actor(strict=True)
                home_model = target.content_type.model_class()
                if not elevated and not home_model(pk=target.object_id).with_actor(actor).has_access("write"):
                    raise exceptions.UploadRecordDenied()
            home = target or generic_target(folder if folder is not None else drive)
            if digest:
                existing = (
                    self.select_for_update()
                    .filter(
                        drive_id=drive.pk,
                        content_hash=digest,
                        upload_state=UploadState.READY,
                        **home.lookups(self.model, "home"),
                    )
                    .first()
                )
                if existing is not None:
                    if ownerless and existing.owner_id is not None:
                        raise exceptions.UploadConflict("The existing bytes belong to a personal file.")
                    if target is not None:
                        self._attach_record(attachments, existing, target)
                    if existing.is_trashed:
                        existing.restore()
                    return existing
            placeholder = secrets.token_hex(32)
            mime = _mime_row(self.model, mime_type)
            row = self.model(
                drive=drive,
                owner_id=(owner_id or (actor_user_id(actor) if not drive.owns_items else None))
                if target is None and not ownerless else None,
                folder_id=folder.pk if folder is not None else None,
                filename=filename,
                mime_type_id=mime.pk if mime is not None else None,
                size_bytes=max(int(size_bytes or 0), 0),
                content_hash=placeholder,
                storage_path=drive.object_key(placeholder, filename),
                upload_state=UploadState.DRAFT,
                **home.lookups(self.model, "home"),
            )
            row.sudo(reason="storage.file.draft")
            try:
                row.full_clean()
            except ValidationError as error:
                raise exceptions.UploadError(f"invalid file request: {error}") from error
            try:
                row.save(ownerless=ownerless)
            except ValidationError as error:
                if target is not None and "home" in getattr(error, "message_dict", {}):
                    raise exceptions.UploadRecordDenied() from error
                raise
            if target is not None:
                self._attach_record(attachments, row, target)
        if actor is not None:
            row.with_actor(actor)
        return row

    @staticmethod
    def _attach_record(attachments: Any, file: Any, target: GenericTarget) -> None:
        """Insert the upload's record edge under the actor; a refused edge denies the upload."""

        try:
            attachments._attach(file, target)
        except PermissionDenied as error:
            raise exceptions.UploadRecordDenied() from error

    def ingest_bytes(
        self,
        content: bytes,
        *,
        filename: str,
        owner_id: Any = None,
        drive_id: str = "",
        drive_slug: str = "",
        folder_id: str = "",
    ) -> tuple[FileT, bool]:
        """Ingest bytes already in hand into a drive and return ``(file, created)``, as ``get_or_create`` does.

        The server-side sibling of the proxy upload: the bytes are trusted (a
        sync fetched them), so this writes them to a unique reserved key and
        finalizes in one call instead of minting an upload token. Existing READY
        bytes in this place return their row with ``created`` false. Other homes
        keep their own file rows and share only the verified blob. ``created`` names
        the call whose insert became the READY row,
        not exclusive use: an identical concurrent ingest resolves to the same
        row. ``owner_id`` sets ``owner`` independently of attribution; the whole
        verb runs elevated, so a sync needs no per-actor drive grant, and read
        access is scoped afterwards by that owner.
        """

        digest = hashlib.sha256(content).hexdigest()
        return self.ingest_stream(
            ContentFile(content),
            filename=filename,
            content_hash=digest,
            size_bytes=len(content),
            owner_id=owner_id,
            drive_id=drive_id,
            drive_slug=drive_slug,
            folder_id=folder_id,
        )

    def ingest_image(self, content: bytes) -> FileT:
        """Ingest an image the server renders inline (an avatar) and return its READY File.

        The bytes must pass :func:`require_image`. The stored filename takes the
        sniffed type's extension. Images land ownerless on the image drive
        (:meth:`DriveManager.image_drive`), so deduplication only ever returns
        another such image, never a user's file, and every signed-in user reads it
        through the drive's signed-in visibility. Raises :class:`exceptions.UploadTooLarge` or
        :class:`exceptions.UploadTypeRefused` before anything is stored, and
        :class:`exceptions.UploadTargetNotFound` while no image drive can exist.
        An image-drive convenience, it returns the bare File rather than
        :meth:`ingest_bytes`'s ``(file, created)``: a shared, ownerless image is
        never its caller's to discard, so whether this call created it decides nothing.
        """

        mime = require_image(content)
        drive = self.model.drive.field.related_model.objects.image_drive()
        if drive is None:
            raise exceptions.UploadTargetNotFound("The image drive needs a default drive to provision it.")
        image, _created = self.ingest_bytes(
            content,
            filename=f"image{attachment_extension(mime)}",
            drive_slug=drive.slug,
        )
        return image

    def ingest_stream(
        self,
        reader: IO[bytes],
        *,
        filename: str,
        content_hash: str,
        size_bytes: int,
        metadata: dict[str, Any] | None = None,
        owner_id: Any = None,
        drive_id: str = "",
        drive_slug: str = "",
        folder_id: str = "",
    ) -> tuple[FileT, bool]:
        """Ingest a pre-hashed stream without materializing it in memory; return ``(file, created)``.

        ``created`` is as in :meth:`ingest_bytes`. The caller hashes outside this
        write path. A READY hit in this home returns
        before the reader is consumed; otherwise the bytes stream through the
        selected Django storage backend and the normal finalize contract
        verifies the declared digest and size. Source filenames are display text,
        truncated to the File field's limit; content identity stays lossless.
        """

        digest = _normalized_hash(content_hash)
        filename_limit = self.model.filename.field.max_length
        assert filename_limit is not None
        filename = truncate_filename(filename, filename_limit)
        expected_size = max(int(size_bytes), 0)
        with system_context(reason="storage.file.ingest_stream"):
            row = self.draft(
                filename=filename,
                size_bytes=expected_size,
                drive_id=drive_id,
                drive_slug=drive_slug,
                folder_id=folder_id,
                content_hash=digest,
                owner_id=owner_id,
                ownerless=owner_id is None,
            )
            if row.upload_state == UploadState.READY:
                row._grant_dedup_reach(owner_id)
                row.merge_metadata(metadata)
                return row, False  # content-addressed dedup hit — the bytes already exist
            storage = row.storage
            saved_path = storage.save(row.storage_path, DjangoFile(reader, name=row.storage_path))
            if saved_path and saved_path != row.storage_path:
                row.storage_path = saved_path
                row.save(update_fields=["storage_path"])
            try:
                # The ingest verb is elevated: the bytes in hand are the authority, not the caller's write.
                result = row.sudo(reason="storage.ingest.finalize").finalize(
                    expected_hash=digest, expected_size=expected_size,
                )
            except exceptions.UploadConflict:
                if row.upload_envelope.get("failure_reason") == "duplicate":
                    row.sudo(reason="storage.ingest.duplicate").purge()
                # A concurrent ingest of identical bytes won the dedup race; the
                # winner is READY, so resolve to it instead of failing the sync.
                winner = self.filter(
                    drive_id=row.drive_id,
                    content_hash=digest,
                    upload_state=UploadState.READY,
                    home_content_type_id=row.home_content_type_id,
                    home_object_id=row.home_object_id,
                ).first()
                if winner is not None:
                    if owner_id is None and winner.owner_id is not None:
                        raise exceptions.UploadConflict("The existing bytes belong to a personal file.")
                    winner._grant_dedup_reach(owner_id)
                    result = winner
                else:
                    raise
            result.merge_metadata(metadata)
            return result, result.pk == row.pk

    def index_external(
        self,
        *,
        drive: Any,
        storage_path: str,
        filename: str,
        content_hash: str,
        size_bytes: int,
        mime_type: str = "",
        folder: Any | None = None,
        metadata: dict[str, Any] | None = None,
        mime_cache: dict[str, Any | None] | None = None,
        existing_pk: Any = None,
        owner_id: Any = None,
    ) -> FileT:
        """Upsert one externally-owned object by its backend key (``storage_path``).

        External bytes are already present, so this path creates READY rows
        directly. The backend key is the identity: a drive-relative path for a
        folder, or a stable source id; the row's folder and filename place it.
        A second external key with identical bytes is reported as
        :class:`~angee.storage.exceptions.ExternalDuplicate`.
        """

        path = str(storage_path).strip()
        if not path:
            raise exceptions.UploadError("storage_path is required")
        digest = _normalized_hash(content_hash)
        with system_context(reason=_EXTERNAL_FILE_CONTENT_WRITE), transaction.atomic():
            mime = self._cached_mime_row(mime_type, cache=mime_cache)
            home = generic_target(folder if folder is not None else drive)
            places = self.filter(home_content_type_id__in=(
                ContentType.objects.get_for_model(type(drive)).pk,
                ContentType.objects.get_for_model(self.model.folder.field.related_model).pk,
            ))
            row = None
            if existing_pk is not None:
                row = places.filter(drive=drive, pk=existing_pk).first()
            if row is None:
                row = places.filter(drive=drive, storage_path=path).first()

            if row is None:
                duplicate = places.filter(
                    drive=drive,
                    content_hash=digest,
                    upload_state=UploadState.READY,
                ).first()
                if duplicate is not None:
                    if not duplicate.is_trashed:
                        self._raise_external_duplicate(duplicate)
                    row = duplicate

            metadata_patch = dict(metadata or {})

            if row is None:
                row = self.model(
                    drive_id=drive.pk,
                    folder_id=folder.pk if folder is not None else None,
                    filename=filename,
                    content_hash=digest,
                    size_bytes=max(int(size_bytes), 0),
                    mime_type_id=mime.pk if mime is not None else None,
                    storage_path=path,
                    metadata=self.model.merged_metadata({}, metadata_patch),
                    upload_state=UploadState.READY,
                    owner_id=owner_id,
                    **home.lookups(self.model, "home"),
                )
                try:
                    row.full_clean()
                except ValidationError as error:
                    raise exceptions.UploadError(f"invalid external file: {error}") from error
                try:
                    with transaction.atomic():
                        row.save()
                except IntegrityError as error:
                    duplicate = places.filter(
                        drive=drive,
                        content_hash=digest,
                        upload_state=UploadState.READY,
                    ).first()
                    if duplicate is not None:
                        self._raise_external_duplicate(duplicate, cause=error)
                    raise
                row._emit_finalized()
                return row

            old_blob_id = row.blob_id
            if old_blob_id is not None and row.content_hash == digest and row.storage_path != path:
                row.blob.relocate_external(path)
            content_changed = row.content_hash != digest
            if content_changed:
                duplicate = (
                    places.filter(
                        drive=drive,
                        content_hash=digest,
                        upload_state=UploadState.READY,
                    )
                    .exclude(pk=row.pk)
                    .first()
                )
                if duplicate is not None:
                    self._raise_external_duplicate(duplicate)
            updates: list[str] = []
            values = {
                "folder": folder,
                **home.lookups(self.model, "home"),
                "filename": filename,
                "content_hash": digest,
                "size_bytes": max(int(size_bytes), 0),
                "mime_type": mime,
                "storage_path": path,
                "upload_state": UploadState.READY,
                **self.model.UNTRASHED_VALUES,
            }
            if metadata_patch:
                values["metadata"] = self.model.merged_metadata(row.metadata, metadata_patch)
            for field, value in values.items():
                if getattr(row, field) != value:
                    setattr(row, field, value)
                    updates.append(field.removesuffix("_id"))
            if updates:
                try:
                    row.full_clean()
                except ValidationError as error:
                    raise exceptions.UploadError(f"invalid external file: {error}") from error
                try:
                    with transaction.atomic():
                        row.save(update_fields=[*updates, "updated_at"])
                except IntegrityError as error:
                    duplicate = (
                        places.filter(
                            drive=drive,
                            content_hash=digest,
                            upload_state=UploadState.READY,
                        )
                        .exclude(pk=row.pk)
                        .first()
                    )
                    if duplicate is not None:
                        self._raise_external_duplicate(duplicate, cause=error)
                    raise
            if old_blob_id is not None and old_blob_id != row.blob_id:
                for occurrence in self.filter(blob_id=old_blob_id).exclude(pk=row.pk).order_by("pk"):
                    occurrence.content_hash = row.content_hash
                    occurrence.size_bytes = row.size_bytes
                    occurrence.storage_path = row.storage_path
                    occurrence.mime_type_id = row.mime_type_id
                    occurrence.save(update_fields=(
                        "content_hash", "size_bytes", "storage_path", "mime_type", "updated_at",
                    ))
                    occurrence._emit_finalized()
                self.model.blob.field.related_model.objects.filter(pk=old_blob_id).delete()
            if content_changed:
                row._emit_finalized()
            return row

    def _cached_mime_row(self, mime_type: str, *, cache: dict[str, Any | None] | None) -> Any | None:
        """Resolve one MIME taxonomy row, caching distinct values for a sync run."""

        key = str(mime_type or "").strip().lower() or FALLBACK_MIME
        if cache is not None and key in cache:
            return cache[key]
        row = _mime_row(self.model, key)
        if row is None and key != FALLBACK_MIME:
            if cache is not None and FALLBACK_MIME in cache:
                row = cache[FALLBACK_MIME]
            else:
                row = _mime_row(self.model, FALLBACK_MIME)
                if cache is not None:
                    cache[FALLBACK_MIME] = row
        if cache is not None:
            cache[key] = row
        return row

    def _raise_external_duplicate(
        self,
        duplicate: Any,
        *,
        cause: Exception | None = None,
    ) -> NoReturn:
        """Raise the canonical collision for a live row at another path."""

        raise exceptions.ExternalDuplicate(f"identical external bytes already exist: {duplicate.sqid}") from cause

    def for_upload_token(self, token: str) -> FileT:
        """Return the DRAFT row a signed proxy upload token addresses.

        Validates the signature, expiry, draft state, and unspent nonce — but
        does not consume it; :meth:`File.receive_bytes` does that atomically
        after its own actor check. The token's nonce is pinned on the returned
        instance so the consume step binds to *this* token, not merely to the
        row's current envelope.
        """

        try:
            payload = signing.loads(token, salt=UPLOAD_TOKEN_SALT, max_age=UPLOAD_TOKEN_MAX_AGE)
        except signing.SignatureExpired as error:
            raise exceptions.UploadDenied("upload token expired") from error
        except signing.BadSignature as error:
            raise exceptions.UploadDenied("invalid upload token") from error
        file_id = str(payload.get("file") or "")
        nonce = str(payload.get("nonce") or "")
        if not file_id or not nonce:
            raise exceptions.UploadDenied("invalid upload token")
        row = self.system_context(reason="storage.upload.proxy").select_related("drive").filter(sqid=file_id).first()
        if row is None:
            raise exceptions.UploadTargetNotFound("file not found")
        if row.upload_state != UploadState.DRAFT:
            raise exceptions.UploadConflict("file is not awaiting bytes")
        envelope = dict(row.upload_envelope or {})
        if envelope.get("nonce") != nonce or envelope.get("used"):
            raise exceptions.UploadDenied("upload token already used")
        row._upload_nonce = nonce
        return row

    def for_download_token(self, token: str) -> FileT:
        """Return the READY file a signed proxy download token addresses.

        The mirror of :meth:`for_upload_token`: re-check ``read`` for the token's
        actor after the elevated lookup. The request needs no credentials: any
        bearer may use the token until it expires or its actor loses access.
        Tokens without an actor claim are rejected. Trashed and unfinished
        rows have no servable bytes.
        """

        try:
            payload = signing.loads(token, salt=DOWNLOAD_TOKEN_SALT, max_age=DOWNLOAD_TOKEN_MAX_AGE)
        except signing.SignatureExpired as error:
            raise exceptions.UploadDenied("download token expired") from error
        except signing.BadSignature as error:
            raise exceptions.UploadDenied("invalid download token") from error
        file_id = str(payload.get("file") or "")
        actor_claim = str(payload.get("actor") or "")
        if not file_id:
            raise exceptions.UploadDenied("invalid download token")
        try:
            actor = canonical_subject_ref(actor_claim)
        except ValueError as error:
            raise exceptions.UploadDenied("invalid download token") from error
        row = (
            self.system_context(reason="storage.download.proxy")
            .select_related("mime_type")
            .filter(sqid=file_id, upload_state=UploadState.READY, is_trashed=False)
            .first()
        )
        if row is None:
            raise exceptions.UploadTargetNotFound("file not found")
        row.with_actor(actor)
        if not row.has_access("read"):
            raise exceptions.UploadDenied("read access to the file is required")
        return row

    def _drive_for(self, *, drive_id: str, drive_slug: str, folder_id: str = "") -> Any:
        """Return the actor-readable, unarchived drive a draft targets.

        A named folder belongs to exactly one drive, so a draft that names only
        its folder targets that folder's drive.
        """

        drive_model = self.model.drive.field.related_model
        if drive_id:
            drive = drive_model._default_manager.all().from_public_id(str(drive_id))
        elif folder_id and not drive_slug:
            folder_model = self.model.folder.field.related_model
            folder = folder_model._default_manager.all().from_public_id(str(folder_id))
            drive = None if folder is None or folder.is_virtual else folder.drive
        else:
            slug = drive_slug or str(settings.ANGEE_STORAGE_DEFAULT_DRIVE)
            drive = drive_model._default_manager.filter(slug=slug).first()
        if drive is None:
            raise exceptions.UploadTargetNotFound("drive not found")
        if drive.is_archived:
            raise exceptions.UploadConflict("drive is archived")
        return drive

    def _folder_for(self, folder_id: str, *, drive: Any) -> Any | None:
        """Return the actor-readable real folder for a draft, if one is named."""

        if not folder_id:
            return None
        folder_model = self.model.folder.field.related_model
        folder = folder_model._default_manager.all().from_public_id(str(folder_id))
        try:
            self.model.validate_placement(folder, drive.pk)
        except ValidationError as error:
            if error.code == "folder_not_found":
                raise exceptions.UploadTargetNotFound("folder not found") from error
            raise exceptions.UploadConflict("folder does not belong to the drive") from error
        return folder


class Blob(AngeeModel, concrete=True):
    """Verified bytes shared by file occurrences within one storage volume.

    A draft's mutable upload receipt stays on File. Once verified, every
    occurrence references this immutable physical object.
    """

    binding_fields = ("drive_id", "content_hash", "size_bytes")
    immutable_fields = ("storage_path",)
    immutable_write_reasons = {"storage_path": (_EXTERNAL_FILE_CONTENT_WRITE,)}
    drive = models.ForeignKey("storage.Drive", on_delete=models.PROTECT, related_name="blobs")
    content_hash = models.CharField(max_length=64, default="", db_default="", db_index=True, editable=False)
    size_bytes = models.PositiveBigIntegerField(default=0, db_default=0, editable=False)
    storage_path = models.CharField(max_length=2048, default="", db_default="", editable=False)

    class Meta:
        abstract = True
        constraints = (
            models.UniqueConstraint(fields=("drive", "content_hash"), name="uniq_storage_blob_drive_hash"),
        )

    def relocate_external(self, storage_path: str) -> None:
        """Follow an externally owned source key while preserving every occurrence."""

        if current_sudo_reason() != _EXTERNAL_FILE_CONTENT_WRITE:
            raise PermissionDenied("External blob relocation requires the external indexing writer.")
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            if locked.storage_path == storage_path:
                return
            locked.storage_path = storage_path
            locked.save(update_fields=("storage_path",))
            for file in locked.files.order_by("pk"):
                file.storage_path = storage_path
                file.save(update_fields=("storage_path", "updated_at"))
        self.storage_path = storage_path


class File(TaggedModel, RecordRefMixin, TrashMixin, OwnerMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """One occurrence of stored bytes, bound to one canonical home.

    Place files keep personal ownership. Record and message-root occurrences
    are ownerless and take their audience from their home. ``created_by`` is
    attribution only.
    ``delete()`` moves the file to the trash; :meth:`purge` is the real delete.
    """

    _upload_nonce: str | None = None
    binding_fields = ("drive_id", "folder_id", "owner_id", "home_content_type_id", "home_object_id")
    binding_move_reasons = (
        "storage.file.move", "ownership.transfer", "ownership.release", _EXTERNAL_FILE_CONTENT_WRITE,
    )

    rebac_grantable = {name: "share" for name in ("viewer", "commenter", "editor", "manager")}
    owner_container = "drive"

    home_content_type = models.ForeignKey(
        ContentType, blank=True,
        on_delete=models.PROTECT, related_name="+", editable=False,
    )
    home_object_id = models.PositiveBigIntegerField(blank=True, editable=False)
    home = GenericForeignKey("home_content_type", "home_object_id")
    """Canonical folder, drive, record or message root; changed only by an authorized move."""

    blob = models.ForeignKey(
        "storage.Blob", null=True, blank=True, default=None, db_default=None,
        on_delete=models.PROTECT, related_name="files", editable=False,
    )

    sqid_prefix = "fil_"
    drive = models.ForeignKey(
        "storage.Drive",
        on_delete=models.PROTECT,
        related_name="files",
        editable=False,
    )
    folder = models.ForeignKey(
        "storage.Folder",
        on_delete=retained_set_null,
        null=True,
        blank=True,
        limit_choices_to={"is_virtual": False},
        related_name="files",
    )
    filename = models.CharField(max_length=512)
    title = models.CharField(max_length=512, blank=True)
    content_hash = models.CharField(max_length=64, db_index=True, editable=False)
    size_bytes = models.PositiveBigIntegerField(default=0, editable=False)
    mime_type = models.ForeignKey(
        "storage.MimeType",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        editable=False,
    )
    storage_path = models.CharField(max_length=2048, editable=False)
    metadata = models.JSONField(default=dict, blank=True)
    # Server-owned upload bookkeeping (proxy token nonce, failure reason).
    # Kept apart from client-writable ``metadata`` so a file writer can never
    # reset a consumed token, and never exposed on the GraphQL type.
    upload_envelope = models.JSONField(default=dict, blank=True, editable=False)
    upload_state = StateField(
        choices_enum=UploadState,
        default=UploadState.DRAFT,
        editable=False,
    )

    objects = FileManager()
    unscoped_objects = _FileUnscopedManager()

    class Meta:
        """Django model options for files."""

        abstract = True
        base_manager_name = "unscoped_objects"
        ordering = ("-updated_at", "filename", "sqid")
        rebac_resource_type = "storage/file"
        constraints = (
            models.UniqueConstraint(
                fields=("home_content_type", "home_object_id", "content_hash"),
                name="uniq_storage_file_home_content_hash",
            ),
        )
        indexes = (
            models.Index(fields=("home_content_type", "home_object_id")),
            models.Index(fields=("drive", "storage_path")),
        )

    def __str__(self) -> str:
        """Return the display title or original filename."""

        return self.title or self.filename

    def insert_owner_default(self) -> Any:
        """Record files retain attribution, but never acquire personal ownership."""

        self.initialize_home()
        if not self.has_place_home() or self.container_owns_items():
            return None
        actor, elevated = self.effective_actor()
        return None if elevated else actor_user_id(actor)

    def initialize_home(self) -> None:
        """Default a new unbound file to its folder, otherwise its drive."""

        if self.home_content_type_id is None and self.home_object_id is None:
            model = type(self).folder.field.related_model if self.folder_id else type(self).drive.field.related_model
            target = generic_target(model(pk=self.folder_id or self.drive_id))
            self.home_content_type_id = target.content_type.pk
            self.home_object_id = target.object_id

    def has_place_home(self) -> bool:
        """Only a folder or drive home admits a personal file owner."""

        return self.home_content_type_id in {
            ContentType.objects.get_for_model(type(self).drive.field.related_model).pk,
            ContentType.objects.get_for_model(type(self).folder.field.related_model).pk,
        }

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        if previous is None:
            self.initialize_home()
        super().validate_persistence(previous, fields=fields, reason=reason)
        if self.home_content_type_id is None or self.home_object_id is None:
            raise ValidationError({"home": "A file requires a canonical home."})
        home_model = self.home_content_type.model_class()
        if home_model is None:
            raise ValidationError({"home": "The file home is unavailable."})
        home = home_model(pk=self.home_object_id)
        self.validate_target(home)
        target = generic_target(home)
        with lock_binding_targets([home], using=self._state.db):
            pass
        if target.content_type.pk != self.home_content_type_id or target.object_id != self.home_object_id:
            raise ValidationError({"home": "Use the home's canonical identity."})
        if self.folder_id:
            with system_context(reason="storage.file.placement"):
                self.validate_placement(self.folder, self.drive_id)
        if self.has_place_home():
            place_field = type(self).folder if self.folder_id else type(self).drive
            place_model = place_field.field.related_model
            place = generic_target(place_model(pk=self.folder_id or self.drive_id))
            if (place.content_type.pk, place.object_id) != (self.home_content_type_id, self.home_object_id):
                raise ValidationError({"home": "The place home must match the file's folder or drive."})
        if not self.has_place_home() and self.owner_id is not None:
            raise ValidationError({"owner": "Record files must be ownerless."})
        if self.upload_state == UploadState.READY:
            if self.blob_id is None:
                raise ValidationError({"blob": "Verified files require their shared byte object."})
            with system_context(reason="storage.file.verify_blob"):
                blob = self.blob
            if (blob.drive_id, blob.content_hash, blob.size_bytes, blob.storage_path) != (
                self.drive_id, self.content_hash, self.size_bytes, self.storage_path,
            ):
                raise ValidationError({"blob": "The upload receipt must match its verified bytes."})

    def bind_blob(self, *, using: str | None = None) -> None:
        """Resolve the verified byte object and reuse its physical storage key."""

        with system_context(reason="storage.file.bind_blob"):
            self.blob, _created = type(self).blob.field.related_model.objects.using(
                using or self._state.db or router.db_for_write(type(self), instance=self),
            ).get_or_create(
                drive_id=self.drive_id, content_hash=self.content_hash,
                defaults={"size_bytes": self.size_bytes, "storage_path": self.storage_path},
            )
        if self.blob.size_bytes != self.size_bytes:
            raise ValidationError({"blob": "The verified size disagrees with the shared byte object."})
        self.storage_path = self.blob.storage_path

    def occurrence(self, home: models.Model) -> Self:
        """Copy readable bytes to a writable home without extending this row's audience."""

        self.validate_target(home)
        target = generic_target(home)
        actor, elevated = self.effective_actor()
        if not elevated:
            self.require_access("read", actor)
            home_model = target.content_type.model_class()
            home_model(pk=target.object_id).with_actor(actor).require_access("write")
        if (self.home_content_type_id, self.home_object_id) == (target.content_type.pk, target.object_id):
            return self
        if self.upload_state != UploadState.READY or self.blob_id is None:
            raise ValidationError("Only verified bytes can be attached to another home.")
        with transaction.atomic(), system_context(reason="storage.file.occurrence"):
            self.refresh_from_db(from_queryset=type(self).system_queryset(lock=("self",)))
            with lock_binding_targets([home], using=self._state.db) as locked:
                destination = locked[0]
                folder_model = type(self).folder.field.related_model
                drive_model = type(self).drive.field.related_model
                place = isinstance(destination, (folder_model, drive_model))
                if isinstance(destination, folder_model):
                    self.validate_placement(destination, self.drive_id)
                elif isinstance(destination, drive_model) and destination.pk != self.drive_id:
                    raise ValidationError({"home": "A shared blob stays on its storage drive."})
                row, _created = type(self).objects.get_or_create(
                    **target.lookups(type(self), "home"),
                    content_hash=self.content_hash,
                    defaults={
                        "drive_id": self.drive_id, "blob_id": self.blob_id,
                        "folder": destination if isinstance(destination, folder_model) else None,
                        "owner_id": self.owner_id if place else None,
                        "filename": self.filename, "title": self.title, "size_bytes": self.size_bytes,
                        "storage_path": self.storage_path, "mime_type_id": self.mime_type_id,
                        "metadata": self.metadata, "upload_state": UploadState.READY,
                    },
                )
        return row.with_actor(actor) if actor is not None and not elevated else row

    def move(self, folder: models.Model | None) -> Self:
        """Move a place occurrence after authorizing disclosure at both ends."""

        actor, elevated = self.effective_actor()
        if not elevated:
            self.require_access("manage", actor)
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            if not locked.has_place_home():
                raise ValidationError({"home": "Record files stay bound to their record."})
            destination = folder if folder is not None else locked.drive
            if folder is not None:
                self.validate_placement(folder, locked.drive_id)
            if not elevated:
                destination.with_actor(actor).require_access("write")
            target = generic_target(destination)
            with lock_binding_targets([destination], using=self._state.db):
                locked.folder = folder
                locked.home_content_type_id = target.content_type.pk
                locked.home_object_id = target.object_id
                locked.sudo(reason="storage.file.move").save(
                    update_fields=("folder", "home_content_type", "home_object_id", "updated_at"),
                )
        self.folder = locked.folder
        self.home_content_type_id = locked.home_content_type_id
        self.home_object_id = locked.home_object_id
        return self

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            self.initialize_home()
        submitted = kwargs.get("update_fields")
        fields = sorted({_READY_CONTENT_FIELDS[key] for key in (
            _READY_CONTENT_FIELDS if submitted is None else submitted
        ) if key in _READY_CONTENT_FIELDS})
        fields = [name for name in fields if name in self.__dict__]
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            if not self._state.adding and fields:
                current = type(self).system_queryset().using(using).lock_if_supported(no_key=True).filter(
                    pk=self.pk,
                ).values(*sorted(set(fields).union({"upload_state"}))).first()
                if current is not None and current["upload_state"] == UploadState.READY and any(
                    current[name] != getattr(self, name) for name in fields
                ):
                    if current_sudo_reason() != _EXTERNAL_FILE_CONTENT_WRITE:
                        raise ValidationError("Ready file content identity is immutable.")
                    file_content_replacing.send(sender=type(self), instance=self, using=using)
            if self.upload_state == UploadState.READY and (self.blob_id is None or fields):
                self.bind_blob(using=using)
                if submitted is not None:
                    kwargs["update_fields"] = (*submitted, "blob", "storage_path")
            super().save(*args, **kwargs)

    def clean(self) -> None:
        """Reject placement in a smart folder or a folder outside this drive."""

        super().clean()
        if self.folder_id:
            folder_model = type(self).folder.field.related_model
            folder = folder_model._base_manager.filter(pk=self.folder_id).only("drive_id", "is_virtual").first()
            try:
                self.validate_placement(folder, self.drive_id)
            except ValidationError as error:
                raise ValidationError({"folder": error}) from error

    @staticmethod
    def validate_placement(folder: Any, drive_id: Any) -> None:
        """Require ``folder`` to be a real folder of the drive ``drive_id`` names.

        The one placement rule for a file row and for a draft naming its folder.
        Raises ``ValidationError`` coded ``folder_not_found`` for an absent or
        smart folder and ``wrong_drive`` for a folder of another drive.
        """

        message = "Folder must be a real folder in this file's drive."
        if folder is None or folder.is_virtual:
            raise ValidationError(message, code="folder_not_found")
        if folder.drive_id != drive_id:
            raise ValidationError(message, code="wrong_drive")

    def merge_metadata(self, metadata: Mapping[str, Any] | None) -> None:
        """Merge caller-owned ``metadata`` into the stored row without dropping other owners' keys.

        The merge reads the committed metadata under the row lock, so concurrent
        owners each keep their keys (:meth:`merged_metadata`). Unless the row's
        own authority is elevated (:meth:`effective_actor`), its actor needs
        ``write``, as the row's save would. This instance takes the stored result.
        """

        if not metadata:
            return
        actor, elevated = self.effective_actor()
        if not elevated:
            self.require_access("write", actor)
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            merged = type(self).merged_metadata(locked.metadata, metadata)
            if merged != locked.metadata:
                locked.metadata = merged
                locked.save(update_fields=["metadata", "updated_at"])
        self.metadata = locked.metadata
        self.updated_at = locked.updated_at

    @staticmethod
    def merged_metadata(current: Any, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Return ``current`` recursively merged with ``updates``.

        A nested :class:`~collections.abc.Mapping` under any key is merged
        recursively, so a caller updating one owner's sub-dict keeps every other
        owner's facts; a non-mapping value (or a value replacing a non-mapping)
        overwrites outright. The metadata schema is opaque to storage — an owner
        namespaces its own keys and this merge names none of them.
        """

        merged = dict(current) if isinstance(current, Mapping) else {}
        for key, value in updates.items():
            existing = merged.get(key)
            if isinstance(existing, Mapping) and isinstance(value, Mapping):
                merged[key] = File.merged_metadata(existing, value)
            else:
                merged[key] = value
        return merged

    def _grant_dedup_reach(self, owner_id: Any) -> None:
        """Give an ingest owner read reach to the existing row its bytes deduplicated onto.

        Ingest deduplicates within one place. A record or message occurrence
        never gains a second home through this grant.
        """

        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            if not locked.has_place_home():
                raise exceptions.UploadConflict("identical bytes already exist")
            if owner_id is None or str(locked.owner_id or "") == str(owner_id):
                return
            user = get_user_model().objects.get(pk=owner_id)
            # The dedup decision is the authority; the ambient actor need not hold `share` on another owner's row.
            locked.system_grant_record_access("viewer", user)

    @property
    def storage(self) -> StorageBackend:
        """Return the resolved backend for this row's drive.

        Resolve an uncached drive and its backend in one query under the native
        system context. Cached relations need no elevation; the backend instance
        comes from the per-``(row, config)`` cache.
        """

        drive_field = type(self).drive.field
        if drive_field.is_cached(self):
            return self.drive.storage
        with system_context(reason="storage.file.storage"):
            drive_field.set_cached_value(
                self,
                drive_field.related_model._base_manager.select_related("backend").get(pk=self.drive_id),
            )
            return self.drive.backend.storage

    def local_path(self) -> Path | None:
        """Return this file's real on-disk path when its backend exposes one.

        A reference mount of a local folder stores rows at backend keys that
        are real filesystem paths (a ``FileSystemStorage`` rooted at the mount
        folder), which lets a mount extractor open the bytes in place; backends
        whose keys name no local file (object stores, remote sources) return
        ``None``. This owns the backend probe so no caller
        reaches into the storage shape from outside.
        """

        try:
            return Path(self.storage.path(self.storage_path))
        except NotImplementedError, ValueError:
            return None

    @property
    def url(self) -> str:
        """Return the backend download URL — presigned when the backend supports it.

        The GraphQL ``url`` field serves the token proxy URL instead (see
        :meth:`download_url`); this is the raw backend address its fallback uses.
        """

        storage = self.storage
        presigned = storage.presigned_get(self.storage_path, expires_in=DOWNLOAD_URL_TTL_SECONDS)
        return presigned or storage.url(self.storage_path)

    def issue_download_token(self, actor: ActorLike | None = None) -> str:
        """Sign a reusable download token for the given or ambient actor.

        An actor is required even in system context; missing actor state raises
        ``NoActorResolvedError``. The claim uses the actor's public identity.
        The token remains a bearer capability; download lookup re-checks that
        actor's ``read`` permission on every request. Expiry rides on the
        signature (``DOWNLOAD_TOKEN_MAX_AGE``). Five-minute window alignment
        keeps repeated reads identical, with 600–900 seconds of validity from
        issue; ``for_download_token`` still owns expiry and read authorization.
        """

        subject = current_actor() if actor is None else to_subject_ref(actor)
        if subject is None:
            raise NoActorResolvedError("an actor is required to issue a download token")
        return DownloadTokenSigner(salt=DOWNLOAD_TOKEN_SALT).sign_object(
            {"file": str(self.sqid), "actor": str(public_subject_ref(subject))},
        )

    def download_url(self, request: Any | None = None) -> str:
        """Return the token-authenticated proxy download URL for this file.

        The filename rides in the path (so the browser saves under it and the URL
        reads cleanly); the signed ``token`` identifies the row and the ambient
        actor whose read permission is re-checked. The content digest versions
        the browser cache independently of credential rotation. Built absolute against
        ``request`` when one is given, otherwise root-relative.
        """

        query = urlencode({"token": self.issue_download_token(), "version": self.content_hash})
        path = f"{reverse('storage_download', args=[self.filename])}?{query}"
        return request.build_absolute_uri(path) if request is not None else path

    def open_stream(self) -> DjangoFile[bytes]:
        """Open this file's stored bytes for reading (the download view streams it)."""

        return self.storage.open(self.storage_path, "rb")

    def read_verified(self, *, max_bytes: int, expected_digest: str = "") -> bytes:
        """Read bounded bytes and verify their stored size and SHA-256 identity.

        Callers own actor-scoped access before reading. ``expected_digest`` also
        checks a retained reference against this row's current content identity.
        Backend IO errors propagate; invalid state or bytes raise ValidationError.
        """

        if max_bytes < 0:
            raise ValueError("A file read requires a nonnegative byte limit.")
        if self.upload_state != UploadState.READY:
            raise ValidationError("The file is not ready.")
        if expected_digest and self.content_hash != expected_digest:
            raise ValidationError("The file content identity changed.")
        if self.size_bytes > max_bytes:
            raise ValidationError("The file exceeds the byte limit.")
        try:
            with self.open_stream() as stream:
                digest, size, content = sha256_stream(
                    CappedReader(stream, max_bytes=max_bytes),
                    capture_head=max_bytes,
                )
        except BodyTooLarge as error:
            raise ValidationError("The file exceeds the byte limit.") from error
        if size != self.size_bytes or digest != self.content_hash:
            raise ValidationError("The stored bytes do not match the file identity.")
        return content

    def read_image(self, *, expected_digest: str = "") -> bytes:
        """Read this file's verified bytes to render elsewhere, as an image :func:`require_image` admits.

        A file stored before the image rule existed may be a type it refuses or
        larger than its cap; that raises :class:`exceptions.UploadTypeRefused` or
        :class:`exceptions.UploadTooLarge` instead of passing the bytes on.
        ``expected_digest`` is as in :meth:`read_verified`.
        """

        require_image_size(self.size_bytes)
        # The read is bounded by the row's own verified size, which the cap already admitted.
        content = self.read_verified(max_bytes=self.size_bytes, expected_digest=expected_digest)
        require_image_type(content)
        return content

    def issue_upload_token(self) -> str:
        """Return a one-shot signed token authorizing a proxy byte push.

        The nonce persists in :attr:`upload_envelope` so the token can be
        consumed exactly once; expiry rides on the signature
        (``UPLOAD_TOKEN_MAX_AGE``).
        """

        nonce = secrets.token_urlsafe(24)
        envelope = dict(self.upload_envelope or {})
        envelope.update(nonce=nonce, used=False)
        type(self)._base_manager.filter(pk=self.pk).update(upload_envelope=envelope)
        self.upload_envelope = envelope
        return signing.dumps({"file": str(self.sqid), "nonce": nonce}, salt=UPLOAD_TOKEN_SALT)

    def receive_bytes(self, body: Reader[bytes]) -> None:
        """Stream a proxied request body into this row's backend key.

        One byte source for the upload flow: the actor must hold file ``write``.
        The one-shot token is
        consumed atomically before the write, the body is capped at
        ``ANGEE_STORAGE_PROXY_UPLOAD_MAX_BYTES``, and an overflow or backend
        error marks the row FAILED and removes the partial object.
        """

        self._authorize_push()
        self._consume_upload_token()
        max_bytes = int(settings.ANGEE_STORAGE_PROXY_UPLOAD_MAX_BYTES)
        storage = self.storage
        wrapper = DjangoFile(CappedReader(body, max_bytes=max_bytes), name=self.storage_path)
        try:
            saved_path = storage.save(self.storage_path, wrapper)
        except BodyTooLarge as error:
            storage.discard(self.storage_path, context="proxy.too_large")
            self._fail(reason="too_large")
            raise exceptions.UploadTooLarge(f"proxy upload exceeds {max_bytes} bytes") from error
        except Exception:
            self._fail(reason="proxy_error")
            raise
        if saved_path and saved_path != self.storage_path:
            # The backend rewrote the key (e.g. a name collision); trust it.
            self.storage_path = saved_path
            with system_context(reason="storage.upload.proxy_path"):
                self.save(update_fields=["storage_path"])

    def finalize(self, *, expected_hash: str = "", expected_size: int | None = None) -> Self:
        """Verify the bytes at this row's key and publish it READY.

        Computes the SHA-256, size, and MIME from the actual stored bytes,
        deduplicates within the home, shares a blob per drive, and flips to READY. ``expected_hash`` /
        ``expected_size`` are asserted against the computed values when a
        source supplies them (the upload path does); a mismatch fails the row
        and raises :class:`exceptions.UploadConflict`. Idempotent on an already
        READY row; a late READY duplicate conflicts and only restores a winner
        the actor can read.
        """

        if self.upload_state == UploadState.READY:
            return self
        if self.upload_state == UploadState.FAILED:
            raise exceptions.UploadConflict("upload already failed")
        if not self.has_access("write"):
            raise exceptions.UploadDenied("write access to the file is required")

        storage = self.storage
        try:
            stream = storage.open(self.storage_path, "rb")
        except OSError as error:
            raise exceptions.UploadTargetNotFound("the bytes are not visible yet") from error
        try:
            actual_hash, actual_size, head = sha256_stream(stream, capture_head=MIME_SNIFF_BYTES)
        finally:
            with contextlib.suppress(OSError):
                stream.close()

        if expected_hash and _normalized_hash(expected_hash) != actual_hash:
            storage.discard(self.storage_path, context="finalize.mismatch")
            self._fail(reason="hash_mismatch")
            raise exceptions.UploadConflict("the bytes do not match the declared hash")
        if expected_size is not None and int(expected_size) != actual_size:
            storage.discard(self.storage_path, context="finalize.mismatch")
            self._fail(reason="size_mismatch")
            raise exceptions.UploadConflict("the bytes do not match the declared size")

        duplicate = (
            type(self)
            ._base_manager.filter(
                home_content_type_id=self.home_content_type_id, home_object_id=self.home_object_id,
                content_hash=actual_hash, upload_state=UploadState.READY,
            )
            .exclude(pk=self.pk)
            .first()
        )
        if duplicate is not None:
            self._yield_to_duplicate(duplicate, storage=storage)

        self.content_hash = actual_hash
        self.size_bytes = actual_size
        self.mime_type = _mime_row(type(self), detect_mime(head, self.filename)) or _mime_row(type(self), FALLBACK_MIME)
        self.upload_state = cast(UploadState, UploadState.READY)
        updated_at = timezone.now()
        try:
            with transaction.atomic():
                uploaded_path = self.storage_path
                self.bind_blob()
                claimed = (
                    type(self)
                    ._base_manager.filter(pk=self.pk, upload_state=UploadState.DRAFT)
                    .update(
                        content_hash=self.content_hash,
                        size_bytes=self.size_bytes,
                        mime_type=self.mime_type,
                        upload_state=UploadState.READY,
                        blob_id=self.blob_id,
                        storage_path=self.storage_path,
                        updated_at=updated_at,
                    )
                )
                if claimed and uploaded_path != self.storage_path:
                    transaction.on_commit(lambda: storage.discard(uploaded_path, context="finalize.shared_blob"))
        except IntegrityError as error:
            # A concurrent finalize for the same bytes won the dedup constraint.
            winner = (
                type(self)
                ._base_manager.filter(
                    home_content_type_id=self.home_content_type_id, home_object_id=self.home_object_id,
                    content_hash=actual_hash,
                )
                .exclude(pk=self.pk)
                .first()
            )
            if winner is not None:
                self._yield_to_duplicate(winner, storage=storage)
            self._fail(reason="duplicate")
            raise exceptions.UploadConflict("identical bytes already exist") from error
        if not claimed:
            self.refresh_from_db()
            if self.upload_state == UploadState.READY:
                return self
            if self.upload_state == UploadState.FAILED:
                raise exceptions.UploadConflict("upload already failed")
            raise exceptions.UploadConflict("upload is no longer awaiting bytes")
        self.updated_at = updated_at
        self._emit_saved(
            update_fields=(
                "content_hash", "size_bytes", "mime_type", "upload_state", "blob", "storage_path", "updated_at",
            ),
        )
        self._emit_finalized()
        return self

    def _authorize_push(self) -> None:
        """Require an authenticated file writer, including record-derived writers."""

        actor = current_actor()
        user_id = actor_user_id(actor)
        if actor is None or user_id is None:
            raise exceptions.UploadDenied("an authenticated user is required")
        allowed = rebac_backend().check_access(subject=actor, action="write", resource=to_object_ref(self))
        if not allowed.allowed:
            raise exceptions.UploadDenied("write access to the file is required")

    def _consume_upload_token(self) -> None:
        """Spend the one-shot proxy token atomically, failing closed on reuse.

        The lock is real on PostgreSQL; SQLite ignores ``FOR UPDATE`` and
        relies on its single-writer serialization instead.
        """

        nonce = self._upload_nonce
        with system_context(reason="storage.upload.consume_token"), transaction.atomic():
            locked = type(self)._base_manager.select_for_update().filter(pk=self.pk).first()
            if locked is None:
                raise exceptions.UploadTargetNotFound("file not found")
            if locked.upload_state != UploadState.DRAFT:
                raise exceptions.UploadConflict("file is not awaiting bytes")
            envelope = dict(locked.upload_envelope or {})
            # Bind to the token resolved by for_upload_token: a re-issued token
            # rotates the nonce, so spending under the lock must match it.
            if envelope.get("used") or (nonce is not None and envelope.get("nonce") != nonce):
                raise exceptions.UploadDenied("upload token already used")
            envelope["used"] = True
            locked.upload_envelope = envelope
            locked.save(update_fields=["upload_envelope"])
        self.upload_envelope = locked.upload_envelope

    def _yield_to_duplicate(self, duplicate: File, *, storage: StorageBackend) -> None:
        """Fail this row without identifying or restoring an unreadable duplicate.

        Never discard a key the winner shares: an overwriting backend would
        otherwise lose the surviving row's bytes.
        """

        if duplicate.storage_path != self.storage_path:
            storage.discard(self.storage_path, context="finalize.duplicate")
        actor = self.actor() or current_actor()
        if duplicate.is_trashed and actor is not None and duplicate.with_actor(actor).has_access("read"):
            duplicate.sudo(reason="storage.finalize.restore_duplicate").restore()
        self._fail(reason="duplicate")
        raise exceptions.UploadConflict("identical bytes already exist")

    def delete(self, using: str | None = None, keep_parents: bool = False) -> tuple[int, dict[str, int]]:
        """Move into the Trash smart folder; backend bytes stay.

        :meth:`purge` (or the ``storage_prune`` command after the trash TTL)
        does the real delete. The soft path persists through ``save()``, so
        the library's ``delete`` gate would never fire — check it explicitly
        to keep the zed ``delete`` permission live.
        """

        del keep_parents
        if using is not None and using != self._state.db:
            raise ValueError("File deletion must use the file's database.")
        if self.is_trashed:
            return 0, {}
        if not self.has_access("delete"):
            raise PermissionDenied(f"Denied: cannot delete {self._meta.label} {self.public_id}")
        self.trash()
        return 1, {self._meta.label: 1}

    def purge(self) -> None:
        """Really delete the row and discard unreferenced backend bytes after commit.

        A shared key stays until its last file row is purged. Backend failures
        never block the row deletion. A failed backend delete is accepted as
        an orphaned object — rows are the source of
        truth and keys are content-addressed, so an orphan can only waste
        space, never serve stale content under a live row.
        """

        storage = self.storage
        key = self.storage_path
        drive_id = self.drive_id
        model = type(self)
        with transaction.atomic():
            blob_model = type(self).blob.field.related_model
            if self.blob_id is not None:
                blob = blob_model.system_queryset(lock=("self",)).get(pk=self.blob_id)
            super().delete()
            if self.blob_id is not None and not model.system_queryset().filter(blob_id=self.blob_id).exists():
                blob.delete()

        def discard_unreferenced() -> None:
            if not model.system_queryset().filter(drive_id=drive_id, storage_path=key).exists():
                storage.discard(key, context="purge")

        transaction.on_commit(discard_unreferenced)

    def purge_if_unretained(self) -> bool:
        """Purge this row only while nothing retains it, and return whether it did.

        The cleanup for an acquisition its flow created: ``created`` from
        :meth:`FileManager.ingest_bytes` names an insert, not exclusive use, so
        the decision is made here under the row lock. A committed edit or owner
        change since this instance was read, a direct share, or any reverse
        foreign key keeps the row, regardless of its on-delete policy. Unless
        the row's own authority is elevated (:meth:`effective_actor`), its actor needs ``delete``; once
        admitted, the retention recheck and the purge run in a system scope.
        """

        actor, elevated = self.effective_actor()
        if not elevated:
            self.require_access("delete", actor)
        try:
            with transaction.atomic(), system_context(reason="storage.file.purge_if_unretained"):
                locked = type(self).system_queryset(lock=("self",)).filter(pk=self.pk).first()
                if (
                    locked is None
                    or (locked.updated_at, locked.owner_id) != (self.updated_at, self.owner_id)
                    or any(
                        relation.related_model._base_manager.filter(**{relation.field.name: locked}).exists()
                        for relation in locked._meta.get_fields(include_hidden=True)
                        if isinstance(relation, models.ManyToOneRel)
                    )
                    or locked.system_direct_record_access()
                ):
                    return False
                locked.purge()
        except ProtectedError:
            return False
        return True

    def _fail(self, *, reason: str) -> None:
        """Transition this row to FAILED, recording why for audit surfaces."""

        envelope = dict(self.upload_envelope or {})
        envelope["failure_reason"] = reason
        self.upload_envelope = envelope
        self.upload_state = cast(UploadState, UploadState.FAILED)
        with system_context(reason=f"storage.upload.failed.{reason}"):
            self.save(update_fields=["upload_envelope", "upload_state", "updated_at"])

    def _emit_finalized(self) -> None:
        """Fire ``file_finalized`` for downstream addons once the row commits."""

        actor = current_actor()
        transaction.on_commit(
            lambda: file_finalized.send(sender=type(self), instance=self, actor=actor),
        )

    def _emit_saved(self, *, update_fields: tuple[str, ...]) -> None:
        """Emit Django's save signal for the conditional finalize update."""

        post_save.send(
            sender=type(self),
            instance=self,
            created=False,
            update_fields=frozenset(update_fields),
            raw=False,
            using=self._state.db,
        )



class FileAttachmentQuerySet[AttachmentT: FileAttachment](AngeeHistoryQuerySet[AttachmentT]):
    """Actor-scoped file edges selected through their record."""

    def for_record(self, record: models.Model) -> Self:
        """Return the readable edges from a canonical record to its live files."""

        return self.filter(
            **generic_target(record).lookups(self.model, "target"),
            file__is_trashed=False,
        ).select_related("file")


_FileAttachmentManagerBase = AngeeHistoryManager.from_queryset(FileAttachmentQuerySet)


class FileAttachmentManager[AttachmentT: FileAttachment](_FileAttachmentManagerBase[AttachmentT]):
    """Owns the polymorphic file edge, stored at :func:`rebac.generic_target`.

    A record and each of its REBAC-typed MTI ancestors share one attachment set.
    The file occurrence owns the canonical home and checks its write permission.
    The edge follows that occurrence and cannot point at a different home.
    """

    def attach(self, file: Any, record: models.Model, *, label: str = "") -> AttachmentT:
        """Attach a readable file to a writable record, idempotently per edge.

        The actor needs file read and record write. A different record receives
        another ownerless occurrence of the same Blob, never another audience
        on the existing file row.
        """

        target = generic_target(record)
        actor, elevated = self.effective_actor(strict=True)
        file = file.sudo(reason="storage.file.attach") if elevated else file.with_actor(actor)
        with transaction.atomic():
            self._lock_target(target)
            occurrence = file.occurrence(record)
            return self._attach(occurrence, target, label=label)

    def _lock_target(self, target: GenericTarget) -> None:
        """Lock the canonical target before a file insert or attachment write."""

        target_model = target.content_type.model_class()
        if target_model is None:
            raise ValueError("File attachment target model is unavailable.")
        row_lock_queryset(target_model).get(pk=target.object_id)

    def _attach(self, file: Any, target: GenericTarget, *, label: str = "") -> AttachmentT:
        """Get or insert one edge under the ambient actor, after its verb locked the target.

        ``attach`` also requires file read; ``draft`` encloses the new file and
        its edge in one transaction.
        """

        lookups = {"file_id": file.pk, **target.lookups(self.model, "target")}
        attachment, _created = self.get_or_create(**lookups, defaults={"label": label})
        return attachment


class FileAttachment(AuditMixin, RecordRefMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """Polymorphic edge attaching one :class:`File` to any model row.

    Consumers attach explicitly through :meth:`FileAttachmentManager.attach` or
    declare a ``GenericRelation("storage.FileAttachment")`` on the target for an
    ergonomic reverse accessor. Declare that reverse relation on the topmost
    REBAC-typed MTI ancestor that :func:`rebac.generic_target` keys the edge on,
    so the delete collector filters at the write content type (the placement
    invariant in :mod:`angee.base.refs`). Edge access follows its file, whose
    canonical home must match this edge's target.
    """

    merge_policy = MergePolicy.MOVE
    binding_fields = ("file_id", "content_type_id", "object_id")
    binding_move_reasons = ("merge",)
    merge_identity = (("file", "content_type", "object_id"),)

    sqid_prefix = "fat_"
    file = models.ForeignKey(
        "storage.File",
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("content_type", "object_id")
    label = models.CharField(max_length=200, blank=True)

    objects = FileAttachmentManager()

    class Meta:
        """Django model options for file attachments."""

        abstract = True
        ordering = ("-created_at", "sqid")
        rebac_resource_type = "storage/file_attachment"
        constraints = (
            models.UniqueConstraint(
                fields=("file", "content_type", "object_id"),
                name="uq_storage_file_attachment_edge",
            ),
        )
        indexes = (models.Index(fields=("content_type", "object_id")),)

    def __str__(self) -> str:
        """Return the attachment label or a file-qualified fallback."""

        return self.label or f"attachment:{self.file_id}"

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        super().validate_persistence(previous, fields=fields, reason=reason)
        with system_context(reason="storage.attachment.home"):
            file = self.file
        if (file.home_content_type_id, file.home_object_id) != (self.content_type_id, self.object_id):
            raise ValidationError({"file": "Attach an occurrence whose home is this record."})




def _mime_row(file_model: type[Any], mime_type: str) -> Any | None:
    """Return the taxonomy row for one MIME string, if catalogued.

    Shared by ``FileManager.draft`` (the begin-time hint) and ``File.finalize``
    (the detected value), so it lives beside the model both reach through.
    """

    if not mime_type:
        return None
    mime_model = file_model.mime_type.field.related_model
    return mime_model._default_manager.filter(mime_type=mime_type.strip().lower()).first()


def _frozen(value: Any) -> Any:
    """Return ``value`` recursively converted to a hashable cache key."""

    if isinstance(value, dict):
        return tuple(sorted((key, _frozen(item)) for key, item in value.items()))
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    return value


def _normalized_hash(value: str) -> str:
    """Return the lowercase SHA-256 hex digest, rejecting malformed input."""

    digest = str(value or "").strip().lower()
    if not _SHA256_HEX.fullmatch(digest):
        raise exceptions.UploadError("content_hash must be a SHA-256 hex digest")
    return digest


def _clamp_utf8(value: str, max_bytes: int) -> str:
    """Return ``value`` trimmed to at most ``max_bytes`` UTF-8 bytes."""

    used = 0
    chars: list[str] = []
    for char in value:
        size = len(char.encode("utf-8"))
        if used + size > max_bytes:
            break
        chars.append(char)
        used += size
    return "".join(chars)


def _object_key_leaf(filename: str) -> str:
    """Return a backend path leaf that stays within common filesystem limits."""

    try:
        safe_name = get_valid_filename(posixpath.basename(str(filename)))
    except SuspiciousFileOperation:
        safe_name = ""
    safe_name = safe_name or "upload.bin"
    if len(safe_name.encode("utf-8")) <= _OBJECT_KEY_LEAF_MAX_BYTES:
        return safe_name
    stem, dot, suffix = safe_name.rpartition(".")
    extension = f"{dot}{suffix}" if dot and stem else ""
    extension_bytes = len(extension.encode("utf-8"))
    if extension and extension_bytes < _OBJECT_KEY_LEAF_MAX_BYTES:
        return f"{_clamp_utf8(stem, _OBJECT_KEY_LEAF_MAX_BYTES - extension_bytes)}{extension}"
    return _clamp_utf8(safe_name, _OBJECT_KEY_LEAF_MAX_BYTES)
