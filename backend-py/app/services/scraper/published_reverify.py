"""Safe bulk re-verification and audited update for published courses.

Re-fetches each published course against its live official source, selects the
LATEST advertised entry term (e.g. ``?term=2027-28`` over ``2026-27``), applies
the university's fresh uncached declarative YAML rules, normalises campus
locations to campus/city only, derives missing degree_level / category, never
downgrades a newer published fee_year, and writes a CourseAuditLog entry for
every field updated.
"""
from __future__ import annotations

import asyncio
import calendar
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import CourseAuditLog
from app.models.course import Course
from app.models.fee import Fee
from app.models.intake import Intake
from app.models.university import University
from app.services.scraper.application_persistence import _load_live_uni_config
from app.services.scraper.application_terms import (
    TermConflict,
    select_latest_term_source,
    start_dates,
)
from app.services.scraper.category import infer_course_taxonomy
from app.services.scraper.extractors.degree_level import classify_degree_level
from app.services.scraper.extractors.location import normalize_campus_location

log = logging.getLogger(__name__)

_DL_MAP = {
    "bachelor's": "Bachelor",
    "bachelor": "Bachelor",
    "master's": "Master",
    "master": "Master",
    "diploma": "Certificate & Diploma",
    "certificate": "Certificate & Diploma",
    "graduate certificate": "Graduate Certificate & Diploma",
    "graduate diploma": "Graduate Certificate & Diploma",
    "doctorate": "Doctor/Doctorate",
    "doctor of philosophy": "Doctor/Doctorate",
    "phd": "Doctor/Doctorate",
    "associate degree": "Associate Degree or Equivalent",
    "foundation": "Foundation",
}


