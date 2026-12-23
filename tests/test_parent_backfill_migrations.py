"""Exercise the populated parent backfill in a native composed project history."""

from pathlib import Path

from angee.base.testing.host import run


def test_parent_backfill_migrations(tmp_path: Path) -> None:
    assert run(
        "angee.messaging",
        (str(Path(__file__).with_name("native_parent_backfill_migrations.py")), "--noconftest", "-q"),
        hosts_dir=tmp_path / "parent-backfill",
    ) == 0
