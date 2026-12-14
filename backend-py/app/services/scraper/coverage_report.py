"""Per-university structured scrape coverage reporting.

Runs at the end of every scrape run (orchestrator.py) and on demand from
the Scrape Assistant so staff immediately see:
  found / eligible / pending (with %) / held / excluded + grouped hold reasons.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ScrapedCourse
from app.services.scraper.application_policy import assess

_ACTIVE_REVIEW_STATUSES = (
    "pending",
    "review",
    "review_ready",
    "needs_confirmation",
    "held",
    "excluded",
)
_ALL_REPORT_STATUSES = _ACTIVE_REVIEW_STATUSES + ("approved", "published", "rejected")
_PENDING_STATUSES = {"pending", "review", "review_ready"}
_HELD_STATUSES = {"needs_confirmation", "held"}
_LIVE_STATUSES = {"approved", "published"}


def _row_identity_key(row: ScrapedCourse) -> tuple[str, str]:
    url_key = (
        getattr(row, "canonical_course_url", None)
        or getattr(row, "course_website", None)
        or getattr(row, "course_name", None)
        or str(getattr(row, "id", ""))
    ).strip().lower().rstrip("/")
    loc_key = (getattr(row, "course_location", None) or "").strip().lower()
    return (url_key, loc_key)


async def build_university_coverage_report(
    db: AsyncSession,
    university_id: int,
    *,
    scrape_job_id: str | None = None,
    top_reasons_limit: int = 10,
) -> dict[str, Any]:
    """Compute live coverage counts, new/updated/unchanged-live breakdown, and
    grouped hold reasons for one university."""
    rows = (await db.execute(
        select(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.status.in_(_ALL_REPORT_STATUSES),
        ).order_by(ScrapedCourse.id)
    )).scalars().all()

    pending = 0
    held = 0
    excluded = 0
    new_count = 0
    updated_count = 0
    superseded_count = 0
    active_keys: set[tuple[str, str]] = set()
    active_course_ids: set[int] = set()
    live_rows: list[ScrapedCourse] = []
    hold_reasons: Counter[str] = Counter()

    for row in rows:
        st = row.status
        if st in _PENDING_STATUSES:
            pending += 1
            active_keys.add(_row_identity_key(row))
            if getattr(row, "course_id", None) is not None:
                updated_count += 1
                active_course_ids.add(int(row.course_id))
            else:
                new_count += 1
        elif st in _HELD_STATUSES:
            held += 1
            active_keys.add(_row_identity_key(row))
            if getattr(row, "course_id", None) is not None:
                updated_count += 1
                active_course_ids.add(int(row.course_id))
            else:
                new_count += 1
            dec = assess(row)
            codes = dec.get("reason_codes") or []
            if not codes:
                em = row.extraction_method if isinstance(row.extraction_method, dict) else {}
                ae = em.get("application_eligibility") or em.get("application_verification") or {}
                codes = ae.get("reason_codes") if isinstance(ae, dict) else None
            for code in (codes or ["unverified"]):
                hold_reasons[str(code)] += 1
        elif st == "excluded":
            excluded += 1
            active_keys.add(_row_identity_key(row))
        elif st in _LIVE_STATUSES:
            live_rows.append(row)
        elif st == "rejected" and scrape_job_id and getattr(row, "scrape_job_id", None) == scrape_job_id:
            if getattr(row, "rejection_reason", None) == "superseded_by_newer_run":
                superseded_count += 1

    # Count distinct live (approved/published) courses that have no active review row
    # pending/held/excluded in this university's queue.
    unchanged_live_keys: set[tuple[str, str]] = set()
    for row in live_rows:
        cid = getattr(row, "course_id", None)
        if cid is not None and int(cid) in active_course_ids:
            continue
        rkey = _row_identity_key(row)
        if rkey in active_keys:
            continue
        unchanged_live_keys.add(rkey)
    unchanged_already_live = len(unchanged_live_keys)

    eligible = pending + held
    found = eligible + excluded
    pending_pct = round((pending / eligible) * 100.0, 1) if eligible else 0.0
    return {
        "university_id": university_id,
        "found": found,
        "eligible": eligible,
        "pending": pending,
        "held": held,
        "excluded": excluded,
        "new": new_count,
        "updated": updated_count,
        "unchanged_already_live": unchanged_already_live,
        "superseded": superseded_count,
        "pending_pct": pending_pct,
        "meets_90_pct_target": eligible > 0 and pending_pct >= 90.0,
        "hold_reasons": dict(hold_reasons.most_common(top_reasons_limit)),
    }


def format_coverage_line(report: dict[str, Any]) -> str:
    """Format a compact one-line summary for scrape logs and assistant replies."""
    top = report.get("hold_reasons") or {}
    top_str = ", ".join(f"{k}:{v}" for k, v in list(top.items())[:5])
    base = (
        f"Coverage: found={report.get('found', 0)} | eligible={report.get('eligible', 0)} | "
        f"pending={report.get('pending', 0)} ({report.get('pending_pct', 0.0)}%) | "
        f"held={report.get('held', 0)} | excluded={report.get('excluded', 0)} | "
        f"new={report.get('new', 0)} updated={report.get('updated', 0)} "
        f"unchanged_live={report.get('unchanged_already_live', 0)}"
    )
    if report.get("superseded"):
        base += f" superseded={report['superseded']}"
    return f"{base} | top_hold={top_str}" if top_str else base
