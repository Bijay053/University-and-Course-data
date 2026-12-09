#!/usr/bin/env python3
"""Read-only-first production restart smoke check.

Run on the deployed host from backend-py. No database write occurs until all
idle, release, service, API, Celery, university, and sample-HTML checks pass.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import importlib.util
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

# Pre-checkout releases run target smoke code against predecessor application
# code. Load the exact target's sidecar before any application/database imports.
_managed_sidecar = Path(__file__).with_suffix(".managed.py")
if _managed_sidecar.exists():
    _managed_spec = importlib.util.spec_from_file_location(
        "app.managed_database_environment", _managed_sidecar
    )
    _managed_module = importlib.util.module_from_spec(_managed_spec)
    _managed_spec.loader.exec_module(_managed_module)
    sys.modules["app.managed_database_environment"] = _managed_module

from app.managed_database_environment import (
    load_managed_database_environment as _load_managed_database_environment,
)


_load_managed_database_environment()

try:
    from . import database_refresh_rehearsal_proof as rehearsal_proof
except ImportError:  # Direct execution: python deploy/safe_restart_smoke.py
    import database_refresh_rehearsal_proof as rehearsal_proof
from sqlalchemy import func, select

from app.database import AsyncSessionLocal, engine
from app.models import ScrapedCourse, University
from app.models.scrape_runtime import ScrapeRuntimeJob, ScrapeRuntimeLog
from app.release_info import UNKNOWN_RELEASE, get_release_revision

ACTIVE_STATUSES = ("queued", "running", "awaiting_approval")
REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_ENV_FILE = REPO_ROOT / "backend-py" / ".release.env"
DEFAULT_UNIVERSITY_ID = None
DEFAULT_COURSE_URL = (
    "https://www.torrens.edu.au/courses/business/"
    "bachelor-of-applied-business-marketing-partnership-with-ducere"
)
DEFAULT_EXPECTED_SKIP_REASON = "domestic_only"
DEFAULT_REHEARSAL_PROOF = Path(
    "/etc/university-portal/database-refresh-rehearsal-proof.json"
)
REHEARSAL_TEMPLATE = Path(__file__).with_name(
    "database-secret-refresh-rehearsal.yaml"
)
REHEARSAL_SIGNERS = Path(__file__).with_name(
    "database-refresh-rehearsal-signers.json"
)
DEFAULT_RELEASE_IDENTITY_TIMEOUT_SECONDS = 15.0
DEFAULT_RELEASE_IDENTITY_WARNING_SECONDS = 5.0
DEFAULT_RELEASE_IDENTITY_RETRY_SECONDS = 1.0
DEFAULT_WORKER_RETURN_TIMEOUT_SECONDS = 60.0
# This short beat task can run as the worker comes up. It must actually return;
# business tasks and unknown maintenance tasks are never waved through.
TRANSIENT_WORKER_TASKS = frozenset({"scrape.requeue_stale"})
DEFAULT_DEPLOYMENT_EVIDENCE_PATH = Path(
    "/var/lib/university-portal/deployment-evidence.jsonl"
)
DEFAULT_DEPLOYMENT_EVIDENCE_MAX_RECORDS = 1_000
MAX_OVERLAY_AUDIT_EVIDENCE_BYTES = 1_000_000
DEFAULT_RELEASE_IDENTITY_REGRESSION_MULTIPLIER = 2.0
DEFAULT_RELEASE_IDENTITY_REGRESSION_MIN_SAMPLES = 3
DEFAULT_RELEASE_IDENTITY_REGRESSION_HISTORY_RECORDS = 10

_SERVICE_EVIDENCE_FIELDS = {
    "uni-api-py": "api_match_elapsed_seconds",
    "uni-celery": "celery_match_elapsed_seconds",
}
_OVERLAY_PATH_ROOT = PurePosixPath("backend-py/scraper_config/runtime_unis")


class SmokeFailure(RuntimeError):
    """A safe-restart precondition or proof failed."""


class WorkerNotReady(SmokeFailure):
    """The worker has not yet replied to its initial readiness probe."""


def persist_deployment_timing_evidence(
    path: Path,
    *,
    release: str,
    api_match_elapsed_seconds: float,
    celery_match_elapsed_seconds: float,
    overlay_audit_evidence: Mapping[str, Any] | None = None,
    recorded_at: datetime | None = None,
    max_records: int = DEFAULT_DEPLOYMENT_EVIDENCE_MAX_RECORDS,
) -> dict[str, Any]:
    """Append one sanitized record, retaining the newest complete records."""
    if max_records < 1:
        raise SmokeFailure("deployment evidence retention must be positive")
    timestamp = recorded_at or datetime.now(UTC)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    record: dict[str, Any] = {
        "revision": release,
        "timestamp": timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "api_match_elapsed_seconds": round(max(0.0, api_match_elapsed_seconds), 3),
        "celery_match_elapsed_seconds": round(
            max(0.0, celery_match_elapsed_seconds), 3
        ),
    }
    if overlay_audit_evidence is not None:
        record.update(_sanitize_overlay_audit_evidence(overlay_audit_evidence))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    lock_descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(lock_descriptor, 0o600)
        fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
        try:
            existing_lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            existing_lines = []
        retained_lines = (
            existing_lines[-(max_records - 1) :] if max_records > 1 else []
        )
        retained_lines.append(
            json.dumps(record, separators=(",", ":"), sort_keys=True)
        )
        temp_descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", dir=path.parent
        )
        try:
            os.fchmod(temp_descriptor, 0o600)
            payload = ("\n".join(retained_lines) + "\n").encode()
            with os.fdopen(temp_descriptor, "wb", closefd=True) as stream:
                temp_descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            os.chmod(path, 0o600)
        finally:
            if temp_descriptor >= 0:
                os.close(temp_descriptor)
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
    finally:
        os.close(lock_descriptor)
    return record


def _sanitize_overlay_audit_evidence(
    evidence: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the bounded overlay fields allowed in deployment history."""
    status = evidence.get("overlay_audit_status", evidence.get("status"))
    if status != "ok":
        return {"overlay_audit_status": "warning"}
    count = evidence.get("redundant_overlay_count")
    paths = evidence.get("redundant_overlay_paths")
    if (
        not isinstance(count, int)
        or isinstance(count, bool)
        or count < 0
        or count > 10_000
        or not isinstance(paths, list)
        or len(paths) != count
    ):
        return {"overlay_audit_status": "warning"}
    safe_paths: list[str] = []
    for value in paths:
        if not isinstance(value, str) or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        ):
            return {"overlay_audit_status": "warning"}
        path = PurePosixPath(value)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.parent != _OVERLAY_PATH_ROOT
        ):
            return {"overlay_audit_status": "warning"}
        safe_paths.append(value)
    return {
        "overlay_audit_status": "ok",
        "redundant_overlay_count": count,
        "redundant_overlay_paths": safe_paths,
    }


