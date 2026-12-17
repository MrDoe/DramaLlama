from __future__ import annotations

from drama_studio.store import ProjectStore

SCRIPT = """# Stable IDs

## SCENE 1

MARA: You're late.
ELIAS: Traffic.

## SCENE 2

MARA: Pack.
"""


def _project(tmp_path):
    store = ProjectStore(tmp_path)
    project = store.create("Stable IDs", "en", SCRIPT)
    return store, project


def test_inserted_line_keeps_existing_line_ids_and_gets_fresh_id(tmp_path):
    store, project = _project(tmp_path)
    before = [line.id for line in project.script.iter_lines()]
    assert before == ["s1-01", "s1-02", "s2-01"]

    project.raw_script = SCRIPT.replace(
        "MARA: You're late.",
        "MARA: One more.\nMARA: You're late.",
    )
    project = store.reparse(project)
    lines = project.script.iter_lines()
    assert [line.text for line in lines] == [
        "One more.",
        "You're late.",
        "Traffic.",
        "Pack.",
    ]
    assert lines[1].id == before[0]
    assert lines[2].id == before[1]
    assert lines[3].id == before[2]
    assert lines[0].id not in before
    assert len({line.id for line in lines}) == len(lines)

    # Parsing the same text again preserves the fresh ID too.
    again = store.reparse(project)
    assert [line.id for line in again.script.iter_lines()] == [
        line.id for line in lines
    ]


def test_edited_line_keeps_its_id_when_speaker_matches(tmp_path):
    store, project = _project(tmp_path)
    before = [line.id for line in project.script.iter_lines()]
    project.raw_script = SCRIPT.replace("Traffic.", "Traffic, again.")
    project = store.reparse(project)
    lines = project.script.iter_lines()
    assert lines[1].text == "Traffic, again."
    assert lines[1].id == before[1]
    assert [line.id for line in lines] == before


def test_inserted_scene_keeps_old_scene_ids_and_updates_line_scene(tmp_path):
    store, project = _project(tmp_path)
    old_scene_ids = [scene.id for scene in project.script.scenes]
    assert old_scene_ids == [1, 2]

    project.raw_script = SCRIPT.replace(
        "## SCENE 1",
        "## SCENE 0\n\nNARRATOR: Before.\n\n## SCENE 1",
    )
    project = store.reparse(project)
    scenes = project.script.scenes
    assert [scene.heading for scene in scenes] == ["SCENE 0", "SCENE 1", "SCENE 2"]
    assert scenes[1].id == old_scene_ids[0]
    assert scenes[2].id == old_scene_ids[1]
    assert scenes[0].id not in old_scene_ids
    for scene in scenes:
        for line in scene.lines:
            assert line.scene == scene.id


def test_removed_line_id_is_not_reused_for_new_line(tmp_path):
    store, project = _project(tmp_path)
    project.raw_script = SCRIPT.replace("ELIAS: Traffic.\n", "")
    project = store.reparse(project)
    removed_id = "s1-02"
    assert removed_id not in {line.id for line in project.script.iter_lines()}

    project.raw_script = project.raw_script.replace(
        "MARA: You're late.",
        "MARA: You're late.\nELIAS: New line.",
    )
    project = store.reparse(project)
    new_elias = next(
        line for line in project.script.iter_lines() if line.text == "New line."
    )
    assert new_elias.id != removed_id
