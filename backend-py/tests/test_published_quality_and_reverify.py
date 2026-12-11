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


def test_one_year_pg_single_amount_international_cell_passes_fee_gate():
    from app.services.scraper.application_source import verify_html

    pg_html = page(**{
        "Duration": "1 year full-time",
        "International tuition fee": "",
    }) + (
        '<table><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr>'
        '<tr><td>International</td><td class="Fees-International-FullTime">£21,300</td><td>Not available</td></tr></table>'
    )
    ev = [{
        "field_key": "international_fee",
        "value": 21300.0,
        "snippet": "International £21,300",
        "source_url": URL,
        "method": "yaml_declarative:table_row",
        "selected": True,
        "decision_status": "selected",
    }]
    proof = verify_html(
        pg_html, URL, HOME,
        {**VALUES, "international_fee": 21300.0, "currency": "GBP", "fee_term": "Annual",
         "duration": 1.0, "duration_term": "Years",
         "degree_level": "Master's", "category": "Business & Management"},
        university_id=113, candidate_evidence=ev,
    )
    assert proof["bucket"] == "staged", proof


def test_parse_fee_ignores_academic_year_and_respects_year_labels_in_cell():
    from app.services.scraper.config.schema import DeclarativeFieldRule
    from app.services.scraper.extractors.declarative_yaml import (
        _parse_fee,
        apply_declarative_rules,
        is_tbc_fee_text,
    )

    # Exact Coventry course 15533 cell text on ?term=2027-28:
    cell = "2027/28 fees TBC 2026/27 fees: £20,800 per year £21,300 per year"

    # For target 2027-28, the 2027/28 segment says TBC -> MUST NOT borrow 2026/27's £20,800!
    assert _parse_fee(cell, f"International {cell}", target_year="2027-28") == (None, None, None)
    assert is_tbc_fee_text(cell, target_year="2027-28")

    # For target 2026-27, the 2026/27 segment has £20,800 per year -> extracts 20800.0 GBP Annual.
    assert _parse_fee(cell, f"International {cell}", target_year="2026-27") == (20800.0, "GBP", "Annual")
    assert not is_tbc_fee_text(cell, target_year="2026-27")

    # End-to-end declarative rule on ?term=2027-28 sets international_fee=None and fee_term='TBC by university'.
    html_27 = (
        "<html><body><table><tr><th>Student</th><th>Full-time</th></tr>"
        f"<tr><td>International</td><td>{cell}</td></tr></table></body></html>"
    )
    payload, ev = {}, []
    apply_declarative_rules(html_27, URL + "?term=2027-28", payload, ev, [
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time", override=True),
    ])
    assert payload["international_fee"] is None
    assert payload["fee_term"] == "TBC by university"
    assert payload["fee_year"] == "2027-28"

    # Even when a YAML rule supplies value_regex="£[\\d,]+" (stripping year labels from span),
    # year labels in the full cell snippet still prevent borrowing 2026/27's £20,800 for 2027-28.
    payload2, ev2 = {}, []
    apply_declarative_rules(html_27, URL + "?term=2027-28", payload2, ev2, [
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time",
                             value_regex=r"£[\d,]+", override=True),
    ])
    assert payload2["international_fee"] is None
    assert payload2["fee_term"] == "TBC by university"
    assert payload2["fee_year"] == "2027-28"

    # Standalone TBC checks
    tbc_only = "2027/28 fees TBC"
    assert _parse_fee(tbc_only, f"International {tbc_only}") == (None, None, None)
    assert is_tbc_fee_text(tbc_only)
    assert is_tbc_fee_text("TBC per year")
    assert not is_tbc_fee_text("Not available")


