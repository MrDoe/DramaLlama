"""Export the Cut board as an editable Ardour 9 session.

Placement comes from the same functions the mixer uses, so the session lines up
with the mix. What differs is that nothing is summed: every line and cue stays
its own region, voice regions point into the whole take, and gain, fades and
ducking remain adjustable. Loudness normalisation, master reverb and spatial
staging are left to Ardour.
"""

from __future__ import annotations

import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from . import spatial
from .ardour_session import (
    SAMPLE_RATE,
    AudioFile,
    Region,
    Session,
    Track,
    track_name,
    write_session,
)
from .audio import apply_region_effects
from .cuts import safe_filename
from .mixer import (
    SR,
    PlacedSegment,
    Timeline,
    _db,
    _duck_envelope,
    _load_audio,
    _place,
    _speech_envelope,
    _telephone,
    cue_skip_reason,
    cue_window,
    load_segment_clip,
    plan_timeline,
)
from .models import Project, Stem, Take

_TEXT_LIMIT = 40
_UNASSIGNED = "Unassigned"
_MISSING_TAKE = "take audio missing, used the saved line clip"
_STALE_CLIP = (
    "saved line clip differs from the Cut board, so the current mix sounds different "
    "here (exported what the board shows; to refresh the mix, change any clip on that "
    "character's track and Save)"
)
_LISTED = 6


def _samples(seconds: float) -> int:
    return round(seconds * SAMPLE_RATE)


class _AudioFolder:
    """Writes each distinct piece of audio into the session once."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._cache: dict[object, tuple[AudioFile, np.ndarray]] = {}
        self._names: set[str] = set()

    def add(self, key: object, wanted: str, load) -> tuple[AudioFile, np.ndarray]:
        if key not in self._cache:
            samples = np.asarray(load(), dtype=np.float32)
            base = safe_filename(wanted)[:80]
            name, number = f"{base}.wav", 2
            while name.lower() in self._names:
                name = f"{base}-{number}.wav"
                number += 1
            self._names.add(name.lower())
            # Float, so audio above full scale is not clipped on the way out.
            sf.write(str(self.directory / name), samples, SAMPLE_RATE, subtype="FLOAT")
            self._cache[key] = (AudioFile(name, len(samples)), samples)
        return self._cache[key]

    def file(self, path: Path, wanted: str) -> tuple[AudioFile, np.ndarray]:
        """`path` as 48 kHz mono, downmixed the way the mixer does it."""
        return self.add(path.resolve(), wanted, lambda: _load_audio(path, SAMPLE_RATE))


def _take_of(item: PlacedSegment, stems: dict[str, Stem]) -> Take | None:
    stem = stems.get(item.stem_id or "")
    if stem is None or item.segment is None:
        return None
    if item.segment.take_id is None:
        return stem.selected_take
    return next((take for take in stem.takes if take.id == item.segment.take_id), None)


def _window(path: Path, start_s: float, end_s: float) -> tuple[int, int, int]:
    """The cut in the take's own samples, rounded as the line clips are sliced."""
    info = sf.info(str(path))
    start = min(max(0, round(start_s * info.samplerate)), info.frames)
    end = min(max(start, round(end_s * info.samplerate)), info.frames)
    return start, end, info.samplerate


def _find_clip(
    clip_path: Path, take_path: Path, start: int, end: int, rate: int
) -> tuple[int, int] | None:
    """Where in the take the clip the mix plays was cut, if it is this cut.

    Saved cut times are rounded, so the clip may sit a few samples away from
    them. None means it holds other audio than the cut sheet says.
    """
    clip, clip_rate = sf.read(str(clip_path), always_2d=True, dtype="float32")
    slack = rate // 1000  # 1 ms
    if clip_rate != rate or abs(len(clip) - (end - start)) > 2 * slack:
        return None
    clip = clip.mean(axis=1)
    low = max(0, start - slack)
    window, _ = sf.read(
        str(take_path), start=low, stop=start + slack + len(clip),
        always_2d=True, dtype="float32",
    )
    window = window.mean(axis=1)
    for shift in sorted(range(-slack, slack + 1), key=abs):
        at = start + shift - low
        fits = at >= 0 and at + len(clip) <= len(window)
        if fits and np.allclose(clip, window[at : at + len(clip)], atol=1e-3):
            return start + shift, start + shift + len(clip)
    return None


