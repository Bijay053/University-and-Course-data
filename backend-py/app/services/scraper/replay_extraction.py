"""Replay extraction: re-run extractors from saved S3 snapshots.

Flow:
  1. Load all page_snapshots for a given scrape_job_id from the DB.
  2. For each snapshot, download the HTML/JSON from S3.
  3. Re-run extraction with the cached content (no live fetch, no Gemini).
  4. Compare with the ORIGINAL extraction stored in snapshot.original_extraction
     (NOT scraped_courses — that may have been updated since the run).
  5. Return a diff report; only update scraped_courses if commit=True.

Supported snapshot types
------------------------
  html   — re-run extract_course() with the saved HTML
  repair — same as html
  json   — deserialise the JSON payload; re-apply post-processing guards
           (used for API providers: SearchStax, Funnelback, Algolia, etc.)

Why diff against original_extraction (not scraped_courses)?
-----------------------------------------------------------
  Diffing against scraped_courses shows "what changed vs current DB state",
  which conflates extractor improvements with manual edits and approved data.
  Diffing against original_extraction isolates purely the extractor delta:
    V1 HTML → original_extraction  (what the old code produced)
    V1 HTML → new_extraction       (what the new code produces from same HTML)
  This lets you quantify an extractor change cleanly.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.page_snapshot import PageSnapshot
from app.models.course import Course
from app.models.scrape_runtime import ScrapeRuntimeJob
from app.models.scraped_course import (
    REVIEW_URL_IDENTITY_CONSTRAINT,
    ScrapedCourse,
    integrity_constraint_name,
)
from app.services.snapshot_store import download_snapshot
from app.services.scraper.url_identity import canonical_course_url_key
from app.services.scraper.approval_guidance import redact_approval_diagnostics

log = logging.getLogger(__name__)

_RESTORE_EXCLUDED_FIELDS = {
    "id", "scrape_job_id", "university_id", "course_id", "status",
    "reviewed_at", "created_at", "last_qualification_approval",
}
_RESTORABLE_FIELDS = {
    column.key for column in ScrapedCourse.__table__.columns
} - _RESTORE_EXCLUDED_FIELDS


def review_restore_lock_scope(university_id: int) -> str:
    """Shared transaction-lock identity for restore and publish operations."""
    return f"restore-review:{university_id}"

# Fields compared in the diff
_DIFF_FIELDS = [
    "course_name",
    "degree_level",
    "international_fee",
    "study_mode",
    "course_location",
    "duration",
    "intake_months",
    "ielts_overall",
    "ielts_reading",
    "ielts_writing",
    "ielts_speaking",
    "ielts_listening",
    "pte_overall",
    "academic_level",
    "academic_score",
    "other_requirement",
    "description",
    "category",
    "cricos_code",
]


def _diff_course(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Return a diff dict of fields that changed between old and new."""
    changes: dict[str, Any] = {}
    for field in _DIFF_FIELDS:
        ov = old.get(field)
        nv = new.get(field)
        ov_s = str(ov).strip() if ov is not None else ""
        nv_s = str(nv).strip() if nv is not None else ""
        if ov_s != nv_s:
            changes[field] = {"old": ov, "new": nv}
    return changes