def read_overlay_audit_evidence(path: Path | None) -> dict[str, Any] | None:
    """Load optional audit handoff; malformed input becomes a warning state."""
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_OVERLAY_AUDIT_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_OVERLAY_AUDIT_EVIDENCE_BYTES:
            return {"overlay_audit_status": "warning"}
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {"overlay_audit_status": "warning"}
    if not isinstance(payload, Mapping):
        return {"overlay_audit_status": "warning"}
    return _sanitize_overlay_audit_evidence(payload)


def recent_deployment_timing_evidence(
    path: Path, *, limit: int
) -> list[Mapping[str, Any]]:
    """Read the newest sanitized activation records from deployment evidence."""
    if limit < 1:
        raise SmokeFailure("recent deployment evidence limit must be positive")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    lock_descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(lock_descriptor, 0o600)
        fcntl.flock(lock_descriptor, fcntl.LOCK_SH)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
    finally:
        os.close(lock_descriptor)
    records: list[Mapping[str, Any]] = []
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SmokeFailure("deployment evidence contains invalid JSON") from exc
        if not isinstance(record, Mapping):
            raise SmokeFailure("deployment evidence contains a non-object record")
        records.append(record)
        if len(records) == limit:
            break
    return records


def optional_recent_deployment_timing_evidence(
    path: Path, *, limit: int
) -> list[Mapping[str, Any]]:
    """Load an optional regression baseline without blocking identity checks."""
    if limit < 1:
        raise SmokeFailure("recent deployment evidence limit must be positive")
    try:
        return recent_deployment_timing_evidence(path, limit=limit)
    except SmokeFailure:
        print(
            "deployment evidence warning: relative comparison unavailable",
            file=sys.stderr,
        )
        return []


def validate_database_rehearsal_requirement(
    proof_path: Path,
    *,
    expected_account_id: str | None,
    max_age_hours: int,
) -> None:
    if not expected_account_id:
        raise SmokeFailure(
            "DATABASE_REFRESH_REHEARSAL_ACCOUNT_ID is required before maintenance"
        )
    if not 1 <= max_age_hours <= 24:
        raise SmokeFailure("database refresh rehearsal maximum age must be 1-24 hours")
    try:
        rehearsal_proof.validate_rehearsal_proof(
            proof_path,
            expected_account_id=expected_account_id,
            template_path=REHEARSAL_TEMPLATE,
            signers_path=REHEARSAL_SIGNERS,
            max_age=timedelta(hours=max_age_hours),
        )
    except rehearsal_proof.RehearsalProofError as exc:
        raise SmokeFailure(str(exc)) from exc


