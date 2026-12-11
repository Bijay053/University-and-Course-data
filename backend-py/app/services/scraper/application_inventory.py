"""Durable, non-destructive application-policy reconciliation for every URL."""
import re
from urllib.parse import parse_qsl, urlsplit
from sqlalchemy import select

from app.models import CourseAuditLog, ScrapedCourse
from .application_policy import HOLD, EXCLUDED, REVIEW, apply_policy
from .catalogue_inventory import reconcile_inventory
from .url_identity import canonical_course_url_key

_TERM_QUERY_KEYS = {
    "term", "year", "entry", "session", "year-of-entry", "entry-year",
    "academic_year", "academicyear", "intake",
}


def base_course_page_key(url: str | None) -> str:
    """Canonical course-page identity ignoring ?term=/year query params and year path segments."""
    if not url:
        return ""
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower().removeprefix("www.")
    path = re.sub(r"/20\d{2}(?:[-/]\d{2})?(?=/|$)", "/<term>", p.path.rstrip("/").lower())
    q = sorted((k.lower(), v) for k, v in parse_qsl(p.query) if k.lower() not in _TERM_QUERY_KEYS)
    return f"{host}{path}?{q}" if q else f"{host}{path}"


def is_empty_placeholder_row(row) -> bool:
    """True when a held row has no extracted core offering fields (inventory placeholder)."""
    if getattr(row, "status", None) not in (HOLD, "held"):
        return False
    return (
        getattr(row, "international_fee", None) is None
        and getattr(row, "ielts_overall", None) is None
        and getattr(row, "duration", None) is None
        and not (getattr(row, "intake_months", None) or [])
        and not (getattr(row, "course_location", None) or "").strip()
    )


async def retire_superseded_placeholders(db, university_id: int) -> int:
    """Retire empty held placeholder rows when a populated row exists for the same course page.

    Treats ?term= / year variants as the same course page across all universities.
    Marks superseded placeholders as status='rejected' with reason 'superseded_by_newer_run'.
    Never touches pending, approved, published, or populated held rows.
    """
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(REVIEW | {HOLD, "held", "approved", "published"}),
    ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()
    populated_keys: set[str] = set()
    placeholders: list[tuple[str, ScrapedCourse]] = []
    for row in rows:
        bkey = base_course_page_key(row.course_website)
        if not bkey:
            continue
        if is_empty_placeholder_row(row):
            placeholders.append((bkey, row))
        else:
            populated_keys.add(bkey)
    retired = 0
    for bkey, row in placeholders:
        if bkey not in populated_keys:
            continue
        old_status = row.status
        row.status = "rejected"
        row.rejection_reason = "superseded_by_newer_run"
        em = dict(row.extraction_method or {})
        em["retired_reason"] = "superseded_by_newer_run"
        row.extraction_method = em
        db.add(CourseAuditLog(
            scraped_course_id=row.id,
            field_key="status",
            action="retire_superseded_placeholder",
            old_value=old_status,
            new_value="rejected",
            reason="superseded_by_newer_run",
            actor="system",
        ))
        retired += 1
    if retired:
        await db.flush()
    return retired


async def finalize_inventory(db, university_id, job_id, inventory, outcomes):
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(REVIEW | {HOLD, EXCLUDED}),
    ).order_by(ScrapedCourse.id).with_for_update())) .scalars().all()
    indexed = {}
    for row in rows:
        key = canonical_course_url_key(row.course_website)
        indexed.setdefault(key, []).append(row)
        # Never let inventory reconciliation downgrade an already-confirmed
        # pending/review_ready row back to HOLD.
        if row.status not in REVIEW:
            apply_policy(row)
    provisional = reconcile_inventory(inventory, outcomes)
    for item in provisional["urls"]:
        key = canonical_course_url_key(item["url"])
        if key in indexed:
            continue
        # An extraction error, fast-mode cap or never-visited URL is not a
        # verified exclusion and must not disappear into an unaccounted count.
        row = ScrapedCourse(scrape_job_id=job_id, university_id=university_id,
            course_name=item.get("name") or "Unconfirmed catalogue course",
            course_website=item["url"], status=HOLD,
            extraction_method={
                "application_pending_reason_codes": item["reason_codes"],
                "application_catalogue_outcome": item,
            })
        db.add(row)
        apply_policy(row)
        indexed[key] = [row]
    for item in inventory:
        group = indexed.get(canonical_course_url_key(item["url"]), [])
        confirmed_in_group = [r for r in group if r.status in REVIEW]
        if confirmed_in_group:
            # Confirmed pending/review_ready rows take precedence over older
            # held placeholders and must never be downgraded to HOLD.
            outcomes[item["url"].rstrip("/")] = {
                "outcome": "staged", "reason_codes": [],
                "reason": "verified_current_offering",
                "eligibility_verified": True,
                "verification_attempted": True,
            }
            continue
        decisions = [apply_policy(row) for row in group]
        if len({d["bucket"] for d in decisions}) > 1:
            # Conflicting non-confirmed histories stay held without touching confirmed rows.
            for row in group:
                if row.status not in REVIEW:
                    row.status = HOLD
                    row.extraction_method = {**(row.extraction_method or {}),
                        "application_pending_reason_codes": ["conflicting_sources"]}
            decisions = [apply_policy(row) for row in group]
        if decisions:
            bucket = decisions[0]["bucket"]
            codes = list(dict.fromkeys(code for d in decisions for code in d["reason_codes"]))
            outcomes[item["url"].rstrip("/")] = {
                "outcome": bucket, "reason_codes": codes,
                "reason": next(iter(codes), "verified_current_offering"),
                "eligibility_verified": bucket == "staged",
                "verification_attempted": all(bool(
                    (row.extraction_method or {}).get("application_verification")
                ) for row in group),
            }
    await db.flush()
    await retire_superseded_placeholders(db, university_id)
    return reconcile_inventory(inventory, outcomes)