async def continuation_review_scope(
    db: AsyncSession,
    job_id: str,
    *,
    max_depth: int = 20,
) -> tuple[list[str], int | None, set[int], bool]:
    """Return review rows plus whether every job performed full discovery."""
    job = await db.get(ScrapeRuntimeJob, job_id)
    if job is None:
        return [], None, set(), False
    university_id = job.university_id
    chain = [job_id]
    seen = {job_id}
    resume_course_ids: set[int] = set()
    full_catalogue_scope = True
    def collect_scope_metadata(candidate: ScrapeRuntimeJob) -> None:
        nonlocal full_catalogue_scope
        payload = getattr(candidate, "request_payload", None) or {}
        from app.services.scraper.review_policy import isolated_review
        if isolated_review(payload):
            full_catalogue_scope = False
        raw_resume_ids = payload.get("resumeCourseIds")
        if isinstance(raw_resume_ids, list):
            resume_course_ids.update(
                raw_id for raw_id in raw_resume_ids[:5000]
                if isinstance(raw_id, int)
                and not isinstance(raw_id, bool)
                and raw_id > 0
            )
        targeted_values = (
            payload.get("courseUrls"),
            payload.get("course_urls"),
            payload.get("repair_targets"),
            payload.get("repairTargets"),
            payload.get("resumeCourseIds"),
        )
        if (
            getattr(candidate, "job_type", None)
            not in {"single", "bulk", "full", "scrape", "university_full"}
            or any(bool(value) for value in targeted_values)
        ):
            full_catalogue_scope = False

    current = job
    for _ in range(max_depth):
        payload = current.request_payload or {}
        collect_scope_metadata(current)
        parent_id = payload.get("retrySourceJobId")
        if not isinstance(parent_id, str):
            break
        parent_id = parent_id.strip()
        if not parent_id or parent_id in seen:
            break
        parent = await db.get(ScrapeRuntimeJob, parent_id)
        if parent is None or parent.university_id != university_id:
            break
        chain.append(parent_id)
        seen.add(parent_id)
        current = parent

    # Review pages commonly remain linked to the original full scrape even
    # after one or more targeted continuations replace its unresolved rows.
    # Walking only toward parents makes those recovered rows disappear from
    # the original review page. Starting at the root reached above, include all
    # same-university descendants in the explicit retrySourceJobId graph.
    try:
        if not isinstance(db, AsyncSession):
            raise TypeError("session double does not support descendant enumeration")
        candidates = (
            await db.execute(
                select(ScrapeRuntimeJob).where(
                    ScrapeRuntimeJob.university_id == university_id
                )
            )
        ).scalars().all()
    except (AssertionError, AttributeError, TypeError):
        # Lightweight unit-test/session doubles may implement only the exact
        # row query used by their caller. Ancestor behavior remains available
        # when they cannot enumerate same-university runtime jobs.
        candidates = []
    children_by_parent: dict[str, list[ScrapeRuntimeJob]] = {}
    for candidate in candidates:
        payload = getattr(candidate, "request_payload", None) or {}
        parent_id = payload.get("retrySourceJobId")
        if isinstance(parent_id, str) and parent_id.strip():
            children_by_parent.setdefault(parent_id.strip(), []).append(candidate)

    frontier = [getattr(current, "runtime_job_id", chain[-1])]
    for _ in range(max_depth):
        next_frontier: list[str] = []
        for parent_id in frontier:
            for child in children_by_parent.get(parent_id, []):
                child_id = child.runtime_job_id
                if child_id in seen:
                    continue
                seen.add(child_id)
                chain.append(child_id)
                collect_scope_metadata(child)
                next_frontier.append(child_id)
        if not next_frontier:
            break
        frontier = next_frontier
    from app.services.scraper.pending_imports import linked_course_ids
    if isinstance(db, AsyncSession):
        resume_course_ids.update(await linked_course_ids(db, chain, university_id))
    return chain, university_id, resume_course_ids, full_catalogue_scope


async def continuation_review_chain(
    db: AsyncSession,
    job_id: str,
    *,
    max_depth: int = 20,
) -> tuple[list[str], int | None]:
    """Return current→ancestor job IDs from explicit retrySourceJobId links."""
    chain, university_id, _, _ = await continuation_review_scope(
        db, job_id, max_depth=max_depth
    )
    return chain, university_id


