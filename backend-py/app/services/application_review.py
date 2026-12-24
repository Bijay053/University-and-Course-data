"""Read the separate confirmation queue, including unprocessed catalogue URLs."""
from collections import Counter

from sqlalchemy import select

from app.models import ScrapedCourse, ScrapeRuntimeJob
from app.services.scraper.application_policy import HOLD, EXCLUDED


def serialize(row):
    from app.services.scraper.application_policy import assess
    methods = row.extraction_method or {}
    live = assess(row)
    cached = methods.get("application_eligibility") or {}
    if live["bucket"] == "staged" and row.status in (HOLD, EXCLUDED):
        extra = methods.get("application_pending_reason_codes") or []
        reason_codes = list(dict.fromkeys(["staff_confirmation_required", *extra])) if extra else []
        evidence = live.get("evidence") or cached.get("evidence") or {}
    else:
        reason_codes = live.get("reason_codes") or cached.get("reason_codes") or [
            row.rejection_reason or "current_source_unconfirmed"
        ]
        evidence = live.get("evidence") or cached.get("evidence") or {}
    return {
        "id": row.id, "name": row.course_name, "url": row.course_website,
        "status": row.status, "reasonCodes": reason_codes,
        "evidence": evidence,
        "candidateEvidence": methods.get("application_candidate_evidence") or [],
        "sourceFailure": methods.get("application_source_failure"),
    }


async def list_review(db, university_id, *, offset=0, limit=50, held_only=False):
    from sqlalchemy import func
    from app.services.scraper.application_inventory import base_course_page_key
    from app.services.scraper.application_policy import REVIEW

    from app.services.eligibility_policy_settings import use_active_policy
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_((HOLD, EXCLUDED)),
    ).order_by(ScrapedCourse.id.desc()))).scalars().all()
    async with use_active_policy(db):
        serialized = [serialize(row) for row in rows]
    # Build known URLs and base-page keys across ALL statuses (including
    # pending, approved, published, and rejected/retired) so stale
    # catalogue_coverage snapshots NEVER resurrect retired placeholders or
    # already-pending courses as id=None ghost rows.
    all_urls = (await db.execute(select(ScrapedCourse.course_website).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.course_website.isnot(None),
    ))).scalars().all()
    known_urls = {(u or "").rstrip("/") for u in all_urls if u}
    known_base_keys = {k for k in (base_course_page_key(u) for u in all_urls if u) if k}
    jobs = (await db.execute(select(ScrapeRuntimeJob.discovered_config).where(
        ScrapeRuntimeJob.university_id == university_id,
        ScrapeRuntimeJob.discovered_config.isnot(None),
    ).order_by(ScrapeRuntimeJob.updated_at.desc()).limit(20))).scalars().all()
    coverage = next((config["catalogue_coverage"] for config in jobs
                     if isinstance(config, dict) and config.get("catalogue_coverage")), None)
    if coverage:
        for entry in coverage["urls"]:
            entry_url = (entry.get("url") or "").rstrip("/")
            entry_bkey = base_course_page_key(entry_url)
            if (
                entry.get("outcome") not in {"held", "excluded"}
                or entry_url in known_urls
                or (entry_bkey and entry_bkey in known_base_keys)
            ):
                continue
            serialized.append({
                "id": None, "name": entry.get("name") or "Unconfirmed catalogue course",
                "url": entry["url"], "status": HOLD if entry["outcome"] == "held" else EXCLUDED,
                "reasonCodes": entry.get("reason_codes") or [entry.get("reason") or "current_source_unconfirmed"],
                "evidence": {}, "candidateEvidence": [], "sourceFailure": None,
            })
    reasons, states = Counter(), Counter()
    for entry in serialized:
        states["held" if entry["status"] == HOLD else "excluded"] += 1
        reasons.update(set(entry["reasonCodes"]))
    displayed = [r for r in serialized if r["status"] == HOLD] if held_only else serialized
    staged_cnt = int((await db.execute(select(func.count()).select_from(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(tuple(REVIEW)),
    ))).scalar() or 0)
    buckets = {"staged": staged_cnt, "held": states["held"], "excluded": states["excluded"]}
    unaccounted = coverage.get("unaccounted", 0) if coverage else 0
    verification_complete = (
        coverage.get("verification_complete", False)
        if coverage
        else bool(staged_cnt or states["held"] or states["excluded"])
    )
    return {"rows": displayed[offset:offset + limit], "total": len(displayed),
            "held": states["held"], "excluded": states["excluded"],
            "reasonCounts": dict(reasons),
            "catalogueBuckets": buckets,
            "catalogueUnaccounted": unaccounted,
            "verificationComplete": verification_complete}
