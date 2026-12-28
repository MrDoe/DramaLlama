from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt

from .models import AlignedLine, Cue, MixResult, Project

SR = 24000
TAIL_S = 2.0
# The SFX bed has no Ambisonic representation of its own. Fold it into the
# omni (W) channel of the Ambisonic *export* at this gain so cues are audible
# there; the stereo mix keeps its existing separate effects sum unchanged.
SFX_AMBISONIC_GAIN = 0.8


def _apply_master_reverb(mix, project_dir: Path, cfg, sr: int, warnings: list[str]):
    """Convolve the finished stereo mix with an impulse response.

    The room sim is limited to its 32768-sample history by SAF, so a long tail
    has to be a post-mix effect. The IR is truncated to TAIL_S (the slack the
    mix already carries after the last line), which keeps the master and the
    Ambisonic export the same length. Any failure degrades to the dry mix with
    a warning — reverb must never break a render.
    """
    if not cfg.enabled or not cfg.ir_path:
        return mix
    try:
        ir_path = (project_dir / cfg.ir_path).resolve()
        ir_path.relative_to(project_dir.resolve())
    except (ValueError, TypeError):
        warnings.append("master reverb: IR path must be inside the project")
        return mix
    if not ir_path.is_file():
        warnings.append(f"master reverb: IR file not found ({cfg.ir_path})")
        return mix
    try:
        data, ir_sr = sf.read(str(ir_path), always_2d=True, dtype="float32")
    except Exception as exc:
        warnings.append(f"master reverb: could not read IR ({exc})")
        return mix

    limit = int(TAIL_S * sr)
    # The input is still at the IR's own rate, so cap it in those samples.
    ir_limit = int(TAIL_S * ir_sr)
    if data.shape[0] > ir_limit:
        data = data[:ir_limit]
        warnings.append(f"master reverb: IR truncated to {TAIL_S:g}s")
    if int(ir_sr) != sr:
        try:
            data = np.stack(
                [resample_poly(data[:, index], sr, int(ir_sr)) for index in range(data.shape[1])],
                axis=1,
            )[:limit]
        except Exception as exc:
            warnings.append(f"master reverb: IR resample failed ({exc})")
            return mix

    # Normalise by IR energy (not the sum of samples — a dense, zero-mean IR
    # would otherwise be scaled almost to silence). An impulse IR passes the
    # mix through unchanged; a decaying IR gives a diffuse tail.
    norm = 1.0 / max(1e-6, float(np.sqrt(np.square(data).sum())))
    wet = np.zeros_like(mix)
    try:
        if mix.ndim == 1:
            wet = fftconvolve(mix, data[:, 0] * norm)[: mix.shape[0]]
        else:
            for channel in range(mix.shape[0]):
                ir = data[:, min(channel, data.shape[1] - 1)] * norm
                wet[channel] = fftconvolve(mix[channel], ir)[: mix.shape[1]]
    except Exception as exc:
        warnings.append(f"master reverb: convolution failed ({exc})")
        return mix
    return mix * (1.0 - float(cfg.wet)) + wet * float(cfg.wet)


def _load_audio(path: Path, sample_rate: int = SR) -> np.ndarray:
    try:
        data, original = sf.read(str(path), always_2d=True, dtype="float32")
        mono = data.mean(axis=1)
        if int(original) != sample_rate:
            mono = resample_poly(mono, sample_rate, int(original)).astype(np.float32)
        return mono.astype(np.float32)
    except Exception:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-",
            ],
            capture_output=True,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode("utf-8", errors="replace")[:300])
        return np.frombuffer(result.stdout, dtype=np.float32).copy()


def _db(value: float) -> float:
    return float(10 ** (value / 20.0))


def _highpass(samples: np.ndarray, cutoff: float = 80.0, sample_rate: int = SR) -> np.ndarray:
    sos = butter(2, cutoff / (sample_rate / 2), btype="highpass", output="sos")
    return sosfilt(sos, samples).astype(np.float32)