async def restore_review_rows(
    job_id: str,
    *,
    commit: bool = False,
    db: AsyncSession | None = None,
) -> dict[str, Any]:
    """Restore missing pending review rows from stored original extractions.

    This deliberately does not download or re-extract page content.  The
    snapshot's ``original_extraction`` is the historical value set and its
    ``scrape_job_id`` remains the restored row's source linkage.
    """
    own_db = db is None
    if own_db:
        db = AsyncSessionLocal()
    try:
        chain, university_id = await continuation_review_chain(db, job_id)
        if not chain:
            return {
                "job_id": job_id, "chain_job_ids": [], "candidates": 0,
                "restored": 0, "skipped_existing": 0, "skipped_unusable": 0,
                "commit": commit, "message": f"Scrape job not found: {job_id}",
            }

        if commit:
            # Serialize restores for the same university.  This closes the
            # read-then-insert race between two operator requests without
            # requiring a broad uniqueness constraint on historic staged data.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:scope))"),
                {"scope": review_restore_lock_scope(university_id)},
            )

        snapshots = list((await db.execute(
            select(PageSnapshot)
            .where(PageSnapshot.scrape_job_id.in_(chain))
            .order_by(PageSnapshot.fetched_at.desc(), PageSnapshot.id.desc())
        )).scalars().all())
        snapshots.sort(
            key=lambda snap: (
                snap.snapshot_type == "staged_row",
                snap.fetched_at or datetime.min.replace(tzinfo=timezone.utc),
                snap.id,
            ),
            reverse=True,
        )

        # Newest snapshot per source-job/URL wins, while ancestry order remains
        # meaningful for provenance.
        unique: dict[tuple[str, str, str], PageSnapshot] = {}
        for snap in snapshots:
            extraction = snap.original_extraction
            if not isinstance(extraction, dict) or not extraction.get("course_name"):
                continue
            unique.setdefault((
                snap.scrape_job_id, snap.course_url,
                str(extraction.get("fee_scope_key") or ""),
            ), snap)

        staged_rows = list((await db.execute(
            select(ScrapedCourse).where(ScrapedCourse.university_id == university_id)
        )).scalars().all())
        occupied_urls = {
            canonical_course_url_key(row.course_website)
            for row in staged_rows if row.course_website
        }
        occupied_scopes = {
            (canonical_course_url_key(row.course_website), getattr(row, "fee_scope_key", "") or "")
            for row in staged_rows if row.course_website
        }
        occupied_names = {
            (row.course_name or "").strip().casefold()
            for row in staged_rows
            if row.course_name
        }

        published_rows = list((await db.execute(
            select(Course).where(Course.university_id == university_id)
        )).scalars().all())
        published_identities = {
            (canonical_course_url_key(row.course_website), (row.name or "").strip().casefold())
            for row in published_rows if row.course_website
        }
        occupied_urls.update(
            canonical_course_url_key(row.course_website)
            for row in published_rows if row.course_website
        )
        occupied_names.update(
            (row.name or "").strip().casefold()
            for row in published_rows if row.name
        )

        restored = skipped_existing = skipped_unusable = 0
        legacy_candidates = 0
        restored_rows: list[dict[str, Any]] = []
        # Ancestors first makes the original source win if two chain jobs
        # snapshotted the same URL but no staged row currently survives. Within
        # one source job, exact post-stage backups must beat legacy extractor
        # payloads even when the legacy URL happens to sort first.
        rank = {source_id: index for index, source_id in enumerate(reversed(chain))}
        def _restore_order(snap: PageSnapshot) -> tuple[int, int, str]:
            extraction = snap.original_extraction or {}
            exact = (
                snap.snapshot_type == "staged_row"
                and extraction.get("_snapshot_schema") == "staged_row_v1"
            )
            return (rank[snap.scrape_job_id], 0 if exact else 1, snap.course_url)

        for snap in sorted(unique.values(), key=_restore_order):
            data = redact_approval_diagnostics(dict(snap.original_extraction or {}))
            is_exact_backup = (
                snap.snapshot_type == "staged_row"
                and data.get("_snapshot_schema") == "staged_row_v1"
            )
            if not is_exact_backup:
                legacy_candidates += 1
            name = str(data.get("course_name") or "").strip()
            restored_url = str(data.get("course_website") or snap.course_url or "").strip()
            normalized_url = canonical_course_url_key(restored_url)
            fee_scope_key = str(data.get("fee_scope_key") or "")
            if not name:
                skipped_unusable += 1
                continue
            # Final staged-row backups carry the canonical review URL and can
            # therefore use the same URL identity as the database constraint.
            # A name match alone is not identity: separate courses can share a
            # title, and stale rows left by an interrupted run must not suppress
            # restoration of a different URL. Legacy extractor snapshots still
            # need the broader name fallback because their fetched URL may not
            # be the final canonical course URL.
            if (
                (
                    (
                        (normalized_url, fee_scope_key) in occupied_scopes
                        or (normalized_url, name.casefold()) in published_identities
                    )
                    if is_exact_backup and fee_scope_key
                    else normalized_url in occupied_urls
                )
                or (not is_exact_backup and name.casefold() in occupied_names)
            ):
                skipped_existing += 1
                continue

            values = {
                key: value for key, value in data.items()
                if key in _RESTORABLE_FIELDS
            }
            values["course_website"] = restored_url
            values["canonical_course_url"] = normalized_url or None
            values["status"] = "pending"
            values["reviewed_at"] = None
            row = ScrapedCourse(
                scrape_job_id=snap.scrape_job_id,
                university_id=university_id,
                course_name=name,
                **{key: value for key, value in values.items() if key != "course_name"},
            )
            if commit:
                try:
                    async with db.begin_nested():
                        db.add(row)
                        await db.flush()
                except IntegrityError as exc:
                    if integrity_constraint_name(exc) != REVIEW_URL_IDENTITY_CONSTRAINT:
                        raise
                    skipped_existing += 1
                    continue
            occupied_urls.add(normalized_url)
            occupied_scopes.add((normalized_url, fee_scope_key))
            occupied_names.add(name.casefold())
            restored += 1
            restored_rows.append({
                "source_job_id": snap.scrape_job_id,
                "course_url": restored_url,
                "snapshot_url": snap.course_url,
                "course_name": name,
            })

        if commit:
            await db.commit()

        return {
            "job_id": job_id,
            "chain_job_ids": chain,
            "candidates": len(unique),
            "restored": restored,
            "skipped_existing": skipped_existing,
            "skipped_unusable": skipped_unusable,
            "legacy_candidates": legacy_candidates,
            "full_fidelity": legacy_candidates == 0,
            "commit": commit,
            "rows": restored_rows,
            "message": (
                f"{'Restored' if commit else 'Can restore'} {restored} pending review "
                f"row(s) from stored extraction snapshots."
                + (
                    f" {legacy_candidates} row(s) use legacy snapshots that contain "
                    "only the extraction fields captured at the time."
                    if legacy_candidates else ""
                )
            ),
        }
    except Exception:
        if commit:
            await db.rollback()
        raise
    finally:
        if own_db:
            await db.close()


