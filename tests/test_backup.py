from __future__ import annotations

import zipfile

import pytest

from drama_studio.backup import BackupError, create_backup, restore_backup
from drama_studio.store import ProjectStore

SCRIPT = """# Backup Test

## SCENE 1

MARA: You're late.
"""


def _store(tmp_path):
    store = ProjectStore(tmp_path / "projects")
    project = store.create("Backup Test", "en", SCRIPT)
    directory = store.project_dir(project.id)
    (directory / "audio" / "takes").mkdir(parents=True, exist_ok=True)
    (directory / "audio" / "takes" / "take.wav").write_bytes(b"audio-bytes")
    return store, project


def test_backup_and_restore_roundtrip_after_delete(tmp_path):
    store, project = _store(tmp_path)
    archive = tmp_path / "backup.zip"
    manifest = create_backup(store, project.id, archive)
    assert manifest["project_id"] == project.id
    assert "audio/takes/take.wav" in manifest["files"]

    store.delete(project.id)
    with pytest.raises(KeyError):
        store.get(project.id)

    restored = restore_backup(store, archive)
    assert restored.id == project.id
    loaded = store.get(project.id)
    assert loaded.title == "Backup Test"
    assert (
        store.project_dir(project.id) / "audio" / "takes" / "take.wav"
    ).read_bytes() == b"audio-bytes"


def test_restore_refuses_existing_without_replace(tmp_path):
    store, project = _store(tmp_path)
    archive = tmp_path / "backup.zip"
    create_backup(store, project.id, archive)

    with pytest.raises(BackupError, match="already exists"):
        restore_backup(store, archive)
    restored = restore_backup(store, archive, replace=True)
    assert restored.title == "Backup Test"


def test_restore_rejects_path_traversal_and_symlinks(tmp_path):
    store, project = _store(tmp_path)
    archive = tmp_path / "backup.zip"
    create_backup(store, project.id, archive)

    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr(
            "manifest.json",
            '{"format":"drama-llama-project","format_version":1,'
            f'"project_id":"{project.id}"}}',
        )
        zf.writestr("project/../../escape.txt", "no")
    with pytest.raises(BackupError, match="unsafe"):
        restore_backup(store, bad)
    assert not (tmp_path / "escape.txt").exists()

    symlink = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink, "w") as zf:
        zf.writestr(
            "manifest.json",
            '{"format":"drama-llama-project","format_version":1,'
            f'"project_id":"{project.id}"}}',
        )
        info = zipfile.ZipInfo("project/link")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "target")
    with pytest.raises(BackupError, match="symlink"):
        restore_backup(store, symlink)


def test_backup_output_cannot_be_inside_project(tmp_path):
    store, project = _store(tmp_path)
    archive = store.project_dir(project.id) / "inside.zip"
    with pytest.raises(BackupError, match="outside"):
        create_backup(store, project.id, archive)