def _telephone(samples: np.ndarray, sample_rate: int = SR) -> np.ndarray:
    sos = butter(4, [300 / (sample_rate / 2), 3400 / (sample_rate / 2)], btype="bandpass", output="sos")
    return np.tanh(sosfilt(sos, samples) * 1.5).astype(np.float32) * 0.85


def _place(
    buffer: np.ndarray,
    clip: np.ndarray,
    start_s: float,
    gain: float = 1.0,
    sample_rate: int = SR,
) -> None:
    start = max(0, round(start_s * sample_rate))
    if start >= len(buffer) or clip.size == 0:
        return
    length = min(len(clip), len(buffer) - start)
    buffer[start : start + length] += clip[:length] * gain


def _place_stereo(
    buffer: np.ndarray,
    clip: np.ndarray,
    start_s: float,
    gain: float = 1.0,
    sample_rate: int = SR,
) -> None:
    """Additively place a (2, n) or (n,) clip into a (2, N) buffer."""
    start = max(0, round(start_s * sample_rate))
    if start >= buffer.shape[1] or clip.size == 0:
        return
    if clip.ndim == 1:
        clip = np.stack([clip, clip])
    length = min(clip.shape[1], buffer.shape[1] - start)
    buffer[:, start : start + length] += clip[:, :length] * gain


def _speech_envelope(dialogue: np.ndarray, sample_rate: int = SR) -> np.ndarray:
    if dialogue.size == 0:
        return np.ones(0, dtype=np.float32)
    frame = max(1, int(0.05 * sample_rate))
    padded = np.pad(dialogue, (0, (-len(dialogue)) % frame))
    rms = np.sqrt(np.mean(padded.reshape(-1, frame) ** 2, axis=1))
    threshold = max(0.0025, float(rms.max()) * 0.02)
    mask = (rms > threshold).astype(np.float32)
    smooth = np.convolve(mask, np.ones(5) / 5, mode="same")
    expanded = np.repeat(smooth, frame)[: len(dialogue)]
    return expanded.astype(np.float32)


def _duck_envelope(speech: np.ndarray, depth_db: float = 4.5) -> np.ndarray:
    duck = _db(-depth_db)
    return (1.0 - (1.0 - duck) * speech).astype(np.float32)


# ------------------------------------------------------------------- spatial


def _scene_bounds(line_by_id, segments, durations) -> dict[int, tuple[float, float]]:
    """First start and last end of every scene that has placed segments."""
    bounds: dict[int, tuple[float, float]] = {}
    for seg_id, line_id, clip_path, pos, _fx in segments:
        line = line_by_id.get(line_id)
        if line is None:
            continue
        end = pos + durations.get(seg_id, 0.0)
        current = bounds.get(line.scene)
        if current is None:
            bounds[line.scene] = (pos, end)
        else:
            bounds[line.scene] = (min(current[0], pos), max(current[1], end))
    return bounds


def _first_stage(stage):
    """Any staged scene: enough to build a decoder-only room instance."""
    for key in sorted(stage.scenes):
        scene = stage.scenes[key]
        if scene.actors:
            return scene
    return next(iter(stage.scenes.values()), None)


def _render_staged_scenes(stage, tracks, scene_bounds, sr, total, spatial_render):
    """Render every staged scene into one Ambisonic timeline.

    Returns (bed, extra) where bed is (n_sh, total) ACN/N3D and extra is the
    centred dry contribution of actors blended out of the room. The bed is also
    what the Ambisonic export writes: rebuilding it per scene for the export
    instead would put each scene back at the end of the previous one whenever
    two scenes' tails overlap.
    """
    order = int(stage.order)
    bed = np.zeros((spatial_render.sh_channels(order), total), dtype=np.float32)
    extra = np.zeros(total, dtype=np.float32)

    for scene_id in spatial_render.staged_scenes(stage):
        scene = stage.scenes.get(str(scene_id))
        span = scene_bounds.get(scene_id)
        if scene is None or span is None:
            continue  # staged but nothing was placed in it

        speakers = [actor.speaker for actor in scene.actors]
        rows = [tracks.get((scene_id, speaker)) for speaker in speakers]
        if not any(row is not None for row in rows):
            continue

        length = max(row.size for row in rows if row is not None)
        sources = np.zeros((len(speakers), length), dtype=np.float32)
        for index, row in enumerate(rows):
            if row is not None:
                sources[index, : row.size] = row

        with spatial_render.RoomSimulator(scene, sr, order) as sim:
            scene_bed, scene_dry = spatial_render.render_scene(
                sim, scene, sources, speakers, span[0]
            )

        start = round(span[0] * sr)
        take = min(scene_bed.shape[1], total - start)
        if take <= 0:
            continue
        bed[:, start : start + take] += scene_bed[:, :take]
        extra[start : start + take] += scene_dry[:take]

    return bed, extra


