from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from drama_studio.ardour_export import export_ardour
from drama_studio.models import (
    AlignedLine,
    AlignmentResult,
    Character,
    Cue,
    Line,
    MasterReverbSettings,
    Project,
    ProjectSettings,
    Scene,
    Script,
    Stem,
    Take,
)

SC = 5880  # superclocks per 48 kHz sample
NOW = datetime(2026, 1, 2, 3, 4, 5)


def tone(seconds, level=0.25, rate=24000, freq=200):
    t = np.arange(int(seconds * rate)) / rate
    return (level * np.sin(2 * np.pi * freq * t)).astype(np.float32)


class Fixture:
    """One speaker, two lines cut from a 4 s take, plus a second take."""

    def __init__(self, tmp_path, speaker="ANNA", title="Night Train"):
        self.dir = tmp_path / "demo"
        (self.dir / "audio" / "takes").mkdir(parents=True)
        (self.dir / "lines").mkdir()
        take = tone(4.0)
        sf.write(self.dir / "audio/takes/one.wav", take, 24000)
        # A stereo take at another rate: it must come out as 48 kHz mono.
        sf.write(self.dir / "audio/takes/two.wav", np.stack([tone(3.0, rate=44100)] * 2, 1), 44100)
        sf.write(self.dir / "lines/s1-01.wav", take[24000:48000], 24000)
        sf.write(self.dir / "lines/s1-02.wav", take[48000:72000], 24000)
        sf.write(self.dir / "rain.wav", tone(1.0, 0.1), 24000)
        lines = [
            Line(id="s1-01", scene=1, speaker=speaker, text="I never said that."),
            Line(id="s1-02", scene=1, speaker=speaker, text="word " * 30),
        ]
        takes = [
            Take(id="one", file="audio/takes/one.wav", engine="fake", duration_s=4,
                 sample_rate=24000, seed=1, selected=True),
            Take(id="two", file="audio/takes/two.wav", engine="suno", duration_s=3,
                 sample_rate=44100, seed=2),
        ]
        self.project = Project(
            id="demo", title=title, language="en", raw_script="",
            script=Script(
                title=title,
                characters={speaker: Character(id=speaker, name=speaker)},
                scenes=[Scene(id=1, heading="THE STATION", lines=lines)],
            ),
            stems=[Stem(id="st1", scene=1, speaker=speaker, line_ids=["s1-01", "s1-02"],
                        text="x", instruction="", takes=takes)],
            alignments={"st1": AlignmentResult(stem_id="st1", lines=[
                AlignedLine(id="s1-01", line_id="s1-01", take_id="one",
                            start_s=1, end_s=2, position_s=0.5),
                AlignedLine(id="s1-02", line_id="s1-02", start_s=2, end_s=3, position_s=2.0),
            ])},
            settings=ProjectSettings(),
        )

    @property
    def cuts(self):
        return self.project.alignments["st1"].lines

    def lookup(self, sfx_id):
        if sfx_id == "rain":
            return SimpleNamespace(path=str(self.dir / "rain.wav"))
        return None

    def export(self):
        self.result = export_ardour(self.project, self.dir, self.lookup, now=NOW)
        self.folder = self.dir / self.result["folder"]
        self.root = ET.parse(self.dir / self.result["session_file"]).getroot()
        self.audio = self.folder / "interchange" / self.folder.name / "audiofiles"
        return self

    def tracks(self):
        routes = [r.get("name") for r in self.root.find("Routes") if r.get("audio-playlist")]
        playlists = self.root.find("Playlists")
        return {name: playlists.find(f"Playlist[@name='{name}.1']").findall("Region") for name in routes}

    def source_file(self, region):
        source = self.root.find(f"Sources/Source[@id='{region.get('source-0')}']")
        return self.audio / source.get("name")


