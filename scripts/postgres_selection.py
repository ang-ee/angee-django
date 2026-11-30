"""Read declared PostgreSQL test targets and size shared shards by stored durations."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELECTION = ROOT / ".github/postgres-selection.txt"
GROUPS = 6


def entries(path: Path = SELECTION) -> list[str]:
    """Return the selection's entries in file order, without its comments and blank lines."""

    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def kept(selection: Iterable[str], reached: Iterable[str]) -> list[str]:
    """Return the entries whose test file a reached path names or contains."""

    roots = [path.rstrip("/") for path in reached]
    result = []
    for entry in selection:
        file = entry.partition("::")[0]
        if any(file == root or file.startswith(f"{root}/") for root in roots):
            result.append(entry)
    return result


def stored(entry: str, durations: Mapping[str, float]) -> float:
    """Return an entry's stored time, or one average test's when the map has none of its tests."""

    prefixes = (f"{entry}[", f"{entry}::")
    seconds = sum(time for test, time in durations.items() if test == entry or test.startswith(prefixes))
    return seconds or sum(durations.values()) / len(durations)


def groups(selection: Iterable[str], chosen: Iterable[str], durations: Mapping[str, float]) -> list[int]:
    """Return the groups that split ``chosen`` as finely as ``GROUPS`` split the whole ``selection``."""

    chosen = tuple(chosen)
    if not chosen:
        return []
    whole = sum(stored(entry, durations) for entry in selection)
    part = sum(stored(entry, durations) for entry in chosen)
    return list(range(1, min(GROUPS, max(1, math.ceil(GROUPS * part / whole))) + 1))
