"""Write an Ardour 9 session file.

Times in this module's data classes are integer samples at `SAMPLE_RATE`.
Ardour stores audio time in superclocks, which are a whole number per sample at
48 kHz, so nothing is rounded on the way into the file.

The skeleton is what `ardour9-new_empty_session` 9.8 writes; only the sources,
regions, playlists, routes and markers are filled in here.
"""

from __future__ import annotations

import unicodedata
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

SAMPLE_RATE = 48000
SUPERCLOCKS_PER_SAMPLE = 282_240_000 // SAMPLE_RATE
GROUPS = ("Dialogue", "Music", "SFX")
_BUSES = {group: f"{group} Bus" for group in GROUPS}
_RESERVED = {"Master", "click", "auditioner", *_BUSES.values()}


@dataclass(frozen=True)
class AudioFile:
    """A mono file already inside interchange/<session>/audiofiles/."""

    name: str
    frames: int


@dataclass
class Region:
    name: str
    audio: AudioFile
    position: int = 0
    start: int = 0
    length: int = 0
    gain: float = 1.0
    fade_in: int = 0
    fade_out: int = 0
    # (offset from the region start, linear gain)
    envelope: list[tuple[int, float]] = field(default_factory=list)
    muted: bool = False


@dataclass
class Track:
    name: str
    group: str
    regions: list[Region] = field(default_factory=list)


@dataclass
class Session:
    name: str
    tracks: list[Track]
    markers: list[tuple[str, int]]
    end: int
    # Whole files listed in the session but not placed on the timeline.
    library: list[Region] = field(default_factory=list)


def track_name(wanted: str, taken: set[str]) -> str:
    """A route name that is unique and safe inside port names; adds it to `taken`."""
    base = "".join(
        char
        for char in wanted
        if char not in "/:\\" and not unicodedata.category(char).startswith("C")
    ).strip() or "Track"
    name, number = base, 2
    while name in taken or name in _RESERVED:
        name = f"{base} {number}"
        number += 1
    taken.add(name)
    return name


def _time(samples: int) -> str:
    return f"a{int(samples) * SUPERCLOCKS_PER_SAMPLE}"


def _number(value: float) -> str:
    return f"{value:.9g}"


class _Builder:
    def __init__(self, root: ET.Element) -> None:
        self.root = root
        self.next_id = 1000
        self.sources: dict[str, str] = {}

    def new_id(self) -> str:
        self.next_id += 1
        return str(self.next_id)

    def source_id(self, audio: AudioFile) -> str:
        if audio.name not in self.sources:
            self.sources[audio.name] = self.new_id()
            ET.SubElement(
                self.root.find("Sources"), "Source",
                name=audio.name, type="audio", flags="", id=self.sources[audio.name],
                channel="0", origin=audio.name, gain="1",
            )
        return self.sources[audio.name]

    def automation(self, parent: ET.Element, tag: str, kind: str, points) -> None:
        holder = ET.SubElement(parent, tag)
        listing = ET.SubElement(
            holder, "AutomationList",
            {"automation-id": kind, "id": self.new_id(), "interpolation-style": "Linear",
             "time-domain": "AudioTime", "state": "Off"},
        )
        events = ET.SubElement(listing, "events")
        events.text = "".join(f"{_time(at)} {_number(value)}\n" for at, value in points)

    def region(self, parent: ET.Element, region: Region, layer: int, whole: bool = False) -> None:
        source = self.source_id(region.audio)
        node = ET.SubElement(
            parent, "Region",
            {
                "name": region.name,
                "muted": "1" if region.muted else "0",
                # Opaque regions hide what lies under them; the mix sums.
                "opaque": "0",
                "whole-file": "1" if whole else "0",
                "start": _time(region.start),
                "length": f"{_time(region.length)}@{_time(region.position)}",
                "envelope-active": "1" if region.envelope else "0",
                "default-fade-in": "0" if region.fade_in else "1",
                "default-fade-out": "0" if region.fade_out else "1",
                "fade-in-active": "1",
                "fade-out-active": "1",
                "scale-amplitude": _number(region.gain),
                "layering-index": str(layer),
                "id": self.new_id(),
                "type": "audio",
                "source-0": source,
                "master-source-0": source,
                "channels": "1",
            },
        )
        if region.envelope:
            self.automation(node, "Envelope", "envelope", region.envelope)
        if region.fade_in:
            self.automation(node, "FadeIn", "fadein", [(0, 0.0), (region.fade_in, 1.0)])
        if region.fade_out:
            self.automation(node, "FadeOut", "fadeout", [(0, 1.0), (region.fade_out, 0.0)])

    def route(
        self, name: str, flags: str, order: int, inputs: list[list[str]],
        outputs: list[list[str]], extra: dict[str, str] | None = None,
    ) -> str:
        route_id = self.new_id()
        route = ET.SubElement(
            self.root.find("Routes"), "Route",
            {"version": "7003", "id": route_id, "name": name, "default-type": "audio",
             "strict-io": "1", "active": "1", **(extra or {})},
        )
        ET.SubElement(route, "PresentationInfo", order=str(order), flags=flags)
        for direction, tag, ports in (("Input", "audio_in", inputs), ("Output", "audio_out", outputs)):
            io = ET.SubElement(
                route, "IO",
                {"name": name, "id": self.new_id(), "direction": direction, "default-type": "audio"},
            )
            for number, connections in enumerate(ports, 1):
                port = ET.SubElement(io, "Port", type="audio", name=f"{name}/{tag} {number}")
                for other in connections:
                    ET.SubElement(port, "Connection", other=other)
        return route_id


