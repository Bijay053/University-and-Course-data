"""Audited preservation of application holds and source-verified candidate checks."""
import asyncio
import json
import logging
from types import SimpleNamespace

from sqlalchemy import select

from .application_policy import HOLD, EXCLUDED, PROTECTED, apply_policy, values_of


async def check_candidate(db, university_id, name, payload, source_url, *, evidence=None):
    from app.models import University
    from .application_source import verify_current_source
    methods = {k: v for k, v in (payload.get("extraction_method") or {}).items()
               if not k.startswith("application_")}
    candidate = SimpleNamespace(**{
        **values_of({**payload, "course_name": name}),
        "university_id": university_id, "course_website": source_url,
        "course_id": None, "status": "pending",
        "extraction_method": methods, "scrape_warnings": [],
    })
    uni = await db.get(University, university_id)
    try:
        if not uni or not source_url:
            raise ValueError("Current official source missing")
        proof = await asyncio.wait_for(
            verify_current_source(candidate, uni.scrape_url, candidate_evidence=evidence), 20,
        )
        candidate.extraction_method = {**methods, "application_verification": proof}
    except Exception as exc:
        logging.getLogger(__name__).warning("Application source verification held: %s", type(exc).__name__)
        candidate.extraction_method = {**methods, "application_source_failure": {
            "type": type(exc).__name__, "reason": str(exc)[:600],
        }}
    # A failed proof is a hold, never a reason to trust extraction fallbacks.
    return candidate, apply_policy(candidate)


async def persist_quarantine(db, candidate, scrape_job_id, evidence=None):
    from app.models import ScrapedCourse, CourseAuditLog
    from .url_identity import canonical_course_url_key
    key = canonical_course_url_key(candidate.course_website)
    existing = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == candidate.university_id,
        ScrapedCourse.canonical_course_url == key,
        ScrapedCourse.status.in_(("pending", "review", "review_ready", HOLD, EXCLUDED)),
    ).order_by(ScrapedCourse.id).with_for_update())) .scalars().all()
    rows = existing or [ScrapedCourse(
        scrape_job_id=scrape_job_id, university_id=candidate.university_id,
        course_name=candidate.course_name or "Unconfirmed course",
        course_website=candidate.course_website, canonical_course_url=key,
        **{k: v for k, v in values_of(candidate).items() if k != "course_name"},
    )]
    cand_vals = values_of(candidate)
    for row in rows:
        old = row.status
        # Sync non-approved rows' protected values with the freshly verified candidate
        # so re-scraping an existing pending/held row never triggers false
        # offering_changed_since_verification against its own fresh proof.
        if row.status not in {"approved", "published"}:
            for k, v in cand_vals.items():
                if k == "course_name" and not v:
                    continue
                if hasattr(row, k):
                    setattr(row, k, v)
        row.extraction_method = {
            **(row.extraction_method or {}), **candidate.extraction_method,
            "application_candidate": cand_vals,
            "application_candidate_evidence": list(evidence or []),
        }
        decision = apply_policy(row)
        db.add(row)
        await db.flush()
        if old != row.status:
            db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
                action="application_eligibility", old_value=old, new_value=row.status,
                reason=json.dumps(decision, default=str), actor="application_policy"))
    await db.commit()
    return rows[0], decision


async def verify_row(db, row, home, *, actor):
    """Recheck in place; preserve values, conflicts and records without publishing."""
    from app.models import CourseAuditLog, ScrapedFieldEvidence
    from .application_source import verify_current_source
    old_status = row.status
    methods = dict(row.extraction_method or {})
    try:
        proof = await asyncio.wait_for(verify_current_source(row, home), 20)
        methods["application_verification"] = proof
        for key, item in proof.get("evidence", {}).items():
            if not isinstance(item, dict) or not item.get("snippet"):
                continue
            db.add(ScrapedFieldEvidence(scraped_course_id=row.id, field_key=key,
                source_url=item["source_url"], snippet=item["snippet"], raw_text=item["snippet"],
                extraction_method="application.current_offering", selected=proof["bucket"] == "staged",
                decision_status="selected" if proof["bucket"] == "staged" else "needs_review",
                validation_status="verified" if proof["bucket"] == "staged" else "needs_confirmation"))
    except Exception as exc:
        logging.getLogger(__name__).warning("Application row verification held: %s", type(exc).__name__)
        methods.pop("application_verification", None)
        methods["application_source_failure"] = {"type": type(exc).__name__, "reason": str(exc)[:600]}
    row.extraction_method = methods
    decision = apply_policy(row)
    db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
        action="application_eligibility_recheck", old_value=old_status, new_value=row.status,
        reason=json.dumps(decision, default=str), actor=actor))
    return decision
