"""Bounded ZIP inspection and safe staging shared by archive consumers."""

from __future__ import annotations

import shutil
import stat
import tempfile
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, cast

RECOGNITION_READ_LIMIT = 128 * 1024 * 1024
"""Aggregate compressed bytes available to one independent archive recognition probe."""

EXTRACT_DECLARED_LIMIT = 128 * 1024 * 1024 * 1024
"""Aggregate declared uncompressed bytes accepted for one staged subtree."""


class ArchiveError(Exception):
    """An archive cannot be inspected or staged within the bridge contract."""


class BoundedReader:
    """Seekable binary-stream proxy enforcing one aggregate read budget.

    ZIP recognition runs once per registered extractor, so every probe must use
    an explicit byte budget and must never issue an unbounded read. Callers may
    call :meth:`reset_budget` between independent candidates inside one archive.
    """

    def __init__(self, stream: BinaryIO, *, limit: int) -> None:
        self.stream = stream
        self.limit = limit
        self.remaining = limit

    def reset_budget(self) -> None:
        """Start the same bounded read allowance for an independent candidate."""

        self.remaining = self.limit

    def read(self, size: int = -1) -> bytes:
        """Read at most the remaining budget, rejecting unbounded requests."""

        if size < 0 or size > self.remaining:
            raise ArchiveError("Archive recognition exceeded its bounded read budget.")
        value = self.stream.read(size)
        self.remaining -= len(value)
        return value

    def seek(self, offset: int, whence: int = 0) -> int:
        """Seek without spending the byte-read budget."""

        return self.stream.seek(offset, whence)

    def tell(self) -> int:
        """Return the wrapped stream position."""

        return self.stream.tell()

    def close(self) -> None:
        """Close the wrapped stream."""

        self.stream.close()

    def readable(self) -> bool:
        """Return whether the wrapped stream can be read."""

        return self.stream.readable()

    def seekable(self) -> bool:
        """Return whether the wrapped stream supports ZIP random access."""

        return self.stream.seekable()


def archive_entries(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Return safe, unique archive members keyed by normalized POSIX path."""

    entries: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        name = safe_member_name(info.filename)
        if name in entries:
            raise ArchiveError(f"Archive repeats member {name!r}.")
        entries[name] = info
    return entries


@contextmanager
def probe_archive(file: Any) -> Generator[tuple[zipfile.ZipFile, dict[str, zipfile.ZipInfo], BoundedReader]]:
    """Open a validated ZIP under the recognition budget and close its stream.

    Consumers may call the yielded reader's ``reset_budget`` before each
    independent candidate. ZIP and stream failures become ``ArchiveError``;
    domain-specific interpretation and its failures remain with the consumer.
    """

    try:
        with file.open_stream() as stream:
            bounded = BoundedReader(stream, limit=RECOGNITION_READ_LIMIT)
            with zipfile.ZipFile(cast(BinaryIO, bounded)) as archive:
                yield archive, archive_entries(archive), bounded
    except (NotImplementedError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as error:
        raise ArchiveError("This file is not a readable ZIP archive.") from error


def safe_member_name(value: str) -> str:
    """Return a normalized relative member path or reject root traversal."""

    if "\\" in value:
        raise ArchiveError(f"Archive member {value!r} is not a POSIX path.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ArchiveError(f"Archive member {value!r} escapes its archive root.")
    parts = tuple(part for part in path.parts if part not in {"", "."})
    if not parts:
        raise ArchiveError("Archive contains an empty member path.")
    return PurePosixPath(*parts).as_posix()


def subtree_entries(
    entries: dict[str, zipfile.ZipInfo],
    parent: PurePosixPath,
) -> dict[str, zipfile.ZipInfo]:
    """Return only archive members inside ``parent``."""

    if str(parent) == ".":
        return entries
    prefix = safe_member_name(parent.as_posix()) + "/"
    return {name: info for name, info in entries.items() if name.startswith(prefix)}


def extract_archive(
    archive: zipfile.ZipFile,
    root: Path,
    *,
    entries: dict[str, zipfile.ZipInfo],
) -> None:
    """Extract normalized files deterministically without following links."""

    for name, info in sorted(entries.items()):
        name = safe_member_name(name)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ArchiveError(f"Archive member {name!r} is a symbolic link.")
        target = root.joinpath(*PurePosixPath(name).parts)
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("wb") as destination:
            shutil.copyfileobj(source, destination)


@contextmanager
def stage_subtree(
    archive: zipfile.ZipFile,
    parent: PurePosixPath,
) -> Generator[Path]:
    """Safely stage one archive subtree under the bridge's declared-size cap.

    The bridge owns the complete generic staging lifecycle: normalized member
    inventory, subtree selection, aggregate declared-size enforcement,
    deterministic extraction, and temporary-directory cleanup. The yielded
    path is the selected subtree root, ready for a vendor-specific delegate.
    """

    entries = subtree_entries(archive_entries(archive), parent)
    declared = sum(info.file_size for info in entries.values())
    if declared > EXTRACT_DECLARED_LIMIT:
        raise ArchiveError("Archive subtree exceeds the supported extraction size.")
    with tempfile.TemporaryDirectory(prefix="angee-archive-stage-") as temporary:
        root = Path(temporary)
        extract_archive(archive, root, entries=entries)
        yield root if str(parent) == "." else root.joinpath(*parent.parts)
