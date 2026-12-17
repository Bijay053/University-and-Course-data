"""Celery entry point. Run worker with:

    celery -A app.tasks.celery_app worker --concurrency=4 --loglevel=info -Q scrape,beat

Run beat (daily snapshot scheduler + stale-job reaper) with:

    celery -A app.tasks.celery_app beat --loglevel=info

Queue strategy
--------------
``scrape``  — user-triggered scrape/repair jobs (scrape.university,
              scrape.repair, scrape.probe_configure, etc.).
              High-priority; never blocked by maintenance work.

``beat``    — periodic maintenance tasks (requeue_stale, monitoring,
              nightly_sweep, refresh_baselines, daily snapshot).
              Lower-priority; Beat injects here so maintenance work
              cannot bury user-triggered scrapes in the same queue.

The worker must subscribe to BOTH queues: ``-Q scrape,beat``.
With Redis as broker and ``worker_prefetch_multiplier=1``, the worker
checks ``scrape`` first on each poll cycle, so user-triggered tasks
get a free worker before any pending beat work.

If Redis isn't reachable, the FastAPI process still boots — only the
``.delay()`` call from the API will quietly fail (and the job stays in
``queued`` state for manual retry).
"""
from __future__ import annotations

import asyncio
import logging

from celery import Celery, bootsteps
from celery.schedules import crontab
from celery.signals import worker_ready

from app.config import settings
from app.release_info import get_release_revision

log = logging.getLogger(__name__)

celery_app = Celery(
    "uniportal",
    task_cls="app.tasks.fenced_request:FencedTask",
    broker=settings.redis_url,
    backend=settings.redis_url,
    # Both the per-job scrape tasks and the daily snapshot live under
    # tasks/ — keep them in one ``include`` list so a single worker
    # process can serve both queues.
    include=[
        "app.tasks.scrape_assistant",
        "app.tasks.code_repair_tasks",
        "app.tasks.scrape_tasks",
        "app.tasks.snapshot_tasks",
        "app.tasks.monitoring_tasks",
        "app.tasks.health_snapshot",
        "app.tasks.auto_repair_task",
    ],
)


class QualificationSchemaReadiness(bootsteps.StartStopStep):
    """Mandatory worker bootstep, before Consumer begins accepting tasks."""
    requires = {"celery.worker.components:Pool"}

    def start(self, worker):
        from app.schema_readiness import check_worker_schema
        asyncio.run(check_worker_schema())


celery_app.steps["worker"].add(QualificationSchemaReadiness)

celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="scrape",
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    # Hard ceiling so a single hung scrape can never block the worker
    # indefinitely (prod incident: ASA job sat for 660+ minutes; Replit
    # incident: UEL browser discovery hung for 45+ min blocking all 4 workers).
    # soft_time_limit raises SoftTimeLimitExceeded inside the task so the
    # orchestrator can mark the job failed cleanly; time_limit sends SIGKILL
    # after the configured extra window if the soft signal is not handled.
    # Task #229: configurable safety ceiling (was a hardcoded 45-min/2700s soft
    # limit that killed healthy 500+ course scrapes mid-run). Now sourced from
    # settings and deliberately generous; large catalogues that still exceed it
    # resume from the staged-course checkpoint on re-run rather than restarting.
    task_soft_time_limit=settings.scrape_task_soft_time_limit_s,
    task_time_limit=settings.scrape_task_hard_time_limit_s,
    # Diff item L (MIGRATION_AUDIT.md §6): daily snapshot at 03:00 UTC.
    # The Node ``daily-backup.ts`` ran hourly and short-circuited when
    # today's row already existed (catch-up safety net for missed
    # windows). Beat gives us a precise once-per-day fire instead. We
    # accept the trade-off: if the worker is down at 03:00, the daily
    # row is skipped that day — operationally simpler than re-deriving
    # the catch-up logic, and the snapshot tables only need to reflect
    # *some* daily-ish history, not strict every-day coverage. A
    # missed-day catch-up can be added later by reusing the existing
    # ``triggered_by="manual"`` code path.
    #
    # Note: every call to ``snapshot_editable_tables`` inserts a fresh
    # snapshot row regardless of whether one already exists for today
    # — manual + scheduled runs on the same date will produce two
    # rows. That's fine (the snapshot history is keyed on
    # ``backed_up_at``, not on the day), but it's not idempotent at
    # the day grain.
    beat_schedule={
        # ── Maintenance tasks → ``beat`` queue ───────────────────────────
        # All periodic/maintenance tasks go to the ``beat`` queue so they
        # can never bury user-triggered scrape.university tasks that land
        # in the higher-priority ``scrape`` queue.  The worker subscribes
        # to both: ``-Q scrape,beat``.
        "snapshot-editable-tables-daily": {
            "task": "tasks.snapshot.editable",
            "schedule": crontab(hour=3, minute=0),
            "args": (),
            "options": {"queue": "beat"},
        },
        "weekly-accuracy-sample-audit": {
            "task": "scrape.weekly_accuracy_audit",
            "schedule": crontab(day_of_week="sun", hour=4, minute=30),
            "args": (20,),
            "options": {"queue": "beat"},
        },
        # Re-dispatch any scrape/repair jobs that are stuck in ``queued``
        # status with no Celery task in-flight (e.g. after a worker restart
        # that left running→queued rows but never enqueued a new task).
        # Fires every minute; the task only re-dispatches jobs whose
        # ``updated_at`` is older than 5 minutes, so rapid re-fires within
        # the cooldown window are prevented by the updated_at bump the task
        # performs before calling ``.delay()``.
        "requeue-stale-queued-jobs": {
            "task": "scrape.requeue_stale",
            "schedule": 60.0,
            "args": (),
            "options": {"queue": "beat"},
        },
        # Recompute fill-rate baselines from the trailing 30 days of clean runs.
        # Runs once a week (Sunday 04:00 UTC) — baselines drift slowly so a
        # weekly refresh keeps them fresh without incurring unnecessary DB load.
        "refresh-baselines-weekly": {
            "task": "scrape.refresh_baselines",
            "schedule": crontab(hour=4, minute=0, day_of_week=0),
            "args": (),
            "options": {"queue": "beat"},
        },
        # Nightly regression sweep: capture a fresh baseline snapshot for all
        # universities, compare against the previous night's snapshot, and
        # push a drift alert (Slack/email) if unexpected field changes are
        # detected.  Runs at 02:00 UTC (after AEST business hours, before the
        # 03:00 snapshot and 04:00 baseline-refresh tasks).
        "nightly-sweep-and-drift-alert": {
            "task": "scrape.nightly_sweep",
            "schedule": crontab(hour=2, minute=0),
            "args": (),
            "options": {"queue": "beat"},
        },
        # Phase 13 — Autonomous Monitoring Engine.
        # Probes all enabled watchers whose next_check_at <= now().
        # Runs every 30 minutes; smart scheduling inside the task means
        # most universities are skipped (next_check_at in the future).
        "monitoring-check-watchers": {
            "task": "monitoring.check_watchers",
            "schedule": 1800.0,  # every 30 minutes
            "args": (),
            "options": {"queue": "beat"},
        },
        # Daily health snapshot: upserts v_university_health into
        # university_health_snapshots at 01:30 UTC — after overnight
        # scrapes finish, before the 02:00 regression sweep reads them.
        "snapshot-university-health-daily": {
            "task": "health.snapshot_daily",
            "schedule": crontab(hour=1, minute=30),
            "args": (),
            "options": {"queue": "beat"},
        },
        # S3 snapshot storage canary — hourly, bounded write/read/delete proof.
        # Logs per-type and per-university counts + estimated S3 size so
        # operators can spot runaway storage growth after the first 10-20
        # university scrapes without needing AWS Console access.
        # Logs a WARNING if total estimated S3 size exceeds 500 MB.
        # Does NOT delete anything — cleanup is manual after operator review.
        "snapshot-storage-monitor-hourly": {
            "task": "scrape.snapshot_storage_monitor",
            "schedule": crontab(minute=15),
            "args": (),
            "options": {"queue": "beat"},
        },
    },
)


# ---------------------------------------------------------------------------
# Worker startup: free any ghost slots left by a previous SIGKILL
# ---------------------------------------------------------------------------
# When the worker process is killed with SIGKILL (e.g. during a deployment
# restart), Python's exception handlers never run, so scraping_jobs rows
# remain in status='running' forever.  The heartbeat reaper in /active takes
# up to 5 minutes to notice.  This hook fires the moment the new worker is
# fully ready and immediately resets those ghost jobs to 'failed', freeing
# all 4 Celery slots right away — no manual "Cancel All" needed.

_REQUEUE_INCOMPLETE_SQL = (
    "UPDATE scrape_runtime_jobs "
    "SET status = 'queued', "
    "    completed_at = NULL, "
    "    error_message = 'Worker restarted mid-run — auto-resuming remaining courses' "
    "WHERE status = 'running' AND job_type <> 'bulk_fix' "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'autonomousVerification') "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'aiRepairWorkflow') "
    "AND COALESCE(total_found, 0) > 0 "
    "AND (COALESCE(imported, 0) + COALESCE(skipped, 0) + COALESCE(errors, 0)) < total_found"
)

