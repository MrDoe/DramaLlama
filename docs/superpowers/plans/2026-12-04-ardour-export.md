# Ardour 9 Export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** One button on the Cut board writes the cut tracks as an editable Ardour 9 session.

**Architecture:** `mixer.py` exposes its placement logic; a pure XML writer turns a small session model into `<name>.ardour`; an exporter maps a project onto that model and writes 48 kHz audio. A worker job and one API route drive it.

**Tech Stack:** Python (stdlib XML, numpy, soundfile, ffmpeg via `mixer._load_audio`), FastAPI, React.

**Spec:** `docs/superpowers/specs/2026-12-04-ardour-export-design.md`

## Global Constraints

- Session is 48 kHz; Ardour time = superclocks, 282240000/s, exactly 5880 per sample.
- `build_mix` output must not change.
- Output goes to `data/projects/<slug>/export/ardour/<title>-<timestamp>/`, never overwritten, never `~/Ardour`.
- The API process must not import torch.
- **No commits:** the user has not asked, and `master` holds their uncommitted work. Do not touch their edits.

Format facts proven against Ardour 9.8 (throwaway render in the scratchpad):
skeleton = Ardour's own empty session; routes need only `PresentationInfo` and two `IO`s;
regions with `opaque="0"` sum; `scale-amplitude` is linear region gain; envelope needs
`envelope-active="1"`; linear fades are two-point `FadeIn`/`FadeOut` lists with
`default-fade-in="0"`; a mono track reaches each stereo master channel at -3 dB.

## Review Focus

- Exporting again after editing a session: the old folder must be untouched (Task 3).
- Titles/speakers with quotes, `<&>`, `/`, `:`, umlauts, or named `Music`/`Master`: session still loads (Tasks 2, 3, 4).
- Two clips overlapping on one track: both audible (Task 4).
- Missing take, line clip or SFX file: export succeeds with a warning (Task 3).
- Cut window past the take's end, or a cue starting before 0: clamped, never an invalid region (Task 3).

---

### Task 1: Share the mixer's placement

**Files:** Modify `src/drama_studio/mixer.py`; Test `tests/test_mixer.py`.

**Produces:**
- `PlacedSegment(seg_id: str, line_id: str, clip_path: Path, position_s: float, duration_s: float, fx: dict | None, stem_id: str | None, segment: AlignedLine | None)`
- `Timeline(segments: list[PlacedSegment], line_starts: dict[str, float], scene_end: dict[int, float], total_s: float)`
- `plan_timeline(project, project_dir, warnings: list[str], only_scene: int | None = None) -> Timeline`
- `cue_window(cue, project, timeline) -> tuple[float, float]` (anchor, limit)
- `cue_skip_reason(cue, anchor, limit, total_s) -> str` (the existing warning text)

- [x] Before editing: scratchpad script builds mixes of a rich fixture and copies of real projects, stores SHA-256 of every output.
- [x] Failing test `test_plan_timeline_matches_mix_placement`: two segments of one line at position 0 are placed back to back; `speed=2` halves `duration_s`; `total_s` = last end + `TAIL_S`; anchored cue window = line start + offset, limit = scene end.
- [x] Extract the functions; `build_mix` calls them.
- [x] Tests pass; the scratchpad hashes are identical.

### Task 2: Session XML writer

**Files:** Create `src/drama_studio/ardour_session.py`; Test `tests/test_ardour_session.py`.

**Produces** (all times integer samples at 48 kHz):
- `AudioFile(name: str, frames: int)` — file already in `interchange/<session>/audiofiles/`
- `Region(name, audio, position=0, start=0, length=0, gain=1.0, fade_in=0, fade_out=0, envelope: list[tuple[int, float]]=[], muted=False)`
- `Track(name: str, group: str, regions: list[Region])`, `group` in `GROUPS = ("Dialogue", "Music", "SFX")`
- `Session(name, tracks, markers: list[tuple[str, int]], end: int, library: list[Region])`
- `write_session(session, directory: Path) -> Path`
- `track_name(wanted: str, taken: set[str]) -> str` — strips `/ \ :` and control characters, avoids `taken`, `Master`, the bus names, adds it to `taken`.