def _routes(builder: _Builder, tracks: list[Track]) -> None:
    def feeding(names: list[str]) -> list[list[str]]:
        return [[f"{name}/audio_out {channel}" for name in names] for channel in (1, 2)]

    def into(name: str) -> list[list[str]]:
        return [[f"{name}/audio_in {channel}"] for channel in (1, 2)]

    builder.route(
        "Master", "MasterOut,OrderSet", 0, feeding(list(_BUSES.values())),
        [["system:playback_1"], ["system:playback_2"]],
    )
    for order, (group, bus) in enumerate(_BUSES.items(), 1):
        members = [track.name for track in tracks if track.group == group]
        builder.route(bus, "AudioBus,OrderSet", order, feeding(members), into("Master"))

    playlists = builder.root.find("Playlists")
    for order, track in enumerate(tracks, len(_BUSES) + 1):
        playlist_id = builder.new_id()
        route_id = builder.route(
            track.name, "AudioTrack,OrderSet", order, [[]], into(_BUSES[track.group]),
            {"audio-playlist": playlist_id, "mode": "Normal"},
        )
        playlist = ET.SubElement(
            playlists, "Playlist",
            {"id": playlist_id, "name": f"{track.name}.1", "type": "audio", "orig-track-id": route_id},
        )
        for layer, region in enumerate(track.regions):
            builder.region(playlist, region, layer)


def write_session(session: Session, directory: Path) -> Path:
    """Write `<directory>/<session.name>.ardour` and return its path."""
    root = ET.fromstring(_SKELETON)
    root.set("name", session.name)
    root.set("uuid", str(uuid.uuid4()))
    builder = _Builder(root)

    for layer, region in enumerate(session.library):
        builder.region(root.find("Regions"), region, layer, whole=True)

    locations = root.find("Locations")
    ET.SubElement(
        locations, "Location", id=builder.new_id(), name=session.name,
        start=_time(0), end=_time(session.end), flags="IsSessionRange",
    )
    for name, position in session.markers:
        ET.SubElement(
            locations, "Location", id=builder.new_id(), name=name,
            start=_time(position), end=_time(position), flags="IsMark",
        )

    _routes(builder, session.tracks)
    root.set("id-counter", str(builder.next_id + 1))

    for kind in ("audiofiles", "midifiles"):
        (directory / "interchange" / session.name / kind).mkdir(parents=True, exist_ok=True)
    for folder in ("analysis", "dead", "export", "externals", "peaks", "plugins"):
        (directory / folder).mkdir(parents=True, exist_ok=True)
    path = directory / f"{session.name}.ardour"
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)
    return path


