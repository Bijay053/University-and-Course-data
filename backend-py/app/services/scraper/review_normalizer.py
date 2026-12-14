"""Shared deterministic review normalization, deduplication, and auto-verification pass.

Runs automatically inside every scrape run (orchestrator.py) before final job
completion — and is also reused by the Scrape Assistant's `normalize_review`
action so staff never need to trigger manual post-scrape cleanup.

100% university-agnostic: operates on unapproved review rows only
(pending / review / review_ready / needs_confirmation / held) and NEVER
approves, publishes, or downgrades a verified pending row.
"""
from __future__ import annotations

import re
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CourseAuditLog, ScrapedCourse, University
from app.services.scraper.application_inventory import retire_superseded_placeholders
from app.services.scraper.application_policy import (
    apply_policy,
    re_sign_verified_normalization,
)
from app.services.scraper.category import classify_category
from app.services.scraper.course_name_cleaner import normalize_course_name_casing
from app.services.scraper.extractors.degree_level import classify_degree_level
from app.services.scraper.field_normalizers import normalize_multi_campus_location

REVIEW_NORMALIZE_STATUSES = (
    "pending",
    "review",
    "review_ready",
    "needs_confirmation",
    "held",
)

_UNI_OF_RE = re.compile(r"^(?:the\s+)?university\s+of\s+([A-Z][a-zA-Z\s'-]{1,40})$", re.I)
_DUAL_RE = re.compile(
    r"(?:\b(?:b\.?sc|b\.?eng|b\.?a)\b[^/\n]{0,18}/\s*(?:m\.?sci|m\.?eng)\b"
    r"|\b(?:m\.?sci|m\.?eng)\b[^/\n]{0,12}/\s*(?:b\.?sc|b\.?eng)\b)",
    re.I,
)
_NON_TUITION_FEE_RE = re.compile(
    r"\b(?:deposit|bursary|payment\s+from\s+the\s+government|government\s+payment|"
    r"nhs\s+learning\s+support|grant|stipend|scholarship|minimum\s+payment)\b",
    re.I,
)
_INTL_TUITION_IN_SNIP_RE = re.compile(
    r"international[^£$€\n]{0,30}[£$€]\s*([\d,]{4,7})",
    re.I,
)
_TBC_SNIP_RE = re.compile(r"\b(?:tbc|to\s+be\s+confirmed|not\s+yet\s+published)\b", re.I)


def normalize_university_name_location(
    loc: str | None,
    *,
    uni_name: str = "",
    uni_city: str = "",
) -> str:
    """Replace a university's own name used as a campus location with its city."""
    s = re.sub(r"\s+", " ", (loc or "").strip())
    if not s:
        return s
    sl = s.lower()
    uni_name_lc = (uni_name or "").strip().lower()
    uni_city_clean = (uni_city or "").strip()
    if uni_name_lc and (
        sl == uni_name_lc
        or sl == f"the {uni_name_lc}"
        or f"the {sl}" == uni_name_lc
    ):
        if uni_city_clean:
            return uni_city_clean
        m_u = _UNI_OF_RE.match(s)
        if m_u:
            return m_u.group(1).strip()
    m_u = _UNI_OF_RE.match(s)
    if m_u and uni_city_clean and m_u.group(1).strip().lower() == uni_city_clean.lower():
        return uni_city_clean
    return s