def _bake(window: np.ndarray, effects: dict) -> np.ndarray:
    """Apply effects at the mixer's rate: the pitch shifter sounds different at 48 kHz."""
    factor = SAMPLE_RATE // SR
    low = resample_poly(window, 1, factor).astype(np.float32)
    return resample_poly(apply_region_effects(low, SR, **effects), factor, 1)


def _voice_region(
    item: PlacedSegment,
    name: str,
    project_dir: Path,
    stems: dict[str, Stem],
    audio: _AudioFolder,
    warnings: list[str],
    notes: dict[str, list[str]],
) -> Region | None:
    """`notes` collects per-clip problems that are reported once for all clips."""
    take = _take_of(item, stems)
    source = None
    if take is not None and (project_dir / take.file).is_file():
        path = project_dir / take.file
        source, samples = audio.file(path, f"take-{take.id}")
        first, last, rate = _window(path, item.segment.start_s, item.segment.end_s)
        if last > first and item.clip_path.is_file():
            found = _find_clip(item.clip_path, path, first, last, rate)
            if found is None:
                notes.setdefault(_STALE_CLIP, []).append(item.line_id)
            else:
                first, last = found
        start = min(round(first * SAMPLE_RATE / rate), source.frames)
        end = min(round(last * SAMPLE_RATE / rate), source.frames)
        if end <= start:
            source = None
    if source is None:
        if not item.clip_path.is_file():
            warnings.append(f"{item.line_id}: no audio found, left out")
            return None
        source, samples = audio.file(item.clip_path, f"line-{item.seg_id}")
        start, end = 0, source.frames
        if not source.frames:
            # Ardour aborts on a zero-length region.
            warnings.append(f"{item.line_id}: the cut is empty, left out")
            return None
        if item.segment is not None:
            notes.setdefault(_MISSING_TAKE, []).append(item.line_id)

    fx = item.fx or {}
    speed = float(fx.get("speed", 1.0) or 1.0)
    baked = {
        "speed": speed,
        "pitch_cents": int(fx.get("pitch_cents", 0)),
        "reverb_mix": float(fx.get("reverb_mix", 0.0)),
        "dereverb": bool(fx.get("dereverb", False)),
    }
    if speed != 1.0 or baked["pitch_cents"] or baked["reverb_mix"] > 0 or baked["dereverb"]:
        window = np.array(samples[start:end])
        source, _ = audio.add(
            ("fx", item.stem_id, item.seg_id),
            f"fx-{item.seg_id}",
            lambda: _bake(window, baked),
        )
        start, end = 0, source.frames

    length = end - start
    # The mixer fades before it changes speed, so a fade shrinks with the clip.
    fade_in, fade_out = (
        min(length, _samples(float(fx.get(key, 0.0)) / speed))
        for key in ("fade_in_s", "fade_out_s")
    )
    return Region(
        name,
        source,
        position=_samples(max(0.0, item.position_s)),
        start=start,
        length=length,
        gain=_db(float(fx.get("gain_db", 0.0))),
        fade_in=fade_in,
        fade_out=fade_out,
        muted=not fx.get("enabled", True),
    )


def _duck_curve(timeline: Timeline, warnings: list[str]) -> np.ndarray:
    """The gain the mixer applies under speech, at its own sample rate."""
    dialogue = np.zeros(max(1, int(timeline.total_s * SR)), dtype=np.float32)
    for item in timeline.segments:
        if not item.clip_path.is_file() or (item.fx and not item.fx.get("enabled", True)):
            continue
        clip = load_segment_clip(item.clip_path, item.fx, SR, item.line_id, warnings)
        _place(dialogue, clip, item.position_s, sample_rate=SR)
    return _duck_envelope(_speech_envelope(dialogue, SR))