Buses are `Dialogue Bus`, `Music Bus`, `SFX Bus`; master outputs connect to `system:playback_1/2`.

- [x] Failing tests: superclock strings (`start="a5880"` for sample 1, `length="a<len>@a<pos>"`); every `id` unique and below `id-counter`; muted/gain/fade/envelope attributes; connections track→bus→master; hostile names round-trip through an XML parser; `track_name("Music", {"Music"}) == "Music 2"`, `track_name("A/B:C", set())` contains no `/` or `:`.
- [x] Implement; tests pass.

### Task 3: Project exporter

**Files:** Create `src/drama_studio/ardour_export.py`; Test `tests/test_ardour_export.py`.

**Consumes:** Tasks 1 and 2, `mixer._load_audio/_speech_envelope/_duck_envelope/_telephone/_db`, `audio.apply_region_effects`.

**Produces:** `export_ardour(project, project_dir: Path, sfx_lookup, now: datetime | None = None) -> dict` with keys `folder` (project-relative), `session_file` (project-relative), `display_path` (absolute), `tracks`, `regions`, `warnings`. Raises `ValueError("nothing to export: ...")` when there is no clip at all.

Rules: speaker tracks in order of first appearance, then `Music` (kind `music`) and `SFX` (other kinds). Region name `ANNA s1-03 – "text"` (text cut at 40 chars). Voice region = window of the converted take (`take_id`, else selected). Speed/pitch/reverb/dereverb bake a separate file; gain and fades stay on the region, fades divided by speed. Legacy sheets without alignments and missing takes use the line clip. All takes of exported stems are `library` regions. Loops are repeated regions. Ducking envelope from the same dialogue envelope as the mix. Markers at each scene's first clip. Warn for staging and master reverb.

- [x] Failing tests, one per rule: `test_regions_point_into_the_take`, `test_effects_are_baked_and_fades_scaled`, `test_disabled_clip_is_muted`, `test_loop_cue_repeats_and_ducks`, `test_other_takes_are_in_the_library`, `test_missing_take_falls_back_to_line_clip`, `test_missing_clip_and_sfx_warn`, `test_window_and_cue_are_clamped`, `test_second_export_does_not_overwrite`, `test_nothing_to_export`.
- [x] Implement; tests pass.

### Task 4: Prove it in Ardour

**Files:** Test `tests/test_ardour_render.py` (skipped without `ardour9-export`).

- [x] Export a fixture with tones (overlapping clips, gain, fade, muted clip, cue, hostile title and speaker), render with `ardour9-export -b float`, assert the left channel matches expected amplitudes × 0.7071 at chosen times. Kill the process group on timeout (a rejected session can hang).
- [x] Export a copy of a real project and render it; compare against a sum built from `plan_timeline`.

### Task 5: Job and API

**Files:** Modify `src/drama_studio/handlers.py`, `src/drama_studio/api.py`; Test `tests/test_api_projects.py`.

**Produces:** job type `export.ardour`; `POST /api/projects/{id}/export/ardour` → 202 job, returns the active job if one is queued; unknown project → 404.

- [x] Failing tests for the route (202, dedupe, 404) and the handler (result keys; `ValueError` → `PermanentJobError`).
- [x] Implement (`find_usages` first); tests pass.

### Task 6: Button, docs, live check

**Files:** Modify `web/src/api.ts`, `web/src/pages/ProjectPage.tsx`, `web/src/components/MultiTrackEditor.tsx`; docs `AGENTS.md`, `.opencode/wiki/`.

**Produces:** `api.exportArdour(projectId)`; `MultiTrackEditor` props `onExportArdour: () => void`, `exportJob?: Job`. Button `Export to Ardour`, disabled while `dirtyCount > 0`, saving, or the job runs; below the toolbar the folder path and warnings, or the error.

- [x] Implement; `npm run build` succeeds.
- [x] Live Firefox check on a scratch project: click, path appears, folder exists, disabled with unsaved edits.
- [x] Full pytest, ruff on new files (no new findings in touched files).