def validate_idle_counts(counts: Mapping[str, int]) -> None:
    active = {status: int(counts.get(status, 0)) for status in ACTIVE_STATUSES}
    if any(active.values()):
        detail = ", ".join(f"{key}={value}" for key, value in active.items())
        raise SmokeFailure(f"active scrape jobs prevent restart smoke: {detail}")


def validate_done_payload(
    payload: Mapping[str, Any] | None,
    *,
    staged_rows: int = 0,
    expected_skip_reason: str = DEFAULT_EXPECTED_SKIP_REASON,
) -> None:
    if not payload:
        raise SmokeFailure("sample produced no DONE payload")
    total = int(payload.get("totalFound") or 0)
    skipped = int(payload.get("skipped") or 0)
    imported = int(payload.get("imported") or 0)
    errors = int(payload.get("errors") or 0)
    reasons = payload.get("skip_reasons")
    # Under the mandatory eligibility rule, policy-skipped courses may persist
    # an audit row (ineligible_excluded / needs_confirmation) rather than being
    # silently dropped, so staged_rows/imported may be 0 or 1 as long as
    # totalFound == 1, skipped == 1, and errors == 0.
    if total != 1 or skipped != 1 or imported not in (0, 1) or errors != 0 or staged_rows not in (0, 1):
        raise SmokeFailure(
            "sample did not perform exactly one policy-skip unit of work "
            f"(totalFound={total}, skipped={skipped}, imported={imported}, "
            f"errors={errors}, staged_rows={staged_rows})"
        )
    expected_reasons = {expected_skip_reason: 1}
    if not isinstance(reasons, Mapping) or dict(reasons) != expected_reasons:
        # Pre-fix predecessor 85a2189d classified Torrens domestic-only under
        # eligibility_unconfirmed=1; allow that only during preflight against
        # 85a2189d, while post-restart verification strictly requires domestic_only=1.
        allow_predecessor_hold = (
            expected_skip_reason == "domestic_only"
            and isinstance(reasons, Mapping)
            and dict(reasons) == {"eligibility_unconfirmed": 1}
            and resolve_expected_release() == "85a2189d75785f5d5d8f2486fe1f41029f7726d7"
        )
        if not allow_predecessor_hold:
            raise SmokeFailure(
                f"DONE payload lacks canonical {expected_skip_reason}=1"
            )


def _run(command: list[str], *, timeout: float = 20, stdout_only: bool = False) -> str:
    result = subprocess.run(
        command, check=False, capture_output=True, text=True, timeout=timeout
    )
    output = f"{result.stdout}\n{result.stderr}".strip()
    if result.returncode:
        raise SmokeFailure(f"{' '.join(command)} failed: {output[:500]}")
    return result.stdout.strip() if stdout_only else output


def resolve_expected_release(
    release_file: Path = RELEASE_ENV_FILE, fallback: str | None = None
) -> str:
    """Read the systemd release file, falling back to process/Git metadata."""
    try:
        for line in release_file.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "RELEASE_REVISION" and value.strip():
                return value.strip()
    except OSError:
        pass
    return fallback if fallback is not None else get_release_revision()


def _read_process_environment(pid: str) -> list[bytes]:
    return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")


def verify_service_process_release_identity(unit: str, release: str) -> None:
    """Require one live service process to carry the exact release revision."""
    _run(["systemctl", "is-active", "--quiet", unit])
    pid = _run(
        ["systemctl", "show", unit, "--property=MainPID", "--value"]
    ).strip()
    if not pid.isdigit() or int(pid) <= 0:
        raise SmokeFailure(f"{unit} has no live MainPID")
    try:
        process_env = _read_process_environment(pid)
    except OSError as exc:
        raise SmokeFailure(f"cannot inspect {unit} process environment") from exc
    expected_env = f"RELEASE_REVISION={release}".encode()
    if expected_env not in process_env:
        raise SmokeFailure(
            f"{unit} running process does not have RELEASE_REVISION={release}"
        )


def verify_service_release_identity(
    unit: str,
    release: str,
    *,
    journal_since: str,
    timeout_seconds: float = DEFAULT_RELEASE_IDENTITY_TIMEOUT_SECONDS,
    retry_seconds: float = DEFAULT_RELEASE_IDENTITY_RETRY_SECONDS,
) -> float:
    """Require exact process and bounded journal evidence for one service."""
    started_at = time.monotonic()
    verify_service_process_release_identity(unit, release)
    expected_log = f"release_revision={release}"
    expected_log_pattern = re.compile(
        rf"(?:^|[\s,(]){re.escape(expected_log)}\)(?:$|\s)"
    )
    deadline = started_at + max(0.0, timeout_seconds)
    while True:
        journal = _run(
            ["journalctl", "-u", unit, "--since", journal_since, "--no-pager"]
        )
        observed_at = time.monotonic()
        if any(expected_log_pattern.search(line) for line in journal.splitlines()):
            return max(0.0, observed_at - started_at)
        if observed_at >= deadline:
            raise SmokeFailure(
                f"{unit} did not report exact {expected_log} "
                f"within {timeout_seconds:g}s"
            )
        time.sleep(min(retry_seconds, max(0.0, deadline - observed_at)))


