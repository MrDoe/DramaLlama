from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config
from .aligner import WhisperAligner
from .ardour_export import export_ardour
from .config import DATA_DIR, PROJECTS_DIR
from .cuts import (
    freeze_legacy_cuts,
    pick_selected_take,
    remap_removed_cuts,
)
from .engines import REFERENCE_REQUIRED_ENGINES, engine_info
from .engines.cosyvoice_directions import classify_directions, local_llm_client
from .engines.fake import FakeEngine
from .engines.manager import EngineManager
from .engines.suno import CaptchaRequiredError, _convert_to_wav, _pick_vocal_stem
from .jobs import enqueue_vocal_extraction
from .llm import LLMError
from .mixer import build_mix
from .models import (
    AlignedLine,
    AlignmentResult,
    Character,
    Job,
    Line,
    Project,
    ReferenceRequest,
    RefVoice,
    RenderSegment,
    Stem,
    StemRenderRequest,
    SunoTrack,
    Take,
    utcnow,
)
from .refvoice import (
    ReferenceCancelled,
    ReferencePreparationError,
    prepare_reference,
)
from .settings import resolve_suno
from .sfx import SfxLibrary
from .stems import delivery_segments, join_line_texts
from .store import ProjectStore, slugify
from .suno import SunoBridge, SunoError
from .suno_lyrics import format_suno_lyrics
from .worker import Handler, JobCancelled, JobContext, PermanentJobError

#: Free VRAM a fresh load needs, in GB; anything unlisted needs 5.
_GPU_NEEDED_GB = {"breeze": 9.0, "cosyvoice": 2.5}

_MANAGER = EngineManager()
_STORE = ProjectStore(PROJECTS_DIR)
_SFX = SfxLibrary()


def demo_sleep(job: Job, ctx: JobContext) -> dict[str, Any]:
    seconds = float(job.payload.get("seconds", 2.0))
    steps = max(1, int(seconds * 5))
    for step in range(steps):
        ctx.check_cancelled()
        time.sleep(seconds / steps)
        ctx.progress((step + 1) / steps, f"slept {step + 1}/{steps}")
    return {"slept_s": seconds}


def demo_echo(job: Job, ctx: JobContext) -> dict[str, Any]:
    return {"echo": job.payload}


def fake_render_stem(job: Job, ctx: JobContext) -> dict[str, Any]:
    try:
        request = StemRenderRequest.model_validate(job.payload)
    except Exception as exc:
        raise PermanentJobError(f"invalid stem render payload: {exc}") from exc

    engine = FakeEngine()
    try:
        result = engine.render_stem(
            request,
            progress=lambda value, message: ctx.progress(value, message),
            cancelled=lambda: ctx.cancelled(),
        )
    except RuntimeError as exc:
        if "cancelled" in str(exc).lower():
            raise JobCancelled(str(exc)) from exc
        raise
    return result.model_dump(mode="json")


def _engine_name(project: Project) -> str:
    if project.default_engine:
        return project.default_engine
    return "breeze" if project.language == "en" else "chatterbox"


def _load_project(project_id: str) -> Project:
    try:
        return _STORE.get(project_id)
    except KeyError as exc:
        raise PermanentJobError(f"project {project_id!r} not found") from exc


def _gpu_free_gb() -> float | None:
    try:
        import torch

        free, _ = torch.cuda.mem_get_info()
        return free / 1e9
    except Exception:
        return None


def _require_gpu(engine_name: str) -> None:
    if engine_name in {"fake", "chatterbox", "suno"}:
        return
    if engine_name == "cosyvoice" and config.COSYVOICE_BACKEND.lower() == "cpu":
        return
    if _MANAGER.is_loaded(engine_name):
        # Resident already: rendering reuses the loaded model instead of
        # paying the load spike again, so the free-VRAM gate does not apply.
        return
    needed = _GPU_NEEDED_GB.get(engine_name, 5.0)
    free = _gpu_free_gb()
    if free is not None and free < needed:
        raise PermanentJobError(
            f"GPU busy: {free:.1f} GB free, need about {needed:.1f} GB for "
            f"{engine_name}. Unload other models and retry."
        )


def _lines_for_stem(project: Project, line_ids: list[str]) -> list[Line]:
    by_id = {
        line.id: line
        for scene in project.script.scenes
        for line in scene.lines
    }
    return [by_id[line_id] for line_id in line_ids if line_id in by_id]


def _freeze_legacy_cuts(
    alignment: AlignmentResult | None, fallback: Take | None
) -> None:
    """Back-compat wrapper around :func:`cuts.freeze_legacy_cuts`."""
    freeze_legacy_cuts(alignment, fallback)


def _remap_removed_cuts(
    alignment: AlignmentResult | None,
    removed: dict[str, Take],
    new_take: Take,
    directory: Path,
) -> None:
    """Back-compat wrapper: re-point cuts, failing clearly on missing audio."""
    try:
        remap_removed_cuts(alignment, removed, new_take, directory)
    except FileNotFoundError as exc:
        raise PermanentJobError(str(exc)) from exc


def _scene_heading(project: Project, scene_id: int) -> str:
    for scene in project.script.scenes:
        if scene.id == scene_id:
            return scene.heading
    return ""


@dataclass
class ResolvedReference:
    path: Path
    ref_text: str | None
    f0_hz: float | None


def _resolve_reference(
    character: Character, directory: Path, ref_voice_id: str | None
) -> ResolvedReference | None:
    """Resolve the reference wav and its matching transcript.

    ``ref_voice_id`` selects one of the character's named RefVoice entries;
    None means the default (legacy ``ref_file``). Returns None when the
    character has no usable reference instead of raising — callers decide
    whether that is an error (Breeze) or a fallback (Chatterbox default).
    """
    if ref_voice_id:
        entry = next(
            (item for item in character.references if item.id == ref_voice_id), None
        )
        if entry is None:
            raise PermanentJobError(
                f"unknown reference voice {ref_voice_id!r} for {character.name}"
            )
        candidate = directory / entry.file
        if not candidate.exists():
            raise PermanentJobError(f"reference file missing: {candidate}")
        return ResolvedReference(
            path=candidate,
            ref_text=entry.ref_text,
            f0_hz=entry.f0_hz,
        )
    if character.ref_file:
        candidate = directory / character.ref_file
        if candidate.exists():
            return ResolvedReference(
                path=candidate,
                ref_text=character.ref_text,
                f0_hz=character.f0_hz,
            )
    return None


