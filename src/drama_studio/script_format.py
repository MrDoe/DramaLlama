"""Deterministic normalization of bracket-tagged audio-drama scripts.

Some exported scripts label each speech with a bracketed header such as
``[Male Voice: Silas, breathless, close]`` and mark scene changes with
``=== SCENE CHANGE: NAME ===``. The generic LLM normalizer used to stop at
the first ``===`` marker and silently drop the rest of the script.

This module rewrites only that attribution/heading syntax into the canonical
screenplay format understood by :func:`drama_studio.parser.parse_script`.
Dialogue is copied verbatim: one physical source line becomes one canonical
speech line, so no words are merged, split, reordered or invented.

When a script does not confidently match this grammar the function returns
``None`` and the caller falls back to the LLM normalizer.
"""

from __future__ import annotations

import re

_VOICE_RE = re.compile(
    r"^\[\s*(?:(?:older|young)\s+)?(?:male|female)\s+voice\s*:\s*(?P<body>.*?)\s*\]$",
    re.IGNORECASE,
)
_NAMED_RE = re.compile(r"^\[\s*(?P<name>[^\[\]:|]{1,60}?)\s*:\s*(?P<body>.*?)\s*\]$")
_BARE_RE = re.compile(r"^\[\s*(?P<name>[^\[\]:|]{1,60}?)\s*\]$")
_SCENE_RE = re.compile(
    r"^=+\s*SCENE\s+CHANGE\s*(?::|—|-)\s*(?P<name>.*?)\s*=+$", re.IGNORECASE
)
_TRACK_RE = re.compile(r"^-+\s*(?:track|szene|scene)\b.*$", re.IGNORECASE)
_STAGE_RE = re.compile(r"^(?:sfx|music|musik|pause|only|silence|beat)\b", re.IGNORECASE)


def _speaker(name: str) -> str:
    """Uppercase a speaker name; empty/too-long names are not parser-safe."""
    cleaned = re.sub(r"\s+", " ", name.strip()).upper()
    return cleaned if 0 < len(cleaned) <= 30 else ""


def _split_voice_body(body: str) -> tuple[str, str]:
    """Split ``Silas, spoken word | 3D: front`` into name and direction."""
    cut = len(body)
    for separator in (",", "|", ";"):
        found = body.find(separator)
        if found != -1:
            cut = min(cut, found)
    name = body[:cut].strip(" .,-|;")
    direction = body[cut:].strip(" ,;|")
    return name, direction


def _header(text: str) -> tuple[str, str] | None:
    """Return ``(speaker, direction)`` for a bracketed speaker header."""
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
    else:
        return None
    if _STAGE_RE.match(inner):
        return None
    match = _VOICE_RE.match(text)
    if match:
        name, direction = _split_voice_body(match.group("body"))
        speaker = _speaker(name)
        return (speaker, direction) if speaker else None
    match = _NAMED_RE.match(text)
    if match:
        speaker = _speaker(match.group("name"))
        return (speaker, match.group("body").strip()) if speaker else None
    match = _BARE_RE.match(text)
    if match:
        speaker = _speaker(match.group("name"))
        return (speaker, "") if speaker else None
    return None


def _stage(text: str) -> str | None:
    """Return the inner text of a bracketed SFX/MUSIC/pause line."""
    if not (text.startswith("[") and text.endswith("]")):
        return None
    inner = text[1:-1].strip()
    return inner if _STAGE_RE.match(inner) else None


def _header_line(speaker: str, direction: str) -> str:
    return f"{speaker} ({direction}):" if direction else f"{speaker}:"


def canonicalize_bracket_script(raw: str) -> str | None:
    """Return canonical screenplay text, or ``None`` for an unknown grammar.

    Recognized syntax:

    * ``-- Track 22: Title`` — metadata, skipped.
    * ``=== SCENE CHANGE: NAME ===`` — starts a numbered ``## SCENE n — NAME``.
    * ``[Male Voice: Silas, delivery | 3D: …]``, ``[Mara: delivery]``,
      ``[Vance]`` — speaker headers; the full delivery text, including the
      3D note, is kept in the canonical parenthetical.
    * ``[SFX: …]``, ``[MUSIC: …]``, ``[Pause …]`` — stage directions, kept
      verbatim in their own scene.
    * Every other non-empty line — a dialogue line, copied verbatim.
    """
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not any(_header(line.strip()) for line in lines if line.strip()):
        return None

    out: list[str] = []
    scene = 1  # the opening section becomes the parser's implicit Scene 1
    current: tuple[str, str] | None = None
    first_speech = False

    for raw_line in lines:
        text = raw_line.strip()
        if not text or _TRACK_RE.match(text):
            continue

        match = _SCENE_RE.match(text)
        if match:
            scene += 1
            out.append(f"## SCENE {scene} — {match.group('name').strip()}")
            out.append("")
            current = None
            first_speech = False
            continue

        if text.startswith("[") and text.endswith("]"):
            stage = _stage(text)
            if stage is not None:
                out.append(f"[{stage}]")
                out.append("")
                current = None
                first_speech = False
                continue
            header = _header(text)
            if header is None:
                # Unrecognized bracket syntax: let the LLM normalize instead.
                return None
            out.append(_header_line(*header))
            current = header
            first_speech = True
            continue

        if current is None:
            out.append(text)
            out.append("")
            continue

        speaker, _direction = current
        if not first_speech:
            # Blank lines finalize a speech in parse_script; repeat the label
            # so every physical line stays its own dialogue line, as before.
            out.append(f"{speaker}:")
        out.append(text)
        out.append("")
        first_speech = False

    return "\n".join(out).strip() + "\n"