def test_tbc_official_fee_is_publishable_with_blank_fee_while_other_fields_stay_strict():
    from app.services.scraper.application_source import verify_html
    from app.services.scraper.config.schema import DeclarativeFieldRule
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

    tbc_html = page(**{"International tuition fee": ""}) + (
        '<table><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr>'
        '<tr><td>International</td><td class="Fees-International-FullTime">TBC per year</td><td>Not available</td></tr></table>'
    )
    payload, ev = {}, []
    updated = apply_declarative_rules(tbc_html, URL, payload, ev, [
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time", override=True),
    ])
    assert "international_fee" in updated
    assert payload["international_fee"] is None
    assert payload["fee_term"] == "TBC by university"

    proof = verify_html(
        tbc_html, URL, HOME,
        {**VALUES, "international_fee": None, "fee_term": "TBC by university",
         "degree_level": "Master's", "category": "Arts & Humanities"},
        university_id=113, candidate_evidence=ev,
    )
    assert proof["bucket"] == "staged", proof

    # Other required fields stay strict even when fee is TBC.
    strict_proof = verify_html(
        tbc_html, URL, HOME,
        {**VALUES, "international_fee": None, "fee_term": "TBC by university",
         "ielts_overall": None, "degree_level": "Master's", "category": "Arts & Humanities"},
        university_id=113, candidate_evidence=ev,
    )
    assert strict_proof["bucket"] == "held"
    assert "english_unconfirmed" in strict_proof["reason_codes"]


def test_assistant_bulk_value_replace_yaml_normalize_campus_and_no_multi_issue_misroute():
    from app.services import assistant_name_cleanup, assistant_staff_values
    from app.services.scraper.config.schema import DeclarativeFieldRule

    req1 = assistant_staff_values.parse(
        'Set course location to "Coventry" for the pending rows that say "Coventry University (Coventry)"'
    )
    assert req1 is not None and not req1.error
    assert req1.values == {"course_location": "Coventry"}
    assert req1.match_old_values == {"course_location": "Coventry University (Coventry)"}
    assert req1.review_only is True and req1.all_courses is True

    req2 = assistant_staff_values.parse(
        'Replace "Coventry University (Coventry)" with "Coventry" in course location for all pending rows'
    )
    assert req2 is not None and not req2.error
    assert req2.values == {"course_location": "Coventry"}
    assert req2.match_old_values == {"course_location": "Coventry University (Coventry)"}

    req3 = assistant_staff_values.parse(
        'Set course location from "Coventry University (Coventry)" to "Coventry" for all pending rows'
    )
    assert req3 is not None and not req3.error
    assert req3.values == {"course_location": "Coventry"}
    assert req3.match_old_values == {"course_location": "Coventry University (Coventry)"}

    req4 = assistant_staff_values.parse(
        'In course location, change "Coventry University (Coventry)" to "Coventry" on pending rows'
    )
    assert req4 is not None and not req4.error
    assert req4.values == {"course_location": "Coventry"}
    assert req4.match_old_values == {"course_location": "Coventry University (Coventry)"}

    # Drafting prompt must teach the YAML config-repair agent about normalize_campus.
    from app.services.code_repair.drafting import SYSTEM as DRAFTING_SYSTEM
    assert "normalize_campus: true" in DRAFTING_SYSTEM

    # Multi-issue prompt mentioning names/intakes alongside location/fees must NOT route to intake-suffix cleanup.
    assert not assistant_name_cleanup.requested(
        "Remove the university name from course location, fix the 2027-28 fees and intakes, and update the YAML rule"
    )
    # Pure intake-date suffix cleanup prompt still routes normally.
    assert assistant_name_cleanup.requested(
        "Remove intake dates from all pending course names"
    )

    rule = DeclarativeFieldRule(
        field="course_location", type="key_value", label_regex="^Location", normalize_campus=True,
    )
    assert rule.normalize_campus is True


@pytest.mark.asyncio
async def test_edit_staged_course_allows_needs_confirmation_and_held_without_approving():
    from fastapi import HTTPException
    from app.routers.scrape import staged_update

    class _FakeDB:
        def __init__(self, row):
            self.row = row
            self.committed = False

        async def get(self, model, pk):
            if model.__name__ == "ScrapedCourse" and pk == self.row.id:
                return self.row
            return None

        async def commit(self):
            self.committed = True

        async def refresh(self, obj):
            pass

    for st in ("needs_confirmation", "held"):
        sc = ScrapedCourse(
            id=62632,
            university_id=77,
            scrape_job_id="job-1",
            course_name="BSc (Hons) Psychology",
            course_website=URL,
            status=st,
            ielts_overall=6.0,
            ielts_listening=None,
            ielts_reading=None,
            ielts_writing=None,
            ielts_speaking=None,
            extraction_method={},
        )
        db = _FakeDB(sc)
        res = await staged_update(
            62632,
            db=db,
            body={"ieltsListening": 5.5, "ieltsReading": 5.5, "ieltsWriting": 5.5, "ieltsSpeaking": 5.5},
        )
        assert res["success"] is True
        assert db.committed is True
        assert sc.status == st  # stays unapproved
        assert (sc.ielts_listening, sc.ielts_reading, sc.ielts_writing, sc.ielts_speaking) == (5.5, 5.5, 5.5, 5.5)

    # Excluded/rejected rows still return 400.
    sc_ex = ScrapedCourse(
        id=62633, university_id=77, scrape_job_id="job-1",
        course_name="Excluded Course", course_website=URL, status="excluded",
    )
    with pytest.raises(HTTPException) as exc:
        await staged_update(62633, db=_FakeDB(sc_ex), body={"ieltsListening": 5.5})
    assert exc.value.status_code == 400