def warn_slow_release_identity_matches(
    match_elapsed_seconds: Mapping[str, float],
    *,
    warning_seconds: float,
    recent_evidence: list[Mapping[str, Any]] | None = None,
    regression_multiplier: float = DEFAULT_RELEASE_IDENTITY_REGRESSION_MULTIPLIER,
    regression_min_samples: int = DEFAULT_RELEASE_IDENTITY_REGRESSION_MIN_SAMPLES,
) -> None:
    """Emit sanitized warnings without changing successful identity matches."""
    if warning_seconds < 0:
        raise SmokeFailure("release identity warning threshold must be non-negative")
    if not math.isfinite(regression_multiplier) or regression_multiplier <= 1:
        raise SmokeFailure("release identity regression multiplier must be greater than 1")
    if regression_min_samples < 1:
        raise SmokeFailure("release identity regression minimum samples must be positive")
    evidence = recent_evidence or []
    for unit, elapsed_seconds in match_elapsed_seconds.items():
        samples: list[float] = []
        evidence_field = _SERVICE_EVIDENCE_FIELDS.get(unit)
        if evidence_field:
            for record in evidence:
                value = record.get(evidence_field)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    and value >= 0
                ):
                    samples.append(float(value))
        relative_threshold: float | None = None
        if len(samples) >= regression_min_samples:
            relative_threshold = statistics.median(samples) * regression_multiplier
        if elapsed_seconds > warning_seconds or (
            relative_threshold is not None and elapsed_seconds > relative_threshold
        ):
            detail = ""
            if relative_threshold is not None and elapsed_seconds > relative_threshold:
                detail = (
                    f" (recent median {statistics.median(samples):.3f}s, "
                    f"regression threshold {relative_threshold:.3f}s)"
                )
            print(
                f"release identity warning: {unit} {elapsed_seconds:.3f}s{detail}",
                file=sys.stderr,
            )


def _verify_release_and_services(
    *,
    journal_since: str | None = None,
    identity_timeout_seconds: float = DEFAULT_RELEASE_IDENTITY_TIMEOUT_SECONDS,
) -> tuple[str, dict[str, float]]:
    release = resolve_expected_release()
    if release == UNKNOWN_RELEASE:
        raise SmokeFailure("deployed release revision is unavailable")
    try:
        head = _run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]).strip()
    except SmokeFailure:
        head = ""
    if head and not (
        head.lower().startswith(release.lower())
        or release.lower().startswith(head.lower())
    ):
        raise SmokeFailure(f"release revision {release!r} does not match Git HEAD {head}")
    match_elapsed_seconds: dict[str, float] = {}
    for unit in ("uni-api-py", "uni-celery"):
        if journal_since is None:
            verify_service_process_release_identity(unit, release)
        else:
            match_elapsed_seconds[unit] = verify_service_release_identity(
                unit,
                release,
                journal_since=journal_since,
                timeout_seconds=identity_timeout_seconds,
            )
    return release, match_elapsed_seconds


def _fetch_json(url: str, timeout: float = 10) -> Mapping[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
        if response.status != 200:
            raise SmokeFailure(f"{url} returned HTTP {response.status}")
        return json.loads(response.read(64_000))


def _verify_api_and_celery(api_health_url: str) -> None:
    health = _fetch_json(api_health_url)
    if health.get("status") != "ok":
        raise SmokeFailure(f"API health is not ok: {health}")
    ping = _run(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "app.tasks.celery_app",
            "inspect",
            "ping",
            "--timeout",
            "10",
        ],
        timeout=20,
    )
    if "pong" not in ping.lower():
        raise SmokeFailure("Celery inspect ping returned no pong")


def _verify_ordinary_html(url: str) -> None:
    request = urllib.request.Request(
        url, headers={"User-Agent": "UniversityPortal-SafeRestartSmoke/1.0"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
        content_type = response.headers.get_content_type()
        body = response.read(512)
    if content_type not in {"text/html", "application/xhtml+xml"}:
        raise SmokeFailure(f"sample is not ordinary HTML (content-type={content_type})")
    if b"<html" not in body.lower() and b"<!doctype html" not in body.lower():
        raise SmokeFailure("sample response does not begin with an HTML document")


async def _active_counts() -> dict[str, int]:
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(ScrapeRuntimeJob.status, func.count())
                .where(ScrapeRuntimeJob.status.in_(ACTIVE_STATUSES))
                .group_by(ScrapeRuntimeJob.status)
            )
        ).all()
    return {str(status): int(count) for status, count in rows}


