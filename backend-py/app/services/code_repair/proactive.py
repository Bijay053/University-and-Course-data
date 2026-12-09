"""Proactive post-scrape self-check that opens repair proposals automatically.

Runs after every completed scrape (non-fatal). Checks:
1. Catalogue coverage vs inventory (unaccounted or major coverage drop)
2. IELTS overall-vs-band consistency (overall < any band)
3. Fee term / part-time / per-module guards (suspiciously low annual fee or part-time module fee)
4. Currency vs provider country (e.g., AUD on a UK university)
5. Duration sanity (<=0 or >10 years)
6. Archived year-suffixed URLs staged
7. Zero-staged-with-many-found (discovery/filter collapse)

When defects are found, opens an AssistantCodeRepair proposal using the lowest
applicable rung (respecting concurrency caps and per-university deduplication).
Never approves or publishes courses.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.models import ScrapedCourse, ScrapeRuntimeJob, University
from app.models.code_repair import AssistantCodeRepair
from app.services.code_repair.ladder import classify

log = logging.getLogger(__name__)

COUNTRY_CURRENCIES = {
    "united kingdom": "GBP",
    "uk": "GBP",
    "australia": "AUD",
    "new zealand": "NZD",
    "canada": "CAD",
    "united states": "USD",
    "usa": "USD",
    "ireland": "EUR",
    "malaysia": "MYR",
    "singapore": "SGD",
}

_ARCHIVED_YEAR_RE = re.compile(r"[-/](20[12]\d)(?:/?$)")


def inspect_rows(
    *,
    university_country: str | None,
    total_found: int,
    rows: list,
    catalogue_report: dict | None = None,
    current_year: int | None = None,
) -> list[dict]:
    """Pure defect detector over a scrape job's staged rows and inventory report."""
    year_now = current_year or datetime.now(timezone.utc).year
    defects: list[dict] = []

    # 1. Zero staged with many found
    staged_count = sum(1 for r in rows if getattr(r, "status", None) in ("pending", "review"))
    if total_found >= 10 and staged_count == 0:
        defects.append({
            "kind": "zero_staged_with_many_found",
            "field": "config_yaml",
            "report": f"Discovery found {total_found} course URLs but 0 courses were staged (possible discovery/filter or blocked site collapse).",
            "count": total_found,
            "rows": [],
        })

    # 2. Catalogue coverage vs inventory
    if isinstance(catalogue_report, dict):
        unaccounted = int(catalogue_report.get("unaccounted") or 0)
        if unaccounted > 0:
            defects.append({
                "kind": "catalogue_coverage_gap",
                "field": "discovery",
                "report": f"Catalogue inventory has {unaccounted} unaccounted course URLs.",
                "count": unaccounted,
                "rows": [],
            })

    ielts_bad, fee_bad, currency_bad, duration_bad, archived_bad = [], [], [], [], []
    expected_currency = COUNTRY_CURRENCIES.get((university_country or "").strip().lower())

    for row in rows:
        if getattr(row, "status", None) not in ("pending", "review"):
            continue
        item = {"id": row.id, "name": row.course_name, "url": row.course_website}

        # 3. IELTS overall-vs-band consistency
        overall = getattr(row, "ielts_overall", None)
        bands = [
            getattr(row, k, None)
            for k in ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
        ]
        present_bands = [float(b) for b in bands if b is not None]
        if overall is not None and present_bands and float(overall) < min(present_bands):
            ielts_bad.append({**item, "value": overall, "reason": f"IELTS overall {overall} is below band floor {min(present_bands)}"})

        # 4. Fee term / part-time / per-module guard
        fee = getattr(row, "international_fee", None)
        fee_term = str(getattr(row, "fee_term", "") or "")
        if fee is not None and fee_term == "Annual" and float(fee) < 3500:
            fee_bad.append({**item, "value": fee, "reason": f"Suspiciously low Annual international fee ({fee}) — possible part-time/per-module amount"})

        # 5. Currency vs country
        currency = (getattr(row, "currency", None) or "").strip().upper()
        if expected_currency and currency and currency != expected_currency:
            currency_bad.append({**item, "value": currency, "reason": f"Currency {currency} does not match provider country {university_country} (expected {expected_currency})"})

        # 6. Duration sanity
        dur = getattr(row, "duration", None)
        dur_term = str(getattr(row, "duration_term", "") or "").lower()
        if dur is not None:
            dval = float(dur)
            if dval <= 0 or ("year" in dur_term and dval > 10) or ("month" in dur_term and dval > 120):
                duration_bad.append({**item, "value": f"{dur} {dur_term}".strip(), "reason": f"Implausible course duration ({dur} {dur_term})"})

        # 7. Archived year-suffixed URLs
        url = str(getattr(row, "course_website", "") or "")
        match = _ARCHIVED_YEAR_RE.search(url)
        if match and int(match.group(1)) <= year_now - 2:
            archived_bad.append({**item, "value": url, "reason": f"Archived year-suffixed URL ({match.group(1)}) was staged"})

    if ielts_bad:
        defects.append({
            "kind": "ielts_overall_below_band",
            "field": "ielts_overall",
            "report": f"Proactive self-check found {len(ielts_bad)} course(s) where IELTS overall is lower than a component band.",
            "count": len(ielts_bad),
            "rows": ielts_bad[:40],
        })
    if fee_bad:
        defects.append({
            "kind": "suspicious_annual_fee",
            "field": "international_fee",
            "report": f"Proactive self-check found {len(fee_bad)} course(s) with a suspiciously low Annual fee (possible part-time/per-module fee).",
            "count": len(fee_bad),
            "rows": fee_bad[:40],
        })
    if currency_bad:
        defects.append({
            "kind": "currency_country_mismatch",
            "field": "international_fee",
            "report": f"Proactive self-check found {len(currency_bad)} course(s) with wrong fee currency for {university_country} (expected {expected_currency}).",
            "count": len(currency_bad),
            "rows": currency_bad[:40],
        })
    if duration_bad:
        defects.append({
            "kind": "duration_sanity",
            "field": "duration",
            "report": f"Proactive self-check found {len(duration_bad)} course(s) with implausible duration values.",
            "count": len(duration_bad),
            "rows": duration_bad[:40],
        })
    if archived_bad:
        defects.append({
            "kind": "archived_urls_staged",
            "field": "discovery",
            "report": f"Proactive self-check found {len(archived_bad)} archived year-suffixed URL(s) staged.",
            "count": len(archived_bad),
            "rows": archived_bad[:40],
        })
    return defects


