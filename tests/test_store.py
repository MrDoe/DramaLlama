from __future__ import annotations

import pytest

from drama_studio.store import ProjectStore, slugify


def test_slugify():
    assert slugify("Kaltes Licht") == "kaltes-licht"
    assert slugify("The House on Bellweather Road") == "the-house-on-bellweather-road"
    assert slugify("  ...  ") == "untitled"


def test_create_get_list_delete(tmp_path):
    store = ProjectStore(tmp_path)
    project = store.create("The Test House", "en", "# THE TEST HOUSE\n\nMARA: Hello.")
    assert project.id.startswith("the-test-house-")
    assert store.get(project.id).title == "The Test House"
    assert len(store.list()) == 1
    store.delete(project.id)
    assert store.list() == []
    with pytest.raises(KeyError):
        store.get(project.id)


def test_reparse_updates_script(tmp_path):
    store = ProjectStore(tmp_path)
    project = store.create("Test", "en", "# Test\n\nMARA: Hello.")
    assert len(project.script.iter_lines()) == 1
    project.raw_script = "# Test\n\nMARA: Hello.\nELIAS: Hi."
    project = store.reparse(project)
    assert len(project.script.iter_lines()) == 2
    assert project.report is not None
    assert project.report.method == "deterministic"


def test_invalid_project_id(tmp_path):
    store = ProjectStore(tmp_path)
    with pytest.raises(ValueError):
        store.project_dir("../escape")


def test_parse_detects_title_when_blank(tmp_path):
    store = ProjectStore(tmp_path)
    project = store.create("", "en", "# DETECTED TITLE\n\nMARA: Hello.")
    assert project.title == "DETECTED TITLE"


def test_stale_save_raises_revision_conflict(tmp_path):
    from drama_studio.store import RevisionConflict

    store = ProjectStore(tmp_path)
    project = store.create("Test", "en", "# Test\n\nMARA: Hello.")
    first = store.get(project.id)
    second = store.get(project.id)
    assert first.revision == second.revision == project.revision

    first.title = "First writer"
    first = store.save(first)
    assert first.revision == project.revision + 1

    second.title = "Stale writer"
    with pytest.raises(RevisionConflict) as error:
        store.save(second)
    assert error.value.current_revision == first.revision
    assert store.get(project.id).title == "First writer"


def test_update_loads_latest_and_checks_expected_revision(tmp_path):
    from drama_studio.store import RevisionConflict

    store = ProjectStore(tmp_path)
    project = store.create("Test", "en", "# Test\n\nMARA: Hello.")

    def rename(current):
        current.title = "Renamed"

    updated = store.update(project.id, rename, expected_revision=project.revision)
    assert updated.title == "Renamed"
    assert updated.revision == project.revision + 1
    assert store.get(project.id).title == "Renamed"

    with pytest.raises(RevisionConflict):
        store.update(project.id, rename, expected_revision=project.revision)


def test_deleted_project_cannot_be_recreated_by_stale_save(tmp_path):
    from drama_studio.store import ProjectDeleted

    store = ProjectStore(tmp_path)
    project = store.create("Delete Me", "en", "# Delete Me\n\nMARA: Hello.")
    stale = store.get(project.id)
    other = ProjectStore(tmp_path)
    other.delete(project.id)

    stale.title = "Resurrected"
    with pytest.raises(ProjectDeleted):
        store.save(stale)
    assert store.list() == []
    assert not (tmp_path / project.id).exists()


def test_list_ignores_store_internal_directories(tmp_path):
    store = ProjectStore(tmp_path)
    project = store.create("Visible", "en", "# Visible\n\nMARA: Hello.")
    store.delete(project.id)
    (tmp_path / ".locks").mkdir(exist_ok=True)
    (tmp_path / ".deleted").mkdir(exist_ok=True)
    assert store.list() == []
