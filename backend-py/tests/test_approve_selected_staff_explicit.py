"""Unit tests for POST /api/scrape/staged/approve-selected staff_explicit_approval & failure reporting."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.routers import staged_selected_approval as route
from app.services.scraper.approve_course import ApprovalValidationError


@pytest.mark.asyncio
async def test_approve_selected_passes_staff_explicit_approval_and_reports_skipped(monkeypatch):
    # Row 1: pending row with stale verification receipt -> should pass staff_explicit_approval=True
    pending_row = SimpleNamespace(
        id=101,
        university_id=113,
        scrape_job_id="job_old",
        status="pending",
        course_name="History MRes",
        course_website="https://www.worcester.ac.uk/courses/history-mres",
        degree_level="Master",
        international_fee=18900.0,
        has_central_fee_page=False,
        ielts_overall=6.5,
        pte_overall=None,
        toefl_overall=None,
        cambridge_overall=None,
        duolingo_overall=None,
        duration=1,
        intake_months=["September"],
        study_mode="On Campus",
        study_load="Full Time",
        extraction_method={},
    )
    # Row 2: excluded row -> must remain blocked and appear in failed with courseName + error + skippedCount
    excluded_row = SimpleNamespace(
        id=102,
        university_id=113,
        scrape_job_id="job_old",
        status="excluded",
        course_name="Musical Theatre BA (Hons)",
        course_website="https://www.worcester.ac.uk/courses/musical-theatre-ba-hons",
        extraction_method={},
    )

    rows_by_id = {101: pending_row, 102: excluded_row}

    # Build a minimal AsyncSession mock
    call_state = {"id": None}

    async def fake_execute(stmt, params=None):
        sql = str(stmt)
        res = MagicMock()
        if "pg_advisory_xact_lock" in sql:
            return res
        if "scraped_courses.university_id" in sql and "scraped_courses.course_name" not in sql:
            # First scalar lookup for university_id
            sid = list(stmt.compile().params.values())[0]
            call_state["id"] = sid
            r = rows_by_id.get(sid)
            res.scalar_one_or_none.return_value = r.university_id if r else None
            return res
        sid = list(stmt.compile().params.values())[0]
        res.scalar_one_or_none.return_value = rows_by_id.get(sid)
        return res

    db = SimpleNamespace(
        execute=AsyncMock(side_effect=fake_execute),
        get=AsyncMock(side_effect=lambda model, cid: rows_by_id.get(cid)),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )

    captured_kwargs = {}

    async def fake_approve(db_arg, child, **kwargs):
        captured_kwargs.update(kwargs)
        return {"course_id": 999}

    monkeypatch.setattr(route, "approve_scraped_course", fake_approve)
    monkeypatch.setattr(route, "unresolved_fee_selection", lambda child: False)
    monkeypatch.setattr(
        "app.services.scraper.ulaw_qualifications.SelectedQualificationProof",
        lambda _db: SimpleNamespace(close=lambda: None),
    )

    out = await route.approve_selected(
        route.ApproveSelectedBody(courseIds=[101, 102], force=False),
        db,
        {"email": "bj@example.com"},
    )

    assert captured_kwargs.get("staff_explicit_approval") is True
    assert out["approvedIds"] == [101]
    assert out["approvedCount"] == 1
    assert out["skippedCount"] == 1
    assert out["attempted"] == 2
    assert len(out["failed"]) == 1
    assert out["failed"][0]["id"] == 102
    assert out["failed"][0]["courseName"] == "Musical Theatre BA (Hons)"
    assert "Only pending courses can be approved" in out["failed"][0]["error"]