_SKELETON = """<Session version="7003" name="empty" sample-rate="48000" session-range-is-free="0" id-counter="73" rg-counter="0" name-counter="1" event-counter="0" vca-counter="1">
  <ProgramVersion created-with="Ardour 9.8" modified-with="Ardour 9.8"/>
  <EngineState/>
  <MIDIPorts>
    <Port name="Cue Control in" type="midi" direction="Input"/>
    <Port name="MIDI Clock out" type="midi" direction="Output"/>
    <Port name="MMC in" type="midi" direction="Input"/>
    <Port name="MMC out" type="midi" direction="Output"/>
    <Port name="MTC out" type="midi" direction="Output"/>
    <Port name="Scene in" type="midi" direction="Input"/>
    <Port name="Scene out" type="midi" direction="Output"/>
    <Port name="x-virtual-keyboard" type="midi" direction="Output"/>
  </MIDIPorts>
  <Config>
    <Option name="use-region-fades" value="1"/>
    <Option name="use-transport-fades" value="1"/>
    <Option name="use-monitor-fades" value="1"/>
    <Option name="native-file-data-format" value="FormatFloat"/>
    <Option name="native-file-header-format" value="WAVE"/>
    <Option name="auto-play" value="0"/>
    <Option name="auto-return" value="0"/>
    <Option name="auto-input" value="1"/>
    <Option name="triggerbox-overrides-disk-monitoring" value="1"/>
    <Option name="cue-behavior" value="FollowCues"/>
    <Option name="punch-in" value="0"/>
    <Option name="punch-out" value="0"/>
    <Option name="count-in" value="0"/>
    <Option name="session-monitoring" value=""/>
    <Option name="record-mode" value="RecLayered"/>
    <Option name="draw-opaque-midi_regions" value="0"/>
    <Option name="subframes-per-frame" value="100"/>
    <Option name="timecode-format" value="timecode_30"/>
    <Option name="minitimeline-span" value="120"/>
    <Option name="raid-path" value=""/>
    <Option name="audio-search-path" value=""/>
    <Option name="midi-search-path" value=""/>
    <Option name="track-name-number" value="0"/>
    <Option name="track-name-take" value="1"/>
    <Option name="take-name" value="Take1"/>
    <Option name="jack-time-master" value="1"/>
    <Option name="use-video-sync" value="0"/>
    <Option name="video-pullup" value="0"/>
    <Option name="external-sync" value="0"/>
    <Option name="insert-merge-policy" value="InsertMergeRelax"/>
    <Option name="timecode-offset" value="0"/>
    <Option name="timecode-offset-negative" value="1"/>
    <Option name="slave-timecode-offset" value=" 00:00:00:00"/>
    <Option name="timecode-generator-offset" value=" 00:00:00:00"/>
    <Option name="midi-copy-is-fork" value="1"/>
    <Option name="tracks-follow-session-time" value="0"/>
    <Option name="realtime-export" value="0"/>
    <Option name="use-surround-master" value="0"/>
    <Option name="use-video-file-fps" value="0"/>
    <Option name="videotimeline-pullup" value="1"/>
    <Option name="wave-amplitude-zoom" value="0"/>
    <Option name="wave-zoom-factor" value="2"/>
    <Option name="show-summary" value="1"/>
    <Option name="show-vertical-summary" value="0"/>
    <Option name="show-group-tabs" value="1"/>
    <Option name="show-region-fades" value="1"/>
    <Option name="show-busses-on-meterbridge" value="0"/>
    <Option name="show-master-on-meterbridge" value="1"/>
    <Option name="show-midi-on-meterbridge" value="1"/>
    <Option name="show-rec-on-meterbridge" value="1"/>
    <Option name="show-mute-on-meterbridge" value="0"/>
    <Option name="show-solo-on-meterbridge" value="0"/>
    <Option name="show-monitor-on-meterbridge" value="0"/>
    <Option name="show-name-on-meterbridge" value="1"/>
    <Option name="show-fader-on-meterbridge" value="0"/>
    <Option name="meterbridge-label-height" value="0"/>
    <Option name="show-master-bus-comment-on-load" value="0"/>
    <Option name="default-time-domain" value="AudioTime"/>
  </Config>
  <Metadata/>
  <Sources/>
  <TriggerBindings/>
  <Regions/>
  <Selection/>
  <Locations/>
  <Bundles/>
  <VCAManager/>
  <Routes/>
  <Playlists/>
  <UnusedPlaylists/>
  <RouteGroups/>
  <Speakers>
    <Speaker azimuth="240" elevation="0" distance="1"/>
    <Speaker azimuth="120" elevation="0" distance="1"/>
  </Speakers>
  <TempoMap superclocks-per-second="282240000">
    <Tempos>
      <Tempo npm="120" enpm="120" note-type="4" type="Constant" locked-to-meter="0" continuing="0" active="1" sclock="0" quarters="0:0" bbt="1|1|0" omega="0"/>
    </Tempos>
    <Meters>
      <Meter note-value="4" divisions-per-bar="4" sclock="0" quarters="0:0" bbt="1|1|0"/>
    </Meters>
    <MusicTimes/>
  </TempoMap>
  <Script lua="Lua 5.3">c2NyaXB0cyA9IHt9IA==</Script>
  <IOPlugins/>
</Session>"""