def test_ielts_band_extractor_declarative_rules_ladder_and_bulk_edit():
    from app.services import assistant_staff_values
    from app.services.code_repair import ladder
    from app.services.scraper.config.schema import DeclarativeFieldRule
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules
    from app.services.scraper.extractors.english_test import _ielts as extract_ielts

    # 1. Shared extractor parses "no component part lower than 5.5" and "at least 5.5 in each component",
    #    while overall-only pages leave bands empty.
    r1 = extract_ielts("IELTS of 6.0 overall (with no component part lower than 5.5)")
    assert r1 == {"overall": 6.0, "listening": 5.5, "reading": 5.5, "writing": 5.5, "speaking": 5.5}
    r1b = extract_ielts("IELTS: 6.0 overall (with no component part lower than 5.5)")
    assert r1b == {"overall": 6.0, "listening": 5.5, "reading": 5.5, "writing": 5.5, "speaking": 5.5}
    r2 = extract_ielts("IELTS 6.5 overall with at least 6.0 in each component")
    assert r2["overall"] == 6.5 and r2["listening"] == 6.0 and r2["speaking"] == 6.0
    r3 = extract_ielts("IELTS 6.0 overall required.")
    assert r3["overall"] == 6.0 and r3.get("listening") is None

    # 2. Declarative ielts_bands rule populates all 4 bands for both phrasings, and leaves overall-only empty.
    rule = DeclarativeFieldRule(field="ielts_bands", type="heading_sibling", label_regex="^English", override=True)
    for txt, expected in (
        ("IELTS of 6.0 overall (with no component part lower than 5.5)", 5.5),
        ("IELTS 6.5 overall with at least 6.0 in each component", 6.0),
        ("IELTS 6.5 overall", None),
    ):
        html = f"<html><body><h3>English language requirements</h3><p>{txt}</p></body></html>"
        payload, ev = {}, []
        apply_declarative_rules(html, URL, payload, ev, [rule])
        if expected is None:
            assert "ielts_listening" not in payload
        else:
            for col in ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                assert payload[col] == expected

    # 3. Ladder routes IELTS band config-repair prompts to config_repair (not repair_catalogue).
    ld = ladder.classify(
        'Add a declarative IELTS band rule for "no component part lower than 5.5" so ielts_listening/reading/writing/speaking are populated'
    )
    assert ld.rung == "config_repair"

    # 4. Staff bulk-edit supports IELTS overall + 4 bands (including missing/empty -> 5.5 and old -> new).
    b1 = assistant_staff_values.parse("Set IELTS bands to 5.5 for all pending rows where IELTS bands is empty")
    assert b1 is not None and not b1.error
    assert b1.values == {"ielts_listening": 5.5, "ielts_reading": 5.5, "ielts_writing": 5.5, "ielts_speaking": 5.5}
    assert b1.missing_only == {"ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"}

    b2 = assistant_staff_values.parse("Replace 6.0 with 6.5 in IELTS overall for all pending rows")
    assert b2 is not None and not b2.error
    assert b2.values == {"ielts_overall": 6.5}
    assert b2.match_old_values == {"ielts_overall": 6.0}


