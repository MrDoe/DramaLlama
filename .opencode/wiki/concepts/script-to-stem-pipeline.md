---
title: Script-to-stem pipeline
tags: [parser, llm, stems, alignment, whisper]
sourceRefs:
  - src/drama_studio/parser.py
  - src/drama_studio/llm.py
  - src/drama_studio/stems.py
  - src/drama_studio/aligner.py
  - src/drama_studio/handlers.py
lastReviewed: 2026-11-27
---

# Script-to-stem pipeline

## Parse

`parse_script()` is the safe first pass:

- scene headings (`INT./EXT.`, `SCENE n`, `SZENE n`, Markdown headings)
- `NAME:` and `**NAME** *(direction)*` speakers
- Markdown cast tables; short names resolve to full cast names when unambiguous
- `[SFX]` / `[AMBIENCE]` / `[PAUSE]` stage directions
- Markdown emphasis is stripped from spoken text, but `<sigh>` tags are kept
- coverage = dialogue lines / (dialogue + unparsed); metadata/appendix excluded

The optional LLM path does **not** emit JSON. `normalize_llm_text()` asks the
configured local or hosted model to rewrite any attribution style
(`[NAME] "x"`, `Name: "x"`, `NAME (dir) text`) into the canonical
`NAME (direction): text` form; `parse_normalized()` then runs the deterministic
parser over that text and checks every parsed line is a verbatim normalized
substring of the pasted source. Below 85% coverage it raises `LLMParseError`;
the API falls back to the deterministic result and records a warning. The gate
is what stops the model from paraphrasing dialogue. Bracket-tagged exports
(`[Male Voice: …]`, `=== SCENE CHANGE: … ===`) skip the model entirely and are
normalized deterministically — see
[[concepts/bracket-script-normalization]].

## Stems

`build_stems()` groups lines by `(scene, speaker)`, joins with `" ... "`, and
generates a scene-level instruction from the character description, scene
heading and per-line beats. Existing takes survive a rebuild only when the stem
text and instruction are unchanged.

## Alignment

When a Suno take has no isolated vocal (library imports and other full mixes),
`_estimate_alignment()` assigns word-count-proportional windows with
`confidence=0.05` and `fallback=True` instead of running Whisper. It still
slices real `lines/<segment>.wav` clips from the take: the mixer and Cut board
read those files, so a timing-only estimate makes an imported stem silent.
Older projects whose estimates never wrote the clips are repaired by
`cuts.repair_missing_estimate_clips()` on `ProjectStore.get()`.

A stem is one continuous performance. `WhisperAligner` (CPU int8,
large-v3) produces word timestamps; the vendored `align_cuts()` sequence-matches
script words to ASR words and returns line cut points plus per-line confidence.
Line clips are written to `lines/<line_id>.wav`.

Every produced line carries the `take_id` it was aligned on. A re-render only
runs alignment when the stem has no cut sheet; existing sheets are preserved
and cuts whose take disappeared are ratio-remapped to the replacement. The cut
sheet is therefore take-aware and can mix takes per line — see
[[concepts/take-aware-cuts]].

### `position_s` is a project slot, not a stem offset

`AlignedLine.position_s` means "where this clip sits on the **project** timeline",
and `None` is the documented marker for "derive it from script order". A stem is
one speaker's performance inside one scene, so a cursor counted from 0 inside the
stem is a *stem* offset, and writing it into `position_s` makes every scene's
first line land at t = 0 — `build_mix` then plays the whole play at once. A
five-scene test piece mixed to 35.8 s instead of 175.9 s this way.

Both producers now leave the field alone. `cuts.repair_per_stem_positions` fixes
projects already aligned by the buggy build: if two different *scenes* both open
at 0.0 the numbers cannot be a placement, so they are cleared. It runs in
[[entities/drama-llama-app]]'s `ProjectStore.get`, beside the other legacy
repairs, so the mix, the Cut board and the stage timing all see one corrected
view. Detection lives in one predicate, `cuts.positions_look_per_stem`.

### The cut allowance

`align_cuts()` is owned by the sibling `~/tts_test` session and must not be
forked, and its boundaries are not wrong — they answer a different question. It
reports where the *words* are; the decay after the last consonant is past that,
so cutting exactly there loses 0.4–1.0 s of every line and the whole drama
sounds clipped. The fix belongs in this wrapper, and is `padded_window()`: walk
the cut outward along a 20 ms RMS envelope, stop when the signal stops, bound
both ends by the neighbouring cuts and the take. The allowance can grow a cut
and never shrink one, so a tight exchange gains nothing and a long beat does not
pick up dead air. `AlignedLine.start_s/end_s` store the *padded* window, so the
Cut board edits what the mix actually plays. See [[concepts/cut-region-effects]].



## Related

- [[entities/breeze-engine]]
- [[entities/chatterbox-engine]]
- [[concepts/cut-board-multitrack]]
- [[concepts/take-aware-cuts]]
- [[sources/kepler-stem-pipeline]]
