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
_PENDING_STATUSES = {"pending", "review", "review_ready"}
_HELD_STATUSES = {"needs_confirmation", "held"}


async def build_university_coverage_report(
    db: AsyncSession,
    university_id: int,
    *,
    top_reasons_limit: int = 10,
) -> dict[str, Any]:
    """Compute live coverage counts and grouped hold reasons for one university."""
    rows = (await db.execute(
        select(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.status.in_(_ACTIVE_REVIEW_STATUSES),
        ).order_by(ScrapedCourse.id)
    )).scalars().all()

    pending = 0
    held = 0
    excluded = 0
    tbc_courses = 0
    tbc_by_field: Counter[str] = Counter()
    hold_reasons: Counter[str] = Counter()

    for row in rows:
        st = row.status
        if st in _PENDING_STATUSES:
            pending += 1
            em = row.extraction_method if isinstance(row.extraction_method, dict) else {}
            av = em.get("application_verification") or em.get("application_eligibility") or {}
            row_tbc = list(av.get("tbc_fields") or []) if isinstance(av, dict) else []
            if (
                "fee" not in row_tbc
                and row.international_fee is None
                and str(row.fee_term or "").strip().lower() == "tbc by university"
            ):
                row_tbc.append("fee")
            if row_tbc:
                tbc_courses += 1
                for f in dict.fromkeys(row_tbc):
                    tbc_by_field[str(f)] += 1
        elif st in _HELD_STATUSES:
            held += 1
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

    eligible = pending + held
    found = eligible + excluded
    pending_pct = round((pending / eligible) * 100.0, 1) if eligible else 0.0

    # Include latest official catalogue_total vs found and flag any gap > 2%.
    catalogue_total: int | None = None
    catalogue_gap_pct: float | None = None
    catalogue_gap_warning = False
    try:
        from app.models import ScrapeRuntimeJob
        latest_job = (await db.execute(
            select(ScrapeRuntimeJob.result_payload, ScrapeRuntimeJob.total_found)
            .where(ScrapeRuntimeJob.university_id == university_id)
            .order_by(ScrapeRuntimeJob.created_at.desc())
            .limit(1)
        )).first()
        if latest_job:
            rp = latest_job.result_payload if isinstance(latest_job.result_payload, dict) else {}
            dc = rp.get("discovered_config") if isinstance(rp.get("discovered_config"), dict) else {}
            ct = rp.get("catalogue_total") or dc.get("effective_catalogue_total") or dc.get("catalogue_total")
            if isinstance(ct, int) and ct > 0:
                catalogue_total = ct
                run_found = int(latest_job.total_found or found)
                catalogue_gap_pct = round(max(0, ct - run_found) / ct * 100.0, 1)
                catalogue_gap_warning = catalogue_gap_pct > 2.0
    except Exception:
        pass

    return {
        "university_id": university_id,
        "catalogue_total": catalogue_total,
        "found": found,
        "catalogue_gap_pct": catalogue_gap_pct,
        "catalogue_gap_warning": catalogue_gap_warning,
        "eligible": eligible,
        "pending": pending,
        "held": held,
        "excluded": excluded,
        "tbc_courses": tbc_courses,
        "tbc_by_field": dict(tbc_by_field.most_common()),
        "pending_pct": pending_pct,
        "meets_90_pct_target": eligible > 0 and pending_pct >= 90.0,
        "hold_reasons": dict(hold_reasons.most_common(top_reasons_limit)),
    }


def format_coverage_line(report: dict[str, Any]) -> str:
    """Format a compact one-line summary for scrape logs and assistant replies."""
    top = report.get("hold_reasons") or {}
    top_str = ", ".join(f"{k}:{v}" for k, v in list(top.items())[:5])
    tbc_map = report.get("tbc_by_field") or {}
    tbc_str = ", ".join(f"{k}:{v}" for k, v in tbc_map.items())
    cat_total = report.get("catalogue_total")
    cat_str = ""
    if cat_total:
        gap = report.get("catalogue_gap_pct") or 0.0
        warn = " [GAP>2%!]" if report.get("catalogue_gap_warning") else ""
        cat_str = f"catalogue={cat_total} (gap={gap}%{warn}) | "
    base = (
        f"Coverage: {cat_str}found={report.get('found', 0)} | eligible={report.get('eligible', 0)} | "
        f"pending={report.get('pending', 0)} ({report.get('pending_pct', 0.0)}%) | "
        f"tbc={report.get('tbc_courses', 0)}"
        + (f" ({tbc_str})" if tbc_str else "")
        + f" | held={report.get('held', 0)} | excluded={report.get('excluded', 0)}"
    )
    return f"{base} | top_hold={top_str}" if top_str else base
