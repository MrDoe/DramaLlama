import { useEffect, useState } from "react";
import { api, clearSunoPersonas } from "../api";
import type { Character, SunoLibraryClip, SunoPersona } from "../types";

const PERSONAS_EVENT = "suno-personas-changed";

export function SunoPersonaPicker({
  character,
  onSelect,
}: {
  character: Character;
  onSelect: (speaker: string, persona: SunoPersona | null) => void;
}) {
  const [personas, setPersonas] = useState<SunoPersona[] | null | undefined>(
    undefined,
  );
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let live = true;
    setPersonas(undefined);
    api
      .sunoPersonas()
      .then((data) => {
        if (!live) return;
        const all = [
          ...(data.own ?? []),
          ...(data.followed ?? []),
          ...(data.loved ?? []),
        ];
        all.sort((a, b) =>
          a.persona_model === b.persona_model
            ? a.name.localeCompare(b.name)
            : a.persona_model === "voice_persona"
              ? -1
              : 1,
        );
        setPersonas(all);
      })
      .catch(() => {
        if (live) setPersonas(null);
      });
    const changed = () => setReload((value) => value + 1);
    window.addEventListener(PERSONAS_EVENT, changed);
    return () => {
      live = false;
      window.removeEventListener(PERSONAS_EVENT, changed);
    };
  }, [reload]);

  if (personas === undefined)
    return <span className="panel-sub">loading voices…</span>;
  // Bridge offline: hide the picker, the preset voice still renders.
  if (personas === null) return null;

  const selectedId = character.suno_persona_id ?? "";
  const selected =
    personas.find((item) => item.id === character.suno_persona_id) ?? null;

  async function preview(persona: SunoPersona) {
    if (!persona.id) return;
    setPreviewBusy(true);
    try {
      const data = await api.sunoPersonaClip(persona.id);
      const clip = (data.persona?.clip ?? {}) as {
        audio_url?: string;
        video_url?: string;
        media_urls?: Array<{ url?: string }>;
      };
      const media = Array.isArray(clip.media_urls)
        ? clip.media_urls[0]?.url
        : undefined;
      const mp4 = clip.video_url || undefined;
      const httpAudio =
        clip.audio_url && !clip.audio_url.includes("/forbidden")
          ? clip.audio_url
          : undefined;
      const proxied = persona.root_clip_id
        ? api.sunoPreviewUrl(persona.root_clip_id)
        : undefined;
      setPreviewUrl(mp4 || proxied || httpAudio || media || null);
    } catch {
      setPreviewUrl(null);
    } finally {
      setPreviewBusy(false);
    }
  }

  return (
    <div className="persona-picker">
      <select
        className="input"
        value={selectedId}
        onChange={(event) => {
          const next =
            personas.find((item) => item.id === event.target.value) ?? null;
          setPreviewUrl(null);
          onSelect(character.id, next);
        }}
        aria-label={`Suno voice for ${character.name}`}
      >
        <option value="">Preset voice (no persona)</option>
        {personas.map((persona) => (
          <option key={persona.id ?? persona.name} value={persona.id ?? ""}>
            {persona.name} ·{" "}
            {persona.persona_model === "style_persona" ? "style" : "voice"}
          </option>
        ))}
      </select>
      {selected?.root_clip_id ? (
        <button
          type="button"
          className="button button-ghost button-sm"
          onClick={() => void preview(selected)}
          disabled={previewBusy}
        >
          {previewBusy ? "Loading…" : "Preview voice"}
        </button>
      ) : null}
      {previewUrl ? (
        <audio controls preload="metadata" src={previewUrl} style={{ width: "100%" }} />
      ) : null}
    </div>
  );
}

/** Build a Suno voice persona from one of the user's existing songs/tracks. */
export function SunoVoiceFromTrack({
  defaultName,
  onCreated,
}: {
  defaultName: string;
  onCreated: (persona: SunoPersona) => void;
}) {
  const [clips, setClips] = useState<SunoLibraryClip[]>([]);
  const [clipId, setClipId] = useState("");
  const [name, setName] = useState(defaultName);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let live = true;
    api
      .sunoLibrary(100)
      .then((data) => {
        if (!live) return;
        const list = data.clips ?? [];
        setClips(list);
        if (!clipId && list.length) setClipId(list[0].id ?? "");
      })
      .catch(() => {
        if (live) setError("Suno library unavailable");
      });
    return () => {
      live = false;
    };
  }, []);

  useEffect(() => setName(defaultName), [defaultName]);

  async function create() {
    if (!clipId || !name.trim()) return;
    setBusy(true);
    setError("");
    try {
      const data = await api.createSunoPersona(name.trim(), clipId);
      clearSunoPersonas();
      window.dispatchEvent(new Event(PERSONAS_EVENT));
      onCreated(data.persona);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not create voice");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="suno-voice-from-track">
      <span className="panel-sub">Create voice from a Suno song/track</span>
      <select
        className="input"
        value={clipId}
        onChange={(event) => setClipId(event.target.value)}
        aria-label="Suno song or track to create the voice from"
        disabled={clips.length === 0}
      >
        {clips.length === 0 ? <option value="">No Suno files yet</option> : null}
        {clips.map((clip) => (
          <option key={clip.id ?? clip.title} value={clip.id ?? ""}>
            {clip.title || "Untitled"} · {(clip.id ?? "").slice(-4)}
          </option>
        ))}
      </select>
      <input
        className="input"
        value={name}
        onChange={(event) => setName(event.target.value)}
        placeholder="Voice name"
        aria-label="New Suno voice name"
        spellCheck={false}
      />
      <button
        type="button"
        className="button button-secondary button-sm"
        onClick={() => void create()}
        disabled={busy || !clipId || !name.trim()}
      >
        {busy ? "Creating…" : "Create voice"}
      </button>
      {error ? <span className="render-error">{error}</span> : null}
    </div>
  );
}

export function SunoVoicePanel({
  character,
  onSelect,
  compact = false,
}: {
  character: Character;
  onSelect: (speaker: string, persona: SunoPersona | null) => void;
  compact?: boolean;
}) {
  return (
    <div className="suno-voice-panel">
      <SunoPersonaPicker character={character} onSelect={onSelect} />
      {compact ? null : (
        <SunoVoiceFromTrack
          defaultName={character.name}
          onCreated={(persona) => onSelect(character.id, persona)}
        />
      )}
    </div>
  );
}
