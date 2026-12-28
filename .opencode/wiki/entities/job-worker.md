---
title: Job worker
tags: [jobs, sqlite, worker, api, sse]
sourceRefs:
  - src/drama_studio/jobs.py
  - src/drama_studio/worker.py
  - src/drama_studio/api.py
  - src/drama_studio/cli.py
  - tests/test_jobs.py
  - tests/test_api_projects.py
lastReviewed: 2026-12-17
---

# Job worker

## Queue

`JobQueue` is a SQLite table in WAL mode. Jobs move
`queued → running → succeeded | failed | cancelled`. Claiming is a
`BEGIN IMMEDIATE` transaction; priority is descending, then FIFO. Failed jobs
retry until `max_attempts`, then stay failed. Each claim generates a unique
`lease_token` (excluded from API serialization); heartbeat, progress, complete,
fail, and running-cancel require that token, so a worker recovered after its
lease was stolen can no longer touch the replacement execution.
`recover_stale()` is transactional, re-checks the heartbeat, preserves
`cancel_requested` by cancelling the stale job, and fails a stale job whose final
attempt expired rather than requeuing it forever; otherwise it requeues with the
lease cleared.

Project job queries use SQL `json_extract(payload, '$.project_id')` so
`GET /projects/{id}/jobs` filters before the per-project limit, and active-job
lookups use `active_project_jobs()` without the old 200-row scan cap.

## Deduplication, dependencies, GPU lease

`enqueue()` derives a scope key (`type:project:stem|speaker|scene|project`)
unless the caller supplies one, stores a request fingerprint, and has a partial
unique index on active scopes. The same payload returns the existing job; the
same scope with different inputs raises `JobConflict` (HTTP 409
`active_job_conflict` with `existing_job_id`). This closes the check-then-enqueue
race without capping dedupe at 200 rows.

Jobs may carry `depends_on` job IDs. `claim()` skips blocked dependents, fails a
dependent whose dependency failed/cancelled/missing, and still claims lower
priority independent work. The mix route depends on active media jobs; Ardour
export depends on active media + mix jobs; Stage preview depends on active media
jobs. A dependent never overtakes the render it needs.

`resource` is `gpu` for Breeze/Chatterbox/CosyVoice/Suno stem renders, reference
design, and Demucs extraction (Suno-method extraction is CPU). A SQLite
`resource_leases` row serializes GPU workers across processes and also gates
API-side local-LLM calls (`local_llm_gate()`); queued/running GPU jobs also block
an API lease, and an API lease blocks workers from claiming GPU jobs. API leases
expire after 15 minutes so a crashed process cannot wedge the queue; leases are
released on complete/fail/cancel/recovery.

`Worker.stop(cancel_active=True)` requests cancellation of the running job;
`cmd_serve` stops the worker, joins briefly, unloads resident engines and then
terminates the Suno bridge on shutdown.

Recovery runs **periodically** (`recovery_interval_s`, default 60 s), not once at
worker startup. A job orphaned by a crash or restart is seconds old when the
worker begins, so a single startup pass skips it and the queue — serialised on
one GPU — stays wedged behind a `running` job nobody is executing until the next
restart, which nothing in the browser can trigger. That is only safe because the
worker also refreshes the lease itself on a timer while a handler runs
(`Worker._keep_lease`): `ctx.progress()` already beats, but a single engine call
longer than the stale timeout does not, and a long Breeze take is exactly that.
Without the keep-alive, periodic recovery would steal healthy renders. The suite
pins both directions — an orphan is reclaimed without a restart, and a silent but
live job is not. See [[concepts/project-json-concurrency]] and
[[concepts/gpu-serialization]].

## Worker

`Worker` is single-threaded and polls one job at a time. Handlers receive a
`JobContext` with `progress()`, `cancelled()`, `check_cancelled()` and
`sleep()`. `JobCancelled` marks the job cancelled; `PermanentJobError` skips
retries.

`serve` starts an in-process worker thread by default. `--no-worker` keeps the
API separate; `drama-llama worker` runs the same handlers in another process.
The API and worker share the SQLite queue, not Python objects.

## Job types

| Type | Work |
|---|---|
| `reference.design` | Breeze voice design |
| `stem.render` | GPU stem render + CPU Whisper alignment |
| `stem.render.fake` | GPU-free test path |
| `mix.render` | timeline assembly, SFX, loudnorm, export |
| `engine.unload` | drop the live model |

## API

`POST /api/jobs`, `GET /api/jobs/{id}`, `POST /api/jobs/{id}/cancel`, and
`GET /api/jobs/{id}/events` (SSE). Project-specific helpers enqueue render,
reference and mix jobs and deduplicate active ones.

## Related

- [[concepts/gpu-serialization]]
- [[entities/drama-llama-app]]
