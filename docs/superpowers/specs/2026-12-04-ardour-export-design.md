# Ardour 9 export — design (short)

## Intent

Take what is on the Cut board into an Ardour 9 project and keep editing it
there. Every line and cue must arrive as its own editable region.

**Goals:** a self-contained session folder that opens in Ardour 9 and, apart
from the omissions below, sounds and lines up like the Drama Llama mix.

**Non-goals:** plain WAV stem export, importing Ardour edits back, loudness
normalization, master reverb, spatial staging, the mixer's final peak scaling.

**Anti-goals:** changing how the existing mix sounds; overwriting a session the
user may have edited.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | Drama Llama writes the `.ardour` file itself | Works without Ardour installed; depends on Ardour's file format |
| B | `ardour9-new_empty_session`, then fill in the XML | Less format to write; needs Ardour on the exporting machine and still edits XML |
| C | WAV files plus a script run inside Ardour | No XML dependency; manual step on every export |

A was picked: one click, no Ardour requirement. The format risk is handled by
modelling on, and testing against, Ardour 9.8.

## What the session contains

- **48 kHz**, stereo master bus.
- One track per character (order of first appearance), then **Music** and
  **SFX**. Cues sit on the lane the Cut board shows them in.
- **Voice regions** point into a copy of the whole take, so edges can be dragged
  to recover trimmed audio. Takes are 24, 44.1 or 48 kHz and some are stereo:
  each used take is written once as 48 kHz mono, matching the mixer's downmix.
- **Gain and fades** are Ardour region settings.
- **Speed, pitch, reverb, dereverb:** the clip is rendered to its own file with
  the effect applied. It cannot be undone or extended in Ardour. Gain and fades
  stay adjustable (fade length divided by speed).
- **Disabled clips** are present and muted.
- **Region names** say who and what: `ANNA s1-03 – "I never said that"`.
- **Group buses** Dialogue, Music and SFX sit between the tracks and the master.
- **Other takes** of each exported stem are included in the session as unused
  regions, not placed on the timeline.
- **Cues:** source copied into the session. Loops become repeated regions.
  Telephone/radio filters are rendered in. Ducking under speech is an editable
  region gain envelope.

## Rules

- Placement comes from the same code as `mixer.build_mix` (script-order
  fallback, same-line stagger, speed-adjusted duration, cue anchoring). Share it
  rather than copy it, with a test written first that pins the mix output so the
  refactor cannot change it.
- Overlapping regions on one track must all be audible, as they are in the mix.
- Paths inside the session are relative, so the folder can be moved.
- Each export writes a new folder:
  `data/projects/<slug>/export/ardour/<title>-<timestamp>/`. Nothing is written
  to `~/Ardour`.
- Runs as a queued CPU job.
- A missing take falls back to the saved line clip. If that is missing too, or a
  cue source is missing, skip it and report a warning.
- Spatially staged scenes export dry, with a warning.

## UI

An **Export to Ardour** button on the Cut board, disabled while there are unsaved
edits. When the job finishes it shows the session folder path and any warnings.

## Verification

- Unit tests for placement, file conversion and the session XML.
- Where Ardour is installed (skipped otherwise): render the session with
  `ardour9-export` and compare it with the expected sum of the clips.
- Live browser check of the button, and one manual open in the Ardour GUI.

## My calls (change any of these)

- Scene starts become named Ardour location markers (not discussed).
- The result is a folder path, not a zip download, since app and Ardour run on
  the same machine.

## Left to the builder

Module layout, XML structure, handling of overlaps (for example a second track).

## Decided while building

- Group buses are named `Dialogue Bus`, `Music Bus`, `SFX Bus` so they do not
  collide with the `Music` and `SFX` tracks.
- Where a saved line clip differs from the cut sheet, the export follows the
  sheet (what the Cut board shows) and warns.
- Baked effects are processed at the mixer's 24 kHz, so they sound like the mix.
- Lines with no saved cut, and empty cuts, are left out and named in a warning.
- Voice, music and SFX audio is mono, as in the mix.

