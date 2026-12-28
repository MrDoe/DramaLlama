from __future__ import annotations

import concurrent.futures
from datetime import timedelta

import pytest

from drama_studio.jobs import JobQueue
from drama_studio.models import utcnow


@pytest.fixture()
def queue(tmp_path):
    q = JobQueue(tmp_path / "jobs.sqlite3")
    yield q
    q.close()


def test_enqueue_and_get(queue):
    job = queue.enqueue("demo.echo", {"hello": "world"})
    assert job.status == "queued"
    assert job.payload == {"hello": "world"}
    assert queue.get(job.id).id == job.id


def test_priority_and_fifo(queue):
    low = queue.enqueue("demo.echo", {}, priority=1)
    high = queue.enqueue("demo.echo", {}, priority=9)
    claimed = queue.claim("worker-a")
    assert claimed is not None
    assert claimed.id == high.id
    queue.complete(claimed.id, lease_token=claimed.lease_token)
    next_job = queue.claim("worker-a")
    assert next_job is not None
    assert next_job.id == low.id


def test_complete_sets_result(queue):
    job = queue.enqueue("demo.echo", {"x": 1})
    claimed = queue.claim("w")
    queue.complete(claimed.id, {"ok": True}, lease_token=claimed.lease_token)
    done = queue.get(job.id)
    assert done.status == "succeeded"
    assert done.progress == 1.0
    assert done.result == {"ok": True}


def test_retry_then_fail(queue):
    job = queue.enqueue("demo.echo", {}, max_attempts=2)
    first = queue.claim("w")
    queue.fail(first.id, "boom", retryable=True, lease_token=first.lease_token)
    retried = queue.get(job.id)
    assert retried.status == "queued"
    assert retried.attempts == 1
    second = queue.claim("w")
    queue.fail(second.id, "boom", retryable=True, lease_token=second.lease_token)
    failed = queue.get(job.id)
    assert failed.status == "failed"
    assert failed.attempts == 2
    assert "boom" in (failed.error or "")


def test_cancel_queued(queue):
    job = queue.enqueue("demo.echo", {})
    queue.cancel(job.id)
    assert queue.get(job.id).status == "cancelled"
    assert queue.claim("w") is None


def test_cancel_running_sets_flag(queue):
    job = queue.enqueue("demo.echo", {})
    claimed = queue.claim("w")
    queue.cancel(claimed.id)
    assert queue.is_cancelled(claimed.id)
    assert queue.get(job.id).status == "running"
    queue.mark_cancelled(claimed.id, lease_token=claimed.lease_token)
    assert queue.get(job.id).status == "cancelled"


def test_recover_stale(queue):
    job = queue.enqueue("demo.echo", {}, max_attempts=2)
    claimed = queue.claim("w")
    old = (utcnow() - timedelta(hours=2)).isoformat()
    queue._conn.execute(
        "UPDATE jobs SET started_at = ?, heartbeat_at = ? WHERE id = ?",
        (old, old, claimed.id),
    )
    queue._conn.commit()
    assert queue.recover_stale(300) == 1
    recovered = queue.get(job.id)
    assert recovered.status == "queued"
    assert recovered.attempts == 1
    assert recovered.lease_token is None


def test_recover_stale_fails_after_exhausted_attempts(queue):
    job = queue.enqueue("demo.echo", {}, max_attempts=1)
    claimed = queue.claim("w")
    old = (utcnow() - timedelta(hours=2)).isoformat()
    queue._conn.execute(
        "UPDATE jobs SET started_at = ?, heartbeat_at = ? WHERE id = ?",
        (old, old, claimed.id),
    )
    queue._conn.commit()
    assert queue.recover_stale(300) == 1
    failed = queue.get(job.id)
    assert failed.status == "failed"
    assert "final attempt" in (failed.error or "")


