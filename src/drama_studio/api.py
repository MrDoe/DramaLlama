from __future__ import annotations

import asyncio
import json
import mimetypes
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, spatial
from .config import DB_PATH, PROJECTS_DIR, SUNO_BRIDGE_URL, WEB_DIST
from .engines import (
    ENGINES,
    REFERENCE_REQUIRED_ENGINES,
    all_engine_info,
    cosyvoice_runtime,
)


def _cosyvoice_installed() -> bool:
    return cosyvoice_runtime.installed()


def _engine_available(name: str) -> bool:
    factory = ENGINES.get(name)
    if factory is None:
        return False
    try:
        return bool(factory().available())
    except Exception:
        return False
from .cuts import suno_take_needing_extraction
from .jobs import JobConflict, JobQueue, ResourceBusy, enqueue_vocal_extraction
from .llm import (
    LLMClient,
    LLMError,
    LLMParseError,
    llm_parse_script,
    make_llm_client,
    make_llm_client_for,
    normalize_messages,
    parse_normalized,
)
from .models import (
    Cue,
    EngineName,
    JobStatus,
    Language,
    ParseReport,
    ParseWarning,
    Project,
    ProjectSettings,
    RefVoice,
    Script,
    StageProject,
    StageRoom,
    utcnow,
)
from .parser import parse_script
from .script_format import canonicalize_bracket_script
from .settings import preview_llm, resolve_llm, resolve_suno, write_llm, write_suno
from .sfx import SfxLibrary
from .stems import build_stems
from .store import ProjectDeleted, ProjectStore, RevisionConflict, slugify
from .suno import SunoBridge, SunoError
from .suno_lyrics import (
    format_suno_lyrics,
    llm_format_suno_lyrics,
    llm_suggest_suno_style,
    suggest_suno_style_deterministic,
)


class JobCreate(BaseModel):
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = 0
    max_attempts: int = 1


class ProjectCreate(BaseModel):
    title: str = ""
    language: Language = "en"
    default_engine: EngineName | None = None
    script_text: str = ""


class ProjectUpdate(BaseModel):
    title: str | None = None
    language: Language | None = None
    raw_script: str | None = None
    settings: ProjectSettings | None = None
    default_engine: Literal["auto"] | EngineName | None = None


class ParseRequest(BaseModel):
    method: str = "deterministic"


class ScriptUpdate(BaseModel):
    script: Script
    report: ParseReport | None = None


class ReferenceBody(BaseModel):
    ref_text: str | None = None
    ref_instruction: str | None = None
    cfg_scale: float = 4.0
    seed: int = 42
    # Optional display name: stores the design as an additional named voice
    # instead of only replacing the character default.
    name: str | None = None


class ReferenceUpdate(BaseModel):
    name: str | None = None
    ref_text: str | None = None
    make_default: bool | None = None


class RenderBody(BaseModel):
    candidates: int = Field(default=2, ge=1, le=3)
    cfg_scale: float | None = None
    seed: int | None = None
    # Deprecated per-stem override: engines are project-level only.
    # Any non-null value is rejected with 400 (see render endpoint).
    engine: str | None = None
    # Explicit Suno lyric sheet override for this render. When None the
    # stored stem sheet is used.
    suno_lyrics: str | None = None
    # Reference voice override (a RefVoice id of the speaker).
    ref_voice_id: str | None = None
    # Per-render Suno params (sliders/model/gender); None = stem value.
    suno_weirdness: float | None = Field(default=None, ge=0, le=100)
    suno_style_weight: float | None = Field(default=None, ge=0, le=100)
    suno_audio_weight: float | None = Field(default=None, ge=0, le=100)
    suno_mv: str | None = None
    suno_vocal_gender: str | None = None
    # After a successful Suno render, queue a Demucs extraction of its take.
    # Only meaningful when the project engine is Suno; ignored otherwise.
    auto_extract_vocals: bool = False


class StemUpdate(BaseModel):
    # Deprecated per-stem override: engines are project-level only.
    # Any non-null value is rejected with 400 (see update_stem).
    engine: str | None = None
    cfg_scale: float | None = None
    seed: int | None = None
    # Editable source text (TTS input) for this stem.
    text: str | None = None
    # Manual lyric sheet edit (empty string clears back to the build default).
    suno_lyrics: str | None = None
    # Per-stem Suno title/tags (empty string clears back to engine defaults).
    suno_title: str | None = None
    suno_tags: str | None = None
    suno_negative_tags: str | None = None
    # Per-stem Suno params (empty/None clears back to defaults).
    suno_weirdness: float | None = Field(default=None, ge=0, le=100)
    suno_style_weight: float | None = Field(default=None, ge=0, le=100)
    suno_audio_weight: float | None = Field(default=None, ge=0, le=100)
    suno_mv: str | None = None
    suno_vocal_gender: str | None = None
    # Reference voice override (RefVoice id, empty string clears to default).
    ref_voice_id: str | None = None


class SunoLyricsBody(BaseModel):
    method: str = "llm"


class SunoStyleBody(BaseModel):
    method: str = "llm"
    overwrite: bool = False
    # Restrict the suggestion to a subset of {"title", "tags"}.
    # The tags wand passes ["tags"] so the title is never touched.
    only: list[str] | None = None


class SunoGenerate(BaseModel):
    kind: str = "instrumental"
    prompt: str = ""
    title: str = ""
    tags: str = ""
    duration: int | None = None
    lyrics: str | None = None
    vocal_gender: str | None = None


class StageUpdate(BaseModel):
    """The whole stage for a project, replaced atomically."""

    stage: StageProject


class StageLayoutRequest(BaseModel):
    scene: int
    # The room on screen, saved or not. The button re-places the cast inside
    # whatever the user is looking at; omit it and the saved scene's room (or
    # the project default) is used.
    room: StageRoom | None = None


class CueCreate(BaseModel):
    kind: str = "one_shot"
    sfx_id: str
    name: str
    anchor_line_id: str | None = None
    offset_s: float = 0.0
    position_s: float | None = None
    end_s: float | None = None
    gain_db: float = -12.0
    fade_in_s: float = 0.0
    fade_out_s: float = 0.0
    loop: bool = False
    duck: bool = True
    filter: str = "none"


class CueUpdate(BaseModel):
    """Partial cue edit; unset fields keep their stored value.

    `anchor_line_id: null` detaches a cue from its line; `position_s: null` puts
    it back under script order.
    """

    kind: Literal["bed", "one_shot", "music"] | None = None
    sfx_id: str | None = None
    name: str | None = None
    anchor_line_id: str | None = None
    offset_s: float | None = None
    position_s: float | None = None
    end_s: float | None = None
    gain_db: float | None = None
    fade_in_s: float | None = None
    fade_out_s: float | None = None
    loop: bool | None = None
    duck: bool | None = None
    filter: Literal["none", "telephone", "radio"] | None = None


class TakeSelect(BaseModel):
    take_id: str


class CutUpdate(BaseModel):
    # Segment id (optional; backend generates if missing).
    id: str | None = None
    line_id: str
    # Which take this cut window belongs to. None = the selected take.
    take_id: str | None = None
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    # Freeform global timeline start. None => seed from cut durations.
    position_s: float | None = None
    # Per-region effects (neutral defaults keep old saves unchanged).
    gain_db: float = Field(default=0.0, ge=-48, le=12)
    fade_in_s: float = Field(default=0.0, ge=0, le=10)
    fade_out_s: float = Field(default=0.0, ge=0, le=10)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch_cents: int = Field(default=0, ge=-1200, le=1200)
    reverb_mix: float = Field(default=0.0, ge=0, le=1)
    dereverb: bool = False
    # False = clip disabled (dim + silent, keeps its slot timing).
    enabled: bool = True


class AlignmentPatch(BaseModel):
    cuts: list[CutUpdate]
    rebuild_mix: bool = True


class BatchAlignmentPatch(BaseModel):
    stems: dict[str, list[CutUpdate]]
    rebuild_mix: bool = True

class CharacterUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    ref_text: str | None = None
    ref_instruction: str | None = None
    baseline_instruct: str | None = None
    # Suno voice selection. suno_persona_id "": clear back to preset voice.
    suno_persona_id: str | None = None
    suno_persona_model: str | None = None
    suno_mv: str | None = None


class LlmUpdate(BaseModel):
    api: str | None = None
    url: str | None = None
    model: str | None = None
    # null/absent: keep the stored key; "": clear it.
    api_key: str | None = None


class ConfigUpdate(BaseModel):
    llm: LlmUpdate | None = None
    suno: dict[str, str] | None = None


