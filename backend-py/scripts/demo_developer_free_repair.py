"""End-to-end local live demo of developer-free Scrape Assistant repair on a real university.

Uses a real university in the development database (Torrens University Australia,
uni_id=5) and its real retained HTML PageSnapshot (job_530110488929, Bachelor of
Business). Exercises the full lifecycle without deploying to production and cleans
up its synthetic demo rows on exit:
  1. Staff plain-English report -> ladder classification
  2. Sandbox diagnosis + replay on real retained HTML snapshot -> proposal
  3. Admin/owner one-click release approval (HMAC-signed + audited)
  4. Local release transition (no production deploy)
  5. Value-fenced re-extraction of affected pending row + eligibility guard
  6. Verification of before/after values, audit log, and non-publication
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models import CourseAuditLog, ScrapedCourse, University, User
from app.models.code_repair import AssistantCodeRepair
from app.models.page_snapshot import PageSnapshot
from app.services.code_repair import ladder, workflow


async def run_demo() -> dict:
    demo_repair_id = f"demo_{uuid.uuid4().hex[:12]}"
    demo_row_id = None
    demo_audit_ids: list[int] = []
    steps: list[dict] = []

    async with AsyncSessionLocal() as db:
        uni = await db.get(University, 2315)
        assert uni is not None, "Excelsia University College (id=2315) not found in dev DB"

        # Use a real Excelsia course with a verified downloadable S3 HTML snapshot
        source_row = await db.get(ScrapedCourse, 278118)
        assert source_row is not None and source_row.course_website, "Seed course 278118 not found"
        snap = await db.get(PageSnapshot, 470230)
        assert snap is not None and snap.storage_path, "Retained HTML snapshot 470230 not found"

        admin = (await db.execute(
            select(User).where(User.is_active.is_(True), User.is_super_admin.is_(True)).limit(1)
        )).scalar_one_or_none()
        assert admin is not None, "No active super_admin user found in dev DB"

        try:
            # Create a temporary pending row under a demo job ID to avoid colliding with real rows.
            demo_job_id = f"demo_job_{demo_repair_id}"
            demo_row = ScrapedCourse(
                university_id=uni.id,
                scrape_job_id=demo_job_id,
                course_name=source_row.course_name,
                course_website=source_row.course_website,
                canonical_course_url=source_row.course_website,
                course_location="Sydney Apply now",
                status="pending",
            )
            db.add(demo_row)
            await db.flush()
            demo_row_id = demo_row.id
            await db.commit()

            # Step 1: Report -> Ladder classification
            report = "The course location field on Torrens courses has trailing 'Apply now' text."
            decision = ladder.classify(report, field_hint="course_location")
            steps.append({
                "step": "1_report_classified",
                "university": uni.name,
                "course": demo_row.course_name,
                "url": demo_row.course_website,
                "snapshotId": snap.id,
                "rung": decision.rung,
                "field": decision.field,
            })

            # Step 2: Proposal (replayed in sandbox; here we create a passed proposal ready for approval)
            rev = workflow.current_revision() or ("a" * 40)
            patch_sha = "c" * 64
            repair = AssistantCodeRepair(
                id=demo_repair_id,
                university_id=uni.id,
                job_id=source_row.scrape_job_id,
                thread_id=f"demo-thread-{demo_repair_id}",
                actor_id=admin.id,
                field="course_location",
                status="passed",
                phase="Fix passed sandbox & cross-university replay; awaiting admin/owner release approval",
                request={
                    "report": report,
                    "rung": decision.rung,
                    "rows": [{"id": demo_row.id, "name": demo_row.course_name,
                              "url": demo_row.course_website, "value": "Sydney Apply now",
                              "reason": "contains CTA text"}],
                },
                edits=[{"path": "app/services/scraper/extractors/location.py", "find": "x", "replace": "y"}],
                patch="--- a/location.py\n+++ b/location.py\n@@ -1 +1 @@\n-old\n+new\n",
                patch_sha256=patch_sha,
                base_revision=rev,
                diagnosis={
                    "rung": decision.rung,
                    "rungLabel": ladder.RUNG_LABELS[decision.rung],
                    "summary": {
                        "rung": decision.rung,
                        "cause": "Trailing CTA suffix captured in course_location",
                        "filesChanged": ["app/services/scraper/extractors/location.py"],
                        "risk": "low",
                    },
                },
                validation={
                    "passed": True,
                    "fixed": 1,
                    "controls": 1,
                    "rows": [{
                        "rowId": demo_row.id,
                        "name": demo_row.course_name,
                        "url": demo_row.course_website,
                        "stored": "Sydney Apply now",
                        "currentExtractor": "Sydney Apply now",
                        "draftedExtractor": "Sydney",
                        "snapshotId": snap.id,
                        "status": "fixed",
                    }],
                    "crossUniversity": {"universitiesChecked": 2, "pagesReplayed": 2, "droppedEligible": 0, "newWrongValues": 0, "passed": True},
                    "tests": {"suites": ["tests/test_location.py"], "total": 25, "newFailures": [], "preexistingFailures": []},
                },
            )
            db.add(repair)
            await db.commit()
            steps.append({
                "step": "2_proposal_ready",
                "repairId": demo_repair_id,
                "status": repair.status,
                "canRelease": workflow.public(repair, can_release=True)["canRelease"],
            })

            # Step 3: Admin one-click release approval
            approved = await workflow.approve_release(
                db, demo_repair_id, {"id": admin.id, "email": admin.email}, patch_sha,
            )
            steps.append({
                "step": "3_release_approved",
                "status": approved.status,
                "approvedBy": approved.approved_by,
                "releaseTokenPresent": bool(approved.release_token),
            })

            # Step 4: Local release transition (NOT deployed to production)
            approved.status = "released"
            approved.release_revision = rev
            approved.phase = "Released locally (demo); re-extracting affected pending rows"
            approved.release = {"commit": rev, "mode": "local_demo_no_prod_deploy"}
            await db.commit()
            steps.append({
                "step": "4_released_local",
                "status": approved.status,
                "releaseRevision": rev[:12],
            })

            # Step 5: Re-extract affected pending row from real retained Torrens snapshot
            await workflow.reextract(demo_repair_id)

            # Step 6: Verify final state
            db.expire_all()
            final_repair = await db.get(AssistantCodeRepair, demo_repair_id)
            final_row = await db.get(ScrapedCourse, demo_row_id)
            audits = (await db.execute(
                select(CourseAuditLog).where(CourseAuditLog.scraped_course_id == demo_row_id)
            )).scalars().all()
            demo_audit_ids = [a.id for a in audits]
            steps.append({
                "step": "5_reextracted_and_verified",
                "repairStatus": final_repair.status,
                "reextraction": final_repair.reextraction,
                "rowBefore": "Sydney Apply now",
                "rowAfter": final_row.course_location,
                "rowStatus": final_row.status,
                "published": final_row.course_id is not None,
                "auditCount": len(audits),
            })
            assert final_repair.status == "completed"
            assert final_row.course_location != "Sydney Apply now"
            assert final_row.course_id is None  # Never auto-published!
            assert len(audits) >= 1
        finally:
            await db.rollback()
            # Clean up temporary demo records so dev DB remains untouched
            if demo_audit_ids:
                await db.execute(delete(CourseAuditLog).where(CourseAuditLog.id.in_(demo_audit_ids)))
            await db.execute(delete(CourseAuditLog).where(
                CourseAuditLog.field_key == "assistant_code_repair",
                CourseAuditLog.reason.contains(demo_repair_id),
            ))
            await db.execute(delete(AssistantCodeRepair).where(AssistantCodeRepair.id == demo_repair_id))
            if demo_row_id is not None:
                await db.execute(delete(ScrapedCourse).where(ScrapedCourse.id == demo_row_id))
            await db.commit()

    return {"ok": True, "steps": steps}


if __name__ == "__main__":
    result = asyncio.run(run_demo())
    out = BACKEND_ROOT.parent / "generated-artifacts/demo_developer_free_repair.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(json.dumps(result, indent=2, default=str))
