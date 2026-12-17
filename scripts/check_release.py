"""CI release preflight: every canonical version file must agree.

Usage:
  python scripts/check_release.py                 # compare the seven files
  python scripts/check_release.py --tag v0.4.4    # also require the tag match

The release flow updates seven files (see docs/wiki release-versioning); a
missing one leaves the wizard, API, CLI and web UI reporting different versions.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _regex(path: str, pattern: str) -> str:
    match = re.search(pattern, _read(path), re.MULTILINE)
    if not match:
        raise SystemExit(f"could not find version in {path}")
    return match.group(1)


def collect_versions() -> dict[str, str]:
    package = json.loads(_read("web/package.json"))
    lock = json.loads(_read("web/package-lock.json"))
    return {
        "pyproject.toml": _regex("pyproject.toml", r'^version = "([^"]+)"'),
        "src/drama_studio/__init__.py": _regex(
            "src/drama_studio/__init__.py", r'^__version__ = "([^"]+)"'
        ),
        "installer/__init__.py": _regex(
            "installer/__init__.py", r'^INSTALLER_VERSION = "([^"]+)"'
        ),
        "web/package.json": str(package.get("version", "")),
        "web/package-lock.json": str(lock.get("version", "")),
        "web/package-lock.json packages['']": str(
            lock.get("packages", {}).get("", {}).get("version", "")
        ),
        "installer/packaging/inno/DramaLlama.iss": _regex(
            "installer/packaging/inno/DramaLlama.iss",
            r"iscc /DAppVersion=([0-9][^ ]*)",
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", help="release tag, e.g. v0.4.4")
    args = parser.parse_args(argv)

    versions = collect_versions()
    for name, version in versions.items():
        print(f"{name}: {version}")
    unique = set(versions.values())
    if len(unique) != 1 or not next(iter(unique)):
        print("error: canonical version files disagree", file=sys.stderr)
        return 1
    version = next(iter(unique))

    install = _read("INSTALL.md")
    expected_install = [
        f"DramaLlama-{version}-x86_64.AppImage",
        f"DramaLlama-Setup-{version}.exe",
    ]
    missing = [item for item in expected_install if item not in install]
    if missing:
        print(
            "error: INSTALL.md does not mention the current release assets: "
            + ", ".join(missing),
            file=sys.stderr,
        )
        return 1

    if args.tag is not None:
        tag_version = args.tag.removeprefix("v")
        if tag_version != version:
            print(
                f"error: tag {args.tag} does not match version {version}",
                file=sys.stderr,
            )
            return 1
    print(f"release version {version} is consistent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