def _speaker_windows(
    project, scene_id: int, speakers: list[str]
) -> dict[str, tuple[float, float]]:
    """When each speaker occupies the scene, in **scene-relative** seconds.

    Auto-staging needs this to place motion: "(approaching)" should walk the
    speaker across the seconds they speak, not across the whole scene. Built
    from the alignments, so a project that has not been rendered and aligned yet
    yields no windows — and therefore no paths. An invented timing would be
    worse than none, because the user would drag a move they cannot hear.

    The times are relative to the scene's first sound, which is the frame
    `render_scene` uses: it gets the scene's audio with sample 0 at the scene
    start, so a keyframe at `t` must mean `t` after that. A segment's stored
    `position_s` is not usable directly — it is per-stem, so every stem's first
    line sits at 0 and two speakers of the same scene would both start their
    move at the top. Positions therefore come from the same script-order layout
    the mixer places with, minus the scene's own start.
    """
    from copy import deepcopy

    from .cuts import layout_script_order, repair_per_stem_positions

    placed = deepcopy(project)
    # Stem-local cursors are not positions anybody chose: repair clears them, and
    # the layout then fills in the script order the mixer places with.
    repair_per_stem_positions(placed)
    layout_script_order(placed, overwrite_positions=False)
    script_lines = {line.id: line for line in placed.script.iter_lines()}

    # Global start and end of every enabled segment in this scene.
    spans: list[tuple[str, float, float]] = []
    for alignment in placed.alignments.values():
        for cut in alignment.lines:
            if not cut.enabled or cut.position_s is None:
                continue
            line = script_lines.get(cut.line_id)
            if line is None or line.scene != scene_id or line.speaker not in speakers:
                continue
            start = float(cut.position_s)
            spans.append((line.speaker, start, start + max(0.4, float(cut.end_s) - float(cut.start_s))))
    if not spans:
        return {}

    origin = min(start for _speaker, start, _end in spans)
    windows: dict[str, tuple[float, float]] = {}
    for speaker, start, end in spans:
        known = windows.get(speaker)
        start -= origin
        end -= origin
        windows[speaker] = (
            (start, end) if known is None else (min(known[0], start), max(known[1], end))
        )
    return windows


