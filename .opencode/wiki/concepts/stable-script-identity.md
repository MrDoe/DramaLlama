---
title: Stable script identity across reparses
tags: [parser, reconciliation, line-ids, scene-ids, cuts, cues]
sourceRefs:
  - src/drama_studio/reconcile.py
  - src/drama_studio/store.py
  - tests/test_reconciliation.py
lastReviewed: 2026-12-17
---

# Stable script identity across reparses

The parser numbers scenes and lines positionally (`s1-01`), which is right for
a fresh parse but would renumber every later line when a script is edited and
re-parsed. Saved cuts, line-anchored cues, cues' scene lookups and staged scene
keys are keyed by those IDs, so silently shifting IDs would attach old edits to
different dialogue.

`ProjectStore.reparse()` now runs `reconcile_script(previous, new)` for both
deterministic and LLM/structured parses:

- **Scenes:** `SequenceMatcher` on headings keeps old IDs on equal headings and
  pairs modified headings inside replace blocks; truly new scenes get an ID above
  every old/new scene ID.
- **Lines:** exact matches on `(speaker, text, direction)` keep old IDs. Inside a
  replace block, same-speaker lines are paired in order, so editing a line's text
  preserves its ID. Unpaired new lines get fresh `s<scene>-x<random>` IDs that are
  never reused from removed lines, avoiding accidental reattachment of old cues.
- Every line's `scene` field is rewritten to its remapped scene ID.

Repeated parses of unchanged text are stable because newly allocated IDs are
preserved by the same content matching on the next parse. Full destructive
reconciliation (dropping takes/alignments for changed sources) remains the job
of `POST /stems` and `build_stems()`.
