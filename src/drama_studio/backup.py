"""Project backup and restore as portable ZIP archives.

The archive contains ``manifest.json`` plus the project directory under
``project/``. Restore validates every member path before extraction, never
follows symlinks, and swaps the restored directory into place under the
project lock.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from . import __version__
from .models import Project, utcnow
from .store import ID_RE, ProjectStore

FORMAT = "drama-llama-project"
FORMAT_VERSION = 1


class BackupError(Exception):
    """A backup archive is unreadable, unsafe, or cannot be restored."""


def create_backup(store: ProjectStore, project_id: str, output: str | Path) -> dict:
    source = store.project_dir(project_id)
    project_json = source / "project.json"
    if not project_json.is_file():
        raise BackupError(f"project {project_id!r} not found")
    project = Project.model_validate_json(project_json.read_text(encoding="utf-8"))
    output_path = Path(output).expanduser()
    output_resolved = output_path.resolve()
    if output_resolved == source.resolve() or source.resolve() in output_resolved.parents:
        raise BackupError("backup output must be outside the project directory")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    files = sorted(
        path for path in source.rglob("*") if path.is_file() and not path.is_symlink()
    )
    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "app_version": __version__,
        "project_id": project_id,
        "title": project.title,
        "exported_at": utcnow().isoformat(),
        "created_at": project.created_at.isoformat(),
        "files": [path.relative_to(source).as_posix() for path in files],
    }
    temp = output_path.with_name(f"{output_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            )
            for path in files:
                archive.write(path, f"project/{path.relative_to(source).as_posix()}")
        temp.replace(output_path)
    finally:
        temp.unlink(missing_ok=True)
    return manifest


def _validate_member(info: zipfile.ZipInfo) -> None:
    name = info.filename
    if not name or "\\" in name:
        raise BackupError(f"unsafe archive member {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
        raise BackupError(f"unsafe archive member {name!r}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        raise BackupError(f"archive contains a symlink: {name!r}")
    if name == "manifest.json":
        return
    if name == "project" or name.startswith("project/"):
        return
    raise BackupError(f"unexpected archive member {name!r}")


def restore_backup(
    store: ProjectStore,
    archive_path: str | Path,
    *,
    replace: bool = False,
) -> Project:
    source = Path(archive_path)
    if not source.is_file():
        raise BackupError(f"backup archive not found: {source}")
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as exc:
        raise BackupError(f"not a valid ZIP archive: {source}") from exc
    staging: Path | None = None
    try:
        infos = archive.infolist()
        for info in infos:
            _validate_member(info)
        try:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
        except (KeyError, ValueError) as exc:
            raise BackupError("backup is missing a readable manifest.json") from exc
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BackupError("archive is not a Drama Llama project backup")
        if manifest.get("format_version") != FORMAT_VERSION:
            raise BackupError(
                f"unsupported backup format version {manifest.get('format_version')!r}"
            )
        project_id = str(manifest.get("project_id") or "")
        if not ID_RE.match(project_id):
            raise BackupError(f"invalid project id in backup: {project_id!r}")
        target = store.project_dir(project_id)

        staging = Path(
            tempfile.mkdtemp(prefix=f".restore-{project_id}-", dir=store.root)
        )
        for info in infos:
            if info.is_dir() or info.filename == "manifest.json":
                continue
            relative = PurePosixPath(info.filename).relative_to("project")
            destination = staging.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as reader, destination.open("wb") as writer:
                shutil.copyfileobj(reader, writer)
        project_file = staging / "project.json"
        if not project_file.is_file():
            raise BackupError("backup does not contain project.json")
        try:
            project = Project.model_validate_json(
                project_file.read_text(encoding="utf-8")
            )
        except ValueError as exc:
            raise BackupError(f"backup project.json is invalid: {exc}") from exc
        if project.id != project_id:
            raise BackupError(
                f"project.json id {project.id!r} does not match manifest {project_id!r}"
            )
        with store._project_lock(project_id):
            if target.exists() and not replace:
                raise BackupError(
                    f"project {project_id!r} already exists; pass --replace to overwrite"
                )
            old: Path | None = None
            if target.exists():
                old = store.root / f".restore-old-{project_id}-{uuid.uuid4().hex[:8]}"
                target.replace(old)
            try:
                staging.replace(target)
            except Exception:
                if old is not None and old.exists() and not target.exists():
                    old.replace(target)
                raise
            store.clear_tombstone(project_id)
            if old is not None:
                shutil.rmtree(old, ignore_errors=True)
        staging = None
        return project
    finally:
        archive.close()
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