def times(region):
    """(position, start, length) in 48 kHz samples."""
    length, position = region.get("length").split("@")
    return tuple(int(v[1:]) // SC for v in (position, region.get("start"), length))


def test_regions_point_into_the_take(tmp_path):
    fx = Fixture(tmp_path).export()
    tracks = fx.tracks()

    assert list(tracks) == ["ANNA", "Music", "SFX"]
    first, second = tracks["ANNA"]
    assert times(first) == (24000, 48000, 48000)
    assert times(second) == (96000, 96000, 48000)  # take_id None = selected take
    info = sf.info(str(fx.source_file(first)))
    assert (info.samplerate, info.channels, info.frames) == (48000, 1, 192000)
    assert fx.source_file(first) == fx.source_file(second)
    assert first.get("name") == 'ANNA s1-01 – "I never said that."'
    assert len(second.get("name")) < 70 and second.get("name").endswith('…"')
    marks = [loc for loc in fx.root.find("Locations") if loc.get("flags") == "IsMark"]
    assert [(m.get("name"), m.get("start")) for m in marks] == [("THE STATION", f"a{24000 * SC}")]
    assert fx.result["tracks"] == 3 and fx.result["regions"] == 2
    assert fx.result["warnings"] == []
    assert fx.result["folder"] == "export/ardour/Night_Train-20260102-030405"
    assert fx.result["display_path"] == str(fx.folder.resolve())


def test_gain_stays_on_the_region(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[0].gain_db = -6.0
    fx.cuts[0].fade_in_s = 0.25
    first = fx.export().tracks()["ANNA"][0]

    assert float(first.get("scale-amplitude")) == pytest.approx(10 ** (-6 / 20))
    assert first.find("FadeIn/AutomationList/events").text == f"a0 0\na{12000 * SC} 1\n"


def test_effects_are_baked_and_fades_scaled(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[0].speed = 2.0
    fx.cuts[0].fade_out_s = 0.5
    fx.cuts[1].reverb_mix = 0.4
    first, second = fx.export().tracks()["ANNA"]

    assert times(first) == (24000, 0, 24000)  # own file, half as long
    assert sf.info(str(fx.source_file(first))).frames == 24000
    assert first.find("FadeOut/AutomationList/events").text == f"a0 1\na{12000 * SC} 0\n"
    assert times(second)[1:] == (0, 48000)
    assert fx.source_file(first) != fx.source_file(second)


def test_disabled_clip_is_muted(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[1].enabled = False
    first, second = fx.export().tracks()["ANNA"]

    assert (first.get("muted"), second.get("muted")) == ("0", "1")


def test_loop_cue_repeats_and_ducks(tmp_path):
    fx = Fixture(tmp_path)
    fx.project.cues = [
        Cue(id="m", sfx_id="rain", name="theme", kind="music", position_s=0.0,
            end_s=2.5, loop=True, gain_db=-12),
        Cue(id="s", sfx_id="rain", name="door", kind="one_shot",
            anchor_line_id="s1-02", offset_s=0.25, filter="telephone"),
    ]
    tracks = fx.export().tracks()

    music = tracks["Music"]
    assert [times(r) for r in music] == [(0, 0, 48000), (48000, 0, 48000), (96000, 0, 24000)]
    assert [r.get("name") for r in music] == ["theme", "theme (2)", "theme (3)"]
    assert float(music[0].get("scale-amplitude")) == pytest.approx(10 ** (-12 / 20))
    # Speech starts at 0.5 s: the first repeat steps down, by 4.5 dB, partway.
    values = [float(line.split()[1]) for line in
              music[0].find("Envelope/AutomationList/events").text.splitlines()]
    assert values[0] == 1.0
    assert min(values) == pytest.approx(10 ** (-4.5 / 20), abs=1e-3)
    (door,) = tracks["SFX"]
    assert times(door) == (108000, 0, 48000)
    assert door.find("Envelope") is None  # one-shots are not ducked
    assert fx.source_file(door) != fx.source_file(music[0])  # filter is baked


def test_other_takes_are_in_the_library(tmp_path):
    fx = Fixture(tmp_path).export()
    library = fx.root.findall("Regions/Region")

    assert [r.get("name") for r in library] == ["ANNA st1 T1 fake", "ANNA st1 T2 suno"]
    info = sf.info(str(fx.source_file(library[1])))
    assert (info.samplerate, info.channels) == (48000, 1)
    assert times(library[1]) == (0, 0, info.frames)


def test_missing_take_falls_back_to_line_clip(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[0].take_id = "gone"
    first = fx.export().tracks()["ANNA"][0]

    assert times(first) == (24000, 0, 48000)
    assert any("s1-01" in w and "take" in w for w in fx.result["warnings"])


def test_legacy_sheet_without_alignments_uses_line_clips(tmp_path):
    fx = Fixture(tmp_path)
    fx.project.alignments = {}
    fx.export()

    assert [times(r)[1:] for r in fx.tracks()["ANNA"]] == [(0, 48000), (0, 48000)]
    assert len(fx.root.findall("Regions/Region")) == 2
    assert fx.result["warnings"] == []


def test_missing_clip_and_sfx_warn(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[0].take_id = "gone"
    (fx.dir / "lines/s1-01.wav").unlink()
    fx.project.cues = [Cue(id="x", sfx_id="nope", name="ghost", position_s=0.0),
                       Cue(id="y", sfx_id="rain", name="late", position_s=99.0)]
    fx.project.settings.master_reverb = MasterReverbSettings(enabled=True, ir_path="ir.wav")
    fx.export()

    assert len(fx.tracks()["ANNA"]) == 1
    text = "\n".join(fx.result["warnings"])
    assert "s1-01" in text and "ghost" in text and "cue late is not in the mix" in text
    assert "master reverb" in text


def test_window_and_cue_are_clamped(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[1].start_s, fx.cuts[1].end_s = 3.5, 9.0  # the take is 4 s long
    fx.project.cues = [Cue(id="n", sfx_id="rain", name="early", kind="one_shot",
                           anchor_line_id="s1-01", offset_s=-5.0)]
    tracks = fx.export().tracks()

    assert times(tracks["ANNA"][1]) == (96000, 168000, 24000)
    assert times(tracks["SFX"][0])[0] == 0


def test_hostile_title_and_speaker(tmp_path):
    fx = Fixture(tmp_path, speaker="Music", title='../Ärger: "a/b" <&>').export()

    assert fx.folder.parent == fx.dir / "export" / "ardour"
    assert list(fx.tracks()) == ["Music 2", "Music", "SFX"]


def test_second_export_does_not_overwrite(tmp_path):
    fx = Fixture(tmp_path).export()
    first = fx.folder
    session = first / f"{first.name}.ardour"
    session.write_text("edited by the user")
    fx.export()

    assert fx.folder != first
    assert session.read_text() == "edited by the user"


def test_nothing_to_export(tmp_path):
    fx = Fixture(tmp_path)
    fx.project.alignments = {}
    for clip in (fx.dir / "lines").iterdir():
        clip.unlink()

    with pytest.raises(ValueError, match="nothing to export"):
        export_ardour(fx.project, fx.dir, fx.lookup, now=NOW)
    assert not list((fx.dir / "export" / "ardour").glob("*"))


def test_empty_clip_is_left_out_with_a_warning(tmp_path):
    # Ardour aborts on a zero-length region.
    fx = Fixture(tmp_path)
    fx.cuts[0].start_s, fx.cuts[0].end_s = 7.0, 8.0  # past the 4 s take
    sf.write(fx.dir / "lines/s1-01.wav", np.zeros(0, dtype=np.float32), 24000)
    fx.export()

    (only,) = fx.tracks()["ANNA"]
    assert times(only)[2] == 48000
    assert any("s1-01" in w and "empty" in w for w in fx.result["warnings"])


def test_cut_points_round_like_the_line_clips(tmp_path):
    # Line clips are sliced at the take's own rate (24 kHz here); rounding at
    # 48 kHz instead would put the region one sample off the mix.
    fx = Fixture(tmp_path)
    fx.cuts[0].start_s, fx.cuts[0].end_s = 1.000015, 2.000015
    take, _ = sf.read(fx.dir / "audio/takes/one.wav", dtype="float32")
    sf.write(fx.dir / "lines/s1-01.wav", take[24000:48000], 24000)
    first = fx.export().tracks()["ANNA"][0]

    assert times(first)[1:] == (48000, 48000)
    assert fx.result["warnings"] == []


def test_stale_line_clip_is_reported_and_the_board_wins(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[0].start_s, fx.cuts[0].end_s = 1.502, 2.502  # the saved clip is 1.0-2.0
    first = fx.export().tracks()["ANNA"][0]

    assert times(first)[1] == 72096
    (warning,) = fx.result["warnings"]
    assert "s1-01" in warning and "differs from the Cut board" in warning


def test_repeated_warnings_are_summed_up(tmp_path):
    fx = Fixture(tmp_path)
    for cut in fx.cuts:
        cut.take_id = "gone"
    fx.export()

    (warning,) = fx.result["warnings"]
    assert warning == "take audio missing, used the saved line clip: s1-01, s1-02"


def test_baked_effects_sound_like_the_mix(tmp_path):
    from scipy.signal import resample_poly

    from drama_studio.mixer import SR, load_segment_clip

    fx = Fixture(tmp_path)
    fx.cuts[0].speed, fx.cuts[0].reverb_mix, fx.cuts[0].pitch_cents = 1.25, 0.5, -300
    first = fx.export().tracks()["ANNA"][0]
    mixed = load_segment_clip(
        fx.dir / "lines/s1-01.wav",
        {"speed": 1.25, "reverb_mix": 0.5, "pitch_cents": -300},
        SR, "s1-01", [],
    )
    exported, _ = sf.read(fx.source_file(first), dtype="float32")
    expected = resample_poly(mixed, 2, 1)
    n = min(len(exported), len(expected))
    error = np.sum((exported[:n] - expected[:n]) ** 2) / np.sum(expected[:n] ** 2)

    assert 10 * np.log10(error) < -30


def test_a_clip_a_sample_off_the_sheet_is_not_stale(tmp_path):
    # Saved cut times are rounded, so a clip can start or end a sample away
    # from them. The region follows the clip: that is what the mix plays.
    fx = Fixture(tmp_path)
    take, _ = sf.read(fx.dir / "audio/takes/one.wav", dtype="float32")
    sf.write(fx.dir / "lines/s1-01.wav", take[24001:48000], 24000)
    first = fx.export().tracks()["ANNA"][0]

    assert fx.result["warnings"] == []
    assert times(first)[1:] == (48002, 47998)


def test_a_split_line_is_named_once_in_a_warning(tmp_path):
    fx = Fixture(tmp_path)
    fx.cuts[1].line_id = "s1-01"
    for cut in fx.cuts:
        cut.take_id = "gone"
    _first, second = fx.export().tracks()["ANNA"]

    assert fx.result["warnings"] == [
        "take audio missing, used the saved line clip: s1-01",
        "no saved cut, so not on the timeline (any takes are in the source list): s1-02",
    ]
    assert second.get("name").endswith('" (2)')


def test_export_job(tmp_path, monkeypatch):
    from drama_studio import handlers

    fx = Fixture(tmp_path)
    monkeypatch.setattr(handlers, "_load_project", lambda _id: fx.project)
    monkeypatch.setattr(handlers, "_STORE", SimpleNamespace(project_dir=lambda _id: fx.dir))
    monkeypatch.setattr(handlers, "_SFX", SimpleNamespace(get=fx.lookup))
    job = SimpleNamespace(payload={"project_id": "demo"})
    context = SimpleNamespace(progress=lambda *_a: None)

    result = handlers.export_ardour_project(job, context)
    assert (fx.dir / result["session_file"]).is_file()

    fx.project.alignments = {}
    for clip in (fx.dir / "lines").iterdir():
        clip.unlink()
    with pytest.raises(handlers.PermanentJobError, match="nothing to export"):
        handlers.export_ardour_project(job, context)


def test_lines_without_a_saved_cut_are_named(tmp_path):
    # The board draws provisional clips for a stem with no saved sheet; the
    # export must not drop those lines silently.
    fx = Fixture(tmp_path)
    del fx.project.alignments["st1"].lines[1]
    fx.export()

    assert fx.result["warnings"] == ["no saved cut, so not on the timeline (any takes are in the source list): s1-02"]


def test_takes_of_a_stem_without_a_cut_are_still_included(tmp_path):
    # The lines cannot be placed, but the user can drag them in by hand.
    fx = Fixture(tmp_path)
    fx.project.stems.append(
        fx.project.stems[0].model_copy(update={"id": "st2", "line_ids": ["s1-03"]}, deep=True)
    )
    fx.project.script.scenes[0].lines.append(
        Line(id="s1-03", scene=1, speaker="ANNA", text="Later.")
    )
    fx.export()

    names = [r.get("name") for r in fx.root.findall("Regions/Region")]
    assert "ANNA st2 T1 fake" in names
    assert fx.result["warnings"] == [
        "no saved cut, so not on the timeline (any takes are in the source list): s1-03"
    ]