async def _create_and_dispatch(university_id: int, course_url: str) -> tuple[str, str]:
    from app.tasks.scrape_tasks import scrape_university, set_initial_dispatch_lock

    job_id = f"safe_restart_smoke_{uuid.uuid4().hex}"
    async with AsyncSessionLocal() as db:
        university = await db.get(University, university_id)
        if university is None:
            raise SmokeFailure(f"university_id={university_id} does not exist")
        job = ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=university.id,
            university_name=university.name,
            url=university.scrape_url or university.website or course_url,
            job_type="safe_restart_smoke",
            status="queued",
            fast_mode=True,
            request_payload={
                "safeRestartSmoke": True,
                "courseUrls": [course_url],
            },
        )
        db.add(job)
        await db.commit()
    try:
        dispatched = scrape_university.delay(job_id)
        set_initial_dispatch_lock(job_id)
    except Exception:
        async with AsyncSessionLocal() as db:
            job = await db.get(ScrapeRuntimeJob, job_id)
            if job is not None:
                job.status = "failed"
                job.error_message = "safe restart smoke dispatch failed"
                await db.commit()
        raise
    return job_id, dispatched.id


def _worker_snapshot(celery: Any, timeout_seconds: float) -> dict[str, Any]:
    """Require complete replies from the same responding worker set."""
    try:
        inspect = celery.control.inspect(timeout=timeout_seconds)
        workers = inspect.ping()
        if workers is None or workers == {}:
            raise WorkerNotReady("cannot inspect workers: no ping replies")
        if (
            not isinstance(workers, Mapping)
            or not workers
            or any(
                not isinstance(reply, Mapping) or reply.get("ok") != "pong"
                for reply in workers.values()
            )
        ):
            raise SmokeFailure("cannot inspect workers: no ping replies")
        states = {}
        complete_replies = {"ping": workers}
        for state in ("reserved", "scheduled", "active"):
            replies = getattr(inspect, state)()
            if not isinstance(replies, Mapping) or set(replies) != set(workers):
                raise SmokeFailure(f"cannot inspect all workers: incomplete {state} replies")
            tasks = []
            for entries in replies.values():
                if not isinstance(entries, list):
                    raise SmokeFailure(f"cannot inspect workers: malformed {state} reply")
                for entry in entries:
                    task = entry.get("request", entry) if isinstance(entry, Mapping) else None
                    if not isinstance(task, Mapping) or not task.get("id") or not task.get("name"):
                        raise SmokeFailure(f"cannot inspect workers: malformed {state} task")
                    tasks.append(task)
            states[state] = tasks
            complete_replies[state] = replies
        states["_workers"] = sorted(workers)
        states["_complete_replies"] = complete_replies
        return states
    except SmokeFailure:
        raise
    except Exception as exc:
        raise SmokeFailure("cannot inspect worker task lifecycle") from exc


