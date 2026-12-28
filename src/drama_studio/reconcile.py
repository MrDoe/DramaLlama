"""Stable scene/line identity across script reparses.

The parser numbers lines and scenes by position (``s1-01``). Re-parsing after
inserting a line would renumber everything after it and silently detach saved
cuts, cues and staged speakers. This module matches old and new scripts by
content/order and keeps old IDs on matched entities; genuinely new entities get
fresh never-reused IDs.
"""

from __future__ import annotations

import uuid
from difflib import SequenceMatcher

from .models import Script


def _remap_scenes(old: Script, new: Script) -> None:
    old_scenes = old.scenes
    new_scenes = new.scenes
    assigned: dict[int, int] = {}
    used_assigned: set[int] = set()
    matcher = SequenceMatcher(
        None,
        [scene.heading for scene in old_scenes],
        [scene.heading for scene in new_scenes],
        autojunk=False,
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            pairs = zip(range(i1, i2), range(j1, j2), strict=False)
        elif tag == "replace":
            pairs = zip(
                range(i1, i1 + min(i2 - i1, j2 - j1)),
                range(j1, j1 + min(i2 - i1, j2 - j1)),
                strict=False,
            )
        else:
            continue
        for old_index, new_index in pairs:
            old_id = old_scenes[old_index].id
            if old_id in used_assigned:
                continue
            assigned[new_index] = old_id
            used_assigned.add(old_id)
    next_id = max(
        [scene.id for scene in old_scenes] + [scene.id for scene in new_scenes] + [0]
    ) + 1
    for index, scene in enumerate(new_scenes):
        scene_id = assigned.get(index)
        if scene_id is None:
            scene_id = next_id
            next_id += 1
        scene.id = scene_id
        for line in scene.lines:
            line.scene = scene_id


def _remap_lines(old: Script, new: Script) -> None:
    old_lines = old.iter_lines()
    new_lines = new.iter_lines()

    def key(line) -> tuple[str, str, str]:
        return (line.speaker, line.text, line.direction)

    assigned: dict[int, str] = {}
    used_assigned: set[str] = set()
    matcher = SequenceMatcher(
        None,
        [key(line) for line in old_lines],
        [key(line) for line in new_lines],
        autojunk=False,
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for old_index, new_index in zip(range(i1, i2), range(j1, j2), strict=False):
                old_id = old_lines[old_index].id
                if old_id not in used_assigned:
                    assigned[new_index] = old_id
                    used_assigned.add(old_id)
        elif tag == "replace":
            # Pair same-speaker lines in order so an edited line keeps its ID
            # instead of every following line shifting. Unpaired lines are new.
            available = list(range(i1, i2))
            for new_index in range(j1, j2):
                new_line = new_lines[new_index]
                position = next(
                    (
                        pos
                        for pos, old_index in enumerate(available)
                        if old_lines[old_index].speaker == new_line.speaker
                    ),
                    None,
                )
                if position is None:
                    continue
                old_index = available.pop(position)
                old_id = old_lines[old_index].id
                if old_id not in used_assigned:
                    assigned[new_index] = old_id
                    used_assigned.add(old_id)

    used_ids = set(used_assigned) | {line.id for line in new_lines}
    for index, line in enumerate(new_lines):
        old_id = assigned.get(index)
        if old_id is not None:
            line.id = old_id
            continue
        # Never reuse a parser positional ID that may belong to a removed line:
        # cues/cuts referencing it would silently attach to a different line.
        candidate = f"s{line.scene}-x{uuid.uuid4().hex[:8]}"
        while candidate in used_ids:
            candidate = f"s{line.scene}-x{uuid.uuid4().hex[:8]}"
        line.id = candidate
        used_ids.add(candidate)


def reconcile_script(old: Script, new: Script) -> Script:
    """Preserve scene/line IDs on matched content and allocate fresh IDs to new ones."""
    _remap_scenes(old, new)
    _remap_lines(old, new)
    return new