async def replay_job(
    scrape_job_id: str,
    *,
    commit: bool = False,
    max_courses: int = 500,
    course_url: str | None = None,
    db: AsyncSession | None = None,
    emit: Callable[..., Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Re-extract all snapshots for a job and return a diff report.

    Parameters
    ----------
    scrape_job_id:
        The job whose snapshots to replay.
    commit:
        If True, update scraped_courses with the new extraction results.
        If False (default), only return the diff without touching the DB.
    max_courses:
        Maximum number of snapshots to replay (safety cap).
    db:
        Optional AsyncSession — a new one is created if not supplied.

    Returns
    -------
    dict with keys:
        job_id, replayed, changed, unchanged, errors, commit, diffs
    """
    own_db = db is None
    if own_db:
        db = AsyncSessionLocal()
    try:
        return await _replay_job_inner(
            scrape_job_id,
            commit=commit,
            max_courses=max_courses,
            course_url=course_url,
            db=db,
            emit=emit,
        )
    finally:
        if own_db:
            await db.close()


def _audience_review(old_data: dict[str, Any], new_data: dict[str, Any]) -> dict[str, Any] | None:
    """Return backend-owned audience evidence and its existing recipe verdict."""
    audience_evidence = (
        new_data.get("audience_evidence")
        or old_data.get("audience_evidence")
    )
    if not isinstance(audience_evidence, dict):
        return None
    from app.services.scraper.recipe_rules import build_audience_scoped_recipe_proposal

    return {
        "evidence": audience_evidence,
        "proposal": build_audience_scoped_recipe_proposal(audience_evidence),
    }


def _audience_review_from_html(
    html: str,
    *,
    page_url: str,
    seed_url: str,
) -> dict[str, Any] | None:
    """Rebuild typed selector evidence from the exact stored replay HTML."""
    from app.services.scraper.ai_repair_live import extract_audience_option_evidence
    from app.services.scraper.recipe_rules import build_audience_scoped_recipe_proposal

    evidence = extract_audience_option_evidence(html, page_url, seed_url)
    if not evidence.get("evidence") and not evidence.get("issues"):
        return None
    return {
        "evidence": evidence,
        "proposal": build_audience_scoped_recipe_proposal(evidence),
    }


def _scoped_replay_values(row: ScrapedCourse, payload: dict[str, Any]) -> dict[str, Any]:
    """Keep page evidence shared, but preserve every staged child's identity."""
    from app.services.scraper.campus_fee_split import scope_refresh_payload

    scoped = scope_refresh_payload(row, payload)
    allowed = set(_DIFF_FIELDS)
    if getattr(row, "fee_scope_key", "") or (row.extraction_method or {}).get("campus_fee_scope"):
        allowed.difference_update({"course_name", "course_location"})
        allowed.update({
            "extraction_method", "scrape_warnings", "fee_year", "fee_term", "currency",
        })
        if not (row.extraction_method or {}).get("campus_fee_scope"):
            raise ValueError(f"Campus scope metadata missing for staged row {row.id}; replay not applied.")
    values = {key: value for key, value in scoped.items() if key in allowed}
    if "campus_fee_scope_requires_review" in (values.get("scrape_warnings") or []):
        values["auto_publish_status"] = "review"
    return values


async def _replay_job_inner(
    scrape_job_id: str,
    *,
    commit: bool,
    max_courses: int,
    course_url: str | None = None,
    db: AsyncSession,
    emit: Callable[..., Awaitable[None]] | None = None,
) -> dict[str, Any]:
    # ── 1. Load snapshots for this job ──────────────────────────────────────
    q = (
        select(PageSnapshot)
        .where(PageSnapshot.scrape_job_id == scrape_job_id)
        .where(PageSnapshot.snapshot_type.in_(["html", "repair", "json"]))
        .where(PageSnapshot.storage_path.isnot(None))
    )
    if course_url:
        q = q.where(PageSnapshot.course_url == course_url)
    result = await db.execute(q.limit(max_courses))
    snapshots: list[PageSnapshot] = list(result.scalars().all())

    if not snapshots:
        if emit:
            await emit("status", "No HTML/JSON snapshots found for this job.")
        return {
            "job_id": scrape_job_id,
            "replayed": 0,
            "changed": 0,
            "unchanged": 0,
            "errors": 0,
            "commit": commit,
            "diffs": [],
            "audience_reviews": [],
            "message": "No HTML/JSON snapshots found for this job.",
        }

    log.info(
        "[REPLAY] job=%s found=%d snapshots (html=%d json=%d) commit=%s",
        scrape_job_id,
        len(snapshots),
        sum(1 for s in snapshots if s.snapshot_type != "json"),
        sum(1 for s in snapshots if s.snapshot_type == "json"),
        commit,
    )
    if emit:
        await emit(
            "status",
            f"Found {len(snapshots)} snapshot(s) — re-extracting (no live fetch, no AI)…",
        )

    # ── 2. Load the uni config so extractors have context ───────────────────
    uni_id_result = await db.execute(
        text(
            "SELECT j.university_id, u.scrape_url, u.name, u.scrape_config "
            "FROM scrape_runtime_jobs j "
            "JOIN universities u ON u.id = j.university_id "
            "WHERE j.runtime_job_id = :jid"
        ),
        {"jid": scrape_job_id},
    )
    job_row = uni_id_result.fetchone()
    if not job_row:
        return {
            "job_id": scrape_job_id,
            "replayed": 0,
            "changed": 0,
            "unchanged": 0,
            "errors": 1,
            "commit": commit,
            "diffs": [],
            "audience_reviews": [],
            "message": f"scrape_runtime_jobs row not found for {scrape_job_id}",
        }

    university_id: int = job_row[0]
    scrape_url: str = job_row[1] or ""
    uni_name: str = job_row[2] or ""
    db_scrape_config: dict | None = job_row[3]

    try:
        from urllib.parse import urlparse as _urlparse
        from app.services.scraper.config import get_config_for_host, set_uni_config
        _cfg_host = (_urlparse(scrape_url).netloc or "").lower()
        _uni_cfg = get_config_for_host(
            hostname=_cfg_host,
            name=uni_name,
            scrape_url=scrape_url,
            university_id=university_id,
            db_scrape_config=db_scrape_config,
        )
        set_uni_config(_uni_cfg)
    except Exception as exc:
        log.warning("[REPLAY] could not set UniConfig: %s", exc)

    # ── 3. Load existing staged courses for commit path only ─────────────────
    # We only need scraped_courses when commit=True (to apply new values).
    staged: dict[str, list[ScrapedCourse]] = {}
    if commit:
        sc_result = await db.execute(
            select(ScrapedCourse).where(
                ScrapedCourse.scrape_job_id == scrape_job_id,
                ScrapedCourse.university_id == university_id,
            ).order_by(ScrapedCourse.id).with_for_update()
            .execution_options(populate_existing=True)
        )
        for sc in sc_result.scalars().all():
            staged.setdefault(canonical_course_url_key(sc.course_website), []).append(sc)

    # ── 4. Replay extraction ─────────────────────────────────────────────────
    from app.services.scraper.pipelines.single_course import extract_course
    from app.services.scraper.snapshot_context import replay_mode_scope

    diffs: list[dict] = []
    audience_reviews: list[dict] = []
    replayed = changed = unchanged = errors = 0
    applied_rows: set[int] = set()

    # Concurrency cap: S3 download + extraction share one semaphore.
    # IMPORTANT: keep the download *inside* the semaphore.  If downloads run
    # outside, asyncio.gather launches all N tasks simultaneously and every
    # task opens a fresh aioboto3 HTTP session before the semaphore gate —
    # producing N (potentially 500+) concurrent S3 connections which floods
    # the asyncio event loop and freezes the server.
    sem = asyncio.Semaphore(6)  # 6 concurrent download+extract slots

    async def _replay_one(snap: PageSnapshot, snap_idx: int) -> None:
        nonlocal replayed, changed, unchanged, errors
        try:
            async with sem:
                # Emit early inside the semaphore so the user sees which
                # courses are actively being processed.
                if emit:
                    await emit(
                        "status",
                        f"↪ [{snap_idx}/{len(snapshots)}] {snap.course_url[:85]}",
                    )
                raw_bytes = await download_snapshot(snap.storage_path)
                if not raw_bytes:
                    log.warning("[REPLAY] S3 download failed for %s", snap.storage_path)
                    errors += 1
                    if emit:
                        await emit("warn", f"S3 download failed: {snap.course_url[:80]}")
                    return

                with replay_mode_scope():
                    html = ""
                    if snap.snapshot_type == "json":
                        # API JSON snapshot — deserialise and re-apply guards
                        new_raw = _replay_from_json(raw_bytes, snap.course_url)
                    else:
                        # HTML snapshot — re-run full extractor (no Gemini)
                        html = raw_bytes.decode("utf-8", errors="replace")
                        new_raw = await extract_course(
                            snap.course_url,
                            html=html,
                            use_ai_fallback=False,
                        )
                        replay_audience_review = _audience_review_from_html(
                            html,
                            page_url=snap.course_url,
                            seed_url=scrape_url or snap.course_url,
                        )

            new_evidence = list(new_raw.get("evidence") or []) if isinstance(new_raw, dict) and isinstance(new_raw.get("evidence"), list) else []
            new_data = new_raw.get("payload") if isinstance(new_raw, dict) and isinstance(new_raw.get("payload"), dict) else new_raw
            new_data = redact_approval_diagnostics(new_data)
            replayed += 1
            if emit:
                await emit(
                    "progress",
                    f"[{replayed}/{len(snapshots)}] ✓ {snap.course_url[:85]}",
                    current=replayed,
                    total=len(snapshots),
                )

            # ── Diff against original_extraction, NOT scraped_courses ────────
            # This compares V1 extractor output vs V2 extractor output on the
            # same HTML — isolating the extractor delta cleanly.
            old_data: dict[str, Any] = redact_approval_diagnostics(snap.original_extraction or {})
            # Fallback: if snapshot predates original_extraction column,
            # fall back to scraped_courses (graceful degradation).
            if not old_data:
                old_rows = staged.get(canonical_course_url_key(snap.course_url), [])
                # A scoped child is not a baseline for the broad page.
                if len(old_rows) == 1 and not getattr(old_rows[0], "fee_scope_key", ""):
                    old_data = {f: getattr(old_rows[0], f, None) for f in _DIFF_FIELDS}

            diff = _diff_course(old_data, new_data)
            audience_review = (
                replay_audience_review
                if snap.snapshot_type != "json"
                else _audience_review(old_data, new_data)
            )
            if audience_review:
                audience_reviews.append({
                    "url": snap.course_url,
                    "new_name": new_data.get("course_name", ""),
                    **audience_review,
                })
            if diff:
                changed += 1
                diffs.append({
                    "url": snap.course_url,
                    "snapshot_key": snap.storage_path,
                    "snapshot_type": snap.snapshot_type,
                    "fetch_method": snap.fetch_method,
                    "fetched_at": snap.fetched_at.isoformat() if snap.fetched_at else None,
                    "scraper_commit": snap.scraper_commit,
                    "yaml_version": snap.yaml_version,
                    "changes": diff,
                    "new_name": new_data.get("course_name", ""),
                })
            else:
                unchanged += 1
            if commit:
                # Prepare the entire fanout before writing. Row locks above
                # fence source edits and concurrent splitting until commit.
                updates = []
                for row in staged.get(canonical_course_url_key(snap.course_url), []):
                    scoped_child = bool(getattr(row, "fee_scope_key", "") or
                                        (row.extraction_method or {}).get("campus_fee_scope"))
                    payload = new_data if scoped_child else {
                        field: change["new"] for field, change in diff.items()
                    }
                    updates.append((row, _scoped_replay_values(row, payload)))
                for row, values in updates:
                    if not values:
                        continue
                    # Offline replay cannot replace a staged intake with the
                    # default term's starts to make a cheaper fee appear valid.
                    if html and scrape_url:
                        from app.services.scraper.application_terms import (
                            TermConflict, academic_term, term_context, validate_term,
                        )
                        from app.services.scraper.application_policy import (
                            VERSION, apply_policy, offering_metadata, sign_proof, values_of,
                        )
                        try:
                            context = term_context(html, snap.course_url)
                            if context["has_terms"]:
                                year = academic_term(values.get("fee_year"))
                                if year:
                                    values["fee_year"] = int(year[:4])
                                elif (context["selected"] and "international_fee" in values
                                      and any(e.get("field_key") == "international_fee" for e in new_evidence)):
                                    values["fee_year"] = int(context["selected"][:4])
                                validate_term(
                                    html, snap.course_url,
                                    {**values_of(row), **values, "intake_months": row.intake_months},
                                    (row.extraction_method or {}).get("application_candidate_evidence") or [],
                                )
                        except TermConflict as exc:
                            proof = sign_proof({
                                "version": VERSION, "university_id": university_id,
                                "source_url": row.course_website,
                                "checked_at": datetime.now(timezone.utc).isoformat(),
                                "values": values_of(row), "offering_metadata": offering_metadata(row),
                                "bucket": "held", "reason_codes": [str(exc)], "evidence": {},
                            })
                            row.extraction_method = {**(row.extraction_method or {}),
                                                     "application_verification": proof}
                            apply_policy(row)
                            applied_rows.add(row.id)
                            continue
                    for field, value in values.items():
                        setattr(row, field, value)
                    row.updated_at = datetime.now(timezone.utc)
                    # Re-verify held rows against the replayed HTML + declarative evidence
                    # so eligible courses transition out of hold without weakening application_policy.
                    if row.status == "needs_confirmation" and html and scrape_url:
                        try:
                            from app.services.scraper.application_policy import apply_policy, values_of
                            from app.services.scraper.application_source import verify_html
                            proof = verify_html(
                                html,
                                snap.course_url,
                                scrape_url,
                                {**values_of(row), "extraction_method": row.extraction_method},
                                university_id=university_id,
                                candidate_evidence=new_evidence,
                            )
                            row.extraction_method = {
                                **(row.extraction_method or {}),
                                "application_verification": proof,
                                "application_candidate_evidence": new_evidence,
                            }
                            apply_policy(row)
                        except Exception as _vexc:
                            log.warning("[REPLAY] application verify skipped for row %s: %s", row.id, _vexc)
                    applied_rows.add(row.id)

        except Exception as exc:
            log.warning("[REPLAY] error replaying %s: %s", snap.course_url, exc)
            errors += 1
            if emit:
                await emit("warn", f"Error on {snap.course_url[:60]}: {exc}")

    await asyncio.gather(*[_replay_one(s, i + 1) for i, s in enumerate(snapshots)])
    if emit:
        await emit(
            "status",
            f"Done: {changed} changed, {unchanged} unchanged, {errors} error(s).",
        )

    if commit and applied_rows:
        try:
            await db.commit()
            log.info("[REPLAY] committed %d updated rows", changed)
        except Exception as exc:
            log.warning("[REPLAY] commit failed: %s", exc)
            await db.rollback()
            raise

    return {
        "job_id": scrape_job_id,
        "replayed": replayed,
        "changed": changed,
        "unchanged": unchanged,
        "errors": errors,
        "commit": commit,
        "diffs": diffs,
        "audience_reviews": audience_reviews,
        "message": (
            f"Replay complete: {changed} changed, {unchanged} unchanged, {errors} errors."
            + (" Changes committed." if commit and applied_rows else "")
        ),
    }


def _replay_from_json(raw_bytes: bytes, url: str) -> dict[str, Any]:
    """Re-apply guards/post-processing to a stored API JSON payload.

    For API providers (SearchStax, Funnelback, Algolia, Solr, Elastic) the
    JSON IS the extraction result — no HTML parsing needed.  Replay just
    re-deserialises the stored payload and returns the diffable fields.
    """
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        # Payload is already in extracted-field format from the provider
        return {
            **{f: payload.get(f) for f in _DIFF_FIELDS},
            **{f: payload[f] for f in (
                "extraction_method", "scrape_warnings", "fee_year", "fee_term", "currency",
            ) if f in payload},
        }
    except Exception as exc:
        log.warning("[REPLAY] json decode failed for %s: %s", url, exc)
        raise ValueError(f"Invalid replay JSON for {url}") from exc
