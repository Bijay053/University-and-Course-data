"""Read the separate confirmation queue, including unprocessed catalogue URLs."""
from collections import Counter

from sqlalchemy import select

from app.models import ScrapedCourse, ScrapeRuntimeJob
from app.services.scraper.application_policy import HOLD, EXCLUDED


def serialize(row):
    methods = row.extraction_method or {}
    decision = methods.get("application_eligibility") or {}
    return {
        "id": row.id, "name": row.course_name, "url": row.course_website,
        "status": row.status, "reasonCodes": decision.get("reason_codes") or [
            row.rejection_reason or "current_source_unconfirmed"],
        "evidence": decision.get("evidence") or {},
        "candidateEvidence": methods.get("application_candidate_evidence") or [],
        "sourceFailure": methods.get("application_source_failure"),
    }


async def list_review(db, university_id, *, offset=0, limit=50, held_only=False):
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_((HOLD, EXCLUDED)),
    ).order_by(ScrapedCourse.id.desc()))).scalars().all()
    serialized = [serialize(row) for row in rows]
    known_urls = {(r["url"] or "").rstrip("/") for r in serialized}
    jobs = (await db.execute(select(ScrapeRuntimeJob.discovered_config).where(
        ScrapeRuntimeJob.university_id == university_id,
        ScrapeRuntimeJob.discovered_config.isnot(None),
    ).order_by(ScrapeRuntimeJob.updated_at.desc()).limit(20))).scalars().all()
    coverage = next((config["catalogue_coverage"] for config in jobs
                     if isinstance(config, dict) and config.get("catalogue_coverage")), None)
    if coverage:
        for entry in coverage["urls"]:
            if entry["outcome"] not in {"held", "excluded"} or entry["url"].rstrip("/") in known_urls:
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
    if coverage:
        buckets = coverage.get("buckets")
        unaccounted = coverage.get("unaccounted")
        verification_complete = coverage.get("verification_complete", False)
    else:
        from sqlalchemy import func
        from app.services.scraper.application_policy import REVIEW
        staged_cnt = int((await db.execute(select(func.count()).select_from(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.status.in_(tuple(REVIEW)),
        ))).scalar() or 0)
        buckets = {"staged": staged_cnt, "held": states["held"], "excluded": states["excluded"]}
        unaccounted = 0
        verification_complete = bool(staged_cnt or states["held"] or states["excluded"])
    return {"rows": displayed[offset:offset + limit], "total": len(displayed),
            "held": states["held"], "excluded": states["excluded"],
            "reasonCounts": dict(reasons),
            "catalogueBuckets": buckets,
            "catalogueUnaccounted": unaccounted,
            "verificationComplete": verification_complete}
