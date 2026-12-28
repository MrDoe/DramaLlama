from __future__ import annotations

import xml.etree.ElementTree as ET

from drama_studio.ardour_session import (
    AudioFile,
    Region,
    Session,
    Track,
    track_name,
    write_session,
)


def _write(tmp_path, tracks, markers=(), library=(), end=480000, name="demo"):
    directory = tmp_path / name
    directory.mkdir()
    path = write_session(Session(name, tracks, list(markers), end, list(library)), directory)
    assert path == directory / f"{name}.ardour"
    return ET.parse(path).getroot()


def _routes(root):
    return {route.get("name"): route for route in root.find("Routes")}


def _connections(route, direction):
    io = next(io for io in route.findall("IO") if io.get("direction") == direction)
    return [[c.get("other") for c in port] for port in io]


def test_region_times_are_superclocks(tmp_path):
    audio = AudioFile("a.wav", 48000)
    region = Region("r", audio, position=1, start=2, length=3)
    root = _write(tmp_path, [Track("ANNA", "Dialogue", [region])])

    node = root.find("Playlists/Playlist/Region")
    assert node.get("start") == "a11760"
    assert node.get("length") == "a17640@a5880"
    assert node.get("opaque") == "0"  # overlapping clips must both be heard
    source = root.find("Sources/Source")
    assert source.get("name") == "a.wav"
    assert node.get("source-0") == source.get("id")


def test_region_gain_mute_fades_and_envelope(tmp_path):
    audio = AudioFile("a.wav", 48000)
    plain = Region("plain", audio, length=100)
    full = Region(
        "full", audio, length=100, gain=0.5, fade_in=10, fade_out=20,
        envelope=[(0, 1.0), (50, 0.25)], muted=True,
    )
    root = _write(tmp_path, [Track("ANNA", "Dialogue", [plain, full])])
    nodes = {n.get("name"): n for n in root.iter("Region")}

    assert nodes["plain"].get("muted") == "0"
    assert nodes["plain"].get("envelope-active") == "0"
    assert list(nodes["plain"]) == []
    node = nodes["full"]
    assert node.get("muted") == "1"
    assert node.get("scale-amplitude") == "0.5"
    assert node.get("envelope-active") == "1"
    assert node.get("default-fade-in") == "0"
    assert node.find("FadeIn/AutomationList/events").text == "a0 0\na58800 1\n"
    assert node.find("FadeOut/AutomationList/events").text == "a0 1\na117600 0\n"
    assert node.find("Envelope/AutomationList/events").text == "a0 1\na294000 0.25\n"


def test_tracks_feed_their_bus_and_buses_feed_master(tmp_path):
    audio = AudioFile("a.wav", 100)
    root = _write(
        tmp_path,
        [
            Track("ANNA", "Dialogue", [Region("r", audio, length=100)]),
            Track("Music", "Music", []),
            Track("SFX", "SFX", []),
        ],
        markers=[("Scene <1>", 48000)],
        end=96000,
    )
    routes = _routes(root)

    assert list(routes) == ["Master", "Dialogue Bus", "Music Bus", "SFX Bus", "ANNA", "Music", "SFX"]
    assert _connections(routes["ANNA"], "Output") == [["Dialogue Bus/audio_in 1"], ["Dialogue Bus/audio_in 2"]]
    assert _connections(routes["Music"], "Output")[0] == ["Music Bus/audio_in 1"]
    assert _connections(routes["Dialogue Bus"], "Input") == [["ANNA/audio_out 1"], ["ANNA/audio_out 2"]]
    assert _connections(routes["SFX Bus"], "Output")[1] == ["Master/audio_in 2"]
    assert _connections(routes["Master"], "Output") == [["system:playback_1"], ["system:playback_2"]]
    # A mono track: one input, panned into a stereo output.
    assert len(_connections(routes["ANNA"], "Input")) == 1
    locations = {loc.get("flags"): loc for loc in root.find("Locations")}
    assert locations["IsSessionRange"].get("end") == f"a{96000 * 5880}"
    assert locations["IsMark"].get("name") == "Scene <1>"


def test_ids_are_unique_and_below_the_counter(tmp_path):
    audio = AudioFile("a.wav", 100)
    other = AudioFile("b.wav", 100)
    root = _write(
        tmp_path,
        [Track("ANNA", "Dialogue", [Region("r", audio, length=100, fade_in=5, envelope=[(0, 1.0)])])],
        markers=[("m", 0)],
        library=[Region("take", other, length=100), Region("take2", audio, length=100)],
    )

    ids = [n.get("id") for n in root.iter() if n.get("id") is not None]
    assert len(ids) == len(set(ids))
    assert max(int(i) for i in ids) < int(root.get("id-counter"))
    assert len(root.findall("Sources/Source")) == 2
    assert [r.get("whole-file") for r in root.findall("Regions/Region")] == ["1", "1"]


def test_hostile_names_survive(tmp_path):
    audio = AudioFile("a.wav", 100)
    name = 'ANNA <&> "Ä"'
    root = _write(tmp_path, [Track(name, "Dialogue", [Region('x "<y>" – ü', audio, length=100)])])

    assert name in _routes(root)
    assert root.find("Playlists/Playlist/Region").get("name") == 'x "<y>" – ü'


def test_track_name_avoids_collisions_and_port_separators():
    taken = {"Music"}
    assert track_name("Music", taken) == "Music 2"
    assert track_name("Master", taken) == "Master 2"
    assert track_name("SFX Bus", taken) == "SFX Bus 2"
    clean = track_name("A/B:C\\D\n", set())
    assert not set(clean) & set("/:\\\n")
    assert track_name("///", set()) == "Track"
    assert "Music 2" in taken