def test_data_quality_penalizes_empty_ielts_bands_null_study_load_mode_and_category_other():
    from app.routers.scrape import _score_quality_rows

    base = {
        "id": 1, "course_name": "BSc (Hons) Psychology", "international_fee": 18300,
        "fee_term": "Annual", "currency": "GBP", "fee_year": "2027-28",
        "ielts_overall": 6.0, "ielts_listening": 5.5, "ielts_reading": 5.5,
        "ielts_writing": 5.5, "ielts_speaking": 5.5,
        "pte_overall": None, "toefl_overall": None, "cambridge_overall": None, "duolingo_overall": None,
        "study_mode": "On Campus", "study_load": "Full Time", "degree_level": "Bachelor",
        "category": "Health & Medicine", "course_location": "Coventry",
        "intake_months": ["September"], "duration": 3, "duration_term": "Years",
        "course_website": URL, "extraction_method": {},
    }
    perfect = _score_quality_rows([base])["courses"][0]
    assert perfect["score"] == 100 and perfect["tier"] == "good"

    # Empty IELTS bands lowers score below 100.
    no_bands = {**base, "id": 2, "ielts_listening": None, "ielts_reading": None, "ielts_writing": None, "ielts_speaking": None}
    q_bands = _score_quality_rows([no_bands])["courses"][0]
    assert q_bands["score"] < 100
    assert any(i["code"] == "missing_ielts_bands" for i in q_bands["issues"])

    # Null study_load and study_mode drops score to Needs Review (<85).
    no_load_mode = {**base, "id": 3, "study_mode": None, "study_load": None}
    q_lm = _score_quality_rows([no_load_mode])["courses"][0]
    assert q_lm["score"] < 85 and q_lm["tier"] == "review"

    # Category "Other" lowers score below 100.
    cat_other = {**base, "id": 4, "category": "Other"}
    q_cat = _score_quality_rows([cat_other])["courses"][0]
    assert q_cat["score"] < 100
    assert any(i["code"] == "generic_or_missing_category" for i in q_cat["issues"])


def test_term_table_row_fee_evidence_staff_verified_fee_and_unpublished_tbc_rule():
    from app.services.scraper.application_source import verify_html

    # 1. Row-oriented International / Full-time table cell (e.g. td.Fees-International-FullTime)
    #    satisfies the fee gate on ?term=2027-28 pages without needing a declarative rule.
    tbl_html = page(**{"International tuition fee": ""}).replace(
        "</main>",
        '<table><thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>'
        '<tbody><tr><td>UK</td><td>£9,535 per year</td><td>Not available</td></tr>'
        '<tr><td>International</td><td class="Fees-International-FullTime">£21,300 per year</td><td>Not available</td></tr>'
        '</tbody></table></main>',
    )
    proof1 = verify_html(
        tbl_html, URL, HOME,
        {**VALUES, "international_fee": 21300, "currency": "GBP", "fee_term": "Annual",
         "fee_year": 2027, "degree_level": "Bachelor", "category": "Architecture & Built Environment"},
        university_id=77,
    )
    assert proof1["bucket"] == "staged", proof1

    # 2. Staff-verified fee (PUT by admin with official course URL) satisfies the fee gate.
    no_fee_html = page(**{"International tuition fee": ""})
    proof2 = verify_html(
        no_fee_html, URL, HOME,
        {**VALUES, "international_fee": 19980, "currency": "GBP", "fee_term": "Annual",
         "fee_year": 2027, "degree_level": "Master's", "category": "Law"},
        university_id=77,
        staff_verified_fee=True,
    )
    assert proof2["bucket"] == "staged", proof2

    # 3. BJ's rule: eligible international full-time on-campus course with TBC/unpublished fee passes
    #    with fee blank and fee_term="TBC by university".
    tbc_html = page(**{"International tuition fee": ""}).replace(
        "</main>",
        '<table><thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>'
        '<tbody><tr><td>International</td><td class="Fees-International-FullTime">Not yet published</td><td>Not available</td></tr>'
        '</tbody></table></main>',
    )
    proof3 = verify_html(
        tbc_html, URL, HOME,
        {**VALUES, "international_fee": None, "fee_term": "TBC by university",
         "fee_year": 2027, "degree_level": "Bachelor", "category": "Business & Management"},
        university_id=77,
    )
    assert proof3["bucket"] == "staged", proof3