def _write_ambisonic_master(path, bed, stage, sr, spatial_render, block: int = 1 << 15):
    """Write the summed Ambisonic timeline out as one ACN/SN3D (AmbiX) master.

    Takes the very array the stereo decode used, so the file is the length of
    the mix by construction and every scene sits where the mix puts it. The
    earlier version re-stitched the per-scene beds here and got both wrong:
    appended end to end they landed late in the timeline whenever a tail reached
    into the next scene, and a two-scene corridor mix came out 1.98 s longer than
    the stereo master.

    Converted and written in blocks, because N3D to SN3D needs a scratch copy and
    a 10-minute third-order master is well over a gigabyte. Unstaged scenes and
    the SFX bed have no Ambisonic representation and read as silence.
    """
    n_sh = spatial_render.sh_channels(stage.order)
    scene = _first_stage(stage)
    if scene is None or bed.shape[0] != n_sh or bed.shape[1] == 0:
        return None

    total = bed.shape[1]
    try:
        with (
            spatial_render.RoomSimulator(scene, sr, int(stage.order)) as sim,
            sf.SoundFile(
                str(path), "w", samplerate=sr, channels=n_sh, subtype="PCM_24", format="WAV"
            ) as handle,
        ):
            for left in range(0, total, block):
                # to_sn3d is a static per-channel scaling, so block boundaries
                # cannot change the result.
                handle.write(sim.to_sn3d(bed[:, left : left + block]).T)
    except Exception:
        path.unlink(missing_ok=True)
        return None
    # MixResult paths are project-relative, like the stereo master's.
    return f"mix/{path.name}"


@dataclass
class PlacedSegment:
    """One cut region where the mix puts it. `fx` is None for legacy sheets."""

    seg_id: str
    line_id: str
    clip_path: Path
    position_s: float
    duration_s: float
    fx: dict | None
    stem_id: str | None = None
    segment: AlignedLine | None = None


@dataclass
class Timeline:
    segments: list[PlacedSegment]
    line_starts: dict[str, float]
    scene_end: dict[int, float]
    total_s: float


