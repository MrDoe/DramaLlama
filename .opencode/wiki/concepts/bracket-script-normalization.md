---
title: Bracket-script normalization
tags: [parser, llm, suno, script-format]
sourceRefs:
  - src/drama_studio/script_format.py
  - src/drama_studio/llm.py
  - src/drama_studio/api.py
  - src/drama_studio/suno_lyrics.py
lastReviewed: 2026-11-27
---

# Bracket-script normalization

Exported audio-drama scripts often label speeches with bracketed headers
(`[Male Voice: Silas, breathless, close | 3D: front left]`, `[Mara: …]`,
`[Vance]`) and scene changes with `=== SCENE CHANGE: NAME ===`. The generic
LLM normalizer used to stop at the first `===` marker: the old report showed
`coverage: 1.0` with no warnings while 31 of 81 source dialogue lines and
every later SFX cue were missing. The precision-only verbatim gate could not
see the loss.

`canonicalize_bracket_script()` now rewrites that grammar deterministically:
`-- Track n: …` is dropped as metadata, each scene-change marker becomes
`## SCENE n — NAME`, voice headers become canonical
`NAME (full delivery incl. 3D note):` labels, `[SFX/MUSIC/Pause …]` lines stay
bracketed stage directions, and each physical dialogue line remains its own
verbatim line. Both parse endpoints (`llm_parse_script()` and the streaming
endpoint) use this path without an LLM call, so the button is exact and works
while the GPU is busy. Unknown formats still go through the prompt in
`llm.py`, which now describes these markers explicitly.

`parse_normalized()` gained an opt-in recall gate: for bracket scripts every
source dialogue line must survive in the parsed output, or the parse is
rejected instead of silently accepting a truncated script.

See [[concepts/script-to-stem-pipeline]] for the rest of the parse pipeline.

## Suno tags are always square brackets

Suno reads `(...)` as **background vocals**, so direction tags in lyric
sheets must use `[...]`. `suno_lyrics.py` strips both bracket kinds in
`_clean_tag_part()`, the LLM lyric prompt forbids parenthetical tags, and
`check_parenthetical_tags()` rejects a model sheet that uses them, letting
`resolve_suno_lyrics()` fall back to the bracket-only deterministic sheet.
See [[entities/suno-engine]].