_FINALIZE_STAGED_SQL = (
    "UPDATE scrape_runtime_jobs j "
    "SET status = 'completed_with_warnings', "
    "    imported = COALESCE(NULLIF(j.imported, 0), sub.staged_cnt), "
    "    completed_at = now(), "
    "    error_message = 'Worker restarted during finalization — staged courses preserved for review and Scrape Assistant' "
    "FROM ("
    "    SELECT scrape_job_id, count(*)::int AS staged_cnt "
    "    FROM scraped_courses "
    "    WHERE status IN ('pending', 'review', 'review_ready', 'needs_confirmation', 'held') "
    "    GROUP BY scrape_job_id"
    ") sub "
    "WHERE j.runtime_job_id = sub.scrape_job_id "
    "AND j.status = 'running' AND j.job_type <> 'bulk_fix' "
    "AND NOT (COALESCE(j.request_payload, '{}'::jsonb) ? 'autonomousVerification') "
    "AND NOT (COALESCE(j.request_payload, '{}'::jsonb) ? 'aiRepairWorkflow') "
    "AND sub.staged_cnt > 0 "
    "AND (COALESCE(j.total_found, 0) = 0 OR (COALESCE(j.imported, 0) + COALESCE(j.skipped, 0) + COALESCE(j.errors, 0)) >= j.total_found)"
)

_REQUEUE_STALE_BULK_FIX_SQL = (
    "UPDATE scrape_runtime_jobs "
    "SET status = 'queued', "
    "    updated_at = now(), "
    "    error_message = 'Worker restarted mid-fix — auto-resuming remaining courses' "
    "WHERE status = 'running' AND job_type = 'bulk_fix' "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'autonomousVerification') "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'aiRepairWorkflow') "
    "AND COALESCE(heartbeat_at, claimed_at, started_at, updated_at) < now() - interval '2 minutes'"
)

_RESET_SQL = (
    "UPDATE scrape_runtime_jobs "
    "SET status = 'failed', "
    "    completed_at = now(), "
    "    error_message = 'Worker restarted — slot freed on startup' "
    "WHERE status = 'running' AND job_type <> 'bulk_fix' "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'autonomousVerification') "
    "AND NOT (COALESCE(request_payload, '{}'::jsonb) ? 'aiRepairWorkflow')"
)


