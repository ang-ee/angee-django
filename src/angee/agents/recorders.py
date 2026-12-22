"""Recorder backends: read another tool's conversations from files already in storage.

One storage drive feeds a recorder, however its files arrived: an upload, a
storage Mount or a move. Integrate's stream driver owns change detection, retries
and quarantine, with one record link per file, or per transcript inside a zip.
"""

from __future__ import annotations

import logging
import stat
import zipfile
import zlib
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from hashlib import sha256
from time import monotonic
from typing import Any, BinaryIO, ClassVar, cast

from django.apps import apps
from django.db.models import Q

from angee.agents.recordings import RecordedSession
from angee.base.models.identity import instances_from_public_ids
from angee.integrate.impl import BridgeImpl
from angee.integrate.states import StreamDefinition, StreamKind
from angee.integrate.streams import ApplyResult, RecordChange, SemanticError, StreamPage
from angee.integrate.sync import sync_deadline_reached
from angee.storage.archives import ArchiveError, probe_archive

logger = logging.getLogger(__name__)

PAGE_RECORDS = 20
PAGE_BYTES = 32 * 1024 * 1024
"""Source bytes after which a page stops taking files, bounding what is parsed in memory at once."""
LINE_MAX_BYTES = 32 * 1024 * 1024
MEMBER_MAX_BYTES = 2 * 1024 * 1024 * 1024
"""The largest transcript read from a zip."""

type Opener = Callable[[], AbstractContextManager[BinaryIO]]


def iter_lines(stream: BinaryIO, *, limit: int = LINE_MAX_BYTES) -> Iterator[bytes]:
    """Yield a stream's lines without holding one longer than ``limit``, which is skipped."""

    while line := stream.readline(limit):
        if line.endswith(b"\n") or len(line) < limit:
            yield line
            continue
        while (rest := stream.readline(limit)) and not rest.endswith(b"\n"):
            pass