async def normalize_university_review(
    db: AsyncSession,
    university_id: int,
    *,
    actor: str = "system:in_run_pipeline",
    audit_action: str = "in_run_normalize_review",
    uni: University | None = None,
) -> dict[str, int]:
    """Run deterministic normalization, deduplication, HMAC proof sync, and
    clean verified-row promotion for all unapproved review rows of a university.

    Caller owns the transaction commit (this function flushes as needed).
    """
    if uni is None:
        uni = await db.get(University, university_id)
    uni_name = (uni.name or "").strip() if uni else ""
    uni_city = (uni.city or "").strip() if uni and getattr(uni, "city", None) else ""

    retired_dups = await retire_superseded_placeholders(db, university_id)

    rev_rows = (await db.execute(
        select(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.status.in_(REVIEW_NORMALIZE_STATUSES),
        ).order_by(ScrapedCourse.id).with_for_update()
    )).scalars().all()

    counts: dict[str, int] = {
        "superseded_retired": retired_dups,
        "dual_award_fixed": 0,
        "degree_level_fixed": 0,
        "location_normalised": 0,
        "category_fixed": 0,
        "zero_fee_tbc": 0,
        "deposit_or_bursary_fixed": 0,
        "name_cased": 0,
        "pending_restored": 0,
    }

    for r in rev_rows:
        row_changed = False

        # 1. Acronym & title casing
        new_name = normalize_course_name_casing(r.course_name)
        if new_name and new_name != r.course_name:
            db.add(CourseAuditLog(
                scraped_course_id=r.id, field_key="course_name",
                action=audit_action, old_value=r.course_name,
                new_value=new_name, reason="Acronym casing normalised", actor=actor,
            ))
            r.course_name = new_name
            counts["name_cased"] += 1
            row_changed = True

        # 2. Canonical degree level (dual-award BSc/MSci -> Bachelor's; MSc/MA/LLM -> Master's)
        inferred_deg, _, _ = classify_degree_level(r.course_name or "")
        is_dual = bool(_DUAL_RE.search(r.course_name or ""))
        if inferred_deg and inferred_deg != r.degree_level:
            if is_dual or r.degree_level in (None, "", "Graduate Certificate", "Graduate Diploma"):
                db.add(CourseAuditLog(
                    scraped_course_id=r.id, field_key="degree_level",
                    action=audit_action, old_value=r.degree_level,
                    new_value=inferred_deg, reason="Canonical degree level from award title", actor=actor,
                ))
                r.degree_level = inferred_deg
                counts["degree_level_fixed"] += 1
                row_changed = True

        # 3. Dual-award corrupted duration -> first full-time route
        if is_dual and (
            r.duration is None
            or float(r.duration) > 10
            or str(r.duration_term or "").lower().startswith("week")
        ):
            em = r.extraction_method if isinstance(r.extraction_method, dict) else {}
            av = em.get("application_verification") if isinstance(em.get("application_verification"), dict) else {}
            dur_ev = ((av.get("evidence") or {}).get("duration") or {}).get("snippet") or ""
            m_ft = re.search(r"(\d+(?:\.\d+)?)\s+years?\s+full[- ]?time", dur_ev, re.I)
            new_dur = float(m_ft.group(1)) if m_ft and 1 <= float(m_ft.group(1)) <= 6 else 3.0
            db.add(CourseAuditLog(
                scraped_course_id=r.id, field_key="duration",
                action=audit_action,
                old_value=f"{r.duration} {r.duration_term}", new_value=f"{new_dur:g} Year",
                reason="Dual-award first full-time duration", actor=actor,
            ))
            r.duration = new_dur
            r.duration_term = "Year"
            counts["dual_award_fixed"] += 1
            row_changed = True

        # 4. University-name & multi-campus location normalisation
        if r.course_location:
            loc_step1 = normalize_university_name_location(
                r.course_location, uni_name=uni_name, uni_city=uni_city,
            )
            norm_loc = normalize_multi_campus_location(loc_step1)
            if norm_loc and norm_loc != r.course_location:
                db.add(CourseAuditLog(
                    scraped_course_id=r.id, field_key="course_location",
                    action=audit_action, old_value=r.course_location,
                    new_value=norm_loc, reason="Location normalised (university name / multi-campus)", actor=actor,
                ))
                r.course_location = norm_loc
                counts["location_normalised"] += 1
                row_changed = True

        # 5. Category "Other" / blank -> canonical taxonomy category
        if not r.category or str(r.category).strip().lower() == "other":
            new_cat = classify_category(r.course_name or "")
            if new_cat and new_cat != r.category:
                db.add(CourseAuditLog(
                    scraped_course_id=r.id, field_key="category",
                    action=audit_action, old_value=r.category,
                    new_value=new_cat, reason="Reclassified from Other using course title", actor=actor,
                ))
                r.category = new_cat
                counts["category_fixed"] += 1
                row_changed = True

        em = r.extraction_method if isinstance(r.extraction_method, dict) else {}
        av = em.get("application_verification") if isinstance(em.get("application_verification"), dict) else {}
        fee_snip = ((av.get("evidence") or {}).get("international_fee") or {}).get("snippet") or ""

        # 6. Fee == 0 OR (Fee is None with Annual/Per Year/TBC snippet) -> blank + "TBC by university"
        if (
            (r.international_fee is not None and float(r.international_fee) <= 0)
            or (
                r.international_fee is None
                and (r.fee_term or "").strip() != "TBC by university"
                and (
                    (r.fee_term or "").strip().lower() in ("annual", "per year", "full course", "per semester")
                    or bool(_TBC_SNIP_RE.search(fee_snip))
                )
            )
        ):
            db.add(CourseAuditLog(
                scraped_course_id=r.id, field_key="international_fee",
                action=audit_action,
                old_value=f"{r.international_fee} ({r.fee_term})",
                new_value="None (TBC by university)",
                reason="Zero or TBC tuition converted to TBC by university", actor=actor,
            ))
            r.international_fee = None
            r.fee_term = "TBC by university"
            counts["zero_fee_tbc"] += 1
            row_changed = True
        # 7. Deposit / Government bursary figure mistakenly captured as tuition (<= 6000)
        elif (
            r.international_fee is not None
            and float(r.international_fee) <= 6000
            and _NON_TUITION_FEE_RE.search(fee_snip)
        ):
            m_real = _INTL_TUITION_IN_SNIP_RE.search(fee_snip)
            recovered = float(m_real.group(1).replace(",", "")) if m_real else None
            if recovered is not None and recovered >= 7000:
                db.add(CourseAuditLog(
                    scraped_course_id=r.id, field_key="international_fee",
                    action=audit_action,
                    old_value=str(r.international_fee),
                    new_value=f"{recovered:g} (Annual)",
                    reason="Replaced bursary/deposit figure with International tuition from verified snippet",
                    actor=actor,
                ))
                r.international_fee = recovered
                r.fee_term = "Annual"
            else:
                db.add(CourseAuditLog(
                    scraped_course_id=r.id, field_key="international_fee",
                    action=audit_action,
                    old_value=str(r.international_fee),
                    new_value="None (TBC by university)",
                    reason="Deposit/bursary figure cleared from tuition", actor=actor,
                ))
                r.international_fee = None
                r.fee_term = "TBC by university"
            counts["deposit_or_bursary_fixed"] += 1
            row_changed = True

        # 8. Keep valid HMAC verification receipts in sync with deterministic
        # normalisation and auto-promote cleanly verified held rows to pending.
        ae = em.get("application_eligibility") if isinstance(em.get("application_eligibility"), dict) else {}
        was_changed_hold = ae.get("reason_codes") == ["offering_changed_since_verification"]
        if row_changed or was_changed_hold:
            re_sign_verified_normalization(r)
        if r.status in ("needs_confirmation", "held"):
            dec_norm = apply_policy(r)
            if dec_norm["bucket"] == "staged" and r.status == "pending":
                counts["pending_restored"] += 1

    # Second dedupe pass after location normalisation / pending promotion so rows
    # that converged onto the same (course_page, campus) are also deduplicated.
    if counts["location_normalised"] or counts["pending_restored"]:
        await db.flush()
        extra_retired = await retire_superseded_placeholders(db, university_id)
        counts["superseded_retired"] += extra_retired

    return counts
