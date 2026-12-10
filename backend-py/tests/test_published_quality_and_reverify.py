"""Tests for latest-term-only publishing, campus-only location normalisation,
degree_level/category gating, and audited bulk published-course re-verification."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.audit import CourseAuditLog
from app.models.course import Course
from app.models.fee import Fee
from app.models.intake import Intake
from app.models.scraped_course import ScrapedCourse
from app.services.scraper.extractors.degree_level import classify_degree_level
from app.services.scraper.extractors.location import _sanitise_for_display, normalize_campus_location
from tests.test_application_eligibility_integration import provider
from tests.test_application_eligibility_policy import HOME, URL, VALUES, candidate, page
from tests.test_scrape_prompt_assistant import assistant_postgres, store  # noqa: F401


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Coventry University (Coventry)", "Coventry"),
        ("CU London (Dagenham, London)", "Dagenham, London"),
        ("Coventry University London (City of London)", "City of London"),
        ("Coventry University (Coventry), CU London (Dagenham, London)", "Coventry, Dagenham, London"),
        ("University of Example (Main Campus)", "Main Campus"),
        ("Worcester", "Worcester"),
        ("Belfast", "Belfast"),
        ("London (Southwark)", "London (Southwark)"),
        ("Coventry University (Full-time)", "Coventry University (Full-time)"),
    ],
)
def test_normalize_campus_location_strips_university_brand_only(raw, expected):
    assert normalize_campus_location(raw) == expected
    if "Full-time" not in raw:
        assert _sanitise_for_display(raw) == expected


@pytest.mark.parametrize(
    "title,expected_level",
    [
        ("BSc (Hons) Sustainability and Environmental Management", "Bachelor's"),
        ("Law with Professional Practice Mlaw", "Master's"),
        ("MLaw with Professional Practice", "Master's"),
        ("Mechatronics for England Htq", "Bachelor's"),
        ("Manufacturing Engineering for England Htq", "Bachelor's"),
    ],
)
def test_degree_level_derives_mlaw_htq_and_bsc(title, expected_level):
    level, _, _ = classify_degree_level(title)
    assert level == expected_level


def test_gate_holds_rows_missing_degree_level_or_category():
    from app.services.scraper.application_policy import publication_block
    from app.services.scraper.application_source import verify_html

    proof = verify_html(
        page(), URL, HOME, {**VALUES, "degree_level": None, "category": None}, university_id=113,
    )
    assert proof["bucket"] == "held"
    assert "degree_level_unconfirmed" in proof["reason_codes"]
    assert "category_unconfirmed" in proof["reason_codes"]

    ok_proof = verify_html(
        page(), URL, HOME, {**VALUES, "degree_level": "Master's", "category": "Computer Science & IT"},
        university_id=113,
    )
    assert ok_proof["bucket"] == "staged"

    row = candidate(proof=ok_proof)
    row.degree_level = None
    row.category = "Computer Science & IT"
    assert publication_block(row) == "degree_level_unconfirmed"
    row.degree_level = "Master's"
    row.category = ""
    assert publication_block(row) == "category_unconfirmed"
    row.category = "Computer Science & IT"
    assert publication_block(row) is None


@pytest.mark.asyncio
async def test_older_term_approval_is_superseded_and_never_overwrites_newer_fee(store):
    from app.services.scraper.application_source import verify_html
    from app.services.scraper.approve_course import approve_scraped_course

    await provider(store)
    p27 = verify_html(
        page(**{"International tuition fee": "GBP 18045 per year (2027)"}),
        URL, HOME, {**VALUES, "international_fee": 18045, "fee_year": 2027,
                    "course_location": "City Campus"},
        university_id=113,
    )
    p26 = verify_html(
        page(**{"International tuition fee": "GBP 17600 per year (2026)"}),
        URL, HOME, {**VALUES, "international_fee": 17600, "fee_year": 2026,
                    "course_location": "City Campus"},
        university_id=113,
    )

    async with store() as db:
        sc27 = ScrapedCourse(
            **{**VALUES, "international_fee": 18045, "fee_year": 2027},
            degree_level="Master's", category="Computer Science & IT",
            university_id=113, scrape_job_id="j27", course_website=URL,
            status="pending", extraction_method={"application_verification": p27},
        )
        sc26 = ScrapedCourse(
            **{**VALUES, "international_fee": 17600, "fee_year": 2026},
            degree_level="Master's", category="Computer Science & IT",
            university_id=113, scrape_job_id="j26", course_website=URL,
            status="pending", extraction_method={"application_verification": p26},
        )
        db.add_all([sc27, sc26])
        await db.commit()

        res27 = await approve_scraped_course(db, sc27, actor="owner")
        assert res27["ok"] is True and not res27.get("superseded")
        cid = res27["course_id"]

        res26 = await approve_scraped_course(db, sc26, actor="owner")
        assert res26["ok"] is True and res26["superseded"] is True
        assert sc26.status == "superseded"

        fees = (await db.execute(select(Fee).where(Fee.course_id == cid))).scalars().all()
        assert [(f.international_fee, f.fee_year) for f in fees] == [(18045.0, 2027)]
        audits = (await db.execute(
            select(CourseAuditLog).where(CourseAuditLog.action == "superseded_older_term_offering")
        )).scalars().all()
        assert len(audits) == 1


@pytest.mark.asyncio
async def test_reverify_published_courses_upgrades_to_latest_term_normalizes_location_and_audits(store, monkeypatch):
    from app.services import official_source_redirects
    from app.services.scraper import published_reverify
    from app.services.scraper.config.schema import DeclarativeFieldRule

    await provider(store)
    url = URL

    def _term_html(term, starts, fee):
        radios = "".join(
            f'<input name="year-of-entry" type="radio" value="{url}?term={t}"'
            f'{" checked" if t == term else ""}><label>{t}</label>'
            for t in ("2026-27", "2027-28")
        )
        return (
            f"<html><body><h1>Law with Professional Practice Mlaw</h1>"
            f"<h3>Start date</h3><p>{starts}</p>"
            f"{radios}"
            f'<div class="feature-box"><h3>Duration</h3><p>4 years full-time</p></div>'
            f"<table><tr><th>Student</th><th>Full-time</th></tr>"
            f"<tr><td>International</td><td>£{fee} per year</td></tr></table>"
            f"</body></html>"
        )

    reader = AsyncMock(side_effect=lambda u, *_: (
        (_term_html("2027-28", "September 2027 November 2027 January 2028", "18,045")
         if "2027-28" in u else _term_html("2026-27", "January 2027 March 2027", "17,600")).encode(),
        u,
        "text/html",
    ))
    monkeypatch.setattr(official_source_redirects, "read_official_source", reader)
    rules = SimpleNamespace(extraction=SimpleNamespace(declarative_rules=[
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time", override=True),
        DeclarativeFieldRule(field="duration", type="heading_sibling",
                             label_regex="^duration\\b", value_regex="\\b\\d+\\s*years?\\b", override=True),
    ]))
    monkeypatch.setattr(published_reverify, "_load_live_uni_config", lambda *a, **kw: rules)

    async with store() as db:
        course = Course(
            university_id=113,
            name="Law with Professional Practice Mlaw",
            course_website=url,
            course_location="Coventry University (Coventry)",
            degree_level=None,
            category=None,
            duration=3.0,
            duration_term="Years",
            status="active",
        )
        db.add(course)
        await db.flush()
        db.add(Fee(course_id=course.id, international_fee=17600.0, fee_year=2026, fee_term="Annual", currency="GBP"))
        db.add(Intake(course_id=course.id, intake_month="January", intake_year=2027))
        await db.commit()
        cid = course.id

    async with store() as db:
        summary = await published_reverify.reverify_published_courses(db, university_id=113, actor="staff:bj")
        assert summary["total"] == 1 and summary["updated"] == 1 and summary["failed"] == 0

    async with store() as db:
        c = await db.get(Course, cid)
        assert c.course_location == "Coventry"
        assert c.degree_level == "Master"
        assert c.category == "Law & Legal Studies"
        assert c.duration == 4.0
        fees = (await db.execute(select(Fee).where(Fee.course_id == cid))).scalars().all()
        assert [(f.international_fee, f.fee_year, f.currency) for f in fees] == [(18045.0, 2027, "GBP")]
        intakes = (await db.execute(select(Intake).where(Intake.course_id == cid).order_by(Intake.id))).scalars().all()
        assert [(i.intake_month, i.intake_year) for i in intakes] == [
            ("September", 2027), ("November", 2027), ("January", 2028),
        ]
        audits = (await db.execute(
            select(CourseAuditLog).where(CourseAuditLog.course_id == cid, CourseAuditLog.action == "published_reverify_latest_term")
        )).scalars().all()
        assert {a.field_key for a in audits} >= {"course_location", "degree_level", "category", "international_fee", "intakes"}
