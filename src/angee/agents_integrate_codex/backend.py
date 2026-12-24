"""The Codex recorder: which files are rollouts, plain or compressed."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator
from compression import zstd
from contextlib import contextmanager
from typing import BinaryIO, ClassVar, cast

from angee.agents.recorders import Opener, RecorderBackend
from angee.agents.recordings import RecordedSession
from angee.agents_integrate_codex.rollouts import read_rollout
from angee.integrate.streams import SemanticError

ROLLOUT = re.compile(
    r"(?:.*/)?rollout-[0-9T-]+-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:_[0-9a-f-]{36})?(?: ?\(\d{1,3}\))?"
    r"\.jsonl(?P<compressed>\.zst)?",
    re.IGNORECASE,
)


class CodexRecorder(RecorderBackend):
    """Reads rollout files. Nothing else in a Codex home is opened."""

    key = "codex"
    label = "Codex"
    icon = "agent"
    defaults = {"vendor": "codex"}
    suffixes: ClassVar[tuple[str, ...]] = (".jsonl", ".jsonl.zst")

    @classmethod
    def admits(cls, path: str) -> bool:
        """Know a rollout by its file name, which carries its time and thread."""

        return ROLLOUT.fullmatch(path) is not None

    @classmethod
    def admits_archive(cls, path: str, roots: Collection[str]) -> bool:
        """Look into a zip placed at the top of the drive."""

        del roots
        return "/" not in path

    def parse(self, path: str, open_stream: Opener) -> Iterable[RecordedSession]:
        """Read one rollout, decompressing it when its name says so."""

        match = ROLLOUT.fullmatch(path)
        assert match is not None  # The recorder parses admitted paths only.
        return read_rollout(_decompressed(open_stream) if match["compressed"] else open_stream)


def _decompressed(open_stream: Opener) -> Opener:
    @contextmanager
    def opener() -> Iterator[BinaryIO]:
        with open_stream() as source, zstd.ZstdFile(source) as stream:
            try:
                yield cast(BinaryIO, stream)
            except (zstd.ZstdError, EOFError) as error:
                raise SemanticError(
                    "file_unreadable", details={"message": "This compressed file is damaged or incomplete."},
                ) from error

    return opener
