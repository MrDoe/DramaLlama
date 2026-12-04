"""Shared cut-sheet domain logic (take-aware cuts).

Centralizes what was previously scattered across handlers.py and api.py:
- safe filenames for line clips,
- freezing legacy cuts (take_id=None) onto the previously selected take,
- ratio-scaled remap when a take disappears,
- validation of a cut window against its take.

The module is pure (no job queue, no store) so both handlers and the API
can share it. Callers translate ValueError/FileNotFoundError into
PermanentJobError / HTTPException.
"""
from __future__ import annotations

import re
from pathlib import Path

from .models import AlignedLine, AlignmentResult, Stem, Take


def safe_filename(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", value).strip("_") or "line"


def segment_filename(seg: AlignedLine) -> str:
    """Filename (without extension) for a segment's line clip."""
    base = seg.id.strip() if seg.id else ""
    if not base:
        base = seg.line_id
    return safe_filename(base)


def freeze_legacy_cuts(
    alignment: AlignmentResult | None, fallback: Take | None
) -> None:
    """Stamp take ids saved before multi-track cuts existed.

    Runs *before* the selected take changes: a legacy cut (take_id is None)
    must keep pointing at the audio it was measured on.
    """
    if alignment is None or fallback is None:
        return
    for line in alignment.lines:
        if line.take_id is None:
            line.take_id = fallback.id


def scale_window(
    start_s: float, end_s: float, old_duration: float, new_duration: float
) -> tuple[float, float]:
    """Scale a cut window by the duration ratio, clamped to the new take."""
    if old_duration <= 1e-6 or new_duration <= 0:
        return round(max(0.0, start_s), 3), round(max(0.0, end_s), 3)
    ratio = new_duration / old_duration
    start = max(0.0, min(new_duration, start_s * ratio))
    end = max(0.0, min(new_duration, end_s * ratio))
    return round(start, 3), round(end, 3)


def validate_cut(
    line_id: str, take: Take, start_s: float, end_s: float, duration_s: float
) -> None:
    """Raise ValueError when a cut window is invalid for its take."""
    if not (0.0 <= start_s < end_s <= duration_s + 1e-3):
        raise ValueError(
            f"cut for {line_id} out of range for take "
            f"{take.id} (0..{duration_s:.2f}s)"
        )


def remap_removed_cuts(
    alignment: AlignmentResult | None,
    removed: dict[str, Take],
    new_take: Take,
    directory: Path,
) -> None:
    """Re-point cuts whose take disappeared at ``new_take``.

    Windows are scaled by the duration ratio so trims survive a re-render,
    then the affected line clips are rewritten from the new take.
    Raises FileNotFoundError when the replacement audio is missing instead
    of silently leaving dead take ids behind.
    """
    if alignment is None or not removed:
        return
    if not any(line.take_id in removed for line in alignment.lines):
        return
    source = directory / new_take.file
    if not source.exists():
        raise FileNotFoundError(f"replacement take audio missing: {source}")

    # Local import to keep module load light (numpy/soundfile only on use).
    from .audio import read_mono, slice_mono, write_mono

    mono, sr = read_mono(source)
    new_duration = len(mono) / sr if sr else float(new_take.duration_s)
    out_dir = directory / "lines"
    out_dir.mkdir(parents=True, exist_ok=True)

    for line in alignment.lines:
        old = removed.get(line.take_id) if line.take_id else None
        if old is None:
            continue
        start, end = scale_window(
            line.start_s, line.end_s, float(old.duration_s), new_duration
        )
        line.take_id = new_take.id
        line.start_s = start
        line.end_s = end
        if end <= start:
            continue
        segment = slice_mono(mono, sr, start, end)
        if segment.size == 0:
            continue
        write_mono(out_dir / f"{segment_filename(line)}.wav", segment, sr)


def normalize_alignment(
    alignment: AlignmentResult | None, takes: list[Take]
) -> AlignmentResult | None:
    """Fill legacy take_id=None / id and repair stale take refs.

    Position is global (script order: Viktoria 1, Andreas 1, Grandmother 1,
    Viktoria 2, ...) so a per-stem cursor would stack every stem at 0 and
    overlap. Leave ``position_s`` as None here — mixer/frontend derive
    script order for None. Use :func:`layout_script_order` to materialize
    script order into explicit positions.

    Cuts that point at a take no longer present on the stem are rebound to the
    selected/fallback take so previously-broken projects remain editable and
    audible in the Cut board.
    """
    if alignment is None:
        return alignment
    fallback = next((take for take in takes if take.selected), None)
    if fallback is None and takes:
        fallback = takes[0]
    valid_ids = {take.id for take in takes}
    if fallback is None:
        for entry in alignment.lines:
            if not entry.id:
                entry.id = entry.line_id
        return alignment
    for entry in alignment.lines:
        if entry.take_id is None or entry.take_id not in valid_ids:
            entry.take_id = fallback.id
        if not entry.id:
            entry.id = entry.line_id
    return alignment


def seed_positions(alignment: AlignmentResult, pause_s: float = 0.5) -> None:
    """Ensure segment ids; positions stay None for script-order derivation.

    Older code seeded a per-stem cursor from 0, which stacked every stem at
    0 (Viktoria 1, Andreas 1 and Grandmother 1 all overlapping) instead of
    interleaving in script order. New code leaves ``position_s`` untouched —
    mixer/frontend derive script order for None. Call
    :func:`layout_script_order` on the project to write explicit script-order
    positions.
    """
    for entry in alignment.lines:
        if entry.id is None or not entry.id:
            entry.id = entry.line_id


def pick_selected_take(takes: list[Take], selected_take_id: str | None) -> Take | None:
    """Honor StemRenderResult.selected_take_id, falling back to flags/order."""
    if not takes:
        return None
    if selected_take_id:
        match = next((take for take in takes if take.id == selected_take_id), None)
        if match is not None:
            return match
    flagged = next((take for take in takes if take.selected), None)
    if flagged is not None:
        return flagged
    return takes[0]


def positions_look_per_stem(project) -> bool:
    """True when stored cut positions are each stem's own clock, not one timeline.

    The aligner and the Suno estimator used to seed a cursor at 0 inside the
    stem they were writing, so the first line of *every* scene landed at t=0 and
    `build_mix` played the scenes on top of each other. Two scenes opening at the
    same instant cannot be a real placement — scenes follow one another — so the
    pattern identifies the legacy data without a schema version. User-authored
    positions never look like this, because a deliberate freeform overlap of two
    whole scenes is not a thing people do by dragging clips.
    """
    openings: set[int] = set()
    by_id = {line.id: line for line in project.script.iter_lines()}
    for alignment in project.alignments.values():
        starts = [
            float(cut.position_s)
            for cut in alignment.lines
            if cut.enabled and cut.position_s is not None
        ]
        if not starts or min(starts) > 0.005:
            continue
        for cut in alignment.lines:
            line = by_id.get(cut.line_id)
            if line is not None:
                openings.add(line.scene)
                break
    return len(openings) > 1


def repair_per_stem_positions(project) -> bool:
    """Blank out stored positions that are really per-stem cursors.

    Returns True when it changed anything. `position_s = None` is the documented
    "derive script order" marker, so clearing them hands the decision back to
    :func:`layout_script_order` everywhere at once — mix, Cut board, staging —
    instead of teaching each consumer to spot the same legacy pattern. Like the
    other repairs in `ProjectStore.get`, this fixes the in-memory view and lands
    on the next save.
    """
    if not positions_look_per_stem(project):
        return False
    for alignment in project.alignments.values():
        for cut in alignment.lines:
            cut.position_s = None
    return True


def repair_missing_estimate_clips(project, directory: Path) -> bool:
    """Recreate line clips that old estimated Suno alignments never wrote.

    ``_estimate_alignment`` used to store cut windows without slicing the
    take, so imported stems had a cut sheet but no ``lines/*.wav`` and the
    mixer/Cut board stayed silent. Slices are regenerated from the cut's own
    take (falling back to the selected one) only when the clip is missing.
    Manual sheets are left alone.
    """
    changed = False
    lines_dir = Path(directory) / "lines"
    for stem in project.stems:
        alignment = project.alignments.get(stem.id)
        if alignment is None or alignment.aligner != "estimate":
            continue
        takes = {take.id: take for take in stem.takes}
        fallback = next((take for take in stem.takes if take.selected), None)
        for seg in alignment.lines:
            clip = lines_dir / f"{segment_filename(seg)}.wav"
            if clip.exists():
                continue
            take = takes.get(seg.take_id) or fallback
            if take is None:
                continue
            source = Path(directory) / take.file
            if not source.exists():
                continue
            try:
                from .audio import read_mono, slice_mono, write_mono

                samples, sample_rate = read_mono(source)
                segment = slice_mono(samples, sample_rate, seg.start_s, seg.end_s)
                if segment.size:
                    write_mono(clip, segment, sample_rate)
                    changed = True
            except Exception:
                # A damaged take must not make the project unreadable.
                continue
    return changed


def layout_script_order(
    project,
    *,
    overwrite_positions: bool = False,
) -> None:
    """Materialize script-order positions into every alignment.

    Walk ``project.script.iter_lines()`` (Viktoria 1, Andreas 1, Grandmother
    1, Viktoria 2, ...), advance a global cursor by each cut's duration plus
    ``settings.pause_ms`` (plus ``scene_gap_ms`` on a scene change), and
    write ``position_s`` on the matching aligned line. With
    ``overwrite_positions=False`` (default) user-moved sections (explicit
    positions) are kept — use True for "Align to script" which re-sorts
    everything. Lines without a cut contribute no duration (gap only when
    the scene changes). Unknown line ids are ignored.
    """
    pause = project.settings.pause_ms / 1000.0
    scene_gap = project.settings.scene_gap_ms / 1000.0

    # Index segments by line id; multiple segments per line share the first
    # one's slot (matching mixer.py line_starts) and stack in order.
    by_line: dict[str, list[tuple[AlignedLine, "object"]]] = {}
    for alignment in project.alignments.values():
        for seg in alignment.lines:
            by_line.setdefault(seg.line_id, []).append((seg, alignment))

    cursor = 0.0
    prev_scene: int | None = None
    for line in project.script.iter_lines():
        if prev_scene is not None and line.scene != prev_scene:
            cursor += scene_gap
        segments = by_line.get(line.id, [])
        line_cursor = cursor
        for seg, _alignment in segments:
            if overwrite_positions or seg.position_s is None:
                seg.position_s = round(line_cursor, 3)
            dur = max(0.0, (seg.end_s or 0) - (seg.start_s or 0))
            line_cursor += dur
        cursor = line_cursor
        if segments:
            cursor += pause
        prev_scene = line.scene
    # Ensure every segment has an id (legacy "" from old saves).
    for alignment in project.alignments.values():
        for seg in alignment.lines:
            if not seg.id:
                seg.id = seg.line_id


def suno_take_needing_extraction(stem: Stem) -> Take | None:
    """The stem's current Suno take, if it still has no isolated vocal.

    Only the selected take counts (the newest Suno take when none is selected):
    extraction selects its result, so picking any other generation would
    silently override the user's choice.
    """
    current = next((take for take in stem.takes if take.selected), None)
    if current is None:
        suno = [take for take in stem.takes if take.engine == "suno"]
        current = max(suno, key=lambda take: take.created_at, default=None)
    if (
        current is None
        or current.engine != "suno"
        or current.vocal_isolated
        or not current.clip_id
    ):
        return None
    if any(
        take.vocal_isolated and take.clip_id == current.clip_id for take in stem.takes
    ):
        return None
    return current