def test_recover_stale_cancels_requested_job(queue):
    job = queue.enqueue("demo.echo", {}, max_attempts=3)
    claimed = queue.claim("w")
    queue.cancel(claimed.id)
    old = (utcnow() - timedelta(hours=2)).isoformat()
    queue._conn.execute(
        "UPDATE jobs SET started_at = ?, heartbeat_at = ? WHERE id = ?",
        (old, old, claimed.id),
    )
    queue._conn.commit()
    assert queue.recover_stale(300) == 1
    assert queue.get(job.id).status == "cancelled"


def test_stale_worker_cannot_touch_replacement_execution(queue):
    job = queue.enqueue("demo.echo", {}, max_attempts=2)
    first = queue.claim("worker-a")
    assert first is not None
    old = (utcnow() - timedelta(hours=2)).isoformat()
    queue._conn.execute(
        "UPDATE jobs SET started_at = ?, heartbeat_at = ? WHERE id = ?",
        (old, old, first.id),
    )
    queue._conn.commit()
    assert queue.recover_stale(300) == 1

    second = queue.claim("worker-b")
    assert second is not None and second.id == job.id
    assert second.lease_token and second.lease_token != first.lease_token

    # The recovered worker's old token must not heartbeat, report progress,
    # complete, or fail the new execution.
    assert queue.heartbeat(job.id, lease_token=first.lease_token) is False
    assert queue.progress(
        job.id, 0.9, "stale", lease_token=first.lease_token
    ) is False
    queue.complete(job.id, {"stale": True}, lease_token=first.lease_token)
    queue.fail(job.id, "stale failure", lease_token=first.lease_token)
    still_running = queue.get(job.id)
    assert still_running.status == "running"
    assert still_running.worker_id == "worker-b"
    assert still_running.progress == 0
    assert still_running.result is None

    queue.complete(job.id, {"ok": True}, lease_token=second.lease_token)
    assert queue.get(job.id).status == "succeeded"


def test_concurrent_claims_are_unique(queue):
    for _ in range(20):
        queue.enqueue("demo.echo", {})

    def claim_one(_):
        job = queue.claim("w")
        return job.id if job else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        ids = [item for item in pool.map(claim_one, range(20)) if item]
    assert len(ids) == len(set(ids)) == 20


def test_stats_and_list(queue):
    a = queue.enqueue("demo.echo", {})
    claimed = queue.claim("w")
    assert claimed is not None
    queue.complete(a.id, lease_token=claimed.lease_token)
    queue.enqueue("demo.echo", {})
    stats = queue.stats()
    assert stats["succeeded"] == 1
    assert stats["queued"] == 1
    assert len(queue.list_jobs(status="succeeded")) == 1


def test_project_job_filter_and_active_scope(queue):
    a = queue.enqueue("demo.echo", {"project_id": "p1", "stem_id": "s1"})
    queue.enqueue("demo.echo", {"project_id": "p2"})
    queue.enqueue("demo.echo", {"project_id": "p1", "stem_id": "s2"})
    for _ in range(5):
        queue.enqueue("demo.echo", {"project_id": "p2"})

    p1_jobs = queue.list_project_jobs("p1", limit=10)
    assert len(p1_jobs) == 2
    assert a.id in {job.id for job in p1_jobs}
    assert len(queue.list_project_jobs("p1", limit=1)) == 1
    assert queue.has_active_jobs("p1")
    assert [job.id for job in queue.active_project_jobs("p1", stem_id="s1")] == [a.id]
    active = queue.active_project_jobs("p1", "demo.echo")
    assert len(active) == 2


def test_scoped_enqueue_deduplicates_and_conflicts(queue):
    from drama_studio.jobs import JobConflict

    payload = {"project_id": "p1", "stem_id": "s1", "seed": 1}
    first = queue.enqueue("stem.render", payload)
    same = queue.enqueue("stem.render", dict(payload))
    assert same.id == first.id

    with pytest.raises(JobConflict) as error:
        queue.enqueue("stem.render", {**payload, "seed": 2})
    assert error.value.existing_id == first.id

    other_stem = queue.enqueue("stem.render", {**payload, "stem_id": "s2"})
    assert other_stem.id != first.id

    claimed = queue.claim("w")
    assert claimed is not None and claimed.id == first.id
    queue.complete(first.id, {}, lease_token=claimed.lease_token)
    replacement = queue.enqueue("stem.render", {**payload, "seed": 3})
    assert replacement.id != first.id


