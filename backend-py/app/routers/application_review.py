from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, get_current_user
from app.models import ScrapedCourse, University
from app.permissions import require_permission
from app.services.application_review import list_review
from app.services.scraper.application_policy import HOLD, EXCLUDED, REVIEW, assess
from app.services.scraper.application_persistence import verify_row

router = APIRouter()


class ApplicationReviewRow(BaseModel):
    id: int | None
    name: str | None
    url: str | None
    status: str
    reasonCodes: list[str]
    evidence: dict[str, Any]
    candidateEvidence: list[dict[str, Any]]
    sourceFailure: dict[str, Any] | None


class ApplicationReview(BaseModel):
    rows: list[ApplicationReviewRow]
    total: int
    held: int
    excluded: int
    reasonCounts: dict[str, int]
    catalogueBuckets: dict[str, int] | None
    catalogueUnaccounted: int | None
    verificationComplete: bool


class ApplicationRecheck(BaseModel):
    rowId: int
    status: str
    bucket: str
    reasonCodes: list[str]
    published: bool = False


@router.get("/application-review", response_model=ApplicationReview,
            dependencies=[Depends(require_permission("staged.view"))])
async def application_review(db: Annotated[AsyncSession, Depends(get_db)],
    university_id: int = Query(alias="universityId", gt=0),
    offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    return await list_review(db, university_id, offset=offset, limit=limit)


async def _recheck(row_id, university_id, db, actor, *, confirm=False):
    row = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.id == row_id, ScrapedCourse.university_id == university_id,
        ScrapedCourse.status.in_(REVIEW | {HOLD, EXCLUDED}),
    ).with_for_update())).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "No review row belongs to this university and record")
    uni = await db.get(University, university_id)
    if not uni:
        raise HTTPException(404, "University not found")
    from app.services.eligibility_policy_settings import use_active_policy
    await verify_row(db, row, uni.scrape_url, actor=str(actor["id"]))
    async with use_active_policy(db):
        decision = assess(row)
    if confirm:
        if decision["bucket"] != "staged":
            await db.commit()
            raise HTTPException(409, {
                "message": "Current official evidence does not confirm this complete eligible offering",
                "reasonCodes": decision["reason_codes"],
            })
        from app.models import CourseAuditLog
        db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
            action="staff_confirmed_eligible_offering", old_value=row.status,
            new_value="pending", reason="Complete current official offering verified; not approved or published",
            actor=str(actor["id"])))
        row.status, row.auto_publish_status = "pending", "review"
        row.pub_decision, row.pub_decision_reason = "needs_review", "Staff confirmed current eligible offering"
        row.eligibility_status, row.eligibility_reason, row.rejection_reason = "eligible", None, None
        row.extraction_method = {**(row.extraction_method or {}), "application_eligibility": decision}
    await db.commit()
    effective = (row.extraction_method or {}).get("application_eligibility", decision)
    return {"rowId": row.id, "status": row.status, "bucket": effective["bucket"],
            "reasonCodes": effective["reason_codes"], "published": False}


@router.post("/application-review/{row_id}/recheck", response_model=ApplicationRecheck,
             dependencies=[Depends(require_permission("scraping.trigger"))])
async def recheck_application(row_id: int, db: Annotated[AsyncSession, Depends(get_db)],
    actor: Annotated[dict, Depends(get_current_user)], university_id: int = Query(alias="universityId", gt=0)):
    return await _recheck(row_id, university_id, db, actor)


@router.post("/application-review/{row_id}/confirm", response_model=ApplicationRecheck,
             dependencies=[Depends(require_permission("staged.approve"))])
async def confirm_application(row_id: int, db: Annotated[AsyncSession, Depends(get_db)],
    actor: Annotated[dict, Depends(get_current_user)], university_id: int = Query(alias="universityId", gt=0)):
    return await _recheck(row_id, university_id, db, actor, confirm=True)