async def run_post_scrape_self_check(
    db,
    *,
    university_id: int,
    job_id: str,
    total_found: int = 0,
    catalogue_report: dict | None = None,
    enqueue: bool = True,
) -> dict:
    """Run proactive self-check after a scrape and open repair proposals for detected defects."""
    from app.config import settings
    from app.services.code_repair.workflow import ACTIVE, RELEASING, now

    uni = await db.get(University, university_id)
    if not uni:
        return {"checked": False, "defects": [], "proposals": []}

    rows = (await db.execute(
        select(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.scrape_job_id == job_id,
        ).limit(500)
    )).scalars().all()

    defects = inspect_rows(
        university_country=uni.country,
        total_found=total_found,
        rows=rows,
        catalogue_report=catalogue_report,
    )
    if not defects or not settings.assistant_code_repair_enabled:
        return {"checked": True, "defects": defects, "proposals": []}

    max_concurrent = int(getattr(settings, "assistant_code_repair_max_concurrent", 3))
    active_count = await db.scalar(
        select(func.count()).select_from(AssistantCodeRepair).where(
            AssistantCodeRepair.status.in_(ACTIVE | RELEASING)
        )
    ) or 0

    proposals = []
    for defect in defects:
        if active_count >= max_concurrent:
            log.info("Proactive repair skipped for uni %s (%s): concurrency cap %d reached",
                     university_id, defect["kind"], max_concurrent)
            break
        field = defect["field"]
        existing = (await db.execute(
            select(AssistantCodeRepair.id).where(
                AssistantCodeRepair.university_id == university_id,
                AssistantCodeRepair.field == field,
                AssistantCodeRepair.status.in_(ACTIVE | RELEASING | {"passed"}),
            ).limit(1)
        )).scalar_one_or_none()
        if existing:
            continue
        decision = classify(defect["report"], field_hint=field)
        repair_id = uuid.uuid4().hex
        repair = AssistantCodeRepair(
            id=repair_id,
            university_id=university_id,
            job_id=job_id,
            thread_id=f"proactive:{job_id}",
            actor_id=0,
            field=decision.field,
            status="queued",
            phase=f"Proactive self-check detected {defect['kind']}; queued ({decision.rung})",
            request={
                "proactive": True,
                "defectKind": defect["kind"],
                "report": defect["report"],
                "rung": decision.rung,
                "rungReason": decision.reason,
                "rows": defect["rows"],
            },
            created_at=now(),
            updated_at=now(),
        )
        db.add(repair)
        await db.commit()
        active_count += 1
        proposals.append({"id": repair_id, "kind": defect["kind"], "rung": decision.rung, "field": decision.field})
        if enqueue:
            try:
                from app.tasks.code_repair_tasks import run_code_repair
                run_code_repair.apply_async(args=[repair_id], countdown=2)
            except Exception as exc:  # pragma: no cover - broker may be stopped in unit tests
                log.warning("Could not enqueue proactive code repair %s: %s", repair_id, exc)
    return {"checked": True, "defects": defects, "proposals": proposals}
