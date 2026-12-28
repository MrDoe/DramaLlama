---
title: GPU serialization
tags: [gpu, vram, breeze, chatterbox, whisper, ollama]
sourceRefs:
  - src/drama_studio/handlers.py
  - src/drama_studio/worker.py
  - src/drama_studio/jobs.py
  - src/drama_studio/api.py
  - src/drama_studio/aligner.py
  - src/drama_studio/spatial.py
  - scripts/smoke_breeze.py
lastReviewed: 2026-12-17
---

# GPU serialization

There is one 16 GB RTX 4090 Laptop GPU. Everything must be scheduled around it.

| Workload | Approx. VRAM |
|---|---:|
| Breeze TTS 2 eager | 8.5 GB peak |
| Chatterbox Multilingual 0.5B (external Docker server) | ~4.4 GB, held only while rendering |
| Ollama `gemma4:12b` | ~7.6 GB |
| faster-whisper large-v3 | CPU int8 (no GPU) |

Breeze + Ollama does not fit. Breeze + Whisper on GPU does not fit. The worker
is single-threaded and the API never imports torch; LLM calls happen before a
render and Ollama is invoked with `keep_alive: 0`. Chatterbox and Suno live in
separate server processes, so `EngineManager` only swaps local Breeze models.
Chatterbox's container is started on demand and stopped after every render, so
its VRAM is not held between jobs. Staging
([[concepts/spatial-stage-rendering]]) is pure CPU and deliberately outside
this queue.

As of the trusted-production tranche, the constraint is enforced beyond one
worker process: jobs classified as `resource='gpu'` acquire a SQLite
`resource_leases` row at claim time and release it on completion/failure/
cancellation/recovery. A second worker process cannot claim another GPU job
while that row exists. API-side local-LLM calls acquire the same lease via
`local_llm_gate()` (and refuse when any GPU job is queued or running); cloud and
deterministic LLM paths skip the gate. API leases expire after 15 minutes and
streaming parse releases its lease in the generator's `finally`. `Worker.shutdown`
via `cmd_serve` cancels active work cooperatively, unloads resident engines, and
stops the Suno bridge when the server exits.

## Preflight

Always check `nvidia-smi` before a model load. Other local sessions and a
persistent `python main.py` can hold ~4.3 GB. The app can still load Breeze
with that baseline, but not alongside another 5–8 GB process.

## Measured M0b run

One MARA scene-1 stem, 28.0 s audio:

- Breeze load: 10.1 s
- stem render: 103.5 s (~3.7× real time)
- Whisper CPU align: 60.8 s
- line cuts: 6/6 at confidence 1.0
- peak VRAM: 8.47 GB

## Related

- [[entities/job-worker]]
- [[entities/breeze-engine]]
- [[entities/chatterbox-engine]]
