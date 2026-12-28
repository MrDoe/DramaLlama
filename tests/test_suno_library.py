from __future__ import annotations

from unittest import mock

import numpy as np
import soundfile as sf

from drama_studio.api import create_app
from drama_studio.jobs import JobQueue
from drama_studio.stems import build_stems
from drama_studio.store import ProjectStore
from drama_studio.worker import Worker

SCRIPT = """# LIBRARY TEST

## SCENE 1

MARA (cold): You're late.
"""


class FakeBridge:
    def __init__(self):
        self.download_formats: list[str] = []

    def list_library(self, limit=50):
        return {
            "ok": True,
            "clips": [
                {
                    "id": "clip-1",
                    "title": "dialogue s1-mara",
                    "status": "complete",
                    "duration": 12.5,
                    "created_at": "2026-10-30T13:00:00Z",
                }
            ],
        }

    def search_library(self, query, limit=100):
        return {
            "ok": True,
            "clips": [
                {
                    "id": "old-clip-9",
                    "title": f"rain theme ({query})",
                    "status": "complete",
                    "duration": 95.0,
                    "created_at": "2026-03-01T09:00:00Z",
                }
            ],
        }

    def wait_for_clip(self, clip_id, timeout_s=120):
        return {"id": clip_id, "status": "complete", "duration": 12.5}

    def download(self, clip_id, output_dir, fmt="wav"):
        from pathlib import Path

        self.download_formats.append(fmt)
        path = Path(output_dir) / f"import_{clip_id[-4:]}.wav"
        sf.write(str(path), np.zeros(12_000, dtype=np.float32), 24000)
        return path


def make_api_client(tmp_path, monkeypatch, bridge):
    from fastapi.testclient import TestClient

    import drama_studio.api as api_module

    monkeypatch.setattr(api_module, "SunoBridge", lambda *args, **kwargs: bridge)
    app = create_app(tmp_path / "jobs.sqlite3", tmp_path / "projects")
    return TestClient(app)


def test_api_suno_library_lists(tmp_path, monkeypatch):
    client = make_api_client(tmp_path, monkeypatch, FakeBridge())
    response = client.get("/api/suno/library")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["clips"][0]["title"] == "dialogue s1-mara"


def test_api_suno_library_bridge_error_is_502(tmp_path, monkeypatch):
    from drama_studio.suno import SunoError

    class FailingBridge(FakeBridge):
        def list_library(self, limit=50):
            raise SunoError("down")

    client = make_api_client(tmp_path, monkeypatch, FailingBridge())
    assert client.get("/api/suno/library").status_code == 502


