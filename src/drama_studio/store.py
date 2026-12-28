from __future__ import annotations

import json
import os
import re
import shutil
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .models import (
    EngineName,
    Language,
    ParseReport,
    Project,
    ProjectSettings,
    ProjectSummary,
    Script,
    utcnow,
)
from .parser import parse_script
from .reconcile import reconcile_script

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")


def slugify(value: str, limit: int = 60) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_value).strip("-").lower()
    return slug[:limit].strip("-") or "untitled"


class RevisionConflict(Exception):
    """A writer tried to save from an older revision than the one on disk."""

    def __init__(
        self, project_id: str, expected_revision: int, current_revision: int | None
    ) -> None:
        super().__init__(
            f"project {project_id} changed since revision {expected_revision}"
        )
        self.project_id = project_id
        self.expected_revision = expected_revision
        self.current_revision = current_revision


class ProjectDeleted(Exception):
    """A stale writer tried to recreate a tombstoned project."""


class ProjectStore:
    """File-based project store. SQLite is only for jobs, never for content."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def project_dir(self, project_id: str) -> Path:
        if not ID_RE.match(project_id):
            raise ValueError(f"invalid project id {project_id!r}")
        return self.root / project_id

    def _lock_path(self, project_id: str) -> Path:
        if not ID_RE.match(project_id):
            raise ValueError(f"invalid project id {project_id!r}")
        lock_dir = self.root / ".locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        return lock_dir / f"{project_id}.lock"

    @contextmanager
    def _project_lock(self, project_id: str) -> Iterator[None]:
        """Cross-process exclusive lock; released automatically on crash."""
        path = self._lock_path(project_id)
        handle = open(path, "a+b")  # noqa: SIM115 - held across the operation
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def _tombstone(self, project_id: str) -> Path:
        return self.root / ".deleted" / project_id

    def _raise_if_deleted(self, project_id: str) -> None:
        if self._tombstone(project_id).exists():
            raise ProjectDeleted(project_id)

    def create(
        self,
        title: str,
        language: Language,
        raw_script: str,
        *,
        project_id: str | None = None,
        default_engine: EngineName | None = None,
    ) -> Project:
        parsed = parse_script(raw_script, language, title or None)
        final_title = title.strip() or parsed.script.title or "Untitled drama"
        parsed.script.title = final_title
        base = slugify(final_title)
        project_id = project_id or f"{base}-{uuid.uuid4().hex[:6]}"
        project = Project(
            id=project_id,
            title=final_title,
            language=language,
            default_engine=default_engine,
            raw_script=raw_script,
            script=parsed.script,
            report=parsed.report,
            settings=ProjectSettings(),
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        self._tombstone(project_id).unlink(missing_ok=True)
        self.save(project)
        return project

    def save(self, project: Project) -> Project:
        with self._project_lock(project.id):
            return self._save_locked(project)

    def _disk_revision(self, path: Path) -> int | None:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return int(data.get("revision", 0))

    def _save_locked(self, project: Project) -> Project:
        self._raise_if_deleted(project.id)
        directory = self.project_dir(project.id)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "project.json"
        current = self._disk_revision(path)
        if current is None:
            if project.revision != 0:
                raise RevisionConflict(project.id, project.revision, None)
        elif current != project.revision:
            raise RevisionConflict(project.id, project.revision, current)
        project.updated_at = utcnow()
        project.revision += 1
        # Unique per save: API threads and the worker write concurrently, and a
        # shared temp name lets one save rename another's half-written file.
        temp = directory / f"project.json.{uuid.uuid4().hex}.tmp"
        try:
            temp.write_text(
                json.dumps(project.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        # A plain-text copy is handy for git and external tools.
        script_temp = directory / f"script.md.{uuid.uuid4().hex}.tmp"
        try:
            script_temp.write_text(project.raw_script, encoding="utf-8")
            script_temp.replace(directory / "script.md")
        finally:
            script_temp.unlink(missing_ok=True)
        return project

    def update(
        self,
        project_id: str,
        mutate: Callable[[Project], None],
        *,
        expected_revision: int | None = None,
    ) -> Project:
        """Load under the project lock, apply mutate, save as the next revision."""
        with self._project_lock(project_id):
            self._raise_if_deleted(project_id)
            project = self.get(project_id)
            if expected_revision is not None and project.revision != expected_revision:
                raise RevisionConflict(project_id, expected_revision, project.revision)
            mutate(project)
            return self._save_locked(project)

    def get(self, project_id: str) -> Project:
        path = self.project_dir(project_id) / "project.json"
        if self._tombstone(project_id).exists() or not path.exists():
            raise KeyError(project_id)
        project = Project.model_validate_json(path.read_text(encoding="utf-8"))
        # Legacy take_id=None cuts follow the selected take; stamp them so
        # old projects stay readable after multi-track cuts landed.
        # (Legacy Stem.engine / Character.engine keys from pre-project-level
        # projects are ignored by pydantic's default extra=ignore.)
        from .cuts import (
            normalize_alignment,
            repair_missing_estimate_clips,
            repair_per_stem_positions,
        )
        from .models import normalize_references

        for stem in project.stems:
            alignment = project.alignments.get(stem.id)
            if alignment is not None:
                normalize_alignment(alignment, stem.takes)
        # Imported Suno stems used to get timing estimates but no line clips;
        # recreate the missing slices so auto-cutting works on older projects.
        repair_missing_estimate_clips(project, self.project_dir(project_id))
        # Builds before the cut-position fix wrote each stem's own cursor, which
        # put every scene's first line at t=0; clear them so script order rules.
        repair_per_stem_positions(project)
        # A reference that only exists as ref_file gets an entry here so the
        # Stems step can select it by name. Not saved: like the cut stamping
        # above, this repairs the in-memory view and lands on the next save.
        normalize_references(project)
        return project

    def find(self, project_id: str) -> Project | None:
        try:
            return self.get(project_id)
        except (KeyError, ValueError):
            return None

    def list(self) -> list[ProjectSummary]:
        summaries: list[ProjectSummary] = []
        for directory in self.root.iterdir():
            if not directory.is_dir() or not ID_RE.match(directory.name):
                continue
            project = self.find(directory.name)
            if project is None:
                continue
            lines = project.script.iter_lines()
            summaries.append(
                ProjectSummary(
                    id=project.id,
                    title=project.title,
                    language=project.language,
                    scenes=len(project.script.scenes),
                    lines=len(lines),
                    stems=len(project.stems),
                    runtime_estimate_s=(
                        project.report.runtime_estimate_s if project.report else 0.0
                    ),
                    coverage=project.report.coverage if project.report else 0.0,
                    updated_at=project.updated_at,
                )
            )
        summaries.sort(key=lambda item: item.updated_at, reverse=True)
        return summaries

    def clear_tombstone(self, project_id: str) -> None:
        self.project_dir(project_id)
        self._tombstone(project_id).unlink(missing_ok=True)

    def delete(self, project_id: str) -> None:
        directory = self.project_dir(project_id)
        with self._project_lock(project_id):
            if not directory.exists():
                raise KeyError(project_id)
            # A tombstone stops a stale job or request from recreating the
            # directory after this point.
            tombstone = self._tombstone(project_id)
            tombstone.parent.mkdir(parents=True, exist_ok=True)
            tombstone.write_text(utcnow().isoformat(), encoding="utf-8")
            shutil.rmtree(directory)

    def reparse(
        self,
        project: Project,
        *,
        method: str = "deterministic",
        report: ParseReport | None = None,
        script: Script | None = None,
    ) -> Project:
        previous = project.script
        if script is not None:
            project.script = reconcile_script(previous, script)
            project.report = report
        else:
            parsed = parse_script(project.raw_script, project.language, project.title)
            parsed.script.title = project.title
            project.script = reconcile_script(previous, parsed.script)
            project.report = parsed.report
        if project.report is not None:
            project.report.method = "llm" if method == "llm" else "deterministic"
        return self.save(project)
