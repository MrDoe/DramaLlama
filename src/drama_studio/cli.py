from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from .config import (
    DATA_DIR,
    DB_PATH,
    HOST,
    PORT,
    PROJECTS_DIR,
    SUNO_BRIDGE_URL,
    ensure_dirs,
)

try:
    from .handlers import default_handlers
except ModuleNotFoundError as exc:
    missing = getattr(exc, "name", None) or str(exc)
    print(
        f"error: missing Python dependency {missing!r}.\n"
        "Drama Llama must run with the TTS virtualenv that contains soundfile, "
        "numpy, faster-whisper, etc.\n"
        "Use ~/.venvs/qwen3tts/bin/python (or set DRAMA_LLAMA_BIN) instead of "
        "the system interpreter.\n"
        "  ~/.venvs/qwen3tts/bin/python -m drama_studio.cli serve",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc
from .jobs import JobQueue
from .worker import Worker


def _queue() -> JobQueue:
    ensure_dirs()
    return JobQueue(DB_PATH)


def cmd_init(_: argparse.Namespace) -> int:
    ensure_dirs()
    queue = _queue()
    print(f"data:     {DATA_DIR}")
    print(f"projects: {PROJECTS_DIR}")
    print(f"queue:    {DB_PATH}")
    print(f"jobs:     {queue.stats()}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    ensure_dirs()
    bridge_proc = _ensure_suno_bridge() if args.suno_bridge else None
    worker: Worker | None = None
    thread: threading.Thread | None = None

    if args.worker:
        queue = _queue()
        worker = Worker(
            queue,
            default_handlers(),
            poll_interval=args.poll,
            recover_stale_after_s=args.stale_after,
        )
        thread = threading.Thread(target=worker.run_forever, daemon=True)
        thread.start()
        print(f"worker started in-process (poll {args.poll}s)")

    try:
        uvicorn.run(
            create_app(),
            host=args.host,
            port=args.port,
            log_level=args.log_level,
        )
    finally:
        if worker is not None:
            # Ask the active handler to stop, wait briefly for its cooperative
            # checkpoint, then free resident models. A handler still blocked in
            # an engine call leaves a recoverable lease for the next start.
            worker.stop(cancel_active=True)
            if thread is not None:
                thread.join(timeout=10)
        try:
            from . import handlers as handler_module

            handler_module._MANAGER.unload_all()
        except Exception:
            pass
        if bridge_proc is not None and bridge_proc.poll() is None:
            bridge_proc.terminate()
    return 0


def _suno_bridge_port() -> int:
    """HTTP port of the Suno sidecar (env override wins, else SUNO_BRIDGE_URL)."""
    if os.environ.get("SUNO_BRIDGE_PORT"):
        return int(os.environ["SUNO_BRIDGE_PORT"])
    try:
        return urlparse(SUNO_BRIDGE_URL).port or 9430
    except ValueError:
        return 9430


def _suno_bridge_healthy(port: int) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=2
        ) as response:
            return response.status == 200
    except Exception:
        return False


def _tcp_in_use(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _bettersuno_env(env: dict[str, str]) -> None:
    """Point the bridge at the bundled submodule unless a legacy path exists.

    cli used to force ``~/code/bettersuno-mcp`` unconditionally. On a clean
    install that path does not exist, so the bridge ignored the working
    ``suno-bridge/node_modules`` resolution and failed to load its modules.
    """
    if env.get("BETTERSUNO_MCP_DIR"):
        return
    legacy = Path.home() / "code" / "bettersuno-mcp"
    if legacy.exists():
        env["BETTERSUNO_MCP_DIR"] = str(legacy)


def _breeze_de_binary_default() -> Path:
    name = "breeze-server.exe" if os.name == "nt" else "breeze-server"
    tag = "windows-x64-vulkan" if os.name == "nt" else "linux-x64-vulkan"
    return (
        Path.home()
        / "code"
        / "breeze-tts-cpp"
        / f"breeze-tts-2-v0.1.6-{tag}"
        / name
    )


def _web_needs_build() -> bool:
    root = Path(__file__).resolve().parents[2]
    web = root / "web"
    dist = web / "dist"
    if not (dist / "index.html").exists():
        return True
    stamp = (dist / "index.html").stat().st_mtime
    watched = [
        web / "src",
        web / "public",
        web / "index.html",
        web / "package.json",
        web / "vite.config.ts",
        web / "tsconfig.json",
    ]
    for item in watched:
        if not item.exists():
            continue
        files = [item] if item.is_file() else [p for p in item.rglob("*") if p.is_file()]
        if any(path.stat().st_mtime > stamp for path in files):
            return True
    return False


def _prepare_web(*, build: bool) -> bool:
    """Build web/dist when needed. Returns False on a missing build."""
    root = Path(__file__).resolve().parents[2]
    web = root / "web"
    dist = web / "dist"
    if not build:
        if (dist / "index.html").exists():
            return True
        print(
            "error: web/dist/index.html is missing and --no-build was given",
            file=sys.stderr,
        )
        return False
    if not _web_needs_build():
        print("web/dist is up to date.")
        return True
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if npm is None:
        if (dist / "index.html").exists():
            print("warning: npm not found; using the existing web/dist", file=sys.stderr)
            return True
        print("error: npm is required to build the web UI", file=sys.stderr)
        return False
    if not (web / "node_modules").is_dir():
        print("Installing web dependencies...")
        if subprocess.call([npm, "install"], cwd=web) != 0:
            return False
    print("Building web UI...")
    return subprocess.call([npm, "run", "build"], cwd=web) == 0


def _open_when_ready(url: str, health_url: str, timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2) as response:
                if response.status == 200:
                    webbrowser.open(url)
                    return
        except Exception:
            pass
        time.sleep(0.5)


def cmd_ui(args: argparse.Namespace) -> int:
    """Build if stale, start the API, then open the browser when healthy."""
    if not _prepare_web(build=args.build):
        return 1
    browse_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    url = f"http://{browse_host}:{args.port}"
    if args.open:
        threading.Thread(
            target=_open_when_ready,
            args=(url, f"{url}/api/health"),
            daemon=True,
        ).start()
    serve_args = argparse.Namespace(
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        worker=args.worker,
        suno_bridge=args.suno_bridge,
        poll=args.poll,
        stale_after=args.stale_after,
    )
    return cmd_serve(serve_args)


def _ensure_suno_bridge() -> subprocess.Popen | None:
    """Start the BetterSuno sidecar if needed. Best-effort: never fail `serve`.

    Returns the child process when this command owns it (caller terminates it
    on shutdown), else None when the bridge was already up or could not start.
    """
    port = _suno_bridge_port()
    if _suno_bridge_healthy(port):
        print(f"Suno bridge already running on http://127.0.0.1:{port}")
        return None
    root = Path(__file__).resolve().parents[2]
    script = root / "suno-bridge" / "server.mjs"
    if not script.exists():
        print(f"warning: {script} not found; Suno engine will be unavailable",
              file=sys.stderr)
        return None
    ws_port = int(os.environ.get("MCP_WS_PORT", "9423"))
    if _tcp_in_use(ws_port):
        print(
            f"warning: ws://127.0.0.1:{ws_port} is already owned (likely the opencode "
            "bettersuno-mcp server); skipping Suno bridge auto-start. "
            "Stop the other owner or run `drama-llama suno-bridge` manually.",
            file=sys.stderr,
        )
        return None
    env = dict(os.environ)
    _bettersuno_env(env)
    env.setdefault("SUNO_BRIDGE_PORT", str(port))
    log_path = DATA_DIR / "suno-bridge.log"
    try:
        with open(log_path, "ab") as log_file:
            try:
                proc = subprocess.Popen(
                    ["node", str(script)],
                    env=env,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                )
            except FileNotFoundError:
                print("warning: node not found; Suno engine will be unavailable",
                      file=sys.stderr)
                return None
    except OSError as exc:
        print(f"warning: cannot open {log_path}: {exc}; Suno bridge not started",
              file=sys.stderr)
        return None
    for _ in range(50):
        if _suno_bridge_healthy(port):
            print(f"Suno bridge on http://127.0.0.1:{port} (log {log_path})")
            return proc
        if proc.poll() is not None:
            print(
                f"warning: Suno bridge exited during startup; see {log_path}. "
                "Suno engine will be unavailable.",
                file=sys.stderr,
            )
            return None
        time.sleep(0.2)
    print(
        f"warning: Suno bridge did not answer on :{port} within 10s; "
        f"see {log_path}. Continuing without it.",
        file=sys.stderr,
    )
    return proc


def cmd_worker(args: argparse.Namespace) -> int:
    queue = _queue()
    worker = Worker(
        queue,
        default_handlers(),
        poll_interval=args.poll,
        recover_stale_after_s=args.stale_after,
    )
    if args.once:
        worked = worker.run_once()
        print("ran one job" if worked else "queue empty")
        return 0
    print(f"worker {worker.worker_id} watching {DB_PATH}")
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        worker.stop(cancel_active=True)
        print("stopped")
    return 0


def cmd_suno_bridge(args: argparse.Namespace) -> int:
    root = Path(__file__).resolve().parents[2]
    script = root / "suno-bridge" / "server.mjs"
    if not script.exists():
        print(f"error: {script} not found", file=sys.stderr)
        return 1
    env = dict(os.environ)
    _bettersuno_env(env)
    env.setdefault("SUNO_BRIDGE_PORT", str(args.port))
    bettersuno = env.get("BETTERSUNO_MCP_DIR") or "suno-bridge/node_modules"
    print(f"Suno bridge on http://127.0.0.1:{args.port} (BetterSuno {bettersuno})")
    try:
        return subprocess.call(["node", str(script)], env=env)
    except KeyboardInterrupt:
        return 0


def cmd_breeze_de(args: argparse.Namespace) -> int:
    binary = Path(args.binary).expanduser()
    if not binary.exists():
        # Fall back to a sibling extracted directory or a PATH lookup.
        name = "breeze-server.exe" if os.name == "nt" else "breeze-server"
        candidates = [
            _breeze_de_binary_default(),
            Path.home()
            / "code"
            / "breeze-tts-cpp"
            / "breeze-tts-2-v0.1.3-linux-x64-vulkan"
            / "breeze-server",
        ]
        on_path = shutil.which(name)
        if on_path:
            candidates.append(Path(on_path))
        for cand in candidates:
            if cand.exists():
                binary = cand
                break
    if not binary.exists():
        print(f"error: breeze-server binary not found at {binary}", file=sys.stderr)
        print("download from https://github.com/HoppouAI/Breeze-TTS-2.cpp/releases", file=sys.stderr)
        return 1
    model = Path(args.model).expanduser()
    if not model.exists():
        print(f"error: model not found at {model}", file=sys.stderr)
        return 1
    port = args.port
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    cpu = bool(args.cpu) or os.environ.get("BREEZE_DE_CPU", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not cpu:
        if "BREEZE_DE_VK_DEVICE" in env:
            env["GGML_VK_DEVICE"] = env["BREEZE_DE_VK_DEVICE"]
        elif "GGML_VK_DEVICE" not in env:
            env["GGML_VK_DEVICE"] = "1"
    command = [str(binary), str(model), "--port", str(port), "--host", "127.0.0.1"]
    if cpu:
        command.append("--cpu")
    print(f"Breeze-DE sidecar on {url} (model {model}, {'CPU' if cpu else 'Vulkan/CPU'})")
    print(f"set BREEZE_DE_URL={url} for Drama Llama")
    try:
        return subprocess.call(command, env=env)
    except KeyboardInterrupt:
        return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    queue = _queue()
    for job in queue.list_jobs(args.status, args.limit):
        print(
            f"{job.id}  {job.status:9s} {job.type:20s} "
            f"{job.progress:5.1%}  {job.message[:60]}"
        )
    return 0


def cmd_enqueue(args: argparse.Namespace) -> int:
    queue = _queue()
    payload = json.loads(args.payload) if args.payload else {}
    job = queue.enqueue(args.type, payload, priority=args.priority)
    print(job.id)
    return 0


def cmd_demo_render(args: argparse.Namespace) -> int:
    from .models import StemRenderRequest

    ensure_dirs()
    project_dir = PROJECTS_DIR / "demo"
    project_dir.mkdir(parents=True, exist_ok=True)
    request = StemRenderRequest(
        project_id="demo",
        stem_id="s1-mara",
        speaker="MARA",
        text=args.text,
        instruction="Cold, controlled, barely containing irritation.",
        output_dir=str(project_dir),
        candidates=args.candidates,
        seed=args.seed,
    )
    queue = _queue()
    job = queue.enqueue("stem.render.fake", request.model_dump(mode="json"))
    print(f"enqueued {job.id} -> {project_dir}")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    from .backup import BackupError, create_backup
    from .store import ProjectStore

    ensure_dirs()
    store = ProjectStore(PROJECTS_DIR)
    try:
        manifest = create_backup(store, args.project_id, args.output)
    except (BackupError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"backed up {manifest['project_id']} "
        f"({len(manifest['files'])} files) to {args.output}"
    )
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    from .backup import BackupError, restore_backup
    from .store import ProjectStore

    ensure_dirs()
    store = ProjectStore(PROJECTS_DIR)
    try:
        project = restore_backup(store, args.archive, replace=args.replace)
    except (BackupError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"restored {project.id}: {project.title}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="drama-llama")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create data directories and the job database")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="run the FastAPI server")
    p.add_argument("--host", default=HOST)
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--log-level", default="info")
    p.add_argument("--worker", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument(
        "--suno-bridge",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="auto-start the BetterSuno sidecar (:9430) with serve",
    )
    p.add_argument("--poll", type=float, default=0.5)
    p.add_argument("--stale-after", type=float, default=300)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser(
        "ui",
        help="build the web UI if needed, serve, and open the browser",
    )
    p.add_argument("--host", default=HOST)
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--log-level", default="info")
    p.add_argument("--worker", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--suno-bridge", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--open", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--build", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--poll", type=float, default=0.5)
    p.add_argument("--stale-after", type=float, default=300)
    p.set_defaults(func=cmd_ui)

    p = sub.add_parser("worker", help="run the job worker")
    p.add_argument("--once", action="store_true")
    p.add_argument("--poll", type=float, default=0.5)
    p.add_argument("--stale-after", type=float, default=300)
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("suno-bridge", help="run the BetterSuno HTTP sidecar")
    p.add_argument("--port", type=int, default=9430)
    p.set_defaults(func=cmd_suno_bridge)

    p = sub.add_parser("breeze-de", help="run the German Breeze (Breeze-TTS-2.cpp) sidecar")
    p.add_argument("--port", type=int, default=8137)
    p.add_argument("--binary", default=str(_breeze_de_binary_default()))
    p.add_argument(
        "--model",
        default=str(Path.home() / "models" / "Articulatio-DE-Stream-TTS-v1.5-Q8_0.gguf"),
    )
    p.add_argument(
        "--cpu",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="force the CPU backend (--no-cpu leaves Vulkan enabled)",
    )
    p.set_defaults(func=cmd_breeze_de)

    p = sub.add_parser("jobs", help="list jobs")
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_jobs)

    p = sub.add_parser("enqueue", help="enqueue a raw job")
    p.add_argument("type")
    p.add_argument("payload", nargs="?", default="{}")
    p.add_argument("--priority", type=int, default=0)
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("demo-render", help="enqueue a fake stem render")
    p.add_argument("--text", default="You're late. Four days after the funeral.")
    p.add_argument("--candidates", type=int, default=2)
    p.add_argument("--seed", type=int, default=42)
    p.set_defaults(func=cmd_demo_render)

    p = sub.add_parser("backup", help="write a project to a portable ZIP archive")
    p.add_argument("project_id")
    p.add_argument("-o", "--output", required=True, help="output ZIP path")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="restore a project from a backup ZIP")
    p.add_argument("archive")
    p.add_argument(
        "--replace",
        action="store_true",
        help="overwrite an existing project with the same id",
    )
    p.set_defaults(func=cmd_restore)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
