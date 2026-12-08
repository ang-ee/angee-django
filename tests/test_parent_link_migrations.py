"""Collect the coordinated parent upgrade without widening an addon's ordinary test host."""

from pathlib import Path

from angee.base.testing.host import run


def test_parent_link_migrations(tmp_path: Path) -> None:
    assert (
        run(
            "angee.extraction",
            (str(Path(__file__).with_name("native_parent_link_migrations.py")), "--noconftest", "-q"),
            hosts_dir=tmp_path / "parent-link",
            apps=("angee.portfolio", "angee.checklists", "tests.checklistdemo"),
        )
        == 0
    )
