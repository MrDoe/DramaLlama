"""Persistent install state, installer version and uninstall bookkeeping."""

from __future__ import annotations

from pathlib import Path

from .paths import InstallPaths, default_prefix, resolve_prefix
from .util import InstallerError, utc_now, write_json

STATE_SCHEMA = 1


def new_state(
    *,
    app_version: str,
    installer_version: str,
    prefix: InstallPaths,
    platform: str,
    device: str,
    components: list[str],
) -> dict:
    now = utc_now()
    return {
        "schema": STATE_SCHEMA,
        "app_version": app_version,
        "installer_version": installer_version,
        "created_at": now,
        "updated_at": now,
        "prefix": str(prefix.prefix),
        "data_dir": str(prefix.data),
        "platform": platform,
        "device": device,
        "components": {name: {"status": "pending"} for name in components},
        "created_paths": [],
        "shortcuts": [],
        "docker": {},
        "breeze_de_cpu": False,
        "cosyvoice_cpu": False,
        "cosyvoice_ggml": "",
        "pending_reboot": False,
        "pending_reason": "",
        "completed": False,
    }


def load_state(prefix: str | Path | InstallPaths, *, strict: bool = False) -> dict | None:
    """Read install-state.json.

    With ``strict=True`` an unreadable state file is preserved beside the
    original name and reported, so an install/repair never silently replaces
    component ownership bookkeeping with defaults.
    """
    paths = prefix if isinstance(prefix, InstallPaths) else InstallPaths.for_prefix(prefix)
    path = paths.state_file
    if not path.exists():
        return None
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise TypeError("state file is not a JSON object")
        return data
    except (OSError, ValueError, TypeError) as exc:
        if not strict:
            return None
        stamp = utc_now().replace(":", "").replace("-", "")
        backup = path.with_name(f"install-state.corrupt-{stamp}.json")
        try:
            path.replace(backup)
        except OSError as move_exc:
            raise InstallerError(
                f"install state at {path} is unreadable ({exc}) and could not be "
                f"moved aside: {move_exc}"
            ) from move_exc
        raise InstallerError(
            f"install state at {path} is unreadable ({exc}); it was preserved at "
            f"{backup}. Inspect or remove that file, then rerun the installer."
        ) from exc


def save_state(prefix: str | Path | InstallPaths, state: dict) -> Path:
    paths = prefix if isinstance(prefix, InstallPaths) else InstallPaths.for_prefix(prefix)
    state["updated_at"] = utc_now()
    return write_json(paths.state_file, state)


def set_component(
    state: dict,
    name: str,
    status: str,
    *,
    message: str = "",
    **details: object,
) -> None:
    component = state.setdefault("components", {}).setdefault(name, {})
    component.update(details)
    component["status"] = status
    component["message"] = message
    component["updated_at"] = utc_now()
    if status == "pending_reboot":
        state["pending_reboot"] = True
        state["pending_reason"] = message or "A reboot or re-login is required."


def component_status(state: dict, name: str) -> str:
    return str(state.get("components", {}).get(name, {}).get("status", "missing"))


def add_created_path(state: dict, path: str | Path) -> None:
    value = str(path)
    paths = state.setdefault("created_paths", [])
    if value not in paths:
        paths.append(value)


def add_shortcut(state: dict, path: str | Path) -> None:
    value = str(path)
    shortcuts = state.setdefault("shortcuts", [])
    if value not in shortcuts:
        shortcuts.append(value)


def record_docker(state: dict, **details: object) -> None:
    state.setdefault("docker", {}).update(details)


def write_location_pointer(actual: str | Path) -> Path | None:
    """Let a later default-prefix uninstall find a custom install location."""
    target = default_prefix()
    pointer = target / "location.txt"
    try:
        if Path(actual).resolve() == target.resolve():
            pointer.unlink(missing_ok=True)
            return None
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(str(Path(actual).resolve()) + "\n", encoding="utf-8")
        return pointer
    except OSError:
        return None


def clear_location_pointer() -> None:
    try:
        (default_prefix() / "location.txt").unlink(missing_ok=True)
    except OSError:
        pass


def installed_prefix(explicit: str | Path | None = None) -> InstallPaths:
    return InstallPaths.for_prefix(resolve_prefix(explicit))