def plan_timeline(
    project: Project,
    project_dir: Path,
    warnings: list[str],
    only_scene: int | None = None,
) -> Timeline:
    """Where every line clip sits. The mix and the exporters share this."""
    pause = project.settings.pause_ms / 1000.0
    scene_gap = project.settings.scene_gap_ms / 1000.0
    lines = project.script.iter_lines()
    line_by_id = {line.id: line for line in lines}

    # Legacy alignments store position_s=None for "script order". Older
    # builds seeded a per-stem cursor from 0 so every stem's first line sat
    # at 0 (overlap). Derive the correct global script-order cursor here:
    # Viktoria 1, Andreas 1, Grandmother 1, Viktoria 2, etc.
    _script_positions: dict[str, float] = {}
    if project.alignments:
        # A cut sheet whose positions are per-stem cursors would stack the scenes,
        # so repair the view first: `None` means script order, and that is what the
        # legacy numbers were standing in for.
        import copy

        from .cuts import layout_script_order, repair_per_stem_positions

        _project_view = copy.deepcopy(project)
        _repaired = repair_per_stem_positions(_project_view)
        if _repaired or any(
            seg.position_s is None
            for alignment in _project_view.alignments.values()
            for seg in alignment.lines
        ):
            layout_script_order(_project_view, overwrite_positions=False)
            for alignment in _project_view.alignments.values():
                for seg in alignment.lines:
                    if seg.position_s is not None:
                        _script_positions.setdefault(seg.line_id, seg.position_s)
        project = _project_view

    # Freeform: placement comes from alignment segments when available.
    # Effects carry per-region fade/volume/speed/pitch/reverb/dereverb.
    segments: list[PlacedSegment] = []
    if project.alignments:
        for stem_id, alignment in project.alignments.items():
            for seg in alignment.lines:
                seg_id = seg.id or seg.line_id
                clip_path = project_dir / "lines" / f"{seg_id}.wav"
                if not clip_path.exists():
                    # Fall back to legacy line_id filename.
                    alt = project_dir / "lines" / f"{seg.line_id}.wav"
                    if alt.exists():
                        clip_path = alt
                pos = seg.position_s
                if pos is None:
                    pos = _script_positions.get(seg.line_id)
                if pos is None:
                    pos = 0.0
                fx = {
                    "gain_db": float(seg.gain_db or 0.0),
                    "fade_in_s": float(seg.fade_in_s or 0.0),
                    "fade_out_s": float(seg.fade_out_s or 0.0),
                    "speed": float(seg.speed or 1.0),
                    "pitch_cents": int(seg.pitch_cents or 0),
                    "reverb_mix": float(seg.reverb_mix or 0.0),
                    "dereverb": bool(seg.dereverb),
                    "enabled": bool(getattr(seg, "enabled", True)),
                }
                segments.append(
                    PlacedSegment(
                        seg_id, seg.line_id, clip_path, float(pos), 0.0, fx, stem_id, seg
                    )
                )
    else:
        # Legacy: script order + cut durations.
        cursor = 0.0
        previous_scene: int | None = None
        for line in lines:
            if previous_scene is not None and line.scene != previous_scene:
                cursor += scene_gap
            clip_path = project_dir / "lines" / f"{line.id}.wav"
            if clip_path.exists():
                info = sf.info(str(clip_path))
                duration = float(info.frames) / float(info.samplerate)
            else:
                duration = 0.0
                warnings.append(f"missing line clip for {line.id} ({line.speaker})")
            segments.append(PlacedSegment(line.id, line.id, clip_path, cursor, 0.0, None))
            cursor += duration + pause
            previous_scene = line.scene

    if only_scene is not None:
        # A scene audition is the scene, not the play it sits in. Keep its
        # segments and rebase them so sample 0 is the scene's first sound;
        # the Stage transport's playhead is scene-relative.
        scene_line_ids = {line.id for line in lines if line.scene == only_scene}
        segments = [item for item in segments if item.line_id in scene_line_ids]
        if segments:
            offset = min(item.position_s for item in segments)
            for item in segments:
                item.position_s -= offset

    # line_starts: first segment position per line; scene_end: max end per scene.
    # Stagger same-line segments left-to-right so sub-clips don't overlap
    # (legacy aligned lines for one line share a position).
    line_starts: dict[str, float] = {}
    scene_end: dict[int, float] = {}
    _seen_lines: dict[str, float] = {}
    max_end = 0.0
    for item in segments:
        line = line_by_id.get(item.line_id)
        rate = max(0.1, float((item.fx or {}).get("speed", 1.0) or 1.0))
        dur = 0.0
        if item.clip_path.exists():
            try:
                info = sf.info(str(item.clip_path))
                dur = (float(info.frames) / float(info.samplerate)) / rate
            except Exception:
                dur = 0.0
        else:
            warnings.append(
                f"missing line clip for {item.line_id} ({line.speaker if line else ''})"
            )
        # For segments beyond the first for this line, shift by the running
        # cursor of previous segments (they belong adjacent, not overlapped).
        if item.line_id in _seen_lines:
            item.position_s = max(item.position_s, _seen_lines[item.line_id])
        item.duration_s = dur
        end = item.position_s + dur
        _seen_lines[item.line_id] = end
        max_end = max(max_end, end)
        if item.line_id not in line_starts or item.position_s < line_starts[item.line_id]:
            line_starts[item.line_id] = item.position_s
        if line is not None:
            scene_end[line.scene] = max(scene_end.get(line.scene, 0.0), end)

    total_s = max_end + TAIL_S if segments else TAIL_S
    return Timeline(segments, line_starts, scene_end, total_s)