def _canonical_published_degree_level(raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return None
    s = str(raw).strip()
    return _DL_MAP.get(s.lower(), s)


def _ordered_months_from_dates(dates) -> list[tuple[str, int]]:
    """Return ordered unique ``(MonthName, year)`` pairs from parsed start dates."""
    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    for d in sorted(dates):
        month_name = calendar.month_name[d.month]
        if month_name not in seen:
            seen.add(month_name)
            out.append((month_name, d.year))
    return out


async def reverify_published_courses(
    db: AsyncSession,
    *,
    university_id: int,
    course_ids: list[int] | None = None,
    dry_run: bool = False,
    prefer_latest_term: bool = True,
    actor: str = "system:published_reverify",
    concurrency: int = 5,
) -> dict[str, Any]:
    """Re-verify active published courses against live official pages and update with audit trail."""
    from app.services.official_source_redirects import read_official_source
    from app.services.scrape_assistant_tools import public_request
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

    uni = await db.get(University, university_id)
    if not uni:
        raise ValueError(f"University {university_id} not found")
    home = (uni.scrape_url or uni.website or "").strip()
    if not home:
        raise ValueError(f"University {university_id} has no official scrape_url")
    uni_cfg = _load_live_uni_config(uni, home=home)
    decl_rules = getattr(getattr(uni_cfg, "extraction", None), "declarative_rules", None) if uni_cfg else None

    stmt = select(Course).where(
        Course.university_id == university_id,
        Course.status == "active",
    ).order_by(Course.id)
    if course_ids:
        stmt = stmt.where(Course.id.in_(course_ids))
    courses = (await db.execute(stmt)).scalars().all()
    if not courses:
        return {
            "universityId": university_id,
            "total": 0,
            "updated": 0,
            "unchanged": 0,
            "failed": 0,
            "dryRun": dry_run,
            "courses": [],
        }

    sem = asyncio.Semaphore(max(1, min(concurrency, 8)))

    async def _fetch_one(course: Course) -> dict[str, Any]:
        url = (course.course_website or "").strip()
        if not url:
            return {"course_id": course.id, "name": course.name, "error": "missing_course_website"}
        async with sem:
            try:
                async def _read(target: str):
                    return await asyncio.wait_for(
                        read_official_source(target, home, public_request),
                        25,
                    )

                raw, resolved_url, _ = await _read(url)
                html = raw.decode("utf-8", errors="replace")
                term_ctx: dict[str, Any] = {"has_terms": False, "selected": None, "starts": set()}
                if prefer_latest_term:
                    html, resolved_url, term_ctx = await select_latest_term_source(html, resolved_url, _read)
                else:
                    term_ctx["starts"] = start_dates(html)

                decl_payload: dict[str, Any] = {}
                decl_evidence: list[dict[str, Any]] = []
                if decl_rules:
                    apply_declarative_rules(html, resolved_url, decl_payload, decl_evidence, decl_rules)

                starts = term_ctx.get("starts") or start_dates(html)
                ordered_intakes = _ordered_months_from_dates(starts)
                selected_term = term_ctx.get("selected")
                fee_year = int(selected_term[:4]) if selected_term else None
                if fee_year is None and decl_payload.get("fee_year") is not None:
                    raw_fy = str(decl_payload["fee_year"]).strip()
                    if len(raw_fy) >= 4 and raw_fy[:4].isdigit():
                        fee_year = int(raw_fy[:4])

                derived_dl = None
                if not (course.degree_level or "").strip():
                    raw_dl, _, _ = classify_degree_level(course.name or "", html)
                    derived_dl = _canonical_published_degree_level(raw_dl)

                derived_cat = None
                if not (course.category or "").strip():
                    tax = infer_course_taxonomy(course.name or "")
                    derived_cat = tax.get("category")

                norm_loc = normalize_campus_location(course.course_location)
                if not norm_loc and decl_payload.get("course_location"):
                    norm_loc = normalize_campus_location(str(decl_payload["course_location"]))

                return {
                    "course_id": course.id,
                    "name": course.name,
                    "resolved_url": resolved_url,
                    "selected_term": selected_term,
                    "fee_year": fee_year,
                    "international_fee": decl_payload.get("international_fee"),
                    "currency": decl_payload.get("currency"),
                    "fee_term": decl_payload.get("fee_term"),
                    "duration": float(decl_payload["duration"]) if decl_payload.get("duration") not in (None, "") else None,
                    "duration_term": decl_payload.get("duration_term"),
                    "intakes": ordered_intakes,
                    "course_location": norm_loc,
                    "degree_level": derived_dl,
                    "category": derived_cat,
                }
            except (TermConflict, Exception) as exc:
                log.warning("Published reverify failed for course %s (%s): %s", course.id, url, exc)
                return {"course_id": course.id, "name": course.name, "error": f"{type(exc).__name__}: {exc}"}

    fetched = await asyncio.gather(*[_fetch_one(c) for c in courses])
    by_id = {c.id: c for c in courses}

    updated = 0
    unchanged = 0
    failed = 0
    report: list[dict[str, Any]] = []

    for res in fetched:
        course = by_id[res["course_id"]]
        if res.get("error"):
            failed += 1
            report.append({"courseId": course.id, "name": course.name, "status": "failed", "error": res["error"]})
            continue

        changes: list[tuple[str, Any, Any]] = []
        reason = f"Re-verified against live {res['resolved_url']}"
        if res.get("selected_term"):
            reason += f" (term {res['selected_term']})"

        # 1. Campus-only location
        new_loc = res.get("course_location")
        if new_loc and new_loc != course.course_location:
            changes.append(("course_location", course.course_location, new_loc))
            if not dry_run:
                course.course_location = new_loc

        # 2. Degree level & Category (fill when missing)
        if res.get("degree_level") and not (course.degree_level or "").strip():
            changes.append(("degree_level", course.degree_level, res["degree_level"]))
            if not dry_run:
                course.degree_level = res["degree_level"]
        if res.get("category") and not (course.category or "").strip():
            changes.append(("category", course.category, res["category"]))
            if not dry_run:
                course.category = res["category"]

        # 3. Duration (only update if extracted cleanly and changed)
        if res.get("duration") is not None and res["duration"] != course.duration:
            changes.append(("duration", course.duration, res["duration"]))
            if not dry_run:
                course.duration = res["duration"]
        if res.get("duration_term") and res["duration_term"] != course.duration_term:
            changes.append(("duration_term", course.duration_term, res["duration_term"]))
            if not dry_run:
                course.duration_term = res["duration_term"]

        # 4. Latest-term Fee (never downgrade a newer published fee_year)
        existing_fees = (await db.execute(select(Fee).where(Fee.course_id == course.id))).scalars().all()
        existing_max_year = max((int(f.fee_year) for f in existing_fees if f.fee_year is not None), default=None)
        new_fee = res.get("international_fee")
        new_fy = res.get("fee_year")
        allow_term_update = (
            existing_max_year is None
            or new_fy is None
            or int(new_fy) >= int(existing_max_year)
        )

        is_tbc_fee = (
            new_fee is None
            and (res.get("fee_term") or "").strip().lower() == "tbc by university"
        )
        if (new_fee is not None or is_tbc_fee) and allow_term_update:
            old_fee_summary = [
                (f.international_fee, f.fee_year, f.currency, f.fee_term) for f in existing_fees
            ]
            new_currency = res.get("currency") or (existing_fees[0].currency if existing_fees else "GBP")
            new_fee_term = "TBC by university" if is_tbc_fee else (res.get("fee_term") or (existing_fees[0].fee_term if existing_fees else "Annual"))
            target_amount = None if is_tbc_fee else float(new_fee)
            target_summary = [(target_amount, new_fy, new_currency, new_fee_term)]
            if old_fee_summary != target_summary:
                changes.append(("international_fee", str(old_fee_summary), str(target_summary)))
                if not dry_run:
                    await db.execute(Fee.__table__.delete().where(Fee.course_id == course.id))
                    db.add(
                        Fee(
                            course_id=course.id,
                            international_fee=target_amount,
                            fee_term=new_fee_term,
                            fee_year=new_fy,
                            currency=new_currency,
                        )
                    )

        # 5. Latest-term Intakes (from the exact same term page)
        new_intakes = res.get("intakes") or []
        if new_intakes and allow_term_update:
            existing_intakes = (await db.execute(
                select(Intake).where(Intake.course_id == course.id).order_by(Intake.id)
            )).scalars().all()
            old_intake_list = [(i.intake_month, i.intake_year) for i in existing_intakes]
            if old_intake_list != new_intakes:
                changes.append(("intakes", str(old_intake_list), str(new_intakes)))
                if not dry_run:
                    await db.execute(Intake.__table__.delete().where(Intake.course_id == course.id))
                    for month_name, year_val in new_intakes:
                        db.add(
                            Intake(
                                course_id=course.id,
                                intake_month=month_name,
                                intake_year=year_val,
                            )
                        )

        if changes:
            updated += 1
            if not dry_run:
                course.updated_at = datetime.now(timezone.utc)
                for field_key, old_val, new_val in changes:
                    db.add(
                        CourseAuditLog(
                            course_id=course.id,
                            field_key=field_key,
                            action="published_reverify_latest_term",
                            old_value=None if old_val is None else str(old_val),
                            new_value=None if new_val is None else str(new_val),
                            reason=reason,
                            actor=actor,
                        )
                    )
            report.append({
                "courseId": course.id,
                "name": course.name,
                "status": "updated" if not dry_run else "would_update",
                "term": res.get("selected_term"),
                "resolvedUrl": res.get("resolved_url"),
                "changes": [{"field": f, "old": o, "new": n} for f, o, n in changes],
            })
        else:
            unchanged += 1
            report.append({
                "courseId": course.id,
                "name": course.name,
                "status": "unchanged",
                "term": res.get("selected_term"),
            })

    if not dry_run and updated > 0:
        await db.commit()

    return {
        "universityId": university_id,
        "total": len(courses),
        "updated": updated,
        "unchanged": unchanged,
        "failed": failed,
        "dryRun": dry_run,
        "courses": report,
    }
