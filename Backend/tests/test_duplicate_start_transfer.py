"""#949 (mkv-auto-release#15): one job, one prep run.

A job got three ``start_transfer`` tasks. Two prepped it in parallel for
half an hour; the one that lost the race waited forever on a raw file the
winner had moved, and ``acks_late`` redelivered it every hour and on every
restart, occupying a postprocess worker. Guards, outermost first:

- admission refuses a job that is already preparing or past prep;
- ``start_transfer`` holds a per-job lock, so a second task exits at once;
- a task whose job already finished prep exits without touching it;
- the post-process quiescence wait fails instead of hanging when a raw
  file is missing or disappears.
"""
from __future__ import annotations

import datetime
import uuid

import pytest

from api import crud, models
from core import disc_locks
from core import stage_gatekeeper as gk
from workers import tasks
from workers.rip_raw_ready import wait_ripped_mkvs_quiescent


def _mk_job(session, *, job_status="running", transfer_phase=None,
            transfer_state=None, queued_at=None):
    disc = models.Disc(id=str(uuid.uuid4()), content_hash=f"hash-{uuid.uuid4().hex[:16]}")
    session.add(disc)
    session.flush()
    job = models.Job(
        id=str(uuid.uuid4()), disc_id=disc.id, disc_num="0", mount_point="/dev/sr0",
        job_status=job_status, rip_state="completed", label_state="skipped",
        transfer_phase=transfer_phase, transfer_state=transfer_state,
        dispatch_queued_at=queued_at, phase="postprocess",
    )
    session.add(job)
    session.commit()
    return job


@pytest.fixture
def dispatched(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(tasks.start_transfer, "delay", lambda job_id: calls.append(job_id))
    return calls


@pytest.fixture
def lock_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(disc_locks, "get_mkvauto_tmp", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def prep_runs(monkeypatch):
    runs: list[str] = []
    monkeypatch.setattr(tasks, "_run_prep_phase", lambda _self, job_id: runs.append(job_id))
    return runs


# ── admission ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("phase,state", [
    ("preparing", None),
    ("transferring", "running"),
    (None, "ready"),
    (None, "completed"),
])
def test_a_job_already_admitted_is_not_dispatched_again(test_db, dispatched, phase, state):
    with test_db() as db:
        job = _mk_job(db, transfer_phase=phase, transfer_state=state)
        assert gk.request_pipeline_start(db, job, "heal") == "already_running"
        assert dispatched == []
        db.refresh(job)
        assert job.transfer_phase == phase and job.transfer_state == state


def test_two_dispatches_for_one_job_make_one_task(test_db, dispatched):
    with test_db() as db:
        job = _mk_job(db)
        assert gk.request_pipeline_start(db, job, "rip_verification_complete") == "dispatched"
        assert gk.request_pipeline_start(db, job, "rip_verification_complete (heal)") == "already_running"
        assert dispatched == [str(job.id)]


def test_a_queued_job_with_a_stale_phase_is_still_promoted(test_db, dispatched):
    now = datetime.datetime.now(datetime.timezone.utc)
    with test_db() as db:
        job = _mk_job(db, transfer_phase="preparing", queued_at=now)
        assert gk.request_pipeline_start(db, job, "promoted from stage queue") == "dispatched"
        assert dispatched == [str(job.id)]


def test_a_failed_job_is_not_treated_as_admitted(test_db, dispatched):
    with test_db() as db:
        job = _mk_job(db, job_status="failed", transfer_phase="preparing")
        assert gk.pipeline_already_admitted(db, job) is False


def test_a_failed_transfer_with_a_stale_phase_can_be_prepped_again(test_db, dispatched):
    """transfer_failed keeps the job running and leaves transfer_phase as is."""
    with test_db() as db:
        job = _mk_job(db, transfer_phase="transferring", transfer_state="failed")
        assert gk.request_pipeline_start(db, job, "transfer/start endpoint") == "dispatched"


def test_the_worker_preps_a_failed_transfer_again(test_db, lock_dir, prep_runs):
    with test_db() as db:
        job_id = str(_mk_job(db, transfer_phase="verifying", transfer_state="failed").id)
    tasks.start_transfer.run(job_id)
    assert prep_runs == [job_id]


# ── worker ─────────────────────────────────────────────────────────────


def test_a_second_task_exits_while_the_first_holds_the_job(test_db, lock_dir, prep_runs):
    with test_db() as db:
        job_id = str(_mk_job(db).id)
    held = disc_locks.try_acquire_job_lock(job_id, disc_locks.OPERATION_PREP)
    assert held is not None
    try:
        tasks.start_transfer.run(job_id)
    finally:
        disc_locks.release_operation_lock(held)
    assert prep_runs == []
    with test_db() as db:
        assert crud.get_job(db, job_id).transfer_phase is None  # untouched