def cue_window(cue: Cue, project: Project, timeline: Timeline) -> tuple[float, float]:
    """(start, limit) of a cue on the timeline; beds and music end at `limit`."""
    if cue.position_s is not None:
        # Freeform: the cue's own slot, bounded by its own end or the
        # timeline. No scene is involved, so a score can span the play and a
        # bed dragged to the last scene stays where it was put.
        limit = timeline.total_s
        if cue.end_s is not None:
            limit = min(timeline.total_s, float(cue.end_s))
        return float(cue.position_s), limit
    anchor = timeline.line_starts.get(cue.anchor_line_id, 0.0) + cue.offset_s
    scenes = project.script.scenes
    scene = next(
        (line.scene for line in project.script.iter_lines() if line.id == cue.anchor_line_id),
        scenes[-1].id if scenes else 0,
    )
    return anchor, timeline.scene_end.get(scene, timeline.total_s)


def cue_skip_reason(cue: Cue, anchor: float, limit: float, total_s: float) -> str:
    """Why a cue cannot be heard.

    A cue that cannot be heard is a mistake the user made, and this used to
    report a successful mix. The two cases read differently — past the end of
    the play, versus past the end of the range the cue is allowed to occupy
    (its scene, when anchored).
    """
    if anchor >= total_s:
        reason = f"it starts at {anchor:.1f}s, after the end of the mix ({total_s:.1f}s)"
    else:
        reason = (
            f"it starts at {anchor:.1f}s, past the end of the "
            f"{'scene it is anchored to' if cue.position_s is None else 'range it was given'}"
            f" ({limit:.1f}s)"
        )
    return f"cue {cue.name} is not in the mix: {reason}"


def load_segment_clip(
    clip_path: Path, fx: dict | None, sr: int, line_id: str, warnings: list[str]
) -> np.ndarray:
    """A line clip as the mix hears it: decoded at `sr` with its effects."""
    from .audio import apply_region_effects

    clip = _load_audio(clip_path, sr)
    if fx:
        try:
            clip = apply_region_effects(
                clip, sr,
                gain_db=float(fx.get("gain_db", 0.0)),
                fade_in_s=float(fx.get("fade_in_s", 0.0)),
                fade_out_s=float(fx.get("fade_out_s", 0.0)),
                speed=float(fx.get("speed", 1.0)),
                pitch_cents=int(fx.get("pitch_cents", 0)),
                reverb_mix=float(fx.get("reverb_mix", 0.0)),
                dereverb=bool(fx.get("dereverb", False)),
            )
        except Exception as exc:
            warnings.append(f"region effects failed for {line_id}: {exc}")
    return clip


