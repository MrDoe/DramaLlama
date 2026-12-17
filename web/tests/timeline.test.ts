import { describe, expect, it } from "vitest";
import { computeTimeline, segIdOf, type Cut } from "../src/audio/timeline";
import { computeCueSpans } from "../src/audio/cues";
import type { Cue, Project } from "../src/types";

function project(overrides: Partial<Project> = {}): Project {
  return {
    id: "p1",
    title: "Test",
    language: "en",
    raw_script: "",
    script: {
      title: "Test",
      language: "en",
      characters: {},
      scenes: [
        {
          id: 1,
          heading: "Scene 1",
          lines: [
            { id: "s1-01", scene: 1, speaker: "MARA", text: "One.", direction: "", sfx: [], emotion: "", intensity: 3 },
            { id: "s1-02", scene: 1, speaker: "ELIAS", text: "Two.", direction: "", sfx: [], emotion: "", intensity: 3 },
          ],
        },
        {
          id: 2,
          heading: "Scene 2",
          lines: [
            { id: "s2-01", scene: 2, speaker: "MARA", text: "Three.", direction: "", sfx: [], emotion: "", intensity: 3 },
          ],
        },
      ],
    },
    report: null,
    stems: [{ id: "s1" }, { id: "s2" }] as Project["stems"],
    alignments: {},
    cues: [],
    suno: [],
    settings: {
      pause_ms: 500,
      scene_gap_ms: 1200,
      loudness_target: "podcast",
      sfx_library_roots: [],
      exclude_sfx_dirs: [],
    },
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function cut(line_id: string, start_s: number, end_s: number, extra: Partial<Cut> = {}): Cut {
  return { line_id, start_s, end_s, ...extra };
}

describe("computeTimeline", () => {
  it("places lines in script order with pauses and scene gaps", () => {
    const p = project();
    const cuts = {
      s1: [cut("s1-01", 0, 2), cut("s1-02", 0, 1)],
      s2: [cut("s2-01", 0, 3)],
    };
    const timeline = computeTimeline(p, cuts);

    expect(timeline.slots.get("s1-01")?.start).toBe(0);
    expect(timeline.slots.get("s1-01")?.end).toBe(2);
    expect(timeline.slots.get("s1-02")?.start).toBe(2.5);
    expect(timeline.slots.get("s1-02")?.end).toBe(3.5);
    // 3.5 + pause 0.5 + scene gap 1.2
    expect(timeline.slots.get("s2-01")?.start).toBe(5.2);
    // 5.2 + 3s line + pause 0.5 + 2s mixer tail
    expect(timeline.total).toBe(10.7);
    expect(timeline.lineStarts.get("s1-01")).toBe(0);
    expect(timeline.lineStarts.get("s1-02")).toBe(2.5);
  });

  it("keeps explicit freeform positions and staggers segments of one line", () => {
    const p = project();
    const cuts = {
      s1: [
        cut("s1-01", 0, 2, { id: "s1-01-a", position_s: 4 }),
        cut("s1-01", 2, 4, { id: "s1-01-b", position_s: 4 }),
      ],
    };
    const timeline = computeTimeline(p, cuts);

    expect(timeline.slots.get("s1-01-a")?.start).toBe(4);
    expect(timeline.slots.get("s1-01-a")?.end).toBe(6);
    expect(timeline.slots.get("s1-01-b")?.start).toBe(6);
    expect(timeline.slots.get("s1-01-b")?.end).toBe(8);
    expect(segIdOf(cuts.s1[0])).toBe("s1-01-a");
    expect(timeline.lineStarts.get("s1-01")).toBe(4);
  });

  it("applies speed when computing segment duration", () => {
    const p = project();
    const cuts = {
      s1: [cut("s1-01", 0, 4, { speed: 2 })],
    };
    const timeline = computeTimeline(p, cuts);
    expect(timeline.slots.get("s1-01")?.end).toBe(2);
  });
});

function makeCue(overrides: Partial<Cue> = {}): Cue {
  return {
    id: "c1",
    kind: "one_shot",
    sfx_id: "sfx1",
    name: "Door",
    anchor_line_id: "s1-01",
    offset_s: 0,
    position_s: null,
    end_s: null,
    loop: false,
    gain_db: 0,
    ...overrides,
  } as Cue;
}

describe("computeCueSpans", () => {
  it("anchors a one-shot to its line slot", () => {
    const p = project();
    const cuts = { s1: [cut("s1-01", 0, 2)] };
    const timeline = computeTimeline(p, cuts);
    const spans = computeCueSpans(
      p,
      [makeCue({ offset_s: 0.25 })],
      timeline.slots,
      timeline.total,
      { sfx1: 1.5 },
      timeline.lineStarts,
    );
    expect(spans).toHaveLength(1);
    expect(spans[0].start).toBeCloseTo(0.25);
    expect(spans[0].end).toBeCloseTo(1.75);
    expect(spans[0].freeform).toBe(false);
  });

  it("runs a freeform bed to an explicit end or the end of the play", () => {
    const p = project();
    const timeline = computeTimeline(p, {});
    const spans = computeCueSpans(
      p,
      [makeCue({ kind: "bed", position_s: 1, end_s: null, loop: true })],
      timeline.slots,
      timeline.total,
      { sfx1: 4 },
      timeline.lineStarts,
    );
    expect(spans[0].freeform).toBe(true);
    expect(spans[0].start).toBe(1);
    expect(spans[0].end).toBe(timeline.total);
  });

  it("marks a cue pushed past the end as off-timeline instead of hiding it", () => {
    const p = project();
    const timeline = computeTimeline(p, {});
    const spans = computeCueSpans(
      p,
      [makeCue({ position_s: timeline.total + 10 })],
      timeline.slots,
      timeline.total,
      { sfx1: 1 },
      timeline.lineStarts,
    );
    expect(spans).toHaveLength(1);
    expect(spans[0].offTimeline).toBe(true);
    expect(spans[0].end).toBeLessThanOrEqual(timeline.total);
  });
});