def test_a_task_runs_prep_and_releases_the_lock(test_db, lock_dir, prep_runs):
    with test_db() as db:
        job_id = str(_mk_job(db).id)
    tasks.start_transfer.run(job_id)
    assert prep_runs == [job_id]
    relock = disc_locks.try_acquire_job_lock(job_id, disc_locks.OPERATION_PREP)
    assert relock is not None
    disc_locks.release_operation_lock(relock)


def test_the_lock_is_released_when_prep_raises(test_db, lock_dir, monkeypatch):
    def boom(_self, _job_id):
        raise RuntimeError("prep failed")

    monkeypatch.setattr(tasks, "_run_prep_phase", boom)
    with test_db() as db:
        job_id = str(_mk_job(db).id)
    with pytest.raises(RuntimeError):
        tasks.start_transfer.run(job_id)
    relock = disc_locks.try_acquire_job_lock(job_id, disc_locks.OPERATION_PREP)
    assert relock is not None
    disc_locks.release_operation_lock(relock)


@pytest.mark.parametrize("phase,state", [(None, "ready"), (None, "completed"), ("verifying", "running")])
def test_a_redelivered_task_for_a_finished_job_is_a_no_op(test_db, lock_dir, prep_runs, phase, state):
    with test_db() as db:
        job_id = str(_mk_job(db, transfer_phase=phase, transfer_state=state).id)
    tasks.start_transfer.run(job_id)
    assert prep_runs == []
    with test_db() as db:
        job = crud.get_job(db, job_id)
        assert (job.transfer_phase, job.transfer_state) == (phase, state)


# ── quiescence wait ───────────────────────────────────────────────────


@pytest.fixture
def fast_wait(monkeypatch):
    monkeypatch.setenv("MKVAUTO_RIP_SHORT_INTERVAL_SECONDS", "1")
    monkeypatch.setattr("workers.rip_raw_ready.time.sleep", lambda _s: None)


def test_postprocess_wait_fails_at_once_on_a_missing_file(tmp_path, fast_wait):
    (tmp_path / "A1_t00.mkv").write_bytes(b"x" * 10)
    with pytest.raises(RuntimeError, match="missing.*A1_t03.mkv"):
        wait_ripped_mkvs_quiescent(tmp_path, ["A1_t00.mkv", "A1_t03.mkv"], files_must_exist=True)


def test_postprocess_wait_fails_when_a_file_is_moved_away(tmp_path, monkeypatch):
    keep = tmp_path / "A1_t00.mkv"
    moved = tmp_path / "A1_t03.mkv"
    keep.write_bytes(b"x" * 10)
    moved.write_bytes(b"x" * 10)
    # The first poll is where the winning task's rename lands.
    monkeypatch.setattr("workers.rip_raw_ready.time.sleep", lambda _s: moved.exists() and moved.unlink())
    with pytest.raises(RuntimeError, match="disappeared.*A1_t03.mkv"):
        wait_ripped_mkvs_quiescent(tmp_path, ["A1_t00.mkv", "A1_t03.mkv"], files_must_exist=True)


def test_postprocess_wait_still_returns_once_files_settle(tmp_path, fast_wait):
    (tmp_path / "A1_t00.mkv").write_bytes(b"x" * 10)
    clock = iter(range(0, 10_000, 20))
    import workers.rip_raw_ready as rr

    rr_time = rr.time

    class _Clock:
        sleep = staticmethod(lambda _s: None)

        @staticmethod
        def monotonic():
            return next(clock)

    rr.time = _Clock
    try:
        wait_ripped_mkvs_quiescent(tmp_path, ["A1_t00.mkv"], files_must_exist=True)
    finally:
        rr.time = rr_time


# ── health check and automatic recovery ───────────────────────────────
#
# The duplicates came from the API's stale post-process check: a prep that
# wrote nothing to the job row for 10 minutes (hashing a large rip) was
# re-enqueued with a bare start_transfer.delay, and after three tries the
# still-running job was marked failed.


def test_lock_probe_sees_a_held_lock_and_never_creates_the_file(lock_dir):
    job_id = str(uuid.uuid4())
    assert disc_locks.is_job_lock_held(job_id, disc_locks.OPERATION_PREP) is False
    assert not (lock_dir / "job_locks").exists() or not any((lock_dir / "job_locks").iterdir())

    held = disc_locks.try_acquire_job_lock(job_id, disc_locks.OPERATION_PREP)
    try:
        assert disc_locks.is_job_lock_held(job_id, disc_locks.OPERATION_PREP) is True
    finally:
        disc_locks.release_operation_lock(held)
    assert disc_locks.is_job_lock_held(job_id, disc_locks.OPERATION_PREP) is False