def _envelope(duck: np.ndarray, position: int, length: int) -> list[tuple[int, float]]:
    """Breakpoints reproducing `duck` under a region; empty when it never dips."""
    step = SAMPLE_RATE // SR
    first = position // step
    window = duck[first : first + max(1, length // step)]
    window = np.pad(window, (0, max(1, length // step) - len(window)), constant_values=1.0)
    if np.all(window == 1.0):
        return []
    points = [(0, float(window[0]))]
    for change in np.nonzero(np.diff(window))[0] + 1:
        # Two points one sample apart keep the mixer's step a step.
        at = int(change) * step
        points.append((at - 1, float(window[change - 1])))
        points.append((at, float(window[change])))
    if points[-1][0] < length:
        points.append((length, float(window[-1])))
    return points


def _cue_tracks(
    project: Project,
    timeline: Timeline,
    sfx_lookup,
    audio: _AudioFolder,
    warnings: list[str],
) -> dict[str, list[Region]]:
    lanes: dict[str, list[Region]] = {"Music": [], "SFX": []}
    duck: np.ndarray | None = None
    total = _samples(timeline.total_s)
    for cue in project.cues:
        item = sfx_lookup(cue.sfx_id)
        if item is None:
            warnings.append(f"missing SFX for cue {cue.name} ({cue.sfx_id})")
            continue
        path = Path(item.path)
        if not path.is_file():
            warnings.append(f"SFX file missing for cue {cue.name}: {path}")
            continue

        def load(path=path, kind=cue.filter):
            samples = _load_audio(path, SAMPLE_RATE)
            if kind == "none":
                return samples
            return _telephone(samples, SAMPLE_RATE) * (0.8 if kind == "radio" else 1.0)

        suffix = "" if cue.filter == "none" else f"-{cue.filter}"
        try:
            source, _ = audio.add(("cue", path, cue.filter), f"{path.stem}{suffix}", load)
        except Exception as exc:
            warnings.append(f"could not decode {cue.name}: {exc}")
            continue

        anchor, limit = cue_window(cue, project, timeline)
        one_shot = cue.kind == "one_shot"
        needed = source.frames if one_shot else max(0, _samples(limit - anchor))
        if needed <= 0 or anchor >= timeline.total_s or source.frames == 0:
            warnings.append(cue_skip_reason(cue, anchor, limit, timeline.total_s))
            continue
        if not one_shot and not cue.loop:
            needed = min(needed, source.frames)
        position = _samples(max(0.0, anchor))
        needed = min(needed, total - position)
        if cue.duck and not one_shot and duck is None:
            duck = _duck_curve(timeline, warnings)

        done, repeat = 0, 1
        while done < needed:
            length = min(source.frames, needed - done)
            region = Region(
                cue.name if repeat == 1 else f"{cue.name} ({repeat})",
                source,
                position=position + done,
                length=length,
                gain=_db(cue.gain_db),
            )
            if cue.duck and not one_shot:
                region.envelope = _envelope(duck, region.position, length)
            lanes["Music" if cue.kind == "music" else "SFX"].append(region)
            done += length
            repeat += 1
    return lanes


def _region_name(speaker: str, line_id: str, text: str, number: int) -> str:
    text = " ".join(text.split())
    if len(text) > _TEXT_LIMIT:
        text = text[:_TEXT_LIMIT].rstrip() + "…"
    suffix = f" ({number})" if number > 1 else ""
    return f'{speaker} {line_id} – "{text}"{suffix}'


def _library(
    project: Project,
    project_dir: Path,
    audio: _AudioFolder,
    warnings: list[str],
) -> list[Region]:
    """Every take of every stem, available but not on the timeline.

    Stems with nothing placed are included too: their lines can only be added
    by hand, from these.
    """
    regions = []
    for stem in project.stems:
        for number, take in enumerate(stem.takes, 1):
            path = project_dir / take.file
            if not path.is_file():
                continue
            try:
                source, _ = audio.file(path, f"take-{take.id}")
            except Exception as exc:
                warnings.append(f"could not decode take {take.id}: {exc}")
                continue
            vocals = " vocals" if take.vocal_isolated else ""
            regions.append(
                Region(
                    f"{stem.speaker} {stem.id} T{number} {take.engine}{vocals}",
                    source,
                    length=source.frames,
                )
            )
    return regions


def _new_folder(parent: Path, title: str, now: datetime) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^\w-]+", "_", title).strip("_")[:60] or "drama"
    base = f"{slug}-{now:%Y%m%d-%H%M%S}"
    folder, number = parent / base, 2
    while True:
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            folder = parent / f"{base}-{number}"
            number += 1


def export_ardour(
    project: Project, project_dir: Path, sfx_lookup, now: datetime | None = None
) -> dict:
    """Write a new session under `<project>/export/ardour/` and describe it.

    An earlier export is never touched: the user may have edited it.
    """
    folder = _new_folder(project_dir / "export" / "ardour", project.title, now or datetime.now())
    try:
        return _export(project, project_dir, sfx_lookup, folder)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _export(project: Project, project_dir: Path, sfx_lookup, folder: Path) -> dict:
    audio_dir = folder / "interchange" / folder.name / "audiofiles"
    audio_dir.mkdir(parents=True)
    audio = _AudioFolder(audio_dir)
    warnings: list[str] = []
    # The mixer's own "missing line clip" notes are dropped: a take can stand in
    # for a missing clip here, and what is really left out is reported below.
    timeline = plan_timeline(project, project_dir, [])

    stems = {stem.id: stem for stem in project.stems}
    lines = {line.id: line for line in project.script.iter_lines()}
    by_speaker: dict[str, list[Region]] = {}
    exported: list[PlacedSegment] = []
    seen: Counter[str] = Counter()
    notes: dict[str, list[str]] = {}
    scene_starts: dict[int, int] = {}
    for item in timeline.segments:
        line = lines.get(item.line_id)
        speaker = line.speaker if line else _UNASSIGNED
        seen[item.line_id] += 1
        name = _region_name(speaker, item.line_id, line.text if line else "", seen[item.line_id])
        try:
            region = _voice_region(item, name, project_dir, stems, audio, warnings, notes)
        except Exception as exc:
            warnings.append(f"{item.line_id}: could not read audio, left out ({exc})")
            continue
        if region is None:
            continue
        by_speaker.setdefault(speaker, []).append(region)
        exported.append(item)
        if line is not None:
            scene_starts[line.scene] = min(
                region.position, scene_starts.get(line.scene, region.position)
            )

    sheeted = {item.line_id for item in timeline.segments}
    uncut = [line_id for line_id in lines if line_id not in sheeted]
    if uncut:
        notes["no saved cut, so not on the timeline (any takes are in the source list)"] = uncut
    for problem, found in notes.items():
        ids = list(dict.fromkeys(found))
        more = f" and {len(ids) - _LISTED} more" if len(ids) > _LISTED else ""
        warnings.append(f"{problem}: {', '.join(ids[:_LISTED])}{more}")

    cues = _cue_tracks(project, timeline, sfx_lookup, audio, warnings)
    if not exported and not any(cues.values()):
        raise ValueError("nothing to export: there are no cut clips or playable cues yet")

    order = list(dict.fromkeys([line.speaker for line in lines.values()] + [_UNASSIGNED]))
    taken = {"Music", "SFX"}
    tracks = [
        Track(track_name(speaker, taken), "Dialogue", by_speaker[speaker])
        for speaker in order
        if speaker in by_speaker
    ]
    tracks += [Track(lane, lane, cues[lane]) for lane in ("Music", "SFX")]

    if project.stage and project.stage.enabled and spatial.staged_scenes(project.stage):
        warnings.append("spatial staging is not exported; staged scenes are dry")
    reverb = project.settings.master_reverb
    if reverb.enabled and reverb.ir_path:
        warnings.append("master reverb is not exported; add it on the Ardour master bus")

    end = max(
        [_samples(timeline.total_s)]
        + [r.position + r.length for track in tracks for r in track.regions]
    )
    markers = [
        (scene.heading or f"Scene {scene.id}", scene_starts[scene.id])
        for scene in project.script.scenes
        if scene.id in scene_starts
    ]
    session = Session(
        folder.name,
        tracks,
        markers,
        end,
        _library(project, project_dir, audio, warnings),
    )
    session_file = write_session(session, folder)
    return {
        "folder": folder.relative_to(project_dir).as_posix(),
        "session_file": session_file.relative_to(project_dir).as_posix(),
        "display_path": str(folder.resolve()),
        "tracks": len(tracks),
        "regions": sum(len(track.regions) for track in tracks),
        "warnings": warnings,
    }
