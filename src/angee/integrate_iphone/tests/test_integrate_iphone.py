"""Tests for the dependency-free Apple-device backup reader."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from angee.base.testing.queries import statement_startswith
from angee.integrate_iphone.backup import BackupError, IosBackup
from angee.integrate_iphone.testing import (
    CAMERA_BYTES,
    CAMERA_DOMAIN,
    CAMERA_PATH,
    NOTES_BYTES,
    NOTES_DOMAIN,
    NOTES_PATH,
    build_iphone_backup,
)


def test_iter_files_uses_one_query_and_skips_a_malformed_file_id(tmp_path: Path) -> None:
    """N manifest rows require one SELECT and a bad row cannot abort enumeration."""

    backup = IosBackup(
        build_iphone_backup(tmp_path / "device", malformed_file_id=True)
    )
    queries: list[str] = []
    backup._manifest.set_trace_callback(queries.append)
    try:
        files = list(backup.iter_files())
    finally:
        backup.close()

    assert [(item.domain, item.relative_path, item.file_id) for item in files] == [
        (CAMERA_DOMAIN, CAMERA_PATH, "10" * 20),
        (NOTES_DOMAIN, NOTES_PATH, "20" * 20),
    ]
    assert [item.blob_path.read_bytes() for item in files] == [CAMERA_BYTES, NOTES_BYTES]
    assert len([query for query in queries if statement_startswith(query.lstrip().upper(), "SELECT")]) == 1


def test_reader_maps_real_directories_and_skips_missing_or_link_rows(tmp_path: Path) -> None:
    """Flags retain the real folder tree while absent files and links stay excluded."""

    backup = IosBackup(build_iphone_backup(tmp_path / "device"))
    try:
        files = list(backup.iter_files())
        directories = list(backup.iter_dirs())
    finally:
        backup.close()

    assert [item.relative_path for item in files] == [CAMERA_PATH, NOTES_PATH]
    assert directories == [
        (CAMERA_DOMAIN, ""),
        (CAMERA_DOMAIN, "Media"),
        (CAMERA_DOMAIN, "Media/DCIM"),
        (CAMERA_DOMAIN, "Media/DCIM/100APPLE"),
        (NOTES_DOMAIN, ""),
        (NOTES_DOMAIN, "Library"),
        (NOTES_DOMAIN, "Library/Notes"),
    ]


def test_reader_degrades_gracefully_without_manifest_flags(tmp_path: Path) -> None:
    """Legacy manifests enumerate existing file blobs and report no explicit dirs."""

    backup = IosBackup(build_iphone_backup(tmp_path / "legacy", flags=False))
    try:
        assert [item.relative_path for item in backup.iter_files()] == [
            CAMERA_PATH,
            NOTES_PATH,
        ]
        assert list(backup.iter_dirs()) == []
    finally:
        backup.close()


def test_reader_rejects_encrypted_backup(tmp_path: Path) -> None:
    """Encrypted Finder backups fail before their manifest is opened."""

    root = build_iphone_backup(tmp_path / "encrypted", encrypted=True)
    with pytest.raises(BackupError, match="encrypted"):
        IosBackup(root)


def test_archive_manifest_resets_caller_budget_for_each_sorted_candidate(tmp_path):
    import zipfile

    from angee.integrate_iphone.archives import backup_manifest
    from angee.integrate_iphone.backup import SQLITE_HEADER

    manifest = tmp_path / "Manifest.db"
    connection = sqlite3.connect(manifest)
    connection.execute("CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)")
    connection.execute("INSERT INTO Files VALUES (?, ?, ?)", ("a" * 40, "AppDomain", "store.db"))
    connection.commit()
    connection.close()
    archive_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.write(manifest, "a/Manifest.db")
        archive.write(manifest, "b/Manifest.db")
        archive.writestr("b/aa/" + "a" * 40, SQLITE_HEADER)
    resets = []
    with zipfile.ZipFile(archive_path) as archive:
        entries = {member.filename: member for member in archive.infolist()}
        result = backup_manifest(archive, entries, domain="AppDomain", relative_path="store.db",
                                 before_candidate=lambda: resets.append(True))
    assert result == "b/Manifest.db" and len(resets) == 2