def _save_job_result(
    project: Project, *, stem_id: str | None = None, alignment_key: str | None = None
) -> Project:
    """Merge this job's work into the current file instead of replacing it.

    A stem render runs for minutes. Writing back the copy it loaded at the start
    silently reverts anything the user did meanwhile, because project.json is
    one file and the last writer wins. Only the render-owned fields (takes and
    generated Suno lyrics) and the alignment this job actually produced are
    taken from our copy; reference/seed/Suno settings remain the fresh values.
    """
    def mutate(fresh: Project) -> None:
        if stem_id is not None:
            mine = next((item for item in project.stems if item.id == stem_id), None)
            if mine is not None:
                for item in fresh.stems:
                    if item.id == stem_id:
                        item.takes = mine.takes
                        item.suno_lyrics = mine.suno_lyrics
                        break
        if alignment_key is not None and alignment_key in project.alignments:
            fresh.alignments[alignment_key] = project.alignments[alignment_key]
        fresh.mix_stale = fresh.mix_stale or project.mix_stale

    return _STORE.update(project.id, mutate)


def _save_character(project_id: str, speaker: str, mutate) -> Project:
    """Apply a character-scoped change to a freshly loaded project, then save.

    A design job sits on the GPU for a minute or two holding the project copy it
    loaded at the start. Writing *that* back discards whatever the user changed
    through the API in the meantime — a voice direction, another character's
    voice — because project.json is a single file and the last writer wins.
    Re-loading and replaying only this speaker's character keeps their edits.
    Observed in the browser: three of four voice directions vanished this way.
    """
    def apply(fresh: Project) -> None:
        character = fresh.script.characters.get(speaker)
        if character is not None:
            mutate(character)

    return _STORE.update(project_id, apply)


def _cosyvoice_segments(
    project: Project, stem: Stem, ctx: JobContext
) -> tuple[list[RenderSegment], list[str]]:
    """Split a stem by delivery, labelling new directions with a local LLM.

    The labels are cached in the project, so a model is only needed when a
    direction appears for the first time. Returns ``(segments, notes)``.
    """
    lines = _lines_for_stem(project, stem.line_ids)
    directed = any(line.direction.strip() for line in lines)
    if directed and stem.text != join_line_texts(lines):
        return delivery_segments(stem, lines, {}), [
            "The stem text was edited, so line directions were not applied."
        ]
    notes: list[str] = []
    if any(
        line.direction.strip() and line.direction.strip() not in project.direction_styles
        for line in lines
    ):
        # Label the whole project at once: one model load instead of one per stem.
        unknown = sorted(
            {
                line.direction.strip()
                for scene in project.script.scenes
                for line in scene.lines
                if line.direction.strip()
            }
            - project.direction_styles.keys()
        )
        client = local_llm_client()
        if client is None:
            notes.append(
                "No local language model is available, so new line directions "
                "were not applied."
            )
        else:
            _MANAGER.unload_all()
            ctx.progress(0.01, f"reading {len(unknown)} stage directions (local model)")
            try:
                styles = classify_directions(unknown, client)
            except LLMError as exc:
                notes.append(f"Line directions were not applied: {exc}")
            else:
                project.direction_styles.update(styles)

                def save_styles(fresh: Project) -> None:
                    fresh.direction_styles.update(styles)

                _STORE.update(project.id, save_styles)
    segments = delivery_segments(
        stem, lines, project.direction_styles, project.language
    )
    return segments, notes


def _delete_replaced_audio(project_id: str, replaced: dict[str, Take]) -> None:
    """Remove the audio of takes a re-render replaced.

    Every generation uses a new seed and therefore new file names, so without
    this each re-render would leave its predecessor's audio behind. Files any
    take still refers to are kept.
    """
    if not replaced:
        return
    directory = _STORE.project_dir(project_id)
    takes_dir = (directory / "audio" / "takes").resolve()
    in_use = {
        take.file for stem in _load_project(project_id).stems for take in stem.takes
    }
    for take in replaced.values():
        path = (directory / take.file).resolve()
        if take.file not in in_use and path.parent == takes_dir:
            path.unlink(missing_ok=True)


