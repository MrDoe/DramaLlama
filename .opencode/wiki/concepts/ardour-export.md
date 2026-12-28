---
title: Ardour 9 export
tags: [export, ardour, cut, multitrack]
sourceRefs:
  - src/drama_studio/ardour_session.py
  - src/drama_studio/ardour_export.py
  - src/drama_studio/mixer.py
  - web/src/components/MultiTrackEditor.tsx
lastReviewed: 2026-12-04
---

# Ardour 9 export

**Export to Ardour** on the Cut board queues `export.ardour`, which writes a new
folder under `<project>/export/ardour/` every time (earlier ones may have been
edited). Design: `docs/superpowers/specs/2026-12-04-ardour-export-design.md`.

## Format facts (Ardour 9.8)

- Skeleton = what `ardour9-new_empty_session` writes. Without its `Config`
  block the session does not load.
- Audio time is superclocks (282240000/s; 5880 per 48 kHz sample).
  A region is `start="a<offset in source>"`, `length="a<len>@a<position>"`.
- Routes need only `PresentationInfo` and two `IO`s; connections are by port name.
- `opaque="0"` makes overlapping regions sum.
- A zero-length region aborts Ardour (`Playlist::relayer` assertion).
- A mono track reaches each side of a stereo master at -3 dB.

## Gotchas found on real projects

- Saved cut times are rounded: a line clip can sit a sample from `start_s`.
- Some line clips no longer match their cut sheet (the mix then plays other
  audio than the board shows), and some are empty.
- The board draws provisional clips for stems with no saved sheet; neither mix
  nor export has them, so the export names those lines.
- Baked effects are processed at the mixer's 24 kHz: the phase vocoder sounds
  different at 48 kHz.

## Related

- [[concepts/cut-board-multitrack]]
- [[concepts/cut-cues-lanes]]
