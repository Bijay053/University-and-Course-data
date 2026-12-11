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


def _extract_row_term_year(row) -> int:
    """Best-effort academic start year from URL (?term=2027-28 / /2027-28/) or fee_year."""
    url = getattr(row, "course_website", None) or ""
    m = re.search(r"(?:[?&](?:term|year|entry|session|academic_year)=|/)(20\d{2})(?:[-/]\d{2})?", url, re.I)
    if m:
        return int(m.group(1))
    fy = getattr(row, "fee_year", None)
    if fy is not None:
        try:
            return int(fy)
        except (TypeError, ValueError):
            pass
    return 0


def _has_explicit_term_param(url: str | None) -> bool:
    if not url:
        return False
    return bool(re.search(r"[?&](?:term|year|entry|session|academic_year)=20\d{2}", url, re.I))


async def retire_superseded_placeholders(db, university_id: int) -> int:
    """Retire empty held placeholders AND older-term/bare-URL duplicates when a newer-term
    populated row exists for the same course page across all universities.

    Treats ?term= / year variants as the same course page.
    Marks superseded rows as status='rejected' with reason 'superseded_by_newer_run'.
    Never downgrades or retires a pending row in favor of a lower-confidence held row.
    """
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(REVIEW | {HOLD, "held", "approved", "published"}),
    ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()

    by_base: dict[str, list[ScrapedCourse]] = {}
    for row in rows:
        bkey = base_course_page_key(row.course_website)
        if bkey:
            by_base.setdefault(bkey, []).append(row)

    def _rank(r: ScrapedCourse) -> tuple[int, int, int, int, int]:
        # Higher tuple = stronger row. Never lets held outrank pending/approved/published.
        st = r.status
        conf = 3 if st in ("approved", "published") else 2 if st in REVIEW else 1 if not is_empty_placeholder_row(r) else 0
        yr = _extract_row_term_year(r)
        has_term = 1 if _has_explicit_term_param(r.course_website) else 0
        return (conf, yr, has_term, 1 if r.international_fee is not None else 0, r.id)

    retired = 0
    for bkey, group in by_base.items():
        if len(group) < 2:
            continue
        has_populated = any(not is_empty_placeholder_row(r) for r in group)
        best = max(group, key=_rank)
        best_conf = _rank(best)[0]
        best_yr = _extract_row_term_year(best)
        best_has_term = _has_explicit_term_param(best.course_website)
        for row in group:
            if row.id == best.id:
                continue
            if row.status in ("approved", "published"):
                continue
            row_empty = is_empty_placeholder_row(row)
            row_conf = _rank(row)[0]
            row_yr = _extract_row_term_year(row)
            row_has_term = _has_explicit_term_param(row.course_website)

            # Case 1: Empty placeholder superseded by any populated row.
            should_retire = row_empty and has_populated
            # Case 2: Any held/needs_confirmation row on the same base course page
            # as an already-pending/approved/published row is a duplicate and must
            # be retired so staff confirmation never creates duplicate pending rows.
            if not should_retire and best_conf >= 2 and row_conf <= 1:
                should_retire = True
            # Case 3: Older-term or bare-URL duplicate superseded by a newer-term row
            # of equal or higher confidence (never retire pending in favor of held).
            if not should_retire and best_conf >= row_conf and best_conf >= 1:
                if best_yr > row_yr and best_yr >= 2026:
                    should_retire = True
                elif best_yr == row_yr and best_has_term and not row_has_term and best.id > row.id:
                    should_retire = True
            if not should_retire:
                continue
            old_status = row.status
            row.status = "rejected"
            row.rejection_reason = "superseded_by_newer_run"
            em = dict(row.extraction_method or {})
            em["retired_reason"] = "superseded_by_newer_run"
            em["superseded_by_id"] = best.id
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