def create_app(
    db_path: str | Path | None = None,
    projects_dir: str | Path | None = None,
    llm_client: LLMClient | None = None,
    sfx_library: SfxLibrary | None = None,
) -> FastAPI:
    queue = JobQueue(db_path or DB_PATH)
    store = ProjectStore(Path(projects_dir) if projects_dir else PROJECTS_DIR)
    llm = llm_client or make_llm_client()
    sfx = sfx_library or SfxLibrary()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        queue.close()

    app = FastAPI(title="Drama Llama", version=__version__, lifespan=lifespan)
    app.state.queue = queue
    app.state.store = store
    app.state.llm = llm
    app.state.sfx = sfx

    @app.exception_handler(RevisionConflict)
    async def revision_conflict_handler(
        _request: Request, exc: RevisionConflict
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "code": "revision_conflict",
                    "message": str(exc),
                    "expected_revision": exc.expected_revision,
                    "current_revision": exc.current_revision,
                }
            },
        )

    @app.exception_handler(ProjectDeleted)
    async def project_deleted_handler(
        _request: Request, exc: ProjectDeleted
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "code": "project_deleted",
                    "message": f"project {exc.args[0]!r} was deleted",
                }
            },
        )

    @app.exception_handler(JobConflict)
    async def job_conflict_handler(
        _request: Request, exc: JobConflict
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "code": "active_job_conflict",
                    "message": str(exc),
                    "existing_job_id": exc.existing_id,
                }
            },
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "jobs": queue.stats(),
            "engines": [
                {
                    **info.__dict__,
                    "languages": sorted(info.languages),
                    "available": _engine_available(info.name),
                }
                for info in all_engine_info()
            ],
        }

    @app.get("/api/engines")
    def engines() -> list[dict[str, Any]]:
        return [
            {
                **info.__dict__,
                "languages": sorted(info.languages),
                "available": _engine_available(info.name),
            }
            for info in all_engine_info()
        ]

    def llm_status() -> dict[str, Any]:
        """Public LLM config. Never includes secrets (no API keys)."""
        settings, sources = resolve_llm()
        provider = getattr(llm, "provider", "local")
        if provider not in ("local", "cloud"):
            provider = "local"
        return {
            "llm": {
                "model": getattr(llm, "model", settings.model),
                "provider": provider,
                "api": getattr(llm, "api_name", settings.api),
                "url": settings.url,
                "apiKeyConfigured": bool(
                    getattr(llm, "api_key", settings.api_key)
                ),
                "sources": sources,
            },
            "suno": suno_block(),
        }

    def suno_block() -> dict[str, Any]:
        suno, suno_sources = resolve_suno()
        return {"plan": suno.plan, "sources": suno_sources}

    @app.get("/api/config")
    def config() -> dict[str, Any]:
        return llm_status()

    @app.put("/api/config")
    def update_config(body: ConfigUpdate) -> dict[str, Any]:
        nonlocal llm
        patch = {}
        if body.llm is not None:
            patch = {
                key: value
                for key, value in body.llm.model_dump().items()
                if value is not None
            }
        try:
            if patch:
                write_llm(patch)
            if body.suno is not None:
                write_suno(body.suno)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if patch:
            llm = make_llm_client()
            app.state.llm = llm
        return llm_status()

    @app.post("/api/config/test")
    def test_config(body: ConfigUpdate | None = None) -> dict[str, Any]:
        patch = {}
        if body is not None and body.llm is not None:
            patch = {
                key: value
                for key, value in body.llm.model_dump().items()
                if value is not None
            }
        try:
            settings = preview_llm(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        client = make_llm_client_for(settings)
        if client.api_name == "openai":
            result = client.check()
            ok, usable, excluded, error = (
                result["ok"],
                result["models"],
                result["excluded"],
                result["error"],
            )
        else:
            ok = client.available()
            usable, excluded = client.probe_models() if ok else ([], [])
            error = None if ok else f"no response at {settings.url}"
        return {
            "ok": ok,
            "api": settings.api,
            "provider": client.provider,
            "model": settings.model,
            "models": usable,
            "excluded": excluded,
            "error": error,
        }

    def project_or_404(project_id: str) -> Project:
        project = store.find(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="project not found")
        return project

    media_job_types = {
        "stem.render",
        "stem.render.fake",
        "stem.render.breeze",
        "stem.realign",
        "stem.extract",
        "stem.import_suno",
    }

    def active_media_job_ids(project_id: str) -> list[str]:
        return [
            job.id
            for job in queue.active_project_jobs(project_id)
            if job.type in media_job_types
        ]

    def _llm_is_local() -> bool:
        return getattr(llm, "provider", "local") == "local"

    def _acquire_local_llm_lease() -> str | None:
        if not _llm_is_local():
            return None
        owner = f"api:llm:{uuid.uuid4().hex}"
        try:
            queue.acquire_gpu_lease(owner)
        except ResourceBusy as exc:
            raise HTTPException(
                status_code=409,
                detail=(
                    "GPU is busy with a queued or running render; wait for it "
                    "to finish before using the local LLM"
                ),
            ) from exc
        return owner

    @contextmanager
    def local_llm_gate():
        owner = _acquire_local_llm_lease()
        try:
            yield
        finally:
            if owner is not None:
                queue.release_gpu_lease(owner)

    @app.get("/api/projects")
    def list_projects() -> list[dict[str, Any]]:
        return [summary.model_dump(mode="json") for summary in store.list()]

    def check_engine(engine: str | None, language: Language) -> None:
        if engine is None:
            return
        info = next((item for item in all_engine_info() if item.name == engine), None)
        if info is None:
            raise HTTPException(status_code=400, detail=f"unknown engine {engine!r}")
        if not info.language_agnostic and language not in info.languages:
            raise HTTPException(
                status_code=400,
                detail=f"{engine} does not support language {language!r}",
            )

    @app.post("/api/projects", status_code=201)
    def create_project(body: ProjectCreate) -> dict[str, Any]:
        check_engine(body.default_engine, body.language)
        engine = body.default_engine
        if engine is None and body.language == "de" and _cosyvoice_installed():
            # Stored explicitly, and for new projects only: existing "auto"
            # projects keep resolving to Chatterbox, next to their takes.
            engine = "cosyvoice"
        project = store.create(
            body.title, body.language, body.script_text, default_engine=engine
        )
        return project.model_dump(mode="json")

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: str) -> dict[str, Any]:
        return project_or_404(project_id).model_dump(mode="json")

    @app.put("/api/projects/{project_id}")
    def update_project(project_id: str, body: ProjectUpdate) -> dict[str, Any]:
        project = project_or_404(project_id)
        changed_text = False
        if body.title is not None and body.title.strip():
            project.title = body.title.strip()
            project.script.title = project.title
        if body.language is not None and body.language != project.language:
            project.language = body.language
            changed_text = True
        if body.raw_script is not None and body.raw_script != project.raw_script:
            project.raw_script = body.raw_script
            changed_text = True
        if body.settings is not None:
            if body.settings != project.settings:
                project.mix_stale = True
            project.settings = body.settings
        effective_language = body.language or project.language
        if body.default_engine is not None:
            if body.default_engine == "auto":
                project.default_engine = None
            else:
                check_engine(body.default_engine, effective_language)
                project.default_engine = body.default_engine
            # Engines are project-level only: stems inherit the project
            # default at render time, no per-stem override is stored.
        elif project.default_engine is not None:
            info = next(
                (item for item in all_engine_info() if item.name == project.default_engine),
                None,
            )
            if (
                info is not None
                and not info.language_agnostic
                and effective_language not in info.languages
            ):
                project.default_engine = None
        if changed_text:
            project.mix_stale = True
            project = store.reparse(project, method="deterministic")
        else:
            project = store.save(project)
        return project.model_dump(mode="json")

    @app.delete("/api/projects/{project_id}", status_code=204)
    def delete_project(project_id: str) -> None:
        project_or_404(project_id)
        if queue.has_active_jobs(project_id):
            raise HTTPException(
                status_code=409,
                detail="project has queued or running jobs; wait for them to finish",
            )
        store.delete(project_id)

    @app.post("/api/projects/{project_id}/parse")
    def parse_project(project_id: str, body: ParseRequest) -> dict[str, Any]:
        project = project_or_404(project_id)
        if body.method not in {"deterministic", "llm"}:
            raise HTTPException(status_code=400, detail="method must be deterministic or llm")
        if body.method == "llm":
            # Bracket scripts are normalized without a model, so they can be
            # parsed while a render holds the GPU.
            canonical = canonicalize_bracket_script(project.raw_script)
            gate = nullcontext() if canonical is not None else local_llm_gate()
            try:
                with gate:
                    result = llm_parse_script(
                        project.raw_script, project.language, client=llm
                    )
                result.script.title = project.title
                project = store.reparse(
                    project,
                    method="llm",
                    script=result.script,
                    report=result.report,
                )
                return project.model_dump(mode="json")
            except (LLMParseError, LLMError) as exc:
                fallback = store.reparse(project, method="deterministic")
                if fallback.report is not None:
                    fallback.report.warnings.append(
                        ParseWarning(
                            source_line=0,
                            message=f"LLM parse failed; deterministic parse kept: {exc}",
                        )
                    )
                    fallback = store.save(fallback)
                return fallback.model_dump(mode="json")
        project = store.reparse(project, method="deterministic")
        return project.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/parse/stream")
    def parse_project_stream(project_id: str, body: ParseRequest):
        from fastapi.responses import StreamingResponse

        project = project_or_404(project_id)
        if body.method != "llm":
            raise HTTPException(status_code=400, detail="method must be llm for streaming")
        canonical = canonicalize_bracket_script(project.raw_script)
        lease_owner = (
            _acquire_local_llm_lease() if canonical is None else None
        )

        def _generate_body():
            client = app.state.llm
            collected = canonical or ""
            if canonical is None:
                try:
                    for chunk in client.chat_stream(
                        normalize_messages(project.raw_script, project.language),
                        temperature=0.2,
                        keep_alive=0,
                        model=None,
                    ):
                        collected += chunk
                        yield f"event: token\ndata: {json.dumps(chunk)}\n\n"
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps(str(exc))}\n\n"
                    return
            else:
                # Bracket scripts need no model call; stream the exact text so
                # the UI's live preview still shows what is being parsed.
                for start in range(0, len(canonical), 400):
                    chunk = canonical[start : start + 400]
                    yield f"event: token\ndata: {json.dumps(chunk)}\n\n"
            try:
                result = parse_normalized(
                    collected,
                    project.raw_script,
                    project.language,
                    check_recall=canonical is not None,
                )
                result.script.title = project.title
                updated = store.reparse(
                    project,
                    method="llm",
                    script=result.script,
                    report=result.report,
                )
                updated = store.save(updated)
                yield f"event: result\ndata: {json.dumps(updated.model_dump(mode='json'))}\n\n"
            except (LLMParseError, LLMError) as exc:
                if canonical is not None:
                    parsed = parse_script(canonical, project.language)
                    parsed.script.title = project.title
                    parsed.report.method = "llm"
                    fallback = store.reparse(
                        project,
                        method="llm",
                        script=parsed.script,
                        report=parsed.report,
                    )
                    message = f"LLM parse failed; bracket normalization kept: {exc}"
                else:
                    fallback = store.reparse(project, method="deterministic")
                    message = f"LLM parse failed; deterministic parse kept: {exc}"
                if fallback.report is not None:
                    fallback.report.warnings.append(
                        ParseWarning(source_line=0, message=message)
                    )
                    fallback = store.save(fallback)
                yield f"event: result\ndata: {json.dumps(fallback.model_dump(mode='json'))}\n\n"
            except Exception as exc:
                yield f"event: error\ndata: {json.dumps(str(exc))}\n\n"

        def generate():
            try:
                yield from _generate_body()
            finally:
                if lease_owner is not None:
                    queue.release_gpu_lease(lease_owner)

        return StreamingResponse(generate(), media_type="text/event-stream")

    @app.post("/api/projects/{project_id}/stems")
    def build_project_stems(project_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        old_stems = {stem.id: stem for stem in project.stems}
        old_snapshot = [stem.model_dump(mode="json") for stem in project.stems]
        new_stems = build_stems(project)
        for stem in new_stems:
            old = old_stems.get(stem.id)
            # A changed source invalidates cuts measured on the old audio.
            if (
                old is None
                or old.text != stem.text
                or old.line_ids != stem.line_ids
                or old.speaker != stem.speaker
                or old.scene != stem.scene
            ):
                project.alignments.pop(stem.id, None)
        current_ids = {stem.id for stem in new_stems}
        project.alignments = {
            stem_id: alignment
            for stem_id, alignment in project.alignments.items()
            if stem_id in current_ids
        }
        project.stems = new_stems
        if [stem.model_dump(mode="json") for stem in new_stems] != old_snapshot:
            project.mix_stale = True
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/stems/{stem_id}/suno-lyrics")
    def suno_lyrics(project_id: str, stem_id: str, body: SunoLyricsBody) -> dict[str, Any]:
        """(Re)build a stem's Suno lyric sheet.

        ``method="deterministic"`` maps each line's direction metadata to
        ``[...]`` tags instantly. ``method="llm"`` (default) asks the local LLM
        for richer delivery tags; dialogue stays verbatim and the sheet is
        rejected with 502 when the model drops or rewrites a line.
        """
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        if body.method not in {"deterministic", "llm"}:
            raise HTTPException(status_code=400, detail="method must be deterministic or llm")
        character = project.script.characters.get(stem.speaker)
        by_id = {
            line.id: line
            for scene in project.script.scenes
            for line in scene.lines
        }
        lines = [by_id[line_id] for line_id in stem.line_ids if line_id in by_id]
        if not lines:
            raise HTTPException(status_code=400, detail="stem has no lines")
        heading = next(
            (scene.heading for scene in project.script.scenes if scene.id == stem.scene),
            "",
        )
        if body.method == "deterministic":
            stem.suno_lyrics = format_suno_lyrics(lines, character, heading)
            project = store.save(project)
            return project.model_dump(mode="json")
        try:
            with local_llm_gate():
                stem.suno_lyrics = llm_format_suno_lyrics(
                    lines, character=character, scene_heading=heading, client=llm
                )
        except (LLMParseError, LLMError) as exc:
            raise HTTPException(status_code=502, detail=f"Suno lyrics LLM failed: {exc}")
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/stems/{stem_id}/suno-style")
    def suno_style(project_id: str, stem_id: str, body: SunoStyleBody) -> dict[str, Any]:
        """Prefill a stem's Suno title/tags.

        ``method="deterministic"`` composes tags from direction metadata
        instantly; ``method="llm"`` (default) asks the local LLM for mood-fit
        tags. Only blank fields are filled unless ``overwrite`` is true.
        """
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        if body.method not in {"deterministic", "llm"}:
            raise HTTPException(status_code=400, detail="method must be deterministic or llm")
        only = body.only if body.only is not None else ["title", "tags"]
        if unknown := [name for name in only if name not in {"title", "tags"}]:
            raise HTTPException(
                status_code=400, detail=f"unknown style fields: {unknown}"
            )
        character = project.script.characters.get(stem.speaker)
        by_id = {
            line.id: line
            for scene in project.script.scenes
            for line in scene.lines
        }
        lines = [by_id[line_id] for line_id in stem.line_ids if line_id in by_id]
        if not lines:
            raise HTTPException(status_code=400, detail="stem has no lines")
        heading = next(
            (scene.heading for scene in project.script.scenes if scene.id == stem.scene),
            "",
        )
        if body.method == "deterministic":
            suggestion = suggest_suno_style_deterministic(lines, character, heading)
        else:
            try:
                with local_llm_gate():
                    suggestion = llm_suggest_suno_style(
                        lines, character=character, scene_heading=heading, client=llm
                    )
            except (LLMParseError, LLMError) as exc:
                raise HTTPException(status_code=502, detail=f"Suno style LLM failed: {exc}")
        if (not stem.suno_title or body.overwrite) and "title" in only:
            stem.suno_title = suggestion["title"] or stem.suno_title
        if (not stem.suno_tags or body.overwrite) and "tags" in only:
            stem.suno_tags = suggestion["tags"] or stem.suno_tags
        project = store.save(project)
        return project.model_dump(mode="json")

    def active_job(
        project_id: str,
        job_type: str,
        stem_id: str | None = None,
        speaker: str | None = None,
    ):
        jobs = queue.active_project_jobs(
            project_id, job_type, stem_id=stem_id, speaker=speaker
        )
        return jobs[0] if jobs else None

    def _upload_voice_sample(
        project_id: str,
        speaker: str,
        file: UploadFile,
        name: str | None = None,
        name_form: str | None = None,
        ref_text: str | None = None,
        ref_instruction: str | None = None,
    ) -> dict[str, Any]:
        name = (name_form or name or "").strip() or None
        if ref_text is not None:
            # allow empty? keep None if blank
            ref_text = ref_text.strip() or None
        if ref_instruction is not None:
            ref_instruction = ref_instruction.strip() or None
        project = project_or_404(project_id)
        character = project.script.characters.get(speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if ref_text is not None:
            character.ref_text = ref_text
        if ref_instruction is not None:
            character.ref_instruction = ref_instruction
        suffix = Path(file.filename or "sample.wav").suffix.lower()
        if suffix not in {".wav", ".mp3", ".m4a", ".flac", ".ogg"}:
            raise HTTPException(status_code=400, detail="unsupported audio format")
        directory = store.project_dir(project.id) / "refs"
        directory.mkdir(parents=True, exist_ok=True)
        safe_speaker = "".join(
            ch if ch.isalnum() else "_" for ch in speaker.lower()
        ).strip("_") or "voice"

        # Determine the stored file name up front so named voices get a
        # unique, stable path (mirroring design_reference).
        if name:
            slug = slugify(name, limit=32) or safe_speaker
            existing_ids = {item.id for item in character.references}
            ref_id = slug
            counter = 2
            base_id = ref_id
            while ref_id in existing_ids:
                ref_id = f"{base_id}-{counter}"
                counter += 1
            base_name = f"{safe_speaker}-{ref_id}"
        else:
            ref_id = None
            base_name = safe_speaker

        # Read upload into a temp file first.
        temp = directory / f".upload-{uuid.uuid4().hex}{suffix}"
        with temp.open("wb") as handle:
            while chunk := file.file.read(1024 * 1024):
                handle.write(chunk)

        # Best-effort conversion to WAV; fall back to original bytes.
        converted = False
        if suffix != ".wav":
            wav_path = directory / f"{base_name}.wav"
            try:
                import subprocess

                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(temp), "-ar", "24000", "-ac", "1", str(wav_path)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                temp.unlink(missing_ok=True)
                temp = wav_path
                converted = True
            except Exception:
                converted = False

        if converted:
            destination = directory / f"{base_name}.wav"
        else:
            destination = directory / f"{base_name}{suffix}"
        if temp != destination or not destination.exists():
            temp.replace(destination)

        relative = str(destination.relative_to(store.project_dir(project.id)))

        # Default voice (no name): keep legacy behaviour of setting ref_file.
        if not name:
            character.ref_file = relative
            project = store.save(project)
            return project.model_dump(mode="json")

        # Named reference voice: append to character.references.
        try:
            from .audio import duration_s as _duration_s

            measured = _duration_s(destination)
        except Exception:
            measured = None
        character.references = [
            item for item in character.references if item.id != ref_id
        ] + [
            RefVoice(
                id=ref_id,
                name=name,
                file=relative,
                ref_text=character.ref_text,
                ref_instruction=character.ref_instruction,
                f0_hz=character.f0_hz,
                source="uploaded",
                duration_s=measured,
                created_at=utcnow(),
            )
        ]
        if character.ref_file is None:
            character.ref_file = relative
        project = store.save(project)
        return project.model_dump(mode="json")

    # Keep the original endpoint name for backwards compatibility.
    @app.post(
        "/api/projects/{project_id}/characters/{speaker}/voice-sample",
        status_code=201,
    )
    def upload_voice_sample(
        project_id: str,
        speaker: str,
        file: UploadFile = File(...),
        name_form: str | None = Form(default=None, alias="name"),
        name_query: str | None = Query(default=None, alias="name"),
        ref_text: str | None = Form(default=None),
        ref_instruction: str | None = Form(default=None),
    ) -> dict[str, Any]:
        return _upload_voice_sample(
            project_id,
            speaker,
            file,
            name=name_form or name_query,
            ref_text=ref_text,
            ref_instruction=ref_instruction,
        )

    # Additional convenience endpoints for uploading named reference voices.
    for _path in (
        "/api/projects/{project_id}/characters/{speaker}/reference/upload",
        "/api/projects/{project_id}/characters/{speaker}/reference-upload",
        "/api/projects/{project_id}/characters/{speaker}/upload-voice",
        "/api/projects/{project_id}/characters/{speaker}/upload-voice-sample",
        "/api/projects/{project_id}/characters/{speaker}/upload_reference",
        "/api/projects/{project_id}/characters/{speaker}/references/upload",
    ):
        def _make(path: str):
            @app.post(path, status_code=201)
            def _upload(
                project_id: str,
                speaker: str,
                file: UploadFile = File(...),
                name: str | None = Form(default=None),
                name_query: str | None = Query(default=None, alias="name"),
                ref_text: str | None = Form(default=None),
                ref_instruction: str | None = Form(default=None),
            ) -> dict[str, Any]:
                return _upload_voice_sample(
                    project_id,
                    speaker,
                    file,
                    name=name_query or name,
                    ref_text=ref_text,
                    ref_instruction=ref_instruction,
                )

            return _upload

        _make(_path)

    @app.post("/api/projects/{project_id}/stems/{stem_id}/extract", status_code=202)
    def extract_project_stem(
        project_id: str, stem_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        if not stem.takes:
            raise HTTPException(status_code=409, detail="render the stem first")
        take_id = body.get("take_id") or (
            next((t.id for t in stem.takes if t.selected), None)
            or stem.takes[0].id
        )
        if not any(t.id == take_id for t in stem.takes):
            raise HTTPException(status_code=404, detail="take not found")
        method = str(body.get("method") or "demucs").strip().lower()
        if method not in {"demucs", "suno"}:
            raise HTTPException(status_code=400, detail="method must be demucs or suno")
        existing = active_job(project_id, "stem.extract", stem_id)
        if existing is not None:
            return existing.model_dump(mode="json")
        job = enqueue_vocal_extraction(
            queue,
            project_id,
            stem_id,
            take_id,
            method=method,
            align=bool(body.get("align", True)),
        )
        return job.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/stems/extract-all", status_code=202)
    def extract_all_project_stems(project_id: str) -> dict[str, Any]:
        """Extract isolated vocals for each stem's current Suno take, if needed."""
        project = project_or_404(project_id)
        jobs: list[dict[str, Any]] = []
        for stem in project.stems:
            take = suno_take_needing_extraction(stem)
            if take is None:
                continue
            existing = active_job(project_id, "stem.extract", stem.id)
            if existing is not None:
                jobs.append(existing.model_dump(mode="json"))
                continue
            job = enqueue_vocal_extraction(queue, project_id, stem.id, take.id)
            jobs.append(job.model_dump(mode="json"))
        return {"jobs": jobs, "count": len(jobs)}

    @app.post("/api/projects/{project_id}/stems/{stem_id}/import-suno", status_code=202)
    def import_suno_take(
        project_id: str, stem_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Attach an existing Suno library clip as a take (recover generations).

        Downloads the clip, converts to wav and stores it as the selected take
        with estimated line timing — the same shape as a fresh Suno render.
        """
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        clip_id = str(body.get("clip_id") or "").strip()
        if not clip_id:
            raise HTTPException(status_code=400, detail="clip_id is required")
        job = queue.enqueue(
            "stem.import_suno",
            {
                "project_id": project_id,
                "stem_id": stem_id,
                "clip_id": clip_id,
            },
            priority=10,
        )
        return job.model_dump(mode="json")

    @app.patch("/api/projects/{project_id}/stems/{stem_id}/alignment")
    def update_alignment(
        request: Request, project_id: str, stem_id: str, body: AlignmentPatch
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        selected = next((take for take in stem.takes if take.selected), None)
        takes_by_id = {take.id: take for take in stem.takes}
        if selected is None and any(cut.take_id is None for cut in body.cuts):
            raise HTTPException(status_code=409, detail="stem has no selected take")

        directory = store.project_dir(project_id)

        from .audio import read_mono, slice_mono, write_mono
        from .cuts import safe_filename, validate_cut
        from .models import AlignedLine, AlignmentResult

        # Ownership validation before touching any audio. Multiple cuts per
        # line (segments) are allowed; segment ids must be distinct.
        seen_ids: set[str] = set()
        for cut in body.cuts:
            if cut.line_id not in stem.line_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"line {cut.line_id} does not belong to stem {stem_id}",
                )
            seg_key = (cut.id or "").strip()
            if seg_key:
                if seg_key in seen_ids:
                    raise HTTPException(
                        status_code=400, detail=f"duplicate segment {seg_key}"
                    )
                seen_ids.add(seg_key)

        alignment = project.alignments.get(stem_id)
        if alignment is None:
            alignment = AlignmentResult(stem_id=stem_id, lines=[], aligner="manual")

        take_audio: dict[str, tuple[Any, int, float]] = {}

        def _take_for(cut: CutUpdate, takes_by_id=takes_by_id, selected=selected):
            take = takes_by_id.get(cut.take_id) if cut.take_id else selected
            if take is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"take {cut.take_id} not found on stem",
                )
            return take

        def _audio_for(take, take_audio=take_audio):
            cached = take_audio.get(take.id)
            if cached is not None:
                return cached
            stem_path = directory / take.file
            if not stem_path.exists():
                raise HTTPException(
                    status_code=404,
                    detail=f"take {take.id} audio missing",
                )
            mono, sr = read_mono(stem_path)
            cached = (mono, sr, len(mono) / sr)
            take_audio[take.id] = cached
            return cached

        # Validate everything before writing anything (atomic batches).
        staged: list[tuple[CutUpdate, Any, int, Any]] = []
        for cut in body.cuts:
            take = _take_for(cut)
            mono, sr, duration = _audio_for(take)
            try:
                validate_cut(cut.line_id, take, cut.start_s, cut.end_s, duration)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            segment = slice_mono(mono, sr, cut.start_s, cut.end_s)
            if segment.size == 0:
                raise HTTPException(
                    status_code=400, detail=f"empty cut for {cut.line_id}"
                )
            staged.append((cut, take, sr, segment))

        out_dir = directory / "lines"
        out_dir.mkdir(parents=True, exist_ok=True)
        # Rebuild the alignment's segment list from the submitted cuts so
        # deleted segments don't linger.
        new_lines: list[AlignedLine] = []
        for cut, take, sr, segment in staged:
            seg_id = (cut.id or "").strip() or f"{cut.line_id}"
            # Ensure uniqueness within this batch.
            existing_ids = {e.id for e in new_lines}
            if seg_id in existing_ids:
                i = 2
                while f"{seg_id}__{i}" in existing_ids:
                    i += 1
                seg_id = f"{seg_id}__{i}"
            fname = safe_filename(seg_id)
            write_mono(out_dir / f"{fname}.wav", segment, sr)
            new_lines.append(
                AlignedLine(
                    id=seg_id,
                    line_id=cut.line_id,
                    take_id=take.id,
                    start_s=round(cut.start_s, 3),
                    end_s=round(cut.end_s, 3),
                    # None = derive from script order after the whole
                    # alignment is known (see layout_script_order below).
                    position_s=(
                        round(float(cut.position_s), 3)
                        if cut.position_s is not None
                        else None
                    ),
                    gain_db=float(cut.gain_db),
                    fade_in_s=float(cut.fade_in_s),
                    fade_out_s=float(cut.fade_out_s),
                    speed=float(cut.speed),
                    pitch_cents=int(cut.pitch_cents),
                    reverb_mix=float(cut.reverb_mix),
                    dereverb=bool(cut.dereverb),
                    enabled=bool(cut.enabled),
                    confidence=1.0,
                    fallback=False,
                )
            )
        alignment.lines = new_lines
        alignment.aligner = "manual"
        project.alignments[stem_id] = alignment
        # Legacy/UI payloads may omit position_s; fill those from the global
        # script order instead of stacking every stem at 0.
        from .cuts import layout_script_order

        layout_script_order(project, overwrite_positions=False)
        project.mix_stale = True
        project = store.save(project)

        if body.rebuild_mix:
            from .mixer import build_mix

            sfx = request.app.state.sfx
            mix_result = build_mix(project, directory, sfx.get)
            project.mix = mix_result
            project.mix_stale = False
            project = store.save(project)

        return {
            "project": project.model_dump(mode="json"),
            "alignment": alignment.model_dump(mode="json"),
        }

    @app.patch("/api/projects/{project_id}/alignments")
    def update_alignments_batch(
        request: Request, project_id: str, body: BatchAlignmentPatch
    ) -> dict[str, Any]:
        """Save cuts for several stems, rebuilding the mix once.

        The Cut board's Save-all uses this so N dirty stems cost one mix
        rebuild instead of N. Validation is per-stem (same rules as the
        single-stem endpoint); if any stem fails nothing is written.
        """
        from .audio import read_mono, slice_mono, write_mono
        from .cuts import safe_filename, validate_cut
        from .models import AlignedLine, AlignmentResult

        project = project_or_404(project_id)
        directory = store.project_dir(project_id)
        stems_by_id = {stem.id: stem for stem in project.stems}

        # Validate all stems first for atomicity.
        plans: dict[str, Any] = {}
        for stem_id, cuts in body.stems.items():
            stem = stems_by_id.get(stem_id)
            if stem is None:
                raise HTTPException(status_code=404, detail=f"stem {stem_id} not found")
            selected = next((take for take in stem.takes if take.selected), None)
            takes_by_id = {take.id: take for take in stem.takes}
            if selected is None and any(cut.take_id is None for cut in cuts):
                raise HTTPException(
                    status_code=409, detail=f"stem {stem_id} has no selected take"
                )
            seen_ids: set[str] = set()
            for cut in cuts:
                if cut.line_id not in stem.line_ids:
                    raise HTTPException(
                        status_code=400,
                        detail=f"line {cut.line_id} does not belong to stem {stem_id}",
                    )
                # Multiple segments per line are allowed (cutting a marked
                # section out of a clip splits it in two); explicit segment
                # ids must still be distinct.
                seg_key = (cut.id or "").strip()
                if seg_key:
                    if seg_key in seen_ids:
                        raise HTTPException(
                            status_code=400, detail=f"duplicate segment {seg_key}"
                        )
                    seen_ids.add(seg_key)
            take_audio: dict[str, tuple[Any, int, float]] = {}

            def _take_for(
                cut: CutUpdate, takes_by_id=takes_by_id, selected=selected
            ):
                take = takes_by_id.get(cut.take_id) if cut.take_id else selected
                if take is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"take {cut.take_id} not found on stem",
                    )
                return take

            def _audio_for(take, take_audio=take_audio):
                cached = take_audio.get(take.id)
                if cached is not None:
                    return cached
                stem_path = directory / take.file
                if not stem_path.exists():
                    raise HTTPException(
                        status_code=404, detail=f"take {take.id} audio missing"
                    )
                mono, sr = read_mono(stem_path)
                cached = (mono, sr, len(mono) / sr)
                take_audio[take.id] = cached
                return cached

            staged: list[tuple[CutUpdate, Any, int, Any]] = []
            for cut in cuts:
                take = _take_for(cut)
                mono, sr, duration = _audio_for(take)
                try:
                    validate_cut(cut.line_id, take, cut.start_s, cut.end_s, duration)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                segment = slice_mono(mono, sr, cut.start_s, cut.end_s)
                if segment.size == 0:
                    raise HTTPException(
                        status_code=400, detail=f"empty cut for {cut.line_id}"
                    )
                staged.append((cut, take, sr, segment))
            plans[stem_id] = staged

        out_dir = directory / "lines"
        out_dir.mkdir(parents=True, exist_ok=True)
        alignments: dict[str, Any] = {}
        for stem_id, staged in plans.items():
            alignment = project.alignments.get(stem_id)
            if alignment is None:
                alignment = AlignmentResult(stem_id=stem_id, lines=[], aligner="manual")
            new_lines: list[AlignedLine] = []
            for cut, take, sr, segment in staged:
                seg_id = (cut.id or "").strip() or f"{cut.line_id}"
                existing_ids = {e.id for e in new_lines}
                if seg_id in existing_ids:
                    i = 2
                    while f"{seg_id}__{i}" in existing_ids:
                        i += 1
                    seg_id = f"{seg_id}__{i}"
                write_mono(out_dir / f"{safe_filename(seg_id)}.wav", segment, sr)
                new_lines.append(
                    AlignedLine(
                        id=seg_id,
                        line_id=cut.line_id,
                        take_id=take.id,
                        start_s=round(cut.start_s, 3),
                        end_s=round(cut.end_s, 3),
                        # None = derive from script order after every stem
                        # in this batch has been assigned.
                        position_s=(
                            round(float(cut.position_s), 3)
                            if cut.position_s is not None
                            else None
                        ),
                        gain_db=float(cut.gain_db),
                        fade_in_s=float(cut.fade_in_s),
                        fade_out_s=float(cut.fade_out_s),
                        speed=float(cut.speed),
                        pitch_cents=int(cut.pitch_cents),
                        reverb_mix=float(cut.reverb_mix),
                        dereverb=bool(cut.dereverb),
                        enabled=bool(cut.enabled),
                        confidence=1.0,
                        fallback=False,
                    )
                )
            alignment.lines = new_lines
            alignment.aligner = "manual"
            project.alignments[stem_id] = alignment
            alignments[stem_id] = alignment
        # Fill omitted positions from global script order (never stack at 0).
        from .cuts import layout_script_order

        layout_script_order(project, overwrite_positions=False)
        project.mix_stale = True
        project = store.save(project)

        if body.rebuild_mix:
            from .mixer import build_mix

            sfx = request.app.state.sfx
            mix_result = build_mix(project, directory, sfx.get)
            project.mix = mix_result
            project.mix_stale = False
            project = store.save(project)

        return {
            "project": project.model_dump(mode="json"),
            "alignments": {
                stem_id: alignment.model_dump(mode="json")
                for stem_id, alignment in alignments.items()
            },
        }

    @app.post("/api/projects/{project_id}/alignments/align-script")
    def align_project_to_script(project_id: str) -> dict[str, Any]:
        """Re-sort every cut according to its appearance in the main script.

        Walks the script (Viktoria 1, Andreas 1, Grandmother 1, Viktoria 2,
        ...) advancing a global cursor by cut length + pause (+ scene gap on
        scene change) and writes ``position_s`` on each segment. This is the
        repair for legacy per-stem-seeded overlaps and the Cut board's
        "Align to script" action. Marks the mix stale.
        """
        from .cuts import layout_script_order

        project = project_or_404(project_id)
        layout_script_order(project, overwrite_positions=True)
        project.mix_stale = True
        project = store.save(project)
        return {"project": project.model_dump(mode="json")}

    @app.post("/api/projects/{project_id}/characters/{speaker}/reference", status_code=202)
    def design_character_reference(
        project_id: str, speaker: str, body: ReferenceBody
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        character = project.script.characters.get(speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if project.default_engine == "cosyvoice":
            raise HTTPException(
                status_code=400,
                detail=(
                    "CosyVoice cannot design a voice; generate one from a sample "
                    "in the Voices step"
                ),
            )
        job = queue.enqueue(
            "reference.design",
            {
                "project_id": project_id,
                "speaker": speaker,
                "ref_text": body.ref_text or character.ref_text,
                "ref_instruction": body.ref_instruction or character.ref_instruction,
                "cfg_scale": body.cfg_scale,
                "seed": body.seed,
                "name": body.name,
            },
            priority=5,
        )
        return job.model_dump(mode="json")

    @app.post(
        "/api/projects/{project_id}/characters/{speaker}/reference/generate",
        status_code=202,
    )
    def generate_character_reference(
        project_id: str,
        speaker: str,
        file: UploadFile = File(...),
        name: str | None = Form(default=None),
        make_default: bool = Form(default=False),
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        character = project.script.characters.get(speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")

        engine_name = project.default_engine or (
            "breeze" if project.language == "en" else "chatterbox"
        )
        if engine_name not in REFERENCE_REQUIRED_ENGINES | {"fake"}:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{engine_name} does not use prepared reference "
                    "voices; use its native sample flow instead"
                ),
            )
        expected_language = {"breeze": "en", "breeze-de": "de"}.get(engine_name)
        if expected_language and project.language != expected_language:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{engine_name} does not support project language "
                    f"{project.language!r}"
                ),
            )

        suffix = Path(file.filename or "sample.wav").suffix.lower()
        if suffix not in {".wav", ".mp3", ".m4a", ".flac", ".ogg"}:
            raise HTTPException(status_code=400, detail="unsupported audio format")

        directory = store.project_dir(project.id)
        upload_dir = directory / "refs" / ".uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        temp = upload_dir / f"{uuid.uuid4().hex}{suffix}"
        max_bytes = 50 * 1024 * 1024
        total = 0
        try:
            with temp.open("wb") as handle:
                while chunk := file.file.read(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail="audio file is larger than 50 MB",
                        )
                    handle.write(chunk)
            if total == 0:
                raise HTTPException(status_code=400, detail="empty audio file")

            from .refvoice import (
                MAX_INPUT_S,
                MIN_INPUT_S,
                ReferencePreparationError,
                probe_duration,
            )

            try:
                duration = probe_duration(temp)
            except ReferencePreparationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if duration < MIN_INPUT_S:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"the clip is {duration:.1f} s; upload a sample of at "
                        f"least {MIN_INPUT_S:.0f} s"
                    ),
                )
            if duration > MAX_INPUT_S:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"the clip is {duration / 60:.1f} minutes; the automatic "
                        "cutter accepts at most 2 minutes"
                    ),
                )

            existing = active_job(
                project.id, "reference.generate", speaker=speaker
            )
            if existing is not None:
                temp.unlink(missing_ok=True)
                return existing.model_dump(mode="json")

            job = queue.enqueue(
                "reference.generate",
                {
                    "project_id": project.id,
                    "speaker": speaker,
                    "input_path": str(temp.relative_to(directory)),
                    "name": (name or "").strip() or None,
                    "make_default": bool(make_default),
                },
                priority=5,
            )
            return job.model_dump(mode="json")
        except HTTPException:
            temp.unlink(missing_ok=True)
            raise
        except Exception:
            temp.unlink(missing_ok=True)
            raise

    @app.patch(
        "/api/projects/{project_id}/characters/{speaker}/references/{ref_id}"
    )
    def update_character_reference(
        project_id: str,
        speaker: str,
        ref_id: str,
        body: ReferenceUpdate,
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        character = project.script.characters.get(speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        entry = next(
            (item for item in character.references if item.id == ref_id), None
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="reference voice not found")

        if body.name is not None:
            new_name = body.name.strip()
            if not new_name:
                raise HTTPException(status_code=400, detail="name must not be blank")
            entry.name = new_name
        if body.ref_text is not None:
            new_text = body.ref_text.strip()
            if not new_text:
                raise HTTPException(
                    status_code=400, detail="transcript must not be blank"
                )
            entry.ref_text = new_text
            entry.transcript_source = "edited"
            entry.transcript_confidence = None
            entry.warnings = [
                warning
                for warning in entry.warnings
                if "confidence" not in warning.lower()
            ]
            if character.ref_file == entry.file:
                character.ref_text = new_text
        if body.make_default:
            character.ref_file = entry.file
            character.ref_text = entry.ref_text
            character.ref_instruction = entry.ref_instruction
            character.f0_hz = entry.f0_hz
        project = store.save(project)
        updated = next(
            item for item in character.references if item.id == ref_id
        )
        return {
            "project": project.model_dump(mode="json"),
            "reference": updated.model_dump(mode="json"),
        }

    @app.post("/api/projects/{project_id}/stems/{stem_id}/render", status_code=202)
    def render_project_stem(
        project_id: str, stem_id: str, body: RenderBody
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        character = project.script.characters.get(stem.speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if body.engine is not None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "per-stem engine selection was removed; "
                    "set Project.default_engine instead"
                ),
            )
        engine_name = project.default_engine or (
            "breeze" if project.language == "en" else "chatterbox"
        )
        if engine_name in REFERENCE_REQUIRED_ENGINES:
            voice_ok = bool(character.ref_file)
            if not voice_ok and (body.ref_voice_id or stem.ref_voice_id):
                voice_ok = any(
                    item.id == (body.ref_voice_id or stem.ref_voice_id)
                    for item in character.references
                )
            if not voice_ok:
                remedy = (
                    f"generate a voice for {stem.speaker} from a sample first"
                    if engine_name == "cosyvoice"
                    else f"design a reference voice for {stem.speaker} first"
                )
                raise HTTPException(status_code=409, detail=remedy)
        job = queue.enqueue(
            "stem.render",
            {
                "project_id": project_id,
                "stem_id": stem_id,
                "candidates": body.candidates,
                "cfg_scale": body.cfg_scale,
                "seed": body.seed,
                "engine": engine_name,
                "suno_lyrics": body.suno_lyrics,
                "ref_voice_id": body.ref_voice_id,
                "suno_weirdness": body.suno_weirdness,
                "suno_style_weight": body.suno_style_weight,
                "suno_audio_weight": body.suno_audio_weight,
                "suno_mv": body.suno_mv,
                "suno_vocal_gender": body.suno_vocal_gender,
                "auto_extract_vocals": body.auto_extract_vocals,
            },
            priority=10,
        )
        return job.model_dump(mode="json")

    @app.patch("/api/projects/{project_id}/stems/{stem_id}")
    def update_stem(
        project_id: str, stem_id: str, body: StemUpdate
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        if body.engine is not None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "per-stem engine selection was removed; "
                    "set Project.default_engine instead"
                ),
            )
        if body.cfg_scale is not None:
            stem.cfg_scale = body.cfg_scale
        if body.seed is not None:
            stem.seed = body.seed
        if body.text is not None:
            new_text = body.text.strip()
            if not new_text:
                raise HTTPException(status_code=400, detail="stem text must not be blank")
            if new_text != stem.text:
                stem.text = new_text
                # Source text changed: invalidate rendered takes and cuts.
                stem.takes = []
                project.alignments.pop(stem.id, None)
                project.mix_stale = True
        if body.suno_lyrics is not None:
            stem.suno_lyrics = body.suno_lyrics.strip() or None
        if body.suno_title is not None:
            stem.suno_title = body.suno_title.strip() or None
        if body.suno_tags is not None:
            stem.suno_tags = body.suno_tags.strip() or None
        if body.suno_negative_tags is not None:
            stem.suno_negative_tags = body.suno_negative_tags.strip() or None
        if body.suno_weirdness is not None:
            stem.suno_weirdness = body.suno_weirdness
        if body.suno_style_weight is not None:
            stem.suno_style_weight = body.suno_style_weight
        if body.suno_audio_weight is not None:
            stem.suno_audio_weight = body.suno_audio_weight
        if body.suno_mv is not None:
            stem.suno_mv = body.suno_mv.strip() or None
        if body.suno_vocal_gender is not None:
            gender = body.suno_vocal_gender.strip()
            if gender and gender not in {"m", "f"}:
                raise HTTPException(
                    status_code=400,
                    detail="suno_vocal_gender must be m or f",
                )
            stem.suno_vocal_gender = gender or None
        if body.ref_voice_id is not None:
            stem.ref_voice_id = body.ref_voice_id.strip() or None
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.delete("/api/projects/{project_id}/stems/{stem_id}/takes/{take_id}")
    def delete_take(project_id: str, stem_id: str, take_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        take = next((item for item in stem.takes if item.id == take_id), None)
        if take is None:
            raise HTTPException(status_code=404, detail="take not found")
        was_selected = take.selected
        stem.takes = [item for item in stem.takes if item.id != take_id]
        if was_selected and stem.takes:
            stem.takes[0].selected = True
        # Also drop alignment if it references this take
        alignment = project.alignments.get(stem_id)
        if alignment is not None:
            alignment.lines = [
                line for line in alignment.lines if line.take_id != take_id
            ]
            if not alignment.lines:
                project.alignments.pop(stem_id, None)
            else:
                project.alignments[stem_id] = alignment
        project.mix_stale = True
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.patch("/api/projects/{project_id}/stems/{stem_id}/take")
    def select_take(project_id: str, stem_id: str, body: TakeSelect) -> dict[str, Any]:
        project = project_or_404(project_id)
        stem = next((item for item in project.stems if item.id == stem_id), None)
        if stem is None:
            raise HTTPException(status_code=404, detail="stem not found")
        if not any(take.id == body.take_id for take in stem.takes):
            raise HTTPException(status_code=404, detail="take not found")
        previous = next((take for take in stem.takes if take.selected), None)
        chosen = next((take for take in stem.takes if take.id == body.take_id), None)
        alignment = project.alignments.get(stem_id)
        # A Suno voice switch means new audio: re-cut it against the main
        # script instead of keeping the previous take's cut windows.
        recut = bool(
            chosen
            and (project.default_engine == "suno" or chosen.engine == "suno")
        )
        if previous is not None and alignment is not None:
            from .cuts import freeze_legacy_cuts

            freeze_legacy_cuts(alignment, previous)
        for take in stem.takes:
            take.selected = take.id == body.take_id

        # Non-Suno projects keep a per-take cut sheet; Suno projects re-cut
        # from the selected take every time the voice changes.
        should_realign = recut or alignment is None or not alignment.lines
        project.mix_stale = True
        project = store.save(project)
        job = active_job(project_id, "stem.realign", stem_id)
        if job is None and should_realign:
            payload: dict[str, Any] = {
                "project_id": project_id,
                "stem_id": stem_id,
            }
            if recut:
                payload["force"] = True
            job = queue.enqueue("stem.realign", payload, priority=5)
        return {
            "project": project.model_dump(mode="json"),
            "job": job.model_dump(mode="json") if job else None,
        }

    @app.get("/api/suno/status")
    def suno_status() -> dict[str, Any]:
        try:
            return SunoBridge().health()
        except SunoError as exc:
            return {"ok": False, "error": str(exc)}

    @app.post("/api/suno/captcha")
    def suno_captcha() -> dict[str, Any]:
        """Force the extension to mint a Turnstile token now.

        Lets the UI resolve a failed verification without waiting for another
        generation attempt. The token stays inside the bridge.
        """
        try:
            return SunoBridge().request_captcha()
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.get("/api/suno/personas")
    def suno_personas() -> dict[str, Any]:
        """Own + followed Suno voice/style personas for the voice picker."""
        try:
            return SunoBridge().list_personas()
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.get("/api/suno/personas/{persona_id}")
    def suno_persona(persona_id: str) -> dict[str, Any]:
        """Persona detail incl. root clip for voice preview."""
        try:
            return SunoBridge().get_persona(persona_id)
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.post("/api/suno/personas")
    def create_suno_persona(body: dict[str, Any]) -> dict[str, Any]:
        """Create a Suno voice from one of the user's existing song/track clips."""
        name = str(body.get("name") or "").strip()
        clip_id = str(body.get("clip_id") or "").strip()
        if not name or not clip_id:
            raise HTTPException(status_code=400, detail="name and clip_id are required")
        try:
            data = SunoBridge().create_persona(name, [clip_id])
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        persona = data.get("persona") or {}
        if not persona.get("id"):
            raise HTTPException(
                status_code=502, detail="Suno did not return a persona id"
            )
        return {"ok": True, "persona": persona}

    @app.get("/api/suno/library")
    def suno_library(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        """Newest own Suno library clips for the import-from-Suno picker.

        Asking for more than 100 is allowed and gets 100: the Suno API refuses a
        larger page, and the point is the recent clips a user might import.
        """
        try:
            return SunoBridge().list_library(limit)
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.get("/api/suno/library/search")
    def suno_library_search(
        q: str = Query(..., min_length=1),
        limit: int = Query(default=100, ge=1, le=100),
    ) -> dict[str, Any]:
        """Search the user's whole Suno library by title.

        Unlike ``/api/suno/library`` (newest feed page, max 100 clips) this
        goes through Suno's own search, so the import picker can find tracks
        from anywhere in the library.
        """
        if not q.strip():
            raise HTTPException(status_code=422, detail="q must not be blank")
        try:
            return SunoBridge().search_library(q, limit)
        except SunoError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @app.get("/api/suno/preview/{clip_id}")
    def suno_preview(clip_id: str):
        """Streamable mp3 preview of a clip (transcoded on the fly, nothing saved).

        Persona catalog streams are AES-encrypted m4a-opus that Firefox cannot
        demux; the bridge decrypts + transcodes to mp3 for preview playback.
        """
        url = f"{SUNO_BRIDGE_URL.rstrip('/')}/preview/{clip_id}"
        try:
            upstream = httpx.stream("GET", url, timeout=180)
            response = upstream.__enter__()
            response.raise_for_status()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Suno preview failed: {exc}"
            )
        else:
            def generate():
                try:
                    yield from response.iter_bytes(65536)
                finally:
                    upstream.__exit__(None, None, None)

            return StreamingResponse(
                generate(),
                media_type="audio/mpeg",
                headers={"Cache-Control": "no-store"},
            )

    @app.post("/api/projects/{project_id}/suno/generate", status_code=202)
    def generate_suno(project_id: str, body: SunoGenerate) -> dict[str, Any]:
        project = project_or_404(project_id)
        if not body.prompt.strip() and not (body.lyrics or "").strip():
            raise HTTPException(status_code=400, detail="prompt or lyrics is required")
        job = queue.enqueue(
            "suno.generate",
            {
                "project_id": project.id,
                "kind": body.kind,
                "prompt": body.prompt,
                "title": body.title or project.title,
                "tags": body.tags,
                "duration": body.duration,
                "lyrics": body.lyrics,
                "vocal_gender": body.vocal_gender,
            },
            priority=8,
        )
        return job.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/mix", status_code=202)
    def render_mix(project_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        job = queue.enqueue(
            "mix.render",
            {"project_id": project.id},
            priority=20,
            depends_on=active_media_job_ids(project.id),
        )
        return job.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/export/ardour", status_code=202)
    def export_ardour_session(project_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        dependencies = active_media_job_ids(project.id) + [
            job.id
            for job in queue.active_project_jobs(project.id, "mix.render")
        ]
        job = queue.enqueue(
            "export.ardour",
            {"project_id": project.id},
            priority=20,
            depends_on=dependencies,
        )
        return job.model_dump(mode="json")

    @app.get("/api/stage/capabilities")
    def stage_capabilities() -> dict[str, Any]:
        """What the spatial renderer can do on this machine, plus room presets.

        The UI gates the Stage step on `available` so a machine without the
        native library never offers a control that cannot render.
        """
        return {
            "available": spatial.available(),
            "library": str(spatial.library_path()) if spatial.library_path() else None,
            "max_sources": spatial.MAX_SOURCES,
            "orders": [1, 3],
            "presets": [dict(preset) for preset in spatial.ROOM_PRESETS],
            "max_tail_s": {
                "24000": round(spatial.max_tail_s(24000), 3),
                "48000": round(spatial.max_tail_s(48000), 3),
            },
        }

    @app.get("/api/projects/{project_id}/stage")
    def get_stage(project_id: str) -> dict[str, Any]:
        project = project_or_404(project_id)
        stage = project.stage or StageProject()
        speakers = {scene.id: sorted({line.speaker for line in scene.lines}) for scene in project.script.scenes}
        return {
            "stage": stage.model_dump(mode="json"),
            "scene_speakers": {str(key): value for key, value in speakers.items()},
            "available": spatial.available(),
        }

    @app.put("/api/projects/{project_id}/stage")
    def put_stage(project_id: str, body: StageUpdate) -> dict[str, Any]:
        project = project_or_404(project_id)
        stage = body.stage
        known = set(project.script.characters) | {line.speaker for line in project.script.iter_lines()}
        for scene_id, scene_stage in stage.scenes.items():
            if scene_id.isdigit() and int(scene_id) not in {scene.id for scene in project.script.scenes}:
                raise HTTPException(status_code=400, detail=f"unknown scene {scene_id}")
            for actor in scene_stage.actors:
                if actor.speaker not in known:
                    raise HTTPException(status_code=400, detail=f"unknown speaker {actor.speaker}")
        project.stage = stage
        # Staging changes the master, so the current mix is no longer current.
        project.mix_stale = True
        project = store.save(project)
        return project.stage.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/stage/layout")
    def layout_stage(project_id: str, body: StageLayoutRequest) -> dict[str, Any]:
        """A deterministic first-pass staging of one scene (no LLM, no GPU)."""
        project = project_or_404(project_id)
        scene = next((item for item in project.script.scenes if item.id == body.scene), None)
        if scene is None:
            raise HTTPException(status_code=404, detail="scene not found")
        speakers = sorted({line.speaker for line in scene.lines})
        stage = project.stage or StageProject()
        layout = spatial.layout_scene(
            stage,
            body.scene,
            speakers,
            lines=scene.lines,
            timing=_speaker_windows(project, body.scene, speakers),
            room=body.room,
        )
        return layout.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/stage/preview", status_code=202)
    def preview_stage(project_id: str, body: StageLayoutRequest) -> dict[str, Any]:
        """Render one staged scene to a stereo preview file."""
        project = project_or_404(project_id)
        if not spatial.available():
            raise HTTPException(status_code=409, detail="spatial renderer is not installed")
        job = queue.enqueue(
            "mix.preview_scene",
            {"project_id": project.id, "scene": body.scene},
            priority=18,
            depends_on=active_media_job_ids(project.id),
        )
        return job.model_dump(mode="json")

    @app.get("/api/projects/{project_id}/files/{file_path:path}")
    def project_file(project_id: str, file_path: str) -> FileResponse:
        project_or_404(project_id)
        directory = store.project_dir(project_id).resolve()
        target = (directory / file_path).resolve()
        try:
            target.relative_to(directory)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="file not found") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file not found")
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=media_type, filename=target.name)

    @app.get("/api/projects/{project_id}/jobs")
    def project_jobs(project_id: str, limit: int = Query(default=50, ge=1, le=200)):
        project_or_404(project_id)
        return [
            job.model_dump(mode="json")
            for job in queue.list_project_jobs(project_id, limit=limit)
        ]

    @app.put("/api/projects/{project_id}/script")
    def update_script(project_id: str, body: ScriptUpdate) -> dict[str, Any]:
        project = project_or_404(project_id)
        if body.script.title:
            project.title = body.script.title
        project.mix_stale = True
        project = store.reparse(
            project,
            method=body.report.method if body.report else "deterministic",
            script=body.script,
            report=body.report,
        )
        return project.model_dump(mode="json")

    @app.get("/api/sfx")
    def search_sfx(q: str = "", limit: int = Query(default=40, ge=1, le=200)):
        return [item.model_dump(mode="json") for item in sfx.search(q, limit)]

    @app.post("/api/sfx/scan")
    def scan_sfx() -> dict[str, Any]:
        return {"indexed": sfx.scan()}

    @app.post("/api/sfx/upload", status_code=201)
    def upload_sfx(file: UploadFile = File(...)) -> dict[str, Any]:
        upload_dir = Path(PROJECTS_DIR).parent / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename or "upload.wav").name
        temp = upload_dir / f"{uuid.uuid4().hex[:8]}-{safe_name}"
        with temp.open("wb") as handle:
            while chunk := file.file.read(1024 * 1024):
                handle.write(chunk)
        try:
            item = sfx.add_upload(temp, safe_name)
        finally:
            temp.unlink(missing_ok=True)
        return item.model_dump(mode="json")

    @app.post("/api/projects/{project_id}/ir/upload", status_code=201)
    def upload_master_reverb_ir(project_id: str, file: UploadFile = File(...)) -> dict[str, Any]:
        """Upload an impulse response into the project for the master reverb."""
        project_or_404(project_id)
        directory = store.project_dir(project_id)
        ir_dir = directory / "irs"
        ir_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename or "ir.wav").name
        target = ir_dir / f"{uuid.uuid4().hex[:8]}-{safe_name}"
        with target.open("wb") as handle:
            while chunk := file.file.read(1024 * 1024):
                handle.write(chunk)
        return {"ir_path": str(target.relative_to(directory))}

    @app.get("/api/sfx/{sfx_id}/audio")
    def sfx_audio(sfx_id: str) -> FileResponse:
        path = sfx.audio_path(sfx_id)
        if path is None:
            raise HTTPException(status_code=404, detail="sfx not found")
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return FileResponse(path, media_type=media_type, filename=path.name)

    @app.post("/api/projects/{project_id}/cues", status_code=201)
    def create_cue(project_id: str, body: CueCreate) -> dict[str, Any]:
        project = project_or_404(project_id)
        line_ids = {line.id for line in project.script.iter_lines()}
        if body.anchor_line_id is not None and body.anchor_line_id not in line_ids:
            raise HTTPException(status_code=400, detail="anchor line not found")
        if body.anchor_line_id is None and body.position_s is None:
            # Nothing says where it goes: the mixer would read line None as t=0
            # and the user would see a cue at the top they never put there.
            raise HTTPException(
                status_code=400,
                detail="a cue needs an anchor line or a timeline position",
            )
        if sfx.get(body.sfx_id) is None:
            raise HTTPException(status_code=404, detail="sfx not found")
        try:
            cue = Cue(
                id=uuid.uuid4().hex[:12],
                kind=body.kind,  # type: ignore[arg-type]
                sfx_id=body.sfx_id,
                name=body.name,
                anchor_line_id=body.anchor_line_id,
                offset_s=body.offset_s,
                position_s=body.position_s,
                end_s=body.end_s,
                gain_db=body.gain_db,
                fade_in_s=body.fade_in_s,
                fade_out_s=body.fade_out_s,
                loop=body.loop,
                duck=body.duck,
                filter=body.filter,  # type: ignore[arg-type]
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        project.cues.append(cue)
        project.mix_stale = True
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.patch("/api/projects/{project_id}/cues/{cue_id}")
    def update_cue(
        project_id: str, cue_id: str, body: CueUpdate
    ) -> dict[str, Any]:
        """Edit a cue from the Cut board (offset drag, gain, kind, …)."""
        project = project_or_404(project_id)
        cue = next((item for item in project.cues if item.id == cue_id), None)
        if cue is None:
            raise HTTPException(status_code=404, detail="cue not found")
        updates = body.model_dump(exclude_unset=True)
        if updates.get("anchor_line_id") is not None:
            line_ids = {line.id for line in project.script.iter_lines()}
            if updates["anchor_line_id"] not in line_ids:
                raise HTTPException(status_code=400, detail="anchor line not found")
        if (
            "sfx_id" in updates
            and updates["sfx_id"] != cue.sfx_id
            and sfx.get(updates["sfx_id"]) is None
        ):
            raise HTTPException(status_code=404, detail="sfx not found")
        try:
            updated = Cue(**{**cue.model_dump(), **updates})
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        project.cues = [
            updated if item.id == cue_id else item for item in project.cues
        ]
        project.mix_stale = True
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.delete("/api/projects/{project_id}/cues/{cue_id}", status_code=204)
    def delete_cue(project_id: str, cue_id: str) -> None:
        project = project_or_404(project_id)
        before = len(project.cues)
        project.cues = [cue for cue in project.cues if cue.id != cue_id]
        if len(project.cues) == before:
            raise HTTPException(status_code=404, detail="cue not found")
        project.mix_stale = True
        store.save(project)

    @app.patch("/api/projects/{project_id}/characters/{speaker}")
    def update_character(
        project_id: str, speaker: str, body: CharacterUpdate
    ) -> dict[str, Any]:
        project = project_or_404(project_id)
        character = project.script.characters.get(speaker)
        if character is None:
            raise HTTPException(status_code=404, detail="character not found")
        if body.name is not None and body.name.strip():
            character.name = body.name.strip()
        if body.description is not None:
            character.description = body.description
        if body.ref_text is not None:
            character.ref_text = body.ref_text
        if body.ref_instruction is not None:
            character.ref_instruction = body.ref_instruction
        if body.baseline_instruct is not None:
            character.baseline_instruct = body.baseline_instruct
        if body.suno_persona_id is not None:
            character.suno_persona_id = body.suno_persona_id.strip() or None
            if character.suno_persona_id is None:
                character.suno_persona_model = None
        if body.suno_persona_model is not None:
            model = body.suno_persona_model.strip()
            if model and model not in {"voice_persona", "style_persona"}:
                raise HTTPException(
                    status_code=400,
                    detail="suno_persona_model must be voice_persona or style_persona",
                )
            character.suno_persona_model = model or None
        if body.suno_mv is not None and body.suno_mv.strip():
            character.suno_mv = body.suno_mv.strip()
        project = store.save(project)
        return project.model_dump(mode="json")

    @app.get("/api/jobs")
    def list_jobs(
        status: JobStatus | None = None,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        return [job.model_dump(mode="json") for job in queue.list_jobs(status, limit)]

    @app.post("/api/jobs", status_code=201)
    def create_job(body: JobCreate) -> dict[str, Any]:
        job = queue.enqueue(
            body.type,
            body.payload,
            priority=body.priority,
            max_attempts=body.max_attempts,
        )
        return job.model_dump(mode="json")

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = queue.find(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job.model_dump(mode="json")

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, Any]:
        try:
            job = queue.cancel(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        return job.model_dump(mode="json")

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, request: Request) -> StreamingResponse:
        if queue.find(job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")

        async def stream() -> AsyncIterator[str]:
            last = ""
            while True:
                if await request.is_disconnected():
                    break
                job = queue.find(job_id)
                if job is None:
                    yield "event: error\ndata: {\"detail\":\"job not found\"}\n\n"
                    break
                payload = json.dumps(job.model_dump(mode="json"), ensure_ascii=False)
                if payload != last:
                    yield f"event: job\ndata: {payload}\n\n"
                    last = payload
                if job.terminal:
                    break
                await asyncio.sleep(0.35)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if WEB_DIST.exists():
        assets = WEB_DIST / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa_fallback(full_path: str) -> FileResponse:
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="not found")
            candidate = WEB_DIST / full_path
            if candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(WEB_DIST / "index.html")

    return app
