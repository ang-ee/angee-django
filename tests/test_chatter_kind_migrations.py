"""Exercise the populated chatter upgrade in a native composed project history."""

from pathlib import Path

from angee.base.testing.host import run


def test_chatter_kind_migrations(tmp_path: Path) -> None:
    assert run(
        "angee.messaging",
        (str(Path(__file__).with_name("native_chatter_kind_migrations.py")), "--noconftest", "-q"),
        hosts_dir=tmp_path / "chatter-kind",
    ) == 0
