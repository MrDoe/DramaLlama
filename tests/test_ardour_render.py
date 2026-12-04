"""The exported session, loaded and rendered by Ardour itself."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from drama_studio.ardour_export import export_ardour
from drama_studio.models import (
    AlignedLine,
    AlignmentResult,
    Cue,
    Line,
    Project,
    Scene,
    Script,
    Stem,
    Take,
)

EXPORTER = shutil.which("ardour9-export")
pytestmark = pytest.mark.skipif(EXPORTER is None, reason="Ardour 9 is not installed")

# A mono track reaches each side of the stereo master at -3 dB.
PAN = 2**-0.5


def render(folder):
    output = folder / "render.wav"
    log = folder / "render.log"
    with log.open("w") as stream:
        process = subprocess.Popen(
            [EXPORTER, "-b", "float", "-o", str(output), str(folder), folder.name],
            stdout=stream, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            process.wait(timeout=90)
        except subprocess.TimeoutExpired:
            # Ardour can hang instead of exiting when it rejects a session.
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    assert output.is_file(), log.read_text()[-3000:]
    return sf.read(output, always_2d=True)


def test_ardour_renders_the_cut_board(tmp_path):
    directory = tmp_path / "demo"
    (directory / "audio").mkdir(parents=True)
    (directory / "lines").mkdir()
    flat = lambda level, seconds: np.full(int(seconds * 48000), level, dtype=np.float32)
    sf.write(directory / "audio/take.wav", flat(0.2, 4), 48000, subtype="FLOAT")
    sf.write(directory / "music.wav", flat(0.05, 6), 48000, subtype="FLOAT")
    sf.write(directory / "sfx.wav", flat(0.1, 1), 48000, subtype="FLOAT")
    ids = ["s1-01", "s1-02", "s1-03"]
    for line_id in ids:
        sf.write(directory / f"lines/{line_id}.wav", flat(0.2, 1), 48000, subtype="FLOAT")
    speaker = 'Music <&> "Ä"/:'
    project = Project(
        id="demo", title='Über "alles" <&>/:', language="de", raw_script="",
        script=Script(title="t", scenes=[Scene(id=1, heading='Gleis <1> & "2"', lines=[
            Line(id=i, scene=1, speaker=speaker, text='Er rief: "Halt!" <&>') for i in ids])]),
        stems=[Stem(id="st", scene=1, speaker=speaker, line_ids=ids, text="x", instruction="",
                    takes=[Take(id="t", file="audio/take.wav", duration_s=4, sample_rate=48000,
                                seed=1, selected=True)])],
        alignments={"st": AlignmentResult(stem_id="st", lines=[
            AlignedLine(id=ids[0], line_id=ids[0], start_s=0, end_s=1, position_s=0.5, gain_db=-6),
            AlignedLine(id=ids[1], line_id=ids[1], start_s=1, end_s=2, position_s=1.0,
                        fade_out_s=0.5),
            AlignedLine(id=ids[2], line_id=ids[2], start_s=2, end_s=3, position_s=3.0,
                        enabled=False),
        ])},
        cues=[
            Cue(id="m", sfx_id="music", name="theme", kind="music", position_s=0, gain_db=0),
            Cue(id="s", sfx_id="sfx", name="door", position_s=4.0, gain_db=0),
        ],
    )
    result = export_ardour(
        project, directory, lambda i: SimpleNamespace(path=str(directory / f"{i}.wav"))
    )
    assert result["warnings"] == []

    audio, rate = render(directory / result["folder"])

    assert rate == 48000
    voice_a = 0.2 * 10 ** (-6 / 20)
    ducked = 0.05 * 10 ** (-4.5 / 20)
    expected = {
        0.2: 0.05,                      # music alone
        0.75: voice_a + ducked,         # region gain, music ducked under speech
        1.25: voice_a + 0.2 + ducked,   # overlapping clips on one track both sound
        1.75: 0.2 * 0.5 + ducked,       # half way through the fade-out
        3.5: 0.05,                      # the disabled clip is muted
        4.5: 0.1 + 0.05,                # one-shot over the unducked music
    }
    for seconds, level in expected.items():
        for channel in (0, 1):
            assert audio[int(seconds * rate), channel] == pytest.approx(level * PAN, abs=2e-3), seconds
