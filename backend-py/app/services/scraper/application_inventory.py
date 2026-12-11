"""Durable, non-destructive application-policy reconciliation for every URL."""
from sqlalchemy import select

from app.models import ScrapedCourse
from .application_policy import HOLD, EXCLUDED, REVIEW, apply_policy
from .catalogue_inventory import reconcile_inventory
from .url_identity import canonical_course_url_key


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
    return reconcile_inventory(inventory, outcomes)