class RecorderBackend(BridgeImpl):
    """One tool's transcript format.

    A subclass names the files it reads (:meth:`admits`, an allowlist: nothing
    else in the drive is opened) and parses one of them (:meth:`parse`). The base
    itself is the built-in entry that reads nothing, so the registry is never empty.
    """

    registry_setting = "ANGEE_SESSION_RECORDER_BACKEND_CLASSES"
    key = "none"
    category = "sessions"
    label = "Session recorder"
    icon = "archive"
    supports_identity_reads = True
    sync_parallelism = 1
    suffixes: ClassVar[tuple[str, ...]] = ()
    """File name endings that can be a transcript; the drive is filtered by them before :meth:`admits`."""
    mapping_version: ClassVar[int] = 1
    """Raise it with a parser change: the next import reads every file again and rebuilds what it holds."""

    def __init__(self, integration: Any) -> None:
        super().__init__(integration)
        self._parsed: dict[str, tuple[RecordedSession, ...]] = {}

    @classmethod
    def admits(cls, path: str) -> bool:
        """Whether the file at this drive- or archive-relative path is a transcript of this tool."""

        del path
        return False

    @classmethod
    def admits_archive(cls, path: str, roots: Collection[str]) -> bool:
        """Whether to look inside the zip at ``path`` in a drive with these top-level folders."""

        del path, roots
        return False

    def parse(self, path: str, open_stream: Opener) -> Iterable[RecordedSession]:
        """Read one admitted file. ``open_stream`` may be called more than once.

        Raise :class:`SemanticError` for a file that is no transcript.
        """

        raise NotImplementedError

    def streams(self, *, deadline: float | None = None) -> Iterable[StreamDefinition]:
        """Follow the drive's files as one replica of file contents."""

        del deadline
        return (StreamDefinition("files", kind=StreamKind.RECORD_REPLICA, mapping_version=self.mapping_version),)

    # Files

    def _files(self) -> Any:
        """The drive's finished candidate files the recorder's owner may read."""

        bridge = self.bridge
        names = Q()
        for suffix in (*self.suffixes, ".zip"):
            names |= Q(filename__iendswith=suffix)
        return (
            apps.get_model("storage", "File").objects.with_actor(bridge.sync_owner())
            .filter(names, drive_id=bridge.drive_id, is_trashed=False, upload_state="ready")
            .order_by("pk")
        )

    def _folders(self) -> dict[Any, tuple[Any, str]]:
        """The drive's folder names by key, to place each file in its source tree."""

        rows = apps.get_model("storage", "Folder").objects.system_context(reason="agents.recorder.folders")
        return {
            pk: (parent, name)
            for pk, parent, name in rows.filter(drive_id=self.bridge.drive_id).values_list("pk", "parent_id", "name")
        }

    @staticmethod
    def _path(file: Any, folders: dict[Any, tuple[Any, str]]) -> str:
        parts = [file.filename]
        folder = file.folder_id
        while folder in folders:
            folder, name = folders[folder]
            parts.append(name)
        return "/".join(reversed(parts))

    def _candidates(self, files: Any) -> Iterator[tuple[Any, str, bool]]:
        """Yield the admitted files with their path and whether each is an archive."""

        folders = self._folders()
        roots = {name for parent, name in folders.values() if parent is None}
        for file in files:
            path = self._path(file, folders)
            if path.lower().endswith(".zip"):
                if self.admits_archive(path, roots):
                    yield file, path, True
            elif self.admits(path):
                yield file, path, False

    def _members(self, entries: dict[str, zipfile.ZipInfo]) -> list[tuple[str, zipfile.ZipInfo]]:
        """An archive's transcripts in a stable order. Links and folders are never followed."""

        return [
            (name, info) for name, info in sorted(entries.items())
            if not info.is_dir() and not stat.S_ISLNK(info.external_attr >> 16) and self.admits(name)
        ]

    # Extraction

    def extract(self, stream: Any, page_bound: int, *, deadline: float | None = None) -> StreamPage:
        """Read the next files whose content changed since the last observation."""

        limit = min(page_bound, PAGE_RECORDS)
        after, member = int(stream.cursor.get("after", 0)), int(stream.cursor.get("member", 0))
        records: list[RecordChange] = []
        size = 0
        for file, path, archive in self._candidates(self._files().filter(pk__gt=after).iterator(chunk_size=500)):
            if records and (
                len(records) >= limit
                or size >= PAGE_BYTES
                or (deadline is not None and sync_deadline_reached(deadline, now=monotonic()))
            ):
                return StreamPage(records, {"after": after, "member": member}, exhausted=False)
            link = self._link(stream, file.public_id)
            if (
                link is not None and link.source_hash == file.content_hash
                and link.last_verified_generation == stream.generation
            ):
                after, member = file.pk, 0
                continue
            if archive:
                found, reached, done = self._read_archive(stream, file, start=member, limit=limit - len(records))
                records.extend(found)
                if not done:
                    return StreamPage(records, {"after": after, "member": reached}, exhausted=False)
            else:
                records.append(self._read(stream, file, file.public_id, path, file.open_stream))
            size += file.size_bytes
            after, member = file.pk, 0
        return StreamPage(records, {}, exhausted=True)

    def _read_archive(
        self, stream: Any, file: Any, *, start: int, limit: int,
    ) -> tuple[list[RecordChange], int, bool]:
        """Read an archive's transcripts from ``start``, then the archive itself once all were read."""

        records: list[RecordChange] = []
        refusal: SemanticError | None = None
        size = 0
        try:
            with probe_archive(file) as (archive, entries, reader):
                members = self._members(entries)
                if not members:
                    raise SemanticError("archive_empty", details={"message": "This zip holds no transcript."})
                for position, (name, info) in enumerate(members[start:], start):
                    if len(records) >= limit or size >= PAGE_BYTES:
                        return records, position, False
                    size += info.file_size
                    records.append(self._read(
                        stream, file, self._member_key(file, name), name,
                        self._member_opener(archive, info, reader.reset_budget),
                    ))
                if len(records) >= limit:
                    return records, len(members), False
        except ArchiveError as error:
            refusal = SemanticError("archive_unreadable", details={"message": str(error)})
        except SemanticError as error:
            refusal = error
        records.append(self._change(stream, file, file.public_id, (), refusal))
        return records, 0, True

    @staticmethod
    def _member_key(file: Any, name: str) -> str:
        return f"{file.public_id}/{sha256(name.encode()).hexdigest()[:32]}"

    @staticmethod
    def _member_opener(archive: zipfile.ZipFile, info: zipfile.ZipInfo, reset: Callable[[], None]) -> Opener:
        """Open one member under its own read budget. A zip never yields more than its declared size."""

        @contextmanager
        def opener() -> Iterator[BinaryIO]:
            if info.flag_bits & 1:
                raise ArchiveError("The transcript is encrypted.")
            if info.file_size > MEMBER_MAX_BYTES:
                raise ArchiveError("The transcript is too large to read from a zip.")
            reset()
            with archive.open(info) as source:
                yield cast(BinaryIO, source)

        return opener

    def _read(self, stream: Any, file: Any, key: str, path: str, open_stream: Opener) -> RecordChange:
        """Parse one transcript, turning any fault of the file into its own refusal."""

        try:
            return self._change(stream, file, key, tuple(self.parse(path, open_stream)))
        except SemanticError as error:
            refusal = error
        except (OSError, EOFError, ArchiveError, zipfile.BadZipFile, zlib.error) as error:
            logger.warning("Recorder %s could not read %s (%s).", self.bridge.pk, key, type(error).__name__)
            refusal = SemanticError("file_unreadable", details={"message": "The file could not be read."})
        except (ValueError, TypeError, LookupError, AttributeError, RecursionError) as error:
            # The message can quote the transcript, so only its type is logged.
            logger.warning("Recorder %s could not parse %s (%s).", self.bridge.pk, key, type(error).__name__)
            refusal = SemanticError("file_invalid", details={"message": "The transcript could not be parsed."})
        return self._change(stream, file, key, (), refusal)

    @staticmethod
    def _link(stream: Any, key: str) -> Any:
        return stream.links.filter(external_key=key).with_sync_evidence().first()

    def _change(
        self, stream: Any, file: Any, key: str, sessions: tuple[RecordedSession, ...],
        failure: SemanticError | None = None,
    ) -> RecordChange:
        """Describe a file by its content hash alone: links are read with the integration, not the conversation.

        The pass is a dependency, so a new one applies an unchanged file again.
        """

        link = self._link(stream, key)
        base = link.applied_base if link is not None else None
        self._parsed[key] = sessions
        return RecordChange(
            key,
            {"size": file.size_bytes},
            file.content_hash,
            projection=base.mapped_payload if base is not None else None,
            mapped_payload={"content_hash": file.content_hash},
            dependency_digest=str(stream.generation),
            failure=failure,
        )

    def read_keys(self, stream: Any, keys: Sequence[str]) -> Iterable[RecordChange]:
        """Read failed files again, one transcript of a zip at a time."""

        wanted = {key: key.partition("/")[::2] for key in keys}
        owners = {owner for owner, _ in wanted.values()}
        files = instances_from_public_ids(apps.get_model("storage", "File"), owners, queryset=self._files())
        found = {file.public_id: (path, archive) for file, path, archive in self._candidates(files.values())}
        for key, (owner, member) in wanted.items():
            if owner not in found:
                self._parsed[key] = ()
                yield RecordChange(key, {}, "", tombstone=True)
                continue
            file, (path, archive) = files[owner], found[owner]
            if not archive:
                yield self._read(stream, file, key, path, file.open_stream)
            else:
                yield self._reread_archive(stream, file, key, member)

    def _reread_archive(self, stream: Any, file: Any, key: str, member: str) -> RecordChange:
        try:
            with probe_archive(file) as (archive, entries, reader):
                members = self._members(entries)
                if not member:
                    if not members:
                        raise ArchiveError("This zip holds no transcript.")
                    return self._change(stream, file, key, ())
                for name, info in members:
                    if self._member_key(file, name) == key:
                        opener = self._member_opener(archive, info, reader.reset_budget)
                        return self._read(stream, file, key, name, opener)
                raise ArchiveError("The transcript is no longer in this zip.")
        except ArchiveError as error:
            refusal = SemanticError("archive_unreadable", details={"message": str(error)})
        return self._change(stream, file, key, (), refusal)

    def apply_record(self, stream: Any, record: Any) -> ApplyResult:
        """Store the conversations parsed from one file. A removed file leaves them in place."""

        if record.tombstone:
            return ApplyResult(mapped_payload={}, count=0)
        sessions = self._parsed.pop(record.external_key)
        manager = apps.get_model("agents", "AgentSession").objects
        changed = manager.ingest(self.bridge, sessions, generation=stream.generation) if sessions else 0
        return ApplyResult(
            mapped_payload=record.mapped_payload, count=changed, dependency_digest=record.dependency_digest,
        )

    def finish_page(self, stream: Any, page: StreamPage, outcomes: Sequence[ApplyResult]) -> None:
        """Drop transcripts the driver did not need to apply."""

        del stream, page, outcomes
        self._parsed.clear()