def test_api_suno_library_search_lists(tmp_path, monkeypatch):
    client = make_api_client(tmp_path, monkeypatch, FakeBridge())
    response = client.get("/api/suno/library/search", params={"q": "rain"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["clips"][0]["id"] == "old-clip-9"


def test_api_suno_library_search_requires_query(tmp_path, monkeypatch):
    client = make_api_client(tmp_path, monkeypatch, FakeBridge())
    assert client.get("/api/suno/library/search").status_code == 422
    assert (
        client.get("/api/suno/library/search", params={"q": "  "}).status_code
        == 422
    )


def test_api_suno_library_search_bridge_error_is_502(tmp_path, monkeypatch):
    from drama_studio.suno import SunoError

    class FailingBridge(FakeBridge):
        def search_library(self, query, limit=100):
            raise SunoError("down")

    client = make_api_client(tmp_path, monkeypatch, FailingBridge())
    response = client.get("/api/suno/library/search", params={"q": "rain"})
    assert response.status_code == 502


def _library_project(tmp_path):
    store = ProjectStore(tmp_path / "projects")
    project = store.create("Library", "en", SCRIPT)
    project.stems = build_stems(project)
    store.save(project)
    return store, project


def test_import_suno_take_attaches_take(tmp_path):
    import drama_studio.handlers as handler_module

    store, project = _library_project(tmp_path)
    stem = next(item for item in project.stems if item.id == "s1-mara")
    bridge = FakeBridge()
    with mock.patch.object(handler_module, "_STORE", store), mock.patch.object(
        handler_module, "SunoBridge", lambda *args, **kwargs: bridge
    ):
        queue = JobQueue(tmp_path / "jobs.sqlite3")
        job = queue.enqueue(
            "stem.import_suno",
            {"project_id": project.id, "stem_id": stem.id, "clip_id": "clip-1"},
        )
        Worker(
            queue, {"stem.import_suno": handler_module.import_suno_take}, worker_id="test"
        ).run_once()
        finished = queue.get(job.id)
        assert finished.status == "succeeded", finished.error

    assert bridge.download_formats == ["wav"]
    updated = store.get(project.id)
    stem = next(item for item in updated.stems if item.id == "s1-mara")
    assert len(stem.takes) == 1
    take = stem.takes[0]
    assert take.selected is True
    assert take.engine == "suno"
    assert take.clip_id == "clip-1"
    assert (store.project_dir(project.id) / take.file).exists()
    alignment = updated.alignments[stem.id]
    assert alignment.lines and all(line.fallback for line in alignment.lines)
    # An estimate is still a cut: the mixer reads lines/<id>.wav, so importing
    # a clip must produce the sliced clips, not just timing metadata.
    lines_dir = store.project_dir(project.id) / "lines"
    for line in alignment.lines:
        clip = lines_dir / f"{line.id}.wav"
        assert clip.exists(), f"no line clip for {line.id}"
        assert sf.info(str(clip)).frames > 0


def test_estimate_alignment_cuts_real_audio(tmp_path):
    from drama_studio.handlers import _estimate_alignment
    from drama_studio.models import Line

    take = tmp_path / "take.wav"
    sf.write(str(take), np.ones(24_000, dtype=np.float32), 24_000)
    lines = [
        Line(id="s1-01", scene=1, speaker="MARA", text="One two."),
        Line(id="s1-02", scene=1, speaker="MARA", text="Three."),
    ]
    alignment = _estimate_alignment(
        "s1-mara",
        1.0,
        lines,
        take_id="take-1",
        take_path=take,
        output_dir=tmp_path,
    )
    assert [line.id for line in alignment.lines] == ["s1-01", "s1-02"]
    first = tmp_path / "lines" / "s1-01.wav"
    second = tmp_path / "lines" / "s1-02.wav"
    assert first.exists() and second.exists()
    data, sr = sf.read(str(first), dtype="float32")
    assert sr == 24_000 and len(data) > 0


def test_store_repairs_missing_clips_on_legacy_estimate(tmp_path):
    from drama_studio.models import AlignedLine, AlignmentResult, Take

    store, project = _library_project(tmp_path)
    stem = next(item for item in project.stems if item.id == "s1-mara")
    take_path = store.project_dir(project.id) / "audio" / "takes" / "legacy.wav"
    take_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(take_path), np.ones(24_000, dtype=np.float32), 24_000)
    take = Take(
        id="legacy-take",
        file=str(take_path.relative_to(store.project_dir(project.id))),
        engine="suno",
        duration_s=1.0,
        sample_rate=24_000,
        seed=1,
        selected=True,
    )
    stem.takes = [take]
    project.alignments[stem.id] = AlignmentResult(
        stem_id=stem.id,
        aligner="estimate",
        lines=[
            AlignedLine(
                id="s1-01",
                line_id="s1-01",
                take_id=take.id,
                start_s=0.0,
                end_s=0.5,
                fallback=True,
            )
        ],
    )
    store.save(project)
    assert not (store.project_dir(project.id) / "lines" / "s1-01.wav").exists()

    loaded = store.get(project.id)
    clip = store.project_dir(project.id) / "lines" / "s1-01.wav"
    assert clip.exists()
    assert sf.info(str(clip)).frames > 0
    assert loaded.alignments[stem.id].lines[0].take_id == take.id


def test_forced_realign_recuts_suno_voice_switch(tmp_path):
    import drama_studio.handlers as handler_module
    from drama_studio.models import AlignedLine, AlignmentResult, Take

    store, project = _library_project(tmp_path)
    stem = next(item for item in project.stems if item.id == "s1-mara")
    directory = store.project_dir(project.id)
    (directory / "audio" / "takes").mkdir(parents=True, exist_ok=True)
    sf.write(
        str(directory / "audio" / "takes" / "b.wav"),
        np.ones(48_000, dtype=np.float32),
        24_000,
    )
    take = Take(
        id="take-b",
        file="audio/takes/b.wav",
        engine="suno",
        duration_s=2.0,
        sample_rate=24_000,
        seed=2,
        selected=True,
    )
    stem.takes = [take]
    project.alignments[stem.id] = AlignmentResult(
        stem_id=stem.id,
        aligner="manual",
        lines=[
            AlignedLine(
                id="s1-01",
                line_id="s1-01",
                take_id="old-take",
                start_s=0.0,
                end_s=0.5,
                position_s=0.0,
            )
        ],
    )
    store.save(project)

    with mock.patch.object(handler_module, "_STORE", store):
        queue = JobQueue(tmp_path / "jobs.sqlite3")
        job = queue.enqueue(
            "stem.realign",
            {
                "project_id": project.id,
                "stem_id": stem.id,
                "force": True,
            },
        )
        Worker(
            queue, {"stem.realign": handler_module.realign_stem}, worker_id="test"
        ).run_once()
        assert queue.get(job.id).status == "succeeded", queue.get(job.id).error

    alignment = store.get(project.id).alignments[stem.id]
    assert alignment.aligner == "estimate"
    assert all(line.take_id == take.id for line in alignment.lines)
    assert sf.info(str(directory / "lines" / "s1-01.wav")).frames > 0


def test_import_suno_take_requires_clip_id(tmp_path):
    import drama_studio.handlers as handler_module

    store, project = _library_project(tmp_path)
    stem = next(item for item in project.stems if item.id == "s1-mara")
    with mock.patch.object(handler_module, "_STORE", store):
        queue = JobQueue(tmp_path / "jobs.sqlite3")
        job = queue.enqueue(
            "stem.import_suno",
            {"project_id": project.id, "stem_id": stem.id, "clip_id": ""},
        )
        Worker(
            queue, {"stem.import_suno": handler_module.import_suno_take}, worker_id="test"
        ).run_once()
        finished = queue.get(job.id)
        assert finished.status == "failed"
        assert "clip_id" in (finished.error or "")


def test_import_suno_endpoint_enqueues(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import drama_studio.api as api_module

    monkeypatch.setattr(api_module, "SunoBridge", lambda *args, **kwargs: FakeBridge())
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", tmp_path / "projects"))
    project = client.post(
        "/api/projects", json={"title": "Library", "language": "en", "script_text": SCRIPT}
    ).json()
    built = client.post(f"/api/projects/{project['id']}/stems").json()
    stem_id = built["stems"][0]["id"]
    response = client.post(
        f"/api/projects/{project['id']}/stems/{stem_id}/import-suno",
        json={"clip_id": "clip-1"},
    )
    assert response.status_code == 202
    assert response.json()["type"] == "stem.import_suno"
    missing = client.post(
        f"/api/projects/{project['id']}/stems/{stem_id}/import-suno", json={}
    )
    assert missing.status_code == 400