def test_scoped_enqueue_is_unique_across_connections(tmp_path):
    first_queue = JobQueue(tmp_path / "jobs.sqlite3")
    second_queue = JobQueue(tmp_path / "jobs.sqlite3")
    payload = {"project_id": "p1", "stem_id": "s1", "seed": 1}

    def enqueue_one(queue):
        return queue.enqueue("stem.render", dict(payload)).id

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(
                pool.map(
                    enqueue_one,
                    [first_queue if i % 2 else second_queue for i in range(16)],
                )
            )
    finally:
        second_queue.close()
        first_queue.close()
    assert len(set(ids)) == 1


def test_job_dependencies_wait_and_fail_with_dependency(queue):
    dependency = queue.enqueue("stem.render.fake", {"project_id": "p1", "stem_id": "s1"})
    mixed = queue.enqueue("mix.render", {"project_id": "p1"}, priority=99, depends_on=[dependency.id])
    assert mixed.status == "queued"

    claimed = queue.claim("w")
    assert claimed is not None and claimed.id == dependency.id
    # The dependent mix has higher priority but cannot run yet.
    assert queue.claim("w") is None

    queue.complete(dependency.id, {}, lease_token=claimed.lease_token)
    claimed_mix = queue.claim("w")
    assert claimed_mix is not None and claimed_mix.id == mixed.id

    # Now verify a failed dependency fails the dependent job at claim time.
    queue2 = JobQueue(queue.db_path.with_name("jobs2.sqlite3"))
    try:
        dep2 = queue2.enqueue("stem.render.fake", {"project_id": "p2", "stem_id": "s1"})
        child2 = queue2.enqueue("mix.render", {"project_id": "p2"}, depends_on=[dep2.id])
        run = queue2.claim("w")
        assert run is not None and run.id == dep2.id
        queue2.fail(dep2.id, "boom", retryable=False, lease_token=run.lease_token)
        assert queue2.claim("w") is None
        failed_child = queue2.get(child2.id)
        assert failed_child.status == "failed"
        assert "dependency" in (failed_child.error or "")
    finally:
        queue2.close()


def test_gpu_resource_is_serialized_and_blocks_api_lease(queue):
    from drama_studio.jobs import ResourceBusy

    first = queue.enqueue("stem.render", {"project_id": "p1", "stem_id": "s1"})
    second = queue.enqueue("stem.render", {"project_id": "p1", "stem_id": "s2"})
    claimed = queue.claim("worker-a")
    assert claimed is not None and claimed.id == first.id
    # A second worker cannot claim another GPU job while the first runs.
    assert queue.claim("worker-b") is None
    with pytest.raises(ResourceBusy):
        queue.acquire_gpu_lease("api:test")
    queue.complete(first.id, {}, lease_token=claimed.lease_token)

    # A queued GPU job also blocks an API local-LLM lease.
    with pytest.raises(ResourceBusy):
        queue.acquire_gpu_lease("api:test")
    claimed_second = queue.claim("worker-a")
    assert claimed_second is not None and claimed_second.id == second.id
    queue.complete(second.id, {}, lease_token=claimed_second.lease_token)

    # An API lease keeps newly queued GPU jobs away from workers until released.
    with queue.gpu_lease("api:parse"):
        third = queue.enqueue("stem.render", {"project_id": "p1", "stem_id": "s3"})
        assert queue.claim("worker-a") is None
    claimed_third = queue.claim("worker-a")
    assert claimed_third is not None and claimed_third.id == third.id