def test_the_worker_waits_out_the_probe(test_db, lock_dir, prep_runs, monkeypatch):
    """A zero-wait attempt could land in the instant the health check probes."""
    seen: list[float] = []
    real = disc_locks.try_acquire_job_lock

    def spy(job_id, operation_type, timeout=0):
        seen.append(timeout)
        return real(job_id, operation_type, timeout)

    monkeypatch.setattr(disc_locks, "try_acquire_job_lock", spy)
    with test_db() as db:
        job_id = str(_mk_job(db).id)
    tasks.start_transfer.run(job_id)
    assert seen and seen[0] > 0
    assert prep_runs == [job_id]


def _age(db, job, seconds):
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    db.query(models.Job).filter(models.Job.id == job.id).update(
        {"updated_at": then}, synchronize_session=False
    )
    db.commit()
    db.refresh(job)


def test_a_job_whose_task_holds_the_lock_is_not_stuck(test_db, lock_dir):
    from api.routers import jobs as jobs_router

    with test_db() as db:
        job = _mk_job(db, transfer_phase="preparing")
        _age(db, job, 1800)  # half an hour of hashing, no row updates
        assert jobs_router._prep_task_is_working(job) is False  # nobody has it

        held = disc_locks.try_acquire_job_lock(str(job.id), disc_locks.OPERATION_PREP)
        try:
            assert jobs_router._prep_task_is_working(job) is True
            _age(db, job, jobs_router.STALE_POSTPROCESS_HELD_TIMEOUT_SECONDS + 60)
            assert jobs_router._prep_task_is_working(job) is False  # hung after all
        finally:
            disc_locks.release_operation_lock(held)


@pytest.fixture
def quiet_cleanup(monkeypatch):
    """Run the real stale-job sweep without Celery or the event loop."""
    from api.routers import jobs as jobs_router
    from core import failure_recovery

    calls: list[str] = []
    monkeypatch.setattr(jobs_router, "_collect_celery_tasks_on_workers", lambda: (True, set()))
    monkeypatch.setattr(
        failure_recovery, "attempt_recovery",
        lambda job, db, reason: (calls.append(str(job.id)) or (True, "recovered")),
    )
    return calls


def test_the_health_check_leaves_a_working_job_alone(test_db, lock_dir, quiet_cleanup):
    from api.routers import jobs as jobs_router

    with test_db() as db:
        job = _mk_job(db, transfer_phase="preparing")
        _age(db, job, 1800)
        held = disc_locks.try_acquire_job_lock(str(job.id), disc_locks.OPERATION_PREP)
        try:
            failed = jobs_router._cleanup_stale_jobs(db)
        finally:
            disc_locks.release_operation_lock(held)
        db.refresh(job)
        assert quiet_cleanup == [] and failed == []
        assert job.job_status == "running" and job.transfer_phase == "preparing"


def test_the_health_check_still_recovers_a_job_whose_task_is_gone(test_db, lock_dir, quiet_cleanup):
    from api.routers import jobs as jobs_router

    with test_db() as db:
        job = _mk_job(db, transfer_phase="preparing")
        _age(db, job, 1800)
        jobs_router._cleanup_stale_jobs(db)
        assert quiet_cleanup == [str(job.id)]


def test_recovery_goes_through_the_admission_gate(test_db, dispatched, monkeypatch):
    from core import failure_recovery

    monkeypatch.setenv("MAX_CONCURRENT_POSTPROCESS", "1")
    with test_db() as db:
        job = _mk_job(db, transfer_phase="preparing")  # its task is gone
        ok, _msg = failure_recovery._recover_postprocess(job, db, "Post-process task appears stuck")
        assert ok is True and dispatched == [str(job.id)]
        db.refresh(job)
        assert job.transfer_phase == "preparing" and job.job_status == "running"


def test_recovery_queues_behind_a_job_that_holds_the_slot(test_db, dispatched, monkeypatch):
    from core import failure_recovery

    monkeypatch.setenv("MAX_CONCURRENT_POSTPROCESS", "1")
    with test_db() as db:
        _mk_job(db, transfer_phase="preparing")  # another job, genuinely preparing
        job = _mk_job(db, transfer_phase="preparing")
        ok, _msg = failure_recovery._recover_postprocess(job, db, "Post-process task appears stuck")
        assert ok is True and dispatched == []
        db.refresh(job)
        assert job.dispatch_queued_at is not None