async def _reset_via_asyncpg(url: str) -> int:
    """Requeue interrupted mid-run jobs with remaining courses; finalize completed-stage jobs; reset empty ghosts to failed."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import postgres_tls_connect_args

    _engine = create_async_engine(
        url, pool_size=1, max_overflow=0, future=True,
        connect_args=postgres_tls_connect_args(),
    )
    from app.tasks.loop_resources import owned_engine
    async with owned_engine(_engine):
        _Session = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
        async with _Session() as db:
            requeued = await db.execute(text(_REQUEUE_INCOMPLETE_SQL))
            requeued_fix = await db.execute(text(_REQUEUE_STALE_BULK_FIX_SQL))
            finalized = await db.execute(text(_FINALIZE_STAGED_SQL))
            result = await db.execute(text(_RESET_SQL))
            await db.commit()
            return int(requeued.rowcount or 0) + int(requeued_fix.rowcount or 0) + int(finalized.rowcount or 0) + int(result.rowcount or 0)


async def _reset_ghost_running_jobs() -> int:
    """Mark all scrape_runtime_jobs rows stuck in status='running' as failed.

    Returns the number of rows reset.
    """
    from app.config import settings

    return await _reset_via_asyncpg(settings.database_url)


async def _check_job_status_single(job_id: str) -> str | None:
    """Return the DB status of a single scrape_runtime_jobs row, or None."""
    from sqlalchemy import text as _text2
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.database import postgres_tls_connect_args
    _url = settings.database_url
    _engine = create_async_engine(
        _url, pool_size=1, max_overflow=0, future=True,
        connect_args=postgres_tls_connect_args(),
    )
    from app.tasks.loop_resources import owned_engine
    async with owned_engine(_engine):
        _Sess = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
        async with _Sess() as _db:
            row = await _db.execute(
                _text2(
                    "SELECT CASE WHEN "
                    "COALESCE(request_payload, '{}'::jsonb) ? 'autonomousVerification' "
                    "OR COALESCE(request_payload, '{}'::jsonb) ? 'aiRepairWorkflow' "
                    "THEN 'running' ELSE status END "
                    "FROM scrape_runtime_jobs WHERE runtime_job_id = :jid"
                ),
                {"jid": job_id},
            )
            return row.scalar()


@worker_ready.connect
def on_worker_ready(**kwargs) -> None:  # noqa: ANN003
    """Reset ghost 'running' scrape_runtime_jobs when the Celery worker comes online,
    then immediately re-dispatch any jobs stuck in 'queued' state with no Celery task
    in the broker (e.g. after Redis was restarted and cleared the task queue).

    Runs once per worker process start — harmless if there are no stuck rows.
    The Redis NX lock in _immediate_requeue_hook makes this race-safe across all
    4 worker processes that each fire this signal on startup.
    """
    log.info(
        "Celery worker starting (release_revision=%s)",
        get_release_revision(),
    )
    # ── Shadow-mode startup log ───────────────────────────────────────────────
    # Emitted at boot so operators can confirm SHADOW_MODE_UNI_IDS /
    # SHADOW_CUTOVER_UNI_IDS are being read by the worker process.
    # If this line is absent from the worker log, the worker is not loading
    # the env var (e.g. .env not sourced at startup) — fix before triggering
    # a shadow scrape or the shadow report will never be written.
    try:
        import os
        _shadow_ids = os.environ.get("SHADOW_MODE_UNI_IDS", "").strip()
        _cutover_ids = os.environ.get("SHADOW_CUTOVER_UNI_IDS", "").strip()
        if _shadow_ids:
            log.info("[SHADOW] shadow mode ENABLED for uni_ids: %s", _shadow_ids)
        else:
            log.info("[SHADOW] shadow mode OFF (SHADOW_MODE_UNI_IDS not set)")
        if _cutover_ids:
            log.info("[SHADOW] cutover ACTIVE for uni_ids: %s", _cutover_ids)
    except Exception as _shadow_exc:
        log.warning("[SHADOW] startup config log failed: %s", _shadow_exc)
    # ── Ghost-job reset ───────────────────────────────────────────────────────
    try:
        reset = asyncio.run(_reset_ghost_running_jobs())
        if reset:
            log.warning(
                "worker_ready: reset %d ghost running job(s) → failed "
                "(left over from previous worker process)",
                reset,
            )
        else:
            log.info("worker_ready: no ghost running jobs found — all slots clean")
    except Exception as exc:
        log.error("worker_ready: ghost-job reset failed: %s", exc)
    # ── Stale uni_lock cleanup ────────────────────────────────────────────────
    # When a Celery worker is SIGKILL'd (e.g. OOM or deployment restart), the
    # orchestrator finally-block that releases scrape:uni_lock:<uni_id> never
    # runs, leaving a lock with a 4-hour TTL in Redis.  Future scrapes of that
    # university see the lock, check the DB, find the holder job is no longer
    # "running"/"queued", and steal it — BUT only after a Celery task actually
    # executes.  When the queue is saturated (workers stuck on long scrapes),
    # new tasks pile up and steal-logic never fires, so the university appears
    # permanently locked until the 4-hour TTL expires.
    #
    # Only remove an ordinary terminal holder if it still matches the holder
    # read before the DB check and has no generation sidecar. A new worker can
    # acquire/refresh a key during that check, so unconditional DELETE is unsafe.
    try:
        import redis as _redis_lib
        from app.services.scraper.fenced_redis_locks import cleanup_legacy_university_lock
        _r = _redis_lib.from_url(settings.redis_url, decode_responses=True)
        _stale_keys: list[str] = []
        for _key in _r.keys("scrape:uni_lock:*"):
            if _key.endswith(":generation"):
                continue
            _holder_jid = _r.get(_key)
            if not _holder_jid:
                continue
            # Use a short-lived DB check via asyncpg
            try:
                from sqlalchemy import text as _text2
                _holder_status = asyncio.run(
                    _check_job_status_single(_holder_jid)
                )
                if (
                    _holder_status not in (None, "running", "queued")
                    and cleanup_legacy_university_lock(_r, _key, _holder_jid)
                ):
                    _stale_keys.append(_key)
            except Exception:
                pass  # leave the lock if we can't check — safe default
        if _stale_keys:
            log.warning(
                "worker_ready: deleted %d stale uni_lock key(s): %s",
                len(_stale_keys), _stale_keys,
            )
        else:
            log.info("worker_ready: no stale uni_lock keys found")
    except Exception as exc:
        log.warning("worker_ready: stale uni_lock cleanup failed (non-fatal): %s", exc)

    # ── Orphaned queued-job recovery ──────────────────────────────────────────
    # After a Redis restart the broker queue is cleared, but DB rows remain in
    # status='queued' with no Celery task to claim them.  Re-dispatch them NOW
    # so they start within seconds of the worker coming online rather than
    # waiting up to STALE_QUEUED_MINUTES (5 min) for the next beat tick.
    # _immediate_requeue_hook uses a Redis NX lock per job so only one of the
    # 4 concurrent worker processes will dispatch each job — no duplicates.
    try:
        from app.tasks.scrape_tasks import _immediate_requeue_hook
        _immediate_requeue_hook()
        log.info("worker_ready: orphaned queued-job recovery sweep complete")
    except Exception as exc:
        log.error("worker_ready: orphaned queued-job recovery failed: %s", exc)
