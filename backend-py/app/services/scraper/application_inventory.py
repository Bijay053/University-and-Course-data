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


def _effective_page_key(row) -> str:
    em = getattr(row, "extraction_method", None)
    av = em.get("application_verification") if isinstance(em, dict) else None
    verified_url = av.get("verified_source_url") if isinstance(av, dict) else None
    return base_course_page_key(verified_url or getattr(row, "course_website", None))


def _norm_campus_key(loc: str | None) -> str:
    return re.sub(r"\s+", " ", (loc or "").strip()).lower()


def _completeness_score(r: ScrapedCourse) -> int:
    score = 0
    if r.international_fee is not None:
        score += 2
    if r.ielts_overall is not None:
        score += 1
    if r.duration is not None:
        score += 1
    if r.intake_months:
        score += 1
    if (r.course_location or "").strip():
        score += 1
    if re.search(r"\b(?:BA|BSc|BEng|LLB|FdA|FdSc|FdEng|MA|MSc|MEng|LLM|MBA|MRes|MMus|MArch|PGCE|PGCert|PGDip|PhD|EdD|MNurse|MSci)\b", r.course_name or "", re.I):
        score += 1
    return score


async def retire_superseded_placeholders(db, university_id: int) -> int:
    """Retire empty held placeholders, older-term/bare-URL duplicates, AND exact
    same-page + same-campus duplicates across all universities.

    Treats ?term= / year variants (and redirected canonical URLs) as the same course page.
    Keeps one row per (course_page, campus) — preserving distinct campuses as separate
    rows while retiring lower-ranked duplicates as status='rejected' ('superseded_by_newer_run').
    Never downgrades or retires an approved/published row, and never retires a pending
    row in favor of a lower-confidence held row.
    """
    rows = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(REVIEW | {HOLD, "held", "approved", "published"}),
    ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()

    by_base: dict[str, list[ScrapedCourse]] = {}
    for row in rows:
        bkey = _effective_page_key(row)
        if bkey:
            by_base.setdefault(bkey, []).append(row)

    def _rank(r: ScrapedCourse) -> tuple[int, int, int, int, int]:
        # Higher tuple = stronger row. Never lets held outrank pending/approved/published.
        st = r.status
        conf = 3 if st in ("approved", "published") else 2 if st in REVIEW else 1 if not is_empty_placeholder_row(r) else 0
        yr = _extract_row_term_year(r)
        has_term = 1 if _has_explicit_term_param(r.course_website) else 0
        return (conf, yr, has_term, _completeness_score(r), r.id)

    retired = 0
    retired_ids: set[int] = set()

    def _mark_retired(row: ScrapedCourse, best: ScrapedCourse) -> None:
        nonlocal retired
        if row.id in retired_ids or row.status in ("approved", "published"):
            return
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
        retired_ids.add(row.id)
        retired += 1

    for bkey, group in by_base.items():
        if len(group) < 2:
            continue
        # Pass A: within each (course_page, campus) subgroup, keep strictly ONE best row.
        by_campus: dict[str, list[ScrapedCourse]] = {}
        for r in group:
            by_campus.setdefault(_norm_campus_key(r.course_location), []).append(r)

        for ckey, cgroup in by_campus.items():
            if len(cgroup) < 2:
                continue
            best_c = max(cgroup, key=_rank)
            for row in cgroup:
                if row.id == best_c.id or row.status in ("approved", "published"):
                    continue
                if _rank(best_c)[0] >= _rank(row)[0]:
                    _mark_retired(row, best_c)

        # Pass B: across the whole base course page (empty placeholder, held vs pending,
        # older-term vs newer-term, or blank-campus duplicate vs populated campus).
        alive = [r for r in group if r.id not in retired_ids]
        if len(alive) < 2:
            continue
        has_populated = any(not is_empty_placeholder_row(r) for r in alive)
        best = max(alive, key=_rank)
        best_conf = _rank(best)[0]
        best_yr = _extract_row_term_year(best)
        best_has_term = _has_explicit_term_param(best.course_website)
        best_has_loc = bool(_norm_campus_key(best.course_location))
        for row in alive:
            if row.id == best.id or row.status in ("approved", "published"):
                continue
            row_empty = is_empty_placeholder_row(row)
            row_conf = _rank(row)[0]
            row_yr = _extract_row_term_year(row)
            row_has_term = _has_explicit_term_param(row.course_website)
            row_blank_loc = not _norm_campus_key(row.course_location)

            should_retire = row_empty and has_populated
            if not should_retire and best_conf >= 2 and row_conf <= 1 and (row_blank_loc or _norm_campus_key(row.course_location) == _norm_campus_key(best.course_location)):
                should_retire = True
            if not should_retire and best_conf >= row_conf and best_conf >= 1:
                if best_yr > row_yr and best_yr >= 2026:
                    should_retire = True
                elif best_yr == row_yr and best_has_term and not row_has_term and best.id > row.id:
                    should_retire = True
                elif row_blank_loc and best_has_loc:
                    should_retire = True
            if should_retire:
                _mark_retired(row, best)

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
        active_group = [r for r in group if r.status != "rejected"]
        decisions = [apply_policy(row) for row in active_group]
        if len({d["bucket"] for d in decisions}) > 1:
            # Conflicting active non-confirmed histories stay held without touching confirmed rows.
            for row in active_group:
                if row.status not in REVIEW:
                    row.status = HOLD
                    row.extraction_method = {**(row.extraction_method or {}),
                        "application_pending_reason_codes": ["conflicting_sources"]}
            decisions = [apply_policy(row) for row in active_group]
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