def test_generic_multi_amount_fee_table_selection_and_ielts_band_phrases():
    from app.services.scraper.extractors.fee import select_main_tuition_from_cell
    from app.services.scraper.extractors.english_test import _ielts
    from app.services.scraper.application_source import verify_html
    from app.services.scraper.guards import should_stage_course

    # Multi-amount cell with placement fee + main tuition
    amt, cur, term = select_main_tuition_from_cell(
        "Placement year £1,800; Full-time tuition £18,300 per year",
        course_name="BSc (Hons) Computer Science",
    )
    assert amt == 18300.0 and cur == "GBP" and term == "Annual"

    # Multi-amount cell with MBA / PGDip / PGCert list
    amt_mba, cur_mba, _ = select_main_tuition_from_cell(
        "PGCert £6,660 | PGDip £13,320 | MBA £19,980 full-time",
        course_name="Global Business MBA",
    )
    assert amt_mba == 19980.0 and cur_mba == "GBP"

    amt_pgdip, _, _ = select_main_tuition_from_cell(
        "MBA £19,980 | PGDip £13,320 | PGCert £6,660",
        course_name="Global Business PGDip",
    )
    assert amt_pgdip == 13320.0

    # Generic IELTS band phrases
    for phrase in (
        "IELTS 6.0 overall with no component lower than 5.5",
        "IELTS 6.5 overall with at least 6.0 in each",
        "IELTS 6.5 overall with a minimum of 5.5 in each element",
    ):
        res = _ielts(phrase)
        assert res is not None, phrase
        assert res["listening"] == res["reading"] == res["writing"] == res["speaking"]
        assert res["listening"] in (5.5, 6.0), (phrase, res)

    # Verification accepts "no component lower than 5.5" and "at least 5.5 in each"
    for eng_text in (
        "IELTS 6.5 overall with no component lower than 5.5",
        "IELTS 6.5 overall with at least 5.5 in each",
        "IELTS 6.5 overall with a minimum of 5.5 in each component",
    ):
        p = verify_html(
            page(IELTS=eng_text), URL, HOME,
            {**VALUES, "ielts_overall": 6.5, "ielts_listening": 5.5, "ielts_reading": 5.5,
             "ielts_writing": 5.5, "ielts_speaking": 5.5,
             "degree_level": "Master's", "category": "Computer Science & IT"},
            university_id=113,
        )
        assert p["bucket"] == "staged", (eng_text, p)

    # TBC rule in staging guard (should_stage_course)
    ok, reason = should_stage_course(
        "BSc (Hons) Cyber Security",
        {"course_name": "BSc (Hons) Cyber Security", "international_fee": None,
         "fee_term": "TBC by university", "study_mode": "On Campus", "study_load": "Full Time"},
        source_url="https://www.example.ac.uk/courses/cyber-security",
    )
    assert ok is True and reason == "accepted"

    # Domestic-only fee table still rejected even if fee_term is TBC
    ok2, reason2 = should_stage_course(
        "BSc (Hons) Cyber Security",
        {"course_name": "BSc (Hons) Cyber Security", "international_fee": None,
         "fee_term": "TBC by university", "fee_table_confirmed_no_international": True},
        source_url="https://www.example.ac.uk/courses/cyber-security",
    )
    assert ok2 is False and reason2 == "no_international_fee"


@pytest.mark.asyncio
async def test_latest_term_source_safe_upgrades_query_and_path_variants():
    from app.services.scraper.application_terms import select_latest_term_source_safe

    html_2026 = (
        '<html><body><main><h1>Computing BSc</h1>'
        '<select name="term"><option value="2026-27" selected>2026-27</option>'
        '<option value="2027-28">2027-28</option></select>'
        '<dl><dt>Start dates</dt><dd>September 2026</dd></dl></main></body></html>'
    )
    html_2027 = (
        '<html><body><main><h1>Computing BSc</h1>'
        '<select name="term"><option value="2026-27">2026-27</option>'
        '<option value="2027-28" selected>2027-28</option></select>'
        '<dl><dt>Start dates</dt><dd>September 2027, January 2028</dd></dl>'
        + (" " * 200) + '</main></body></html>'
    )

    async def fake_read(target_url: str):
        assert "term=2027-28" in target_url
        return html_2027.encode("utf-8"), target_url, {}

    out_html, out_url, ctx = await select_latest_term_source_safe(
        html_2026, "https://www.example.ac.uk/courses/computing?term=2026-27", fake_read
    )
    assert "term=2027-28" in out_url
    assert ctx["selected"] == "2027-28"
    assert "September 2027" in out_html