async def _wait_for_worker_idle(
    timeout_seconds: float = DEFAULT_WORKER_RETURN_TIMEOUT_SECONDS,
    *,
    sample_task_id: str | None = None,
    sample_job_id: str | None = None,
    wait_for_startup: bool = False,
) -> dict[str, Any]:
    """Observe return; never revoke, purge queues, or stop a worker."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise SmokeFailure("worker return timeout must be finite and positive")
    deadline = time.monotonic() + timeout_seconds
    expected_workers = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SmokeFailure("worker tasks did not return within the worker return timeout")
        # Bound the observer process too: a wedged broker/result-backend socket
        # must not extend the wait indefinitely. This never signals a worker.
        try:
            states, result = _worker_observation(
                min(25.0, remaining), sample_task_id
            )
        except WorkerNotReady:
            # Only the initial post-restart absence of replies is readiness.
            # Once observed, a disappearing worker remains a hard failure.
            if not wait_for_startup or expected_workers is not None or sample_task_id is not None:
                raise
            await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            continue
        workers = states["_workers"]
        if expected_workers is None:
            expected_workers = workers
        elif workers != expected_workers:
            raise SmokeFailure("cannot inspect workers: worker set changed during the wait")
        tasks = [
            task for state in ("reserved", "scheduled", "active")
            for task in states[state]
        ]
        for task in tasks:
            owned_sample = (
                sample_task_id is not None
                and task["id"] == sample_task_id
                and task["name"] == "scrape.university"
                and task.get("args") in ([sample_job_id], (sample_job_id,))
            )
            kwargs = task.get("kwargs")
            owned_performance = (
                sample_task_id is not None
                and sample_job_id is not None
                and task["name"] == "scrape.record_job_performance"
                and task.get("args") in ([], ())
                and isinstance(kwargs, Mapping)
                and set(kwargs) == {"university_id", "job_id"}
                and kwargs["job_id"] == sample_job_id
                and isinstance(kwargs["university_id"], int)
                and not isinstance(kwargs["university_id"], bool)
                and kwargs["university_id"] > 0
            )
            if not owned_sample and not owned_performance and task["name"] not in TRANSIENT_WORKER_TASKS:
                raise SmokeFailure(
                    f"unrelated worker task prevents release: {task['name']} id={task['id']}"
                )
        returned = sample_task_id is None
        if sample_task_id is not None:
            if not isinstance(result, Mapping):
                raise SmokeFailure("cannot inspect sample task result")
            state = result.get("state")
            if state == "SUCCESS":
                value = result.get("value")
                if (
                    not isinstance(value, Mapping)
                    or value.get("ok") is not True
                    or value.get("id") != sample_job_id
                ):
                    raise SmokeFailure(
                        "sample Celery task returned an unsuccessful or mismatched result"
                    )
            if state in {"FAILURE", "REVOKED"}:
                raise SmokeFailure(f"sample Celery task ended as {state}")
            returned = state == "SUCCESS"
        if returned and not tasks and time.monotonic() < deadline:
            return {
                "observed_at": datetime.now(UTC).isoformat(),
                "complete_worker_replies": states.get("_complete_replies"),
                "task_id": sample_task_id,
                "job_id": sample_job_id,
                "result": result,
            }
        await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def _worker_observation(
    timeout_seconds: float, sample_task_id: str | None
) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
    """Read-only, killable observer; keep every broker operation wall-clock bounded."""
    code = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("deploy.release_smoke_observer", sys.argv[3])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
_worker_snapshot, WorkerNotReady = module._worker_snapshot, module.WorkerNotReady
from app.tasks.celery_app import celery_app
try:
    states = _worker_snapshot(celery_app, min(5.0, float(sys.argv[1]) / 5))
except WorkerNotReady:
    print(json.dumps({"not_ready": True}))
    sys.exit(0)
result = None
if sys.argv[2]:
    sample = celery_app.AsyncResult(sys.argv[2])
    state = sample.state
    result = {"state": state, "value": sample.result if state == "SUCCESS" else None}
print(json.dumps({"states": states, "result": result}))
"""
    try:
        raw = _run(
            [sys.executable, "-B", "-c", code, str(timeout_seconds), sample_task_id or "", str(Path(__file__).resolve())],
            timeout=timeout_seconds,
            stdout_only=True,
        )
        observation = json.loads(raw)
        if observation == {"not_ready": True}:
            raise WorkerNotReady("cannot inspect workers: no ping replies")
        states = observation["states"]
        if not isinstance(states, dict) or set(states) != {"reserved", "scheduled", "active", "_workers", "_complete_replies"}:
            raise ValueError("invalid worker states")
        return states, observation["result"]
    except WorkerNotReady:
        raise
    except (SmokeFailure, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise SmokeFailure("cannot inspect worker lifecycle within the observation deadline") from exc


async def _resolve_university_id(
    explicit_university_id: int | None, course_url: str
) -> int:
    if explicit_university_id is not None:
        return explicit_university_id
    course_host = (urlparse(course_url).hostname or "").lower().removeprefix("www.")
    if not course_host:
        raise SmokeFailure("sample course URL has no hostname")
    async with AsyncSessionLocal() as db:
        universities = (await db.execute(select(University))).scalars().all()
    matches = []
    for university in universities:
        hosts = {
            (urlparse(value).hostname or "").lower().removeprefix("www.")
            for value in (university.scrape_url, university.website)
            if value
        }
        if any(
            course_host == host
            or course_host.endswith("." + host)
            or host.endswith("." + course_host)
            for host in hosts
            if host
        ):
            matches.append(university.id)
    if len(matches) != 1:
        raise SmokeFailure(
            f"sample course hostname matched {len(matches)} universities; "
            "pass --university-id explicitly"
        )
    return matches[0]


async def _wait_for_done(
    job_id: str, timeout_seconds: int
) -> tuple[Mapping[str, Any], int]:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    saw_completed = False
    while asyncio.get_running_loop().time() < deadline:
        async with AsyncSessionLocal() as db:
            job = await db.get(ScrapeRuntimeJob, job_id)
            if job is None:
                raise SmokeFailure("smoke job disappeared")
            if job.status not in ACTIVE_STATUSES:
                if job.status != "completed":
                    raise SmokeFailure(
                        f"smoke job ended as {job.status}: "
                        f"{job.error_message or 'no error'}"
                    )
                saw_completed = True
                row = (
                    await db.execute(
                        select(ScrapeRuntimeLog.payload)
                        .where(
                            ScrapeRuntimeLog.runtime_job_id == job_id,
                            ScrapeRuntimeLog.event == "done",
                        )
                        .order_by(ScrapeRuntimeLog.sequence.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if isinstance(row, Mapping):
                    staged_rows = int(
                        (
                            await db.execute(
                                select(func.count())
                                .select_from(ScrapedCourse)
                                .where(ScrapedCourse.scrape_job_id == job_id)
                            )
                        ).scalar_one()
                    )
                    return row, staged_rows
        await asyncio.sleep(2)
    if saw_completed:
        raise SmokeFailure("completed sample has no persisted DONE payload")
    raise SmokeFailure(f"sample did not finish within {timeout_seconds}s")


async def _main(args: argparse.Namespace) -> None:
    started_at = datetime.now(UTC).isoformat()
    recent_limit = getattr(args, "recent_deployment_evidence", None)
    evidence_path = getattr(
        args, "deployment_evidence_path", DEFAULT_DEPLOYMENT_EVIDENCE_PATH
    )
    if recent_limit is not None:
        for record in recent_deployment_timing_evidence(
            evidence_path, limit=recent_limit
        ):
            print(json.dumps(record, separators=(",", ":"), sort_keys=True))
        return
    if args.release_identity_only:
        regression_history_records = getattr(
            args,
            "release_identity_regression_history_records",
            DEFAULT_RELEASE_IDENTITY_REGRESSION_HISTORY_RECORDS,
        )
        recent_evidence = optional_recent_deployment_timing_evidence(
            evidence_path, limit=regression_history_records
        )
        release, match_elapsed_seconds = _verify_release_and_services(
            journal_since=args.journal_since,
            identity_timeout_seconds=args.release_identity_timeout_seconds,
        )
        warn_slow_release_identity_matches(
            match_elapsed_seconds,
            warning_seconds=getattr(
                args,
                "release_identity_warning_seconds",
                DEFAULT_RELEASE_IDENTITY_WARNING_SECONDS,
            ),
            recent_evidence=recent_evidence,
            regression_multiplier=getattr(
                args,
                "release_identity_regression_multiplier",
                DEFAULT_RELEASE_IDENTITY_REGRESSION_MULTIPLIER,
            ),
            regression_min_samples=getattr(
                args,
                "release_identity_regression_min_samples",
                DEFAULT_RELEASE_IDENTITY_REGRESSION_MIN_SAMPLES,
            ),
        )
        persist_deployment_timing_evidence(
            evidence_path,
            release=release,
            api_match_elapsed_seconds=match_elapsed_seconds["uni-api-py"],
            celery_match_elapsed_seconds=match_elapsed_seconds["uni-celery"],
            overlay_audit_evidence=read_overlay_audit_evidence(
                getattr(args, "overlay_audit_evidence_path", None)
            ),
        )
        print(
            "release identity passed: "
            f"release={release} "
            f"uni-api-py_match_elapsed_s={match_elapsed_seconds['uni-api-py']:.3f} "
            f"uni-celery_match_elapsed_s={match_elapsed_seconds['uni-celery']:.3f}"
        )
        return
    validate_database_rehearsal_requirement(
        args.database_rehearsal_proof,
        expected_account_id=args.expected_rehearsal_account_id,
        max_age_hours=args.max_rehearsal_age_hours,
    )
    counts = await _active_counts()
    validate_idle_counts(counts)
    release, _ = _verify_release_and_services()
    _verify_api_and_celery(args.api_health_url)
    worker_timeout = getattr(
        args, "worker_return_timeout_seconds", DEFAULT_WORKER_RETURN_TIMEOUT_SECONDS
    )
    await _wait_for_worker_idle(worker_timeout)
    _verify_ordinary_html(args.course_url)

    # Re-check immediately before the first write to close the long preflight gap.
    validate_idle_counts(await _active_counts())
    await _wait_for_worker_idle(worker_timeout)
    university_id = await _resolve_university_id(args.university_id, args.course_url)
    job_id, task_id = await _create_and_dispatch(university_id, args.course_url)
    payload, staged_rows = await _wait_for_done(job_id, args.timeout_seconds)
    validate_done_payload(payload, staged_rows=staged_rows)
    worker_evidence = await _wait_for_worker_idle(
        worker_timeout, sample_task_id=task_id, sample_job_id=job_id
    )
    final_counts = await _active_counts()
    validate_idle_counts(final_counts)
    try:
        import importlib.util
        receipt_module_path = Path(__file__).with_suffix(".receipt.py")
        if not receipt_module_path.exists():
            receipt_module_path = Path(__file__).with_name("smoke_receipt.py")
        spec = importlib.util.spec_from_file_location("smoke_receipt", receipt_module_path)
        receipt_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(receipt_module)
        receipt = receipt_module.save_receipt(
            Path(getattr(args, "receipt_directory", "/var/lib/university-portal/smoke-receipts")),
            release=release, job_id=job_id, task_id=task_id,
            payload=payload, staged_rows=staged_rows,
            worker_evidence=worker_evidence, counts=final_counts,
            started_at=started_at,
        )
    except Exception as exc:
        raise SmokeFailure(
            f"successful sample receipt could not be retained: job_id={job_id} "
            f"task_id={task_id}; inspect this existing sample, do not rerun it"
        ) from exc
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    print(f"safe restart smoke passed: release={release} job_id={job_id}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--university-id", type=int, default=DEFAULT_UNIVERSITY_ID)
    parser.add_argument("--course-url", default=DEFAULT_COURSE_URL)
    parser.add_argument(
        "--api-health-url", default="http://127.0.0.1:8000/api/health"
    )
    parser.add_argument("--timeout-seconds", type=int, default=300)
    parser.add_argument(
        "--receipt-directory", type=Path,
        default=Path("/var/lib/university-portal/smoke-receipts"),
        help="private directory for atomic successful sample JSON receipts",
    )
    parser.add_argument(
        "--worker-return-timeout-seconds",
        type=float,
        default=DEFAULT_WORKER_RETURN_TIMEOUT_SECONDS,
        help="bounded wait for actual Celery return and inspect-confirmed worker idle",
    )
    parser.add_argument(
        "--release-identity-only",
        action="store_true",
        help="verify exact process and journal release identity, then exit",
    )
    parser.add_argument(
        "--journal-since",
        default="10 minutes ago",
        help="journalctl --since value for release identity evidence",
    )
    parser.add_argument(
        "--release-identity-timeout-seconds",
        type=float,
        default=DEFAULT_RELEASE_IDENTITY_TIMEOUT_SECONDS,
    )
    parser.add_argument(
        "--release-identity-warning-seconds",
        type=float,
        default=DEFAULT_RELEASE_IDENTITY_WARNING_SECONDS,
        help="warn when a service takes longer than this to report its release",
    )
    parser.add_argument(
        "--release-identity-regression-multiplier",
        type=float,
        default=DEFAULT_RELEASE_IDENTITY_REGRESSION_MULTIPLIER,
        help="warn when startup exceeds this multiple of its service median",
    )
    parser.add_argument(
        "--release-identity-regression-min-samples",
        type=int,
        default=DEFAULT_RELEASE_IDENTITY_REGRESSION_MIN_SAMPLES,
        help="successful service timings required before relative warnings",
    )
    parser.add_argument(
        "--release-identity-regression-history-records",
        type=int,
        default=DEFAULT_RELEASE_IDENTITY_REGRESSION_HISTORY_RECORDS,
        help="newest successful deployments used for each service baseline",
    )
    parser.add_argument(
        "--deployment-evidence-path",
        type=Path,
        default=DEFAULT_DEPLOYMENT_EVIDENCE_PATH,
        help="append-only sanitized successful activation history",
    )
    parser.add_argument(
        "--overlay-audit-evidence-path",
        type=Path,
        help="sanitized post-checkout overlay audit handoff",
    )
    parser.add_argument(
        "--recent-deployment-evidence",
        type=int,
        metavar="COUNT",
        help="print the newest successful activation records and exit",
    )
    parser.add_argument(
        "--database-rehearsal-proof",
        type=Path,
        default=Path(
            os.environ.get(
                "DATABASE_REFRESH_REHEARSAL_PROOF",
                str(DEFAULT_REHEARSAL_PROOF),
            )
        ),
    )
    parser.add_argument(
        "--expected-rehearsal-account-id",
        default=os.environ.get("DATABASE_REFRESH_REHEARSAL_ACCOUNT_ID"),
    )
    parser.add_argument(
        "--max-rehearsal-age-hours",
        type=int,
        default=int(os.environ.get("DATABASE_REFRESH_REHEARSAL_MAX_AGE_HOURS", "24")),
    )
    args = parser.parse_args()
    try:
        asyncio.run(_main_with_cleanup(args))
    except (SmokeFailure, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"safe restart smoke aborted: {exc}", file=sys.stderr)
        return 1
    return 0


async def _main_with_cleanup(args: argparse.Namespace) -> None:
    try:
        await _main(args)
    finally:
        # Close this process's loop-owned connections before asyncio.run exits.
        await asyncio.wait_for(engine.dispose(), timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())