def design_reference(job: Job, ctx: JobContext) -> dict[str, Any]:
    payload = job.payload
    project_id = payload["project_id"]
    speaker = payload["speaker"]
    project = _load_project(project_id)
    if _engine_name(project) == "cosyvoice":
        raise PermanentJobError(
            "CosyVoice cannot design a voice; generate one from a sample in the "
            "Voices step"
        )
    character = project.script.characters.get(speaker)
    if character is None:
        raise PermanentJobError(f"character {speaker!r} not found in project")

    if payload.get("ref_text"):
        character.ref_text = payload["ref_text"].strip()
    if payload.get("ref_instruction"):
        character.ref_instruction = payload["ref_instruction"].strip()
    if not character.ref_text or not character.ref_instruction:
        raise PermanentJobError("reference text and instruction are required")

    directory = _STORE.project_dir(project.id)
    ref_name = (payload.get("name") or "").strip()
    explicit_name = bool(ref_name)
    if not ref_name:
        # An unnamed design still has to appear in the reference list. Setting
        # `ref_file` alone leaves the Voices panel offering the previous voice
        # while every render, and the next mix, uses the new one.
        ref_name = f"Voice {len(character.references) + 1}"
    speaker_slug = speaker.lower().replace(" ", "_")
    ref_id = slugify(ref_name, limit=32) or speaker_slug
    existing_ids = {item.id for item in character.references}
    suffix = 2
    base_id = ref_id
    while ref_id in existing_ids:
        ref_id = f"{base_id}-{suffix}"
        suffix += 1
    # A name-less call keeps the historic single-slot filename, so re-designing
    # it stays a replace rather than a pile-up of unused files.
    output = (
        directory / "refs" / f"{speaker_slug}-{ref_id}.wav"
        if explicit_name
        else directory / "refs" / f"{speaker_slug}.wav"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    cfg_value = payload.get("cfg_scale")
    seed_value = payload.get("seed")
    request = ReferenceRequest(
        character_id=speaker,
        text=character.ref_text,
        instruction=character.ref_instruction,
        output_path=str(output),
        cfg_scale=float(cfg_value) if cfg_value is not None else 4.0,
        seed=int(seed_value) if seed_value is not None else 42,
    )

    engine_name = _engine_name(project)
    if engine_name == "suno":
        raise PermanentJobError(
            "Suno uses preset voices; set a persona on the character instead "
            "of designing a reference"
        )
    _require_gpu(engine_name)
    ctx.progress(0.02, f"loading {engine_name}")
    engine = _MANAGER.get(engine_name)
    engine.load()
    ctx.progress(0.08, f"{engine_name} ready")
    ctx.progress(0.12, f"designing reference for {speaker}")
    result = engine.design_reference(request)
    ctx.progress(0.95, "saving reference")
    relative = str(output.relative_to(directory))
    # What the payload asked for, applied to whoever is in the file now.
    wanted_text = character.ref_text
    wanted_instruction = character.ref_instruction

    def apply(target) -> None:
        if wanted_text:
            target.ref_text = wanted_text
        if wanted_instruction:
            target.ref_instruction = wanted_instruction
        target.ref_file = relative
        target.f0_hz = result.f0_hz
        # Registered whether or not the caller named it: the WAV the engine
        # wrote must be selectable, or the panel and the mix disagree.
        target.references = [
            item
            for item in target.references
            if item.id != ref_id and str(item.file) != relative
        ] + [
            RefVoice(
                id=ref_id,
                name=ref_name,
                file=relative,
                ref_text=target.ref_text,
                ref_instruction=target.ref_instruction,
                f0_hz=result.f0_hz,
                f0_range_hz=result.f0_range_hz,
                source="designed",
                duration_s=result.duration_s,
                warnings=result.warnings,
                created_at=utcnow(),
            )
        ]

    fresh = _save_character(project_id, speaker, apply)
    character = fresh.script.characters.get(speaker) or character
    ctx.progress(1.0, "reference ready")
    return {
        "speaker": speaker,
        "ref_file": character.ref_file,
        "ref_voice_id": ref_id or None,
        "reference": result.model_dump(mode="json"),
    }


def generate_reference(job: Job, ctx: JobContext) -> dict[str, Any]:
    """Build a Breeze reference voice from an uploaded speech clip.

    This is deliberately CPU-only: no TTS model is loaded and no GPU memory is
    touched. The job commits the voice; the frontend edits its transcript via
    the reference PATCH endpoint afterwards.
    """
    payload = job.payload
    project = _load_project(payload["project_id"])
    speaker = payload["speaker"]
    character = project.script.characters.get(speaker)
    if character is None:
        raise PermanentJobError(f"character {speaker!r} not found in project")

    engine_name = _engine_name(project)
    if engine_name not in REFERENCE_REQUIRED_ENGINES | {"fake"}:
        raise PermanentJobError(
            f"{engine_name} does not use prepared reference voices"
        )
    expected_language = {"breeze": "en", "breeze-de": "de"}.get(engine_name)
    if expected_language and project.language != expected_language:
        raise PermanentJobError(
            f"{engine_name} does not support project language "
            f"{project.language!r}"
        )

    directory = _STORE.project_dir(project.id).resolve()
    raw_input = str(payload.get("input_path") or "").strip()
    if not raw_input:
        raise PermanentJobError("input_path is required")
    relative_input = Path(raw_input)
    if relative_input.is_absolute():
        raise PermanentJobError("input_path must be relative to the project")
    input_path = (directory / relative_input).resolve()
    try:
        input_path.relative_to(directory)
    except ValueError as exc:
        raise PermanentJobError("input_path escapes the project directory") from exc
    if not input_path.is_file():
        raise PermanentJobError(f"uploaded clip not found: {raw_input}")
    temp_upload = input_path if input_path.parent.name == ".uploads" else None

    speaker_slug = slugify(speaker, limit=32) or "voice"
    requested_name = (payload.get("name") or "").strip()
    display_name = requested_name or f"Sample {len(character.references) + 1}"
    base_id = slugify(display_name, limit=32) or "sample"
    existing_ids = {item.id for item in character.references}
    ref_id = base_id
    suffix = 2
    output = directory / "refs" / f"{speaker_slug}-{ref_id}.wav"
    while ref_id in existing_ids or output.exists():
        ref_id = f"{base_id}-{suffix}"
        suffix += 1
        output = directory / "refs" / f"{speaker_slug}-{ref_id}.wav"
    output.parent.mkdir(parents=True, exist_ok=True)

    language = project.language

    def _progress(value: float, message: str) -> None:
        ctx.progress(0.02 + 0.93 * max(0.0, min(1.0, value)), message)

    try:
        ctx.progress(0.02, f"preparing reference for {speaker}")
        prepared = prepare_reference(
            input_path,
            output,
            language=language,
            progress=_progress,
            cancelled=ctx.cancelled,
        )
    except ReferenceCancelled as exc:
        raise JobCancelled(str(exc)) from exc
    except ReferencePreparationError as exc:
        raise PermanentJobError(str(exc)) from exc
    except RuntimeError as exc:
        if "cancel" in str(exc).lower():
            raise JobCancelled(str(exc)) from exc
        raise PermanentJobError(str(exc)) from exc
    finally:
        if temp_upload is not None:
            temp_upload.unlink(missing_ok=True)

    relative = str(output.relative_to(directory))
    entry = RefVoice(
        id=ref_id,
        name=display_name,
        file=relative,
        ref_text=prepared.ref_text,
        ref_instruction=None,
        f0_hz=prepared.f0_hz,
        f0_range_hz=prepared.f0_range_hz,
        source="generated",
        duration_s=prepared.duration_s,
        transcript_confidence=prepared.transcript_confidence,
        transcript_source="whisper",
        window_start_s=prepared.window_start_s,
        window_end_s=prepared.window_end_s,
        warnings=prepared.warnings,
        created_at=utcnow(),
    )
    decided: dict[str, bool] = {}

    def apply(target) -> None:
        target.references = [
            item for item in target.references if item.id != ref_id
        ] + [entry]
        # Default when asked, or when this character has no voice yet — decided
        # against the file as it is now, not as it looked before Whisper ran.
        is_default = bool(payload.get("make_default")) or not target.ref_file
        decided["is_default"] = is_default
        if is_default:
            target.ref_file = relative
            target.ref_text = prepared.ref_text
            target.ref_instruction = None
            target.f0_hz = prepared.f0_hz

    _save_character(payload["project_id"], speaker, apply)
    is_default = decided.get("is_default", False)
    ctx.progress(1.0, "reference ready")
    return {
        "speaker": speaker,
        "ref_voice_id": ref_id,
        "ref_file": relative,
        "is_default": is_default,
        "ref_text": prepared.ref_text,
        "duration_s": prepared.duration_s,
        "sample_rate": prepared.sample_rate,
        "f0_hz": prepared.f0_hz,
        "f0_range_hz": prepared.f0_range_hz,
        "transcript_confidence": prepared.transcript_confidence,
        "window_start_s": prepared.window_start_s,
        "window_end_s": prepared.window_end_s,
        "warnings": prepared.warnings,
        "reference": entry.model_dump(mode="json"),
    }


def render_stem(job: Job, ctx: JobContext) -> dict[str, Any]:
    payload = job.payload
    project_id = payload["project_id"]
    stem_id = payload["stem_id"]
    project = _load_project(project_id)
    stem = next((item for item in project.stems if item.id == stem_id), None)
    if stem is None:
        raise PermanentJobError(f"stem {stem_id!r} not found in project")
    character = project.script.characters.get(stem.speaker)
    if character is None:
        raise PermanentJobError(f"character {stem.speaker!r} not found in project")

    engine_name = _engine_name(project)
    try:
        info = engine_info(engine_name)
    except ValueError as exc:
        raise PermanentJobError(str(exc)) from exc
    if not info.language_agnostic and project.language not in info.languages:
        raise PermanentJobError(
            f"{engine_name} does not support project language {project.language!r}"
        )

    directory = _STORE.project_dir(project.id)
    ref_voice_id = payload.get("ref_voice_id") or stem.ref_voice_id
    ref_path = None
    ref_text = character.ref_text
    resolved: ResolvedReference | None = None
    if engine_name in REFERENCE_REQUIRED_ENGINES | {"chatterbox"}:
        resolved = _resolve_reference(character, directory, ref_voice_id)
    if engine_name in REFERENCE_REQUIRED_ENGINES:
        # A per-stem voice override wins; otherwise the default reference.
        # Either way these engines need a usable reference file and transcript.
        if resolved is None:
            remedy = (
                "generate one from a sample in the Voices step"
                if engine_name == "cosyvoice"
                else "design it first"
            )
            raise PermanentJobError(
                f"no reference voice for {stem.speaker}; {remedy}"
            )
        ref_path = resolved.path
        ref_text = resolved.ref_text
        if not ref_text:
            raise PermanentJobError(
                f"reference voice for {stem.speaker} has no transcript; "
                "edit the voice and add the matching text first"
            )
    elif engine_name == "chatterbox":
        # Reference clips are optional; the Chatterbox server falls back to its
        # configured default voice when no sample is attached.
        if resolved is not None:
            ref_path = resolved.path
    elif engine_name == "suno":
        # Suno uses preset voices/personas; no local reference file.
        ref_path = None

    cfg_value = payload.get("cfg_scale")
    seed_value = payload.get("seed")
    lines = _lines_for_stem(project, stem.line_ids)
    # Suno sings the bracket-tagged lyric sheet, not the flat "..."-joined
    # prose: explicit payload override wins, then the stored stem sheet, then a
    # fresh deterministic sheet so legacy stems without one still render.
    suno_lyrics = payload.get("suno_lyrics") or stem.suno_lyrics
    if engine_name == "suno" and not suno_lyrics and lines:
        ctx.progress(0.03, "formatting Suno lyric sheet")
        suno_lyrics = format_suno_lyrics(
            lines, character, _scene_heading(project, stem.scene)
        )
    if suno_lyrics and suno_lyrics != stem.suno_lyrics:
        stem.suno_lyrics = suno_lyrics

    def _suno_param(name: str, default: Any = None) -> Any:
        """Render payload override wins, then the stored stem value."""
        value = payload.get(name)
        if value is None:
            value = getattr(stem, name, None)
        return default if value is None else value

    segments: list[RenderSegment] = []
    notes: list[str] = []
    if engine_name == "cosyvoice":
        # Before the GPU gate: the local model must be done and unloaded first.
        segments, notes = _cosyvoice_segments(project, stem, ctx)

    request = StemRenderRequest(
        segments=segments,
        project_id=project.id,
        stem_id=stem.id,
        speaker=stem.speaker,
        text=stem.text,
        instruction=stem.instruction,
        output_dir=str(directory),
        ref_audio_path=str(ref_path) if ref_path else None,
        ref_text=ref_text,
        language=project.language,
        cfg_scale=float(cfg_value) if cfg_value is not None else stem.cfg_scale,
        seed=int(seed_value) if seed_value is not None else stem.seed,
        candidates=int(payload.get("candidates", 2)),
        persona_id=getattr(character, "suno_persona_id", None),
        persona_model=getattr(character, "suno_persona_model", None),
        mv=(
            payload.get("suno_mv")
            or stem.suno_mv
            or getattr(character, "suno_mv", None)
            or "chirp-hawk"
        ),
        suno_lyrics=suno_lyrics,
        suno_title=stem.suno_title,
        suno_tags=stem.suno_tags,
        suno_negative_tags=stem.suno_negative_tags,
        suno_weirdness=_suno_param("suno_weirdness"),
        suno_style_weight=_suno_param("suno_style_weight"),
        suno_audio_weight=_suno_param("suno_audio_weight"),
        suno_vocal_gender=_suno_param("suno_vocal_gender"),
    )

    _require_gpu(engine_name)
    ctx.progress(0.02, f"loading {engine_name}")
    engine = _MANAGER.get(engine_name)
    ctx.progress(0.05, f"rendering {stem.speaker} / scene {stem.scene}")
    try:
        result = engine.render_stem(
            request,
            progress=lambda value, message: ctx.progress(0.05 + 0.7 * value, message),
            cancelled=lambda: ctx.cancelled(),
        )
    except CaptchaRequiredError as exc:
        # A verification tick is required; retrying immediately would only pile
        # more requests onto Cloudflare. Fail permanently so the UI can offer
        # "Re-check verification" instead of burning attempts.
        raise PermanentJobError(str(exc)) from exc
    except RuntimeError as exc:
        if "cancelled" in str(exc).lower():
            raise JobCancelled(str(exc)) from exc
        raise
    for take in result.takes:
        take.warnings = [*notes, *take.warnings]

    old_selected = next((take for take in stem.takes if take.selected), None)
    existing_alignment = project.alignments.get(stem.id)
    _freeze_legacy_cuts(existing_alignment, old_selected)

    removed: dict[str, Take] = {}
    picked = pick_selected_take(result.takes, result.selected_take_id)
    if picked is None and result.takes:
        picked = result.takes[0]
    for take in result.takes:
        take.selected = picked is not None and take.id == picked.id
    if engine_name == "suno":
        # Suno generations accumulate: each render adds tracks and leaves the
        # earlier audio and cuts intact so clips can mix across generations.
        new_keys = {
            (take.engine, take.clip_id, take.vocal_isolated)
            for take in result.takes
        }
        kept: list[Take] = []
        for take in stem.takes:
            key = (take.engine, take.clip_id, take.vocal_isolated)
            if take.clip_id and key in new_keys:
                removed[take.id] = take
            else:
                kept.append(take)
        for take in kept:
            take.selected = False
        if picked is not None:
            picked.selected = True
        stem.takes = kept + result.takes
    else:
        replaced = [take for take in stem.takes if take.engine == engine_name]
        removed = {take.id: take for take in replaced}
        stem.takes = [
            take for take in stem.takes if take.engine != engine_name
        ] + result.takes
        for take in stem.takes:
            take.selected = False
        chosen = picked or result.takes[0]
        chosen.selected = True

    selected = next((take for take in stem.takes if take.selected), None)
    needs_remap = bool(
        selected is not None
        and existing_alignment is not None
        and removed
        and any(line.take_id in removed for line in existing_alignment.lines)
    )
    if needs_remap and selected is not None:
        # Remap in-memory so this job's result and any subsequent logic see
        # valid take ids/windows; clip files are rewritten from the new take.
        _remap_removed_cuts(existing_alignment, removed, selected, directory)
    project.mix_stale = True
    # Save the stem (and new takes) first without overwriting the alignment,
    # so concurrent cut/position edits on disk are not clobbered.
    _save_job_result(project, stem_id=stem.id)

    alignment = None
    align_requested = bool(payload.get("align", True))
    preserved_alignment = (
        align_requested
        and selected is not None
        and existing_alignment is not None
        and bool(existing_alignment.lines)
    )
    if preserved_alignment:
        alignment = existing_alignment
        if needs_remap and selected is not None:
            # Persist remapped take ids/windows against the freshest on-disk
            # alignment so concurrent position edits are preserved.
            fresh = _load_project(project.id)
            fresh_alignment = fresh.alignments.get(stem.id)
            if fresh_alignment is not None and any(
                line.take_id in removed for line in fresh_alignment.lines
            ):
                _remap_removed_cuts(fresh_alignment, removed, selected, directory)
                fresh.alignments[stem.id] = fresh_alignment
                fresh.mix_stale = True
                _STORE.save(fresh)
            else:
                _save_job_result(project, stem_id=stem.id, alignment_key=stem.id)
    elif align_requested and selected is not None:
        ctx.check_cancelled()
        lines = _lines_for_stem(project, stem.line_ids)
        if lines and engine_name == "suno" and not selected.vocal_isolated:
            # Suno only separates vocals on paid plans. Whisper on a full song
            # (instruments + backing vocals) produces confidently wrong cuts,
            # so estimate timings by word count and mark them low-confidence.
            ctx.progress(0.78, "estimating line timing (no vocal stem)")
            alignment = _estimate_alignment(
                stem.id,
                selected.duration_s,
                lines,
                take_id=selected.id,
                take_path=directory / selected.file,
                output_dir=directory,
            )
            from .cuts import seed_positions

            seed_positions(alignment)
            project.alignments[stem.id] = alignment
            project.mix_stale = True
            _save_job_result(project, stem_id=stem.id, alignment_key=stem.id)
        elif lines:
            ctx.progress(0.78, "aligning stem with Whisper")
            aligner = WhisperAligner(language=project.language)
            alignment = aligner.align(
                directory / selected.file,
                lines,
                directory,
                stem_id=stem.id,
                language=project.language,
            )
            for line in alignment.lines:
                line.take_id = selected.id
            from .cuts import seed_positions

            seed_positions(alignment)
            project.alignments[stem.id] = alignment
            project.mix_stale = True
            _save_job_result(project, stem_id=stem.id, alignment_key=stem.id)
    elif needs_remap and selected is not None and existing_alignment is not None:
        # Align disabled but cuts referenced removed takes: persist remap.
        fresh = _load_project(project.id)
        fresh_alignment = fresh.alignments.get(stem.id)
        if fresh_alignment is not None and any(
            line.take_id in removed for line in fresh_alignment.lines
        ):
            _remap_removed_cuts(fresh_alignment, removed, selected, directory)
            fresh.alignments[stem.id] = fresh_alignment
            fresh.mix_stale = True
            _STORE.save(fresh)
        else:
            _save_job_result(project, stem_id=stem.id, alignment_key=stem.id)
        alignment = existing_alignment

    # Queued here, after the render has succeeded, so a failed or cancelled
    # render never extracts anything and a second worker cannot get ahead of it.
    extract_job_id = None
    if (
        payload.get("auto_extract_vocals")
        and engine_name == "suno"
        and selected is not None
        and not selected.vocal_isolated
    ):
        ctx.check_cancelled()
        extract_job_id = enqueue_vocal_extraction(
            ctx.queue, project.id, stem.id, selected.id
        ).id

    if engine_name != "suno":
        # Last: the cuts have been moved to the new take by now.
        _delete_replaced_audio(project.id, removed)

    ctx.progress(1.0, "stem ready")
    return {
        "stem_id": stem.id,
        "render": result.model_dump(mode="json"),
        "alignment": alignment.model_dump(mode="json") if alignment else None,
        "extract_job_id": extract_job_id,
    }


def _estimate_alignment(
    stem_id: str,
    duration_s: float,
    lines: list[Line],
    take_id: str | None = None,
    *,
    take_path: str | Path | None = None,
    output_dir: str | Path | None = None,
) -> AlignmentResult:
    """Proportional timing for audio the aligner cannot trust.

    Used when a Suno take is a full mix (vocal separation is a paid feature):
    each line gets a slice of the clip proportional to its word count, with a
    low confidence so the UI flags it as an estimate rather than a cut.

    An estimate is still a cut: when the take and project directory are given,
    the audio is sliced into ``lines/<line_id>.wav`` just like Whisper does.
    Without those files the cut sheet exists but the mixer finds no line clips
    and the stem is silent — the "auto cutting did nothing" symptom on
    imported Suno stems.
    """
    audio: tuple[Any, int] | None = None
    if take_path is not None and output_dir is not None:
        try:
            from .audio import read_mono

            audio = read_mono(Path(take_path))
        except Exception:
            audio = None

    weights = [max(1, len(line.text.split())) for line in lines]
    total = sum(weights) or 1
    cursor = 0.0
    aligned: list[AlignedLine] = []
    for line, weight in zip(lines, weights, strict=False):
        span = duration_s * weight / total
        start = round(cursor, 2)
        end = round(cursor + span, 2)
        aligned.append(
            AlignedLine(
                id=line.id,
                line_id=line.id,
                take_id=take_id,
                start_s=start,
                end_s=end,
                # None, not `cursor`: this is a slice of one take, and the take
                # is only one speaker's share of one scene. A position here would
                # be read as a slot on the project timeline and stack the scenes.
                position_s=None,
                confidence=0.05,
                fallback=True,
            )
        )
        if audio is not None:
            from .audio import slice_mono, write_mono
            from .cuts import safe_filename

            samples, sample_rate = audio
            segment = slice_mono(samples, sample_rate, start, end)
            if segment.size:
                write_mono(
                    Path(output_dir) / "lines" / f"{safe_filename(line.id)}.wav",
                    segment,
                    sample_rate,
                )
        cursor += span
    return AlignmentResult(stem_id=stem_id, lines=aligned, aligner="estimate")


def align_stem(job: Job, ctx: JobContext) -> dict[str, Any]:
    payload = job.payload
    try:
        stem_path = payload["stem_path"]
        output_dir = payload["output_dir"]
        lines = [Line.model_validate(item) for item in payload["lines"]]
        language = payload.get("language", "en")
    except Exception as exc:
        raise PermanentJobError(f"invalid align payload: {exc}") from exc

    ctx.progress(0.02, "loading Whisper")
    aligner = WhisperAligner(language=language)
    ctx.progress(0.1, f"aligning {len(lines)} lines")
    result = aligner.align(
        stem_path,
        lines,
        output_dir,
        stem_id=payload.get("stem_id"),
        language=language,
    )
    return result.model_dump(mode="json")


def realign_stem(job: Job, ctx: JobContext) -> dict[str, Any]:
    project = _load_project(job.payload["project_id"])
    stem = next(
        (item for item in project.stems if item.id == job.payload["stem_id"]), None
    )
    if stem is None:
        raise PermanentJobError("stem not found")
    selected = next((take for take in stem.takes if take.selected), None)
    if selected is None:
        raise PermanentJobError("stem has no selected take")
    # A queued realign must not clobber newer manual trims: if the cut sheet
    # became manual (or mixed-take) after the job was queued, keep it. A voice
    # switch in a Suno project queues with force=True: the new take's audio
    # needs fresh cuts from the main script, so the old sheet must be replaced.
    forced = bool(job.payload.get("force"))
    existing = project.alignments.get(stem.id)
    if (
        not forced
        and existing is not None
        and existing.lines
        and existing.aligner == "manual"
    ):
        ctx.progress(1.0, "alignment kept (manual edits beat queued realign)")
        return existing.model_dump(mode="json")
    lines = _lines_for_stem(project, stem.line_ids)
    if not lines:
        raise PermanentJobError("stem has no lines")

    directory = _STORE.project_dir(project.id)
    if selected.engine == "suno" and not selected.vocal_isolated:
        ctx.progress(0.2, "estimating line timing (no vocal stem)")
        alignment = _estimate_alignment(
            stem.id,
            selected.duration_s,
            lines,
            take_id=selected.id,
            take_path=directory / selected.file,
            output_dir=directory,
        )
        from .cuts import seed_positions

        seed_positions(alignment)
        committed = {"alignment": alignment}

        def save_estimate(fresh: Project) -> None:
            current = fresh.alignments.get(stem.id)
            if (
                not forced
                and current is not None
                and current.lines
                and current.aligner == "manual"
            ):
                committed["alignment"] = current
                return
            fresh.alignments[stem.id] = alignment
            fresh.mix_stale = True

        _STORE.update(project.id, save_estimate)
        alignment = committed["alignment"]
        ctx.progress(1.0, "alignment ready (estimated)")
        return alignment.model_dump(mode="json")

    ctx.progress(0.1, "loading Whisper")
    aligner = WhisperAligner(language=project.language)
    ctx.progress(0.2, f"realigning {len(lines)} lines")
    alignment = aligner.align(
        directory / selected.file,
        lines,
        directory,
        stem_id=stem.id,
        language=project.language,
    )
    for line in alignment.lines:
        line.take_id = selected.id
    from .cuts import seed_positions

    seed_positions(alignment)
    committed = {"alignment": alignment}

    def save_alignment(fresh: Project) -> None:
        # A manual edit saved while Whisper ran wins over this queued realign.
        current = fresh.alignments.get(stem.id)
        if (
            not forced
            and current is not None
            and current.lines
            and current.aligner == "manual"
        ):
            committed["alignment"] = current
            return
        fresh.alignments[stem.id] = alignment
        fresh.mix_stale = True

    _STORE.update(project.id, save_alignment)
    alignment = committed["alignment"]
    ctx.progress(1.0, "alignment ready")
    return alignment.model_dump(mode="json")


def import_suno_take(job: Job, ctx: JobContext) -> dict[str, Any]:
    """Attach an existing Suno library clip as a stem take.

    Recovers generations whose render job failed before downloading (or any
    other Suno clip): downloads + converts to wav, stores as the selected
    take with estimated line timing, like a fresh non-isolated Suno render.
    """
    payload = job.payload
    project_id = payload["project_id"]
    stem_id = payload["stem_id"]
    clip_id = str(payload.get("clip_id") or "").strip()
    if not clip_id:
        raise PermanentJobError("clip_id is required")

    project = _load_project(project_id)
    stem = next((item for item in project.stems if item.id == stem_id), None)
    if stem is None:
        raise PermanentJobError(f"stem {stem_id!r} not found in project")

    directory = _STORE.project_dir(project.id)
    take_dir = directory / "audio" / "takes"
    take_dir.mkdir(parents=True, exist_ok=True)
    lines = _lines_for_stem(project, stem.line_ids)

    bridge = SunoBridge()
    ctx.progress(0.1, f"waiting for Suno clip {clip_id}")
    try:
        finished = bridge.wait_for_clip(clip_id, timeout_s=120)
    except SunoError as exc:
        raise PermanentJobError(f"Suno clip {clip_id} not ready: {exc}") from exc
    preview_url = finished.get("audio_url")

    ctx.progress(0.4, "downloading Suno clip")
    try:
        downloaded = bridge.download(clip_id, take_dir, "wav")
    except SunoError as exc:
        raise PermanentJobError(f"Suno download failed: {exc}") from exc
    uid = uuid.uuid4().hex[:8]
    slug = slugify(f"{stem.id}-import")[:40]
    wav_path = take_dir / f"{slug}-{uid}.wav"
    try:
        if downloaded.suffix.lower() != ".wav":
            _convert_to_wav(downloaded, wav_path)
        elif downloaded.resolve() != wav_path.resolve():
            shutil.copy2(downloaded, wav_path)
    except Exception as exc:
        raise PermanentJobError(f"audio conversion failed: {exc}") from exc

    import soundfile as sf

    try:
        info = sf.info(str(wav_path))
        duration = float(info.frames) / float(info.samplerate)
        sample_rate = int(info.samplerate)
    except Exception:
        duration = float(finished.get("duration") or 0)
        sample_rate = 24000

    new_take_id = f"suno-import-{stem.id}-{uid}"
    take = Take(
        id=new_take_id,
        file=str(wav_path.relative_to(directory)),
        engine="suno",
        duration_s=duration,
        sample_rate=sample_rate,
        seed=stem.seed,
        clip_id=clip_id,
        preview_url=preview_url,
        vocal_isolated=False,
        selected=True,
    )
    old_selected = next((item for item in stem.takes if item.selected), None)
    existing_alignment = project.alignments.get(stem.id)
    _freeze_legacy_cuts(existing_alignment, old_selected)
    # Re-importing the same clip refreshes that track instead of duplicating
    # it; cuts that pointed at the old copy move to the fresh download.
    removed = {
        old.id: old
        for old in stem.takes
        if old.engine == take.engine
        and old.clip_id == take.clip_id
        and old.vocal_isolated == take.vocal_isolated
    }
    kept = [old for old in stem.takes if old.id not in removed]
    for existing in kept:
        existing.selected = False
    stem.takes = kept + [take]
    _remap_removed_cuts(existing_alignment, removed, take, directory)
    project.mix_stale = True
    _STORE.save(project)

    alignment = None
    if lines:
        if existing_alignment is not None and existing_alignment.lines:
            alignment = existing_alignment
        else:
            ctx.progress(0.8, "estimating line timing (imported Suno mix)")
            alignment = _estimate_alignment(
                stem.id,
                duration,
                lines,
                take_id=take.id,
                take_path=wav_path,
                output_dir=directory,
            )
            from .cuts import seed_positions

            seed_positions(alignment)
            project.alignments[stem.id] = alignment
            project.mix_stale = True
            _STORE.save(project)

    ctx.progress(1.0, "Suno clip imported")
    return {
        "stem_id": stem.id,
        "take": take.model_dump(mode="json"),
        "alignment": alignment.model_dump(mode="json") if alignment else None,
    }


def extract_stem(job: Job, ctx: JobContext) -> dict[str, Any]:
    payload = job.payload
    project_id = payload["project_id"]
    stem_id = payload["stem_id"]
    take_id = payload.get("take_id")
    method = str(payload.get("method") or "demucs").strip().lower()
    if method not in {"demucs", "suno"}:
        raise PermanentJobError(f"unknown extraction method {method!r}")

    project = _load_project(project_id)
    stem = next((item for item in project.stems if item.id == stem_id), None)
    if stem is None:
        raise PermanentJobError(f"stem {stem_id!r} not found in project")
    if not take_id:
        raise PermanentJobError("take_id is required")
    take = next((item for item in stem.takes if item.id == take_id), None)
    if take is None:
        raise PermanentJobError(f"take {take_id!r} not found in stem")

    directory = _STORE.project_dir(project.id)
    source = directory / take.file
    if not source.exists():
        raise PermanentJobError(f"take audio not found: {source}")

    lines = _lines_for_stem(project, stem.line_ids)
    take_dir = directory / "audio" / "takes"
    take_dir.mkdir(parents=True, exist_ok=True)

    slug = slugify(f"{stem.id}-{take.id}")[:40]
    uid = uuid.uuid4().hex[:8]
    vocal_name = f"{slug}-{uid}-vocals.wav"
    instr_name = f"{slug}-{uid}-instrumental.wav"
    vocal_path = take_dir / vocal_name
    instr_path = take_dir / instr_name

    ctx.progress(0.05, f"extracting stem ({method})")
    instrumental_sfx_id = None

    if method == "demucs":
        device = str(payload.get("device") or "cpu").strip().lower()
        if device not in {"cpu", "cuda"}:
            device = "cpu"
        work_dir = directory / "audio" / "extracted" / take.id
        work_dir.mkdir(parents=True, exist_ok=True)
        # Clean previous outputs for this take.
        for child in work_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        cmd = [
            sys.executable,
            "-m",
            "demucs",
            "-n",
            "htdemucs",
            "--two-stems",
            "vocals",
            "-d",
            device,
            "-o",
            str(work_dir),
            str(source),
        ]
        try:
            subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
            raise PermanentJobError(f"Demucs failed: {detail or exc}") from exc
        # Demucs writes work_dir/htdemucs/<track>/vocals.wav + no_vocals.wav
        vocal_src = None
        instr_src = None
        for wav in work_dir.rglob("*.wav"):
            name = wav.name.lower()
            if name == "vocals.wav":
                vocal_src = wav
            elif name == "no_vocals.wav":
                instr_src = wav
        if vocal_src is None:
            raise PermanentJobError("Demucs did not produce vocals.wav")
        shutil.copy2(vocal_src, vocal_path)
        if instr_src is not None:
            shutil.copy2(instr_src, instr_path)
        engine_name = "demucs"
    else:
        plan, _ = resolve_suno()
        if plan.plan != "pro":
            raise PermanentJobError(
                "Suno stem extraction requires a Pro/Premier plan"
            )
        if not take.clip_id:
            raise PermanentJobError("take has no Suno clip id")
        try:
            stems_result = SunoBridge().make_stems(take.clip_id)
        except Exception as exc:
            raise PermanentJobError(f"Suno stem extraction failed: {exc}") from exc
        stem_clips = stems_result.get("clips") or []
        vocal = _pick_vocal_stem(stem_clips)
        if not vocal or not vocal.get("id"):
            raise PermanentJobError("Suno returned no vocal stem")
        instr_clip = None
        for clip in stem_clips:
            title = str(clip.get("title") or "").lower()
            if "instrumental" in title or "no_vocal" in title:
                instr_clip = clip
                break
        if instr_clip is None and len(stem_clips) > 1:
            # Fall back to the clip that is not the vocal.
            for clip in stem_clips:
                if clip.get("id") != vocal.get("id"):
                    instr_clip = clip
                    break

        def _download(clip_id: str, dst: Path) -> Path:
            try:
                downloaded = SunoBridge().download(clip_id, take_dir, "wav")
            except SunoError as exc:
                raise PermanentJobError(f"Suno download failed: {exc}") from exc
            wav_path = dst
            try:
                if downloaded.suffix.lower() != ".wav":
                    _convert_to_wav(downloaded, wav_path)
                elif downloaded.resolve() != wav_path.resolve():
                    shutil.copy2(downloaded, wav_path)
            except Exception as exc:
                raise PermanentJobError(f"audio conversion failed: {exc}") from exc
            return wav_path

        _download(vocal.get("id"), vocal_path)
        if instr_clip and instr_clip.get("id"):
            _download(instr_clip.get("id"), instr_path)
        engine_name = "suno"

    # Probe vocal duration.
    import soundfile as sf

    try:
        info = sf.info(str(vocal_path))
        duration = float(info.frames) / float(info.samplerate)
        sample_rate = int(info.samplerate)
    except Exception:
        duration = take.duration_s
        sample_rate = take.sample_rate

    new_take_id = f"{method}-{stem.id}-{uid}"
    vocal_take = Take(
        id=new_take_id,
        file=str(vocal_path.relative_to(directory)),
        engine=engine_name,
        duration_s=duration,
        sample_rate=sample_rate,
        seed=take.seed,
        clip_id=take.clip_id,
        preview_url=take.preview_url,
        vocal_isolated=True,
        selected=True,
    )
    # Extraction runs for minutes. Apply the result to the file as it is now,
    # not to the copy loaded at the start, or edits made meanwhile are reverted.
    project = _load_project(project_id)
    stem = next((item for item in project.stems if item.id == stem_id), None)
    if stem is None:
        raise PermanentJobError(f"stem {stem_id!r} was removed during extraction")
    old_selected = next((item for item in stem.takes if item.selected), None)
    existing_alignment = project.alignments.get(stem.id)
    _freeze_legacy_cuts(existing_alignment, old_selected)

    # Deselect others, append new vocal take.
    for existing in stem.takes:
        existing.selected = False
    stem.takes = [t for t in stem.takes if t.id != new_take_id] + [vocal_take]
    project.mix_stale = True
    _STORE.save(project)

    # Add instrumental to the Sound library.
    if instr_path.exists():
        try:
            item = _SFX.add_upload(
                instr_path,
                filename=f"{stem.speaker} {stem.id} instrumental.wav",
            )
            instrumental_sfx_id = item.id
        except Exception:
            instrumental_sfx_id = None

    # Auto-align vocal take if requested.
    alignment = None
    if bool(payload.get("align", True)) and lines:
        mixed = bool(existing_alignment and existing_alignment.lines) and any(
            line.take_id not in {None, take.id}
            for line in existing_alignment.lines
        )
        if mixed:
            # The cut sheet mixes several takes; replacing it would throw
            # those choices away, so leave it (and its line clips) alone.
            alignment = existing_alignment
        else:
            ctx.progress(0.85, "aligning extracted vocal")
            aligner = WhisperAligner(language=project.language)
            try:
                alignment = aligner.align(
                    directory / vocal_take.file,
                    lines,
                    directory,
                    stem_id=stem.id,
                    language=project.language,
                )
                for line in alignment.lines:
                    line.take_id = new_take_id
                from .cuts import seed_positions

                seed_positions(alignment)
                # Whisper is slow too: reload before writing the cut sheet.
                fresh = _load_project(project_id)
                fresh.alignments[stem.id] = alignment
                fresh.mix_stale = True
                _STORE.save(fresh)
            except Exception:
                alignment = None

    ctx.progress(1.0, "stem extracted")
    return {
        "stem_id": stem.id,
        "take_id": take.id,
        "new_take_id": new_take_id,
        "method": method,
        "instrumental_sfx_id": instrumental_sfx_id,
        "alignment": alignment.model_dump(mode="json") if alignment else None,
    }

def suno_generate(job: Job, ctx: JobContext) -> dict[str, Any]:
    project = _load_project(job.payload["project_id"])
    payload = job.payload
    bridge = SunoBridge()
    try:
        health = bridge.health()
    except SunoError as exc:
        raise PermanentJobError(str(exc)) from exc
    if not health.get("extensionConnected"):
        raise PermanentJobError(
            "BetterSuno extension is not connected. Open suno.com with the "
            "BetterSuno extension loaded, then retry."
        )

    ctx.progress(0.05, "submitting music prompt to Suno")
    try:
        result = bridge.generate(
            {
                "kind": payload.get("kind", "instrumental"),
                "prompt": payload.get("prompt", ""),
                "title": payload.get("title", ""),
                "tags": payload.get("tags", ""),
                "duration": payload.get("duration"),
                "lyrics": payload.get("lyrics"),
                "vocal_gender": payload.get("vocal_gender"),
            }
        )
    except SunoError as exc:
        raise PermanentJobError(str(exc)) from exc

    clips = result.get("clips") or []
    if not clips:
        raise PermanentJobError("Suno returned no clips")
    ctx.progress(0.15, f"Suno queued {len(clips)} clip(s); waiting for audio")

    out_dir = DATA_DIR / "sfx" / "suno" / project.id
    out_dir.mkdir(parents=True, exist_ok=True)
    tracks: list[SunoTrack] = []
    for index, clip in enumerate(clips[:2]):
        clip_id = clip.get("id")
        if not clip_id:
            continue
        ctx.progress(0.2 + 0.5 * index / max(1, len(clips)), f"waiting for clip {clip_id}")
        try:
            finished = bridge.wait_for_clip(clip_id, timeout_s=180)
            file = bridge.download(clip_id, out_dir, "wav")
        except SunoError as exc:
            ctx.log(f"clip {clip_id} failed: {exc}")
            continue
        _SFX.scan()
        item = _SFX.find_by_path(file)
        if item is None:
            ctx.log(f"downloaded {file.name} but it was not indexed")
            continue
        track = SunoTrack(
            clip_id=clip_id,
            title=finished.get("title") or clip.get("title") or "Suno track",
            file=str(file.relative_to(DATA_DIR / "sfx")),
            sfx_id=item.id,
            duration_s=item.duration_s,
            prompt=payload.get("prompt", ""),
        )
        tracks.append(track)
        project.suno.append(track)

    if not tracks:
        raise PermanentJobError("Suno clips finished but no audio could be downloaded")

    def save_tracks(fresh: Project) -> None:
        existing = {(t.clip_id, t.file) for t in fresh.suno}
        for track in tracks:
            if (track.clip_id, track.file) not in existing:
                fresh.suno.append(track)
                existing.add((track.clip_id, track.file))

    _STORE.update(project.id, save_tracks)
    ctx.progress(1.0, "Suno music ready")
    return {"tracks": [track.model_dump(mode="json") for track in tracks]}


def mix_project(job: Job, ctx: JobContext) -> dict[str, Any]:
    project = _load_project(job.payload["project_id"])
    source_revision = project.revision
    directory = _STORE.project_dir(project.id)
    ctx.progress(0.1, "building dialogue timeline")
    result = build_mix(project, directory, _SFX.get)

    def save_mix(fresh: Project) -> None:
        fresh.mix = result
        # Only the exact input revision may clear the stale flag. If the user
        # edited cuts/settings while the mix rendered, this master is old.
        fresh.mix_stale = fresh.revision != source_revision

    _STORE.update(project.id, save_mix)
    ctx.progress(1.0, "mix ready")
    return result.model_dump(mode="json")


def export_ardour_project(job: Job, ctx: JobContext) -> dict[str, Any]:
    project = _load_project(job.payload["project_id"])
    directory = _STORE.project_dir(project.id)
    ctx.progress(0.1, "writing the Ardour session")
    try:
        result = export_ardour(project, directory, _SFX.get)
    except ValueError as exc:
        raise PermanentJobError(str(exc)) from exc
    ctx.progress(1.0, "Ardour session ready")
    return result


def mix_preview_scene(job: Job, ctx: JobContext) -> dict[str, Any]:
    """Render one staged scene to an audition file.

    Goes through the same build_mix path as the master with the other scenes
    removed and the cue bed muted, so what you hear is what the master will
    contain for that scene — on the scene's own clock, starting at its first
    sound. The Stage board samples motion paths relative to that clock.
    """
    import copy

    from .spatial import SpatialUnavailable, staged_scenes

    project = _load_project(job.payload["project_id"])
    directory = _STORE.project_dir(project.id)
    scene_id = int(job.payload["scene"])
    if project.stage is None or str(scene_id) not in project.stage.scenes:
        raise ValueError(f"scene {scene_id} is not staged")
    if scene_id not in staged_scenes(project.stage):
        raise ValueError(f"scene {scene_id} has no staged sources")

    ctx.progress(0.1, f"rendering scene {scene_id} preview")
    preview = copy.deepcopy(project)
    stage = preview.stage
    keep = str(scene_id)
    stage.scenes = {keep: stage.scenes[keep]}
    preview.cues = []  # the bed is context, not part of a staging audition
    name = f"preview_s{scene_id}"
    result = build_mix(
        preview,
        directory,
        lambda _sfx_id: None,
        name=name,
        only_scene=scene_id,
    )
    if not result.spatial:
        raise SpatialUnavailable("spatial renderer produced no staged output")
    ctx.progress(1.0, "preview ready")
    return result.model_dump(mode="json")


def unload_engines(job: Job, ctx: JobContext) -> dict[str, Any]:
    _MANAGER.unload_all()
    return {"unloaded": True}


def default_handlers() -> dict[str, Handler]:
    return {
        "demo.sleep": demo_sleep,
        "demo.echo": demo_echo,
        "stem.render.fake": fake_render_stem,
        "stem.render": render_stem,
        "stem.render.breeze": render_stem,
        "stem.extract": extract_stem,
        "stem.import_suno": import_suno_take,
        "reference.design": design_reference,
        "reference.design.breeze": design_reference,
        "reference.generate": generate_reference,
        "stem.align.breeze": align_stem,
        "stem.realign": realign_stem,
        "suno.generate": suno_generate,
        "mix.render": mix_project,
        "export.ardour": export_ardour_project,
        "mix.preview_scene": mix_preview_scene,
        "engine.unload": unload_engines,
    }
