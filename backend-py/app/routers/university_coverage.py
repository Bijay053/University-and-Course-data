"""University official-catalogue coverage endpoint ("coverage: X of Y official courses accounted for")."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db
from app.models import Course, ScrapeRuntimeJob, ScrapedCourse, University
from app.permissions import require_permission
from app.services.scraper.application_policy import EXCLUDED, HOLD, REVIEW

router = APIRouter()


@router.get("/universities/{university_id}/coverage")
async def get_university_coverage(
    university_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    _user=Depends(require_permission("scraping.view")),
):
    uni = await db.get(University, university_id)
    if uni is None:
        raise HTTPException(status_code=404, detail="University not found")

    staged_rows = (await db.execute(
        select(ScrapedCourse.status).where(ScrapedCourse.university_id == university_id)
    )).scalars().all()
    approved_count = len((await db.execute(
        select(Course.id).where(Course.university_id == university_id)
    )).scalars().all())

    counts = {
        "staged": sum(1 for s in staged_rows if s in REVIEW),
        "held": sum(1 for s in staged_rows if s == HOLD),
        "excluded": sum(1 for s in staged_rows if s in (EXCLUDED, "rejected")),
        "approved": approved_count,
    }
    accounted = sum(counts.values())

    latest_job = (await db.execute(
        select(ScrapeRuntimeJob)
        .where(ScrapeRuntimeJob.university_id == university_id)
        .order_by(ScrapeRuntimeJob.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()
    official_total = max(accounted, int(getattr(latest_job, "total_found", 0) or 0))
    return {
        "universityId": university_id,
        "universityName": uni.name,
        "officialTotal": official_total,
        "accountedTotal": accounted,
        "missingTotal": max(0, official_total - accounted),
        "coveragePct": round((100.0 * accounted / official_total), 1) if official_total else None,
        "coverageLabel": f"coverage: {accounted} of {official_total} official courses accounted for",
        "bucketCounts": counts,
    }