def build_mix(
    project: Project,
    project_dir: Path,
    sfx_lookup,
    name: str = "master",
    only_scene: int | None = None,
) -> MixResult:
    """Assemble the master mix.

    `name` selects the output filenames inside `mix/`; the Stage step uses a
    per-scene name so a preview never overwrites the real master.

    `only_scene` keeps one scene's segments and rebases them to start at 0.
    That is what a scene audition needs: the Stage board samples motion paths
    on a scene-relative clock, so a full-length file would make every scene
    after the first move at the wrong time.
    """
    warnings: list[str] = []
    lines = project.script.iter_lines()
    line_by_id = {line.id: line for line in lines}
    timeline = plan_timeline(project, project_dir, warnings, only_scene)
    segments = [
        (seg.seg_id, seg.line_id, seg.clip_path, seg.position_s, seg.fx)
        for seg in timeline.segments
    ]
    durations = {seg.seg_id: seg.duration_s for seg in timeline.segments}
    total_s = timeline.total_s

    # Spatial staging is opt-in per project and per scene. A project with
    # staging enabled but no native renderer falls back to the dry mono mix and
    # says so, rather than failing the job.
    from . import spatial as spatial_render

    stage = project.stage
    staged = set(spatial_render.staged_scenes(stage)) if stage and stage.enabled else set()
    spatial_on = bool(staged) and spatial_render.available()
    if staged and not spatial_on:
        warnings.append("spatial staging enabled but the renderer library is missing; mixed dry")
        staged = set()

    sr = int(project.settings.spatial_sample_rate) if spatial_on else SR
    total = max(1, int(total_s * sr))
    tail_pad = min(stage.tail_s, spatial_render.max_tail_s(sr)) if spatial_on else 0.0

    # A staged scene renders as a unit: its own room, its own source list, its
    # own zero-padded tail. Everything is gathered relative to the scene start
    # and written back at the scene's timeline offset.
    scene_bounds = _scene_bounds(line_by_id, segments, durations)
    bed: np.ndarray | None = None
    dialogue = np.zeros(total, dtype=np.float32)

    if spatial_on:
        # Per (scene, speaker) timelines, in samples relative to scene start.
        # Only speakers that actually have an actor slot get a track; anything
        # else stays in the centre dialogue so nothing silently disappears.
        cast: dict[int, set[str]] = {
            scene_id: {actor.speaker for actor in stage.scenes[str(scene_id)].actors}
            for scene_id in staged
            if str(scene_id) in stage.scenes
        }
        tracks: dict[tuple[int, str], np.ndarray] = {}
        pending: list[tuple[int, str, np.ndarray, float]] = []
    else:
        cast = {}
        tracks = {}
        pending = []

    # Place every enabled segment clip at its (freeform) position.
    # Disabled segments keep their slot (timing) but stay silent.
    for seg_id, line_id, clip_path, pos, fx in segments:
        if not clip_path.exists():
            continue
        if fx is not None and not fx.get("enabled", True):
            continue
        clip = load_segment_clip(clip_path, fx, sr, line_id, warnings)

        line = line_by_id.get(line_id)
        scene = line.scene if line is not None else None
        if scene is not None and scene in staged and line.speaker in cast.get(scene, set()):
            # Staged speech joins its scene's per-speaker track instead of the
            # mono sum; the room renderer replaces the panning it used to get.
            key = (scene, line.speaker)
            if key not in tracks:
                span = scene_bounds[scene]
                size = round((span[1] - span[0] + tail_pad) * sr)
                tracks[key] = np.zeros(max(1, size), dtype=np.float32)
            pending.append((scene, line.speaker, clip, pos))
        else:
            _place(dialogue, clip, pos, sample_rate=sr)

    if spatial_on:
        for scene, speaker, clip, pos in pending:
            span = scene_bounds[scene]
            _place(tracks[(scene, speaker)], clip, pos - span[0], sample_rate=sr)
        dialogue = _highpass(dialogue, 80.0, sr)
        try:
            bed, extra = _render_staged_scenes(
                stage, tracks, scene_bounds, sr, total, spatial_render
            )
        except spatial_render.SpatialUnavailable as exc:
            # Never lose lines to a renderer failure: fold the staged tracks back
            # into the centre and mix the project dry.
            warnings.append(f"spatial render failed ({exc}); mixed dry")
            bed = None
            for (scene, _speaker), buffer in tracks.items():
                span = scene_bounds[scene]
                _place(dialogue, buffer, span[0], sample_rate=sr)
        else:
            dialogue += extra

    # Duck under everything the listener hears, spatial bed included. The W
    # channel is the omni component, so it is the right thing to envelope.
    speech_source = dialogue if bed is None else dialogue + bed[0]
    speech = _speech_envelope(speech_source, sr)
    duck = _duck_envelope(speech)

    effects = np.zeros(total, dtype=np.float32)
    cue_count = 0
    for cue in project.cues:
        item = sfx_lookup(cue.sfx_id)
        if item is None:
            warnings.append(f"missing SFX for cue {cue.name} ({cue.sfx_id})")
            continue
        path = Path(item.path)
        if not path.exists():
            warnings.append(f"SFX file missing for cue {cue.name}: {path}")
            continue
        try:
            source = _load_audio(path, sr)
        except Exception as exc:
            warnings.append(f"could not decode {cue.name}: {exc}")
            continue

        anchor, limit = cue_window(cue, project, timeline)
        if cue.kind == "one_shot":
            needed = len(source)
        else:
            needed = max(0, int((limit - anchor) * sr))
        if needed <= 0 or anchor >= total_s:
            warnings.append(cue_skip_reason(cue, anchor, limit, total_s))
            continue
        if cue.kind != "one_shot":
            if cue.loop:
                source = np.tile(source, int(np.ceil(needed / max(1, len(source)))))
            source = source[:needed]
        if cue.filter == "telephone":
            source = _telephone(source, sr)
        elif cue.filter == "radio":
            source = _telephone(source, sr) * 0.8
        gain = _db(cue.gain_db)
        if cue.duck and cue.kind != "one_shot":
            start = max(0, int(anchor * sr))
            segment = duck[start : start + len(source)]
            if len(segment) < len(source):
                segment = np.pad(segment, (0, len(source) - len(segment)), constant_values=1.0)
            source = source * segment
        _place(effects, source, anchor, gain, sr)
        cue_count += 1

    if bed is None:
        mix = dialogue + effects
    else:
        # Decode the summed Ambisonic timeline once, then fold in the centre
        # material and the (still non-spatial) effects bed.
        with spatial_render.RoomSimulator(_first_stage(stage), sr, int(stage.order)) as decoder:
            dialogue_stereo = decoder.decode_stereo(bed)
        mix = np.zeros((2, total), dtype=np.float32)
        mix[0] = dialogue_stereo[0] + dialogue + effects
        mix[1] = dialogue_stereo[1] + dialogue + effects

    if project.settings.master_reverb.enabled:
        mix = _apply_master_reverb(
            mix, project_dir, project.settings.master_reverb, sr, warnings
        )

    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0:
        mix = mix * (0.89 / peak)

    mix_dir = project_dir / "mix"
    mix_dir.mkdir(parents=True, exist_ok=True)
    pre_path = mix_dir / (f"{name}_pre.wav" if bed is not None else f"{name}_24k.wav")
    # soundfile wants (frames, channels); the mix is (channels, frames).
    sf.write(str(pre_path), mix.T if mix.ndim == 2 else mix, sr, subtype="PCM_24")

    ambisonic_path: str | None = None
    if bed is not None and stage is not None and stage.export_ambisonic:
        # Add the SFX bed to a *copy* so the stereo decode above stays exactly
        # as it was. The W channel is the omni component, so a mono cue folded
        # in there reaches the Ambisonic master without changing the dialogue
        # image. Unstaged scenes remain silent there (no SH representation).
        ambisonic_bed = bed.copy()
        if effects.size:
            ambisonic_bed[0] += effects[: ambisonic_bed.shape[1]] * SFX_AMBISONIC_GAIN
        ambisonic_path = _write_ambisonic_master(
            mix_dir / f"{name}_ambisonic.wav", ambisonic_bed, stage, sr, spatial_render
        )
        if ambisonic_path is None:
            warnings.append("could not write the Ambisonic master")

    target = "-16" if project.settings.loudness_target == "podcast" else "-23"
    master = mix_dir / f"{name}.wav"
    mp3 = mix_dir / f"{name}.mp3"
    result = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(pre_path),
            "-af",
            f"loudnorm=I={target}:TP=-1.5:LRA=11",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(master),
        ],
        capture_output=True,
    )
    if result.returncode != 0:
        warnings.append(f"ffmpeg loudnorm failed; peak-normalised {sr // 1000} kHz master kept")
        master.write_bytes(pre_path.read_bytes())
        mp3_path = None
    else:
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(master), "-b:a", "320k", str(mp3)],
            capture_output=True,
        )
        mp3_path = str(mp3.relative_to(project_dir)) if result.returncode == 0 else None

    return MixResult(
        file=str(master.relative_to(project_dir)),
        mp3=mp3_path,
        duration_s=round(total_s, 2),
        loudness_target=f"{target} LUFS",
        line_count=len({lid for (_sid, lid, cp, _p, _fx) in segments if cp.exists()}),
        cue_count=cue_count,
        spatial=bed is not None,
        ambisonic=ambisonic_path,
        warnings=warnings,
    )
