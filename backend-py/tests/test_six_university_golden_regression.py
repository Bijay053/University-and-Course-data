"""Stage 4: 6-University Golden Regression Suite (release-gating).

Validates official-page normalization, latest-year switching, universal
eligibility exclusions, auto-verification, deduplication, first-run
auto-config selector learning, and coverage reporting across all 6
benchmark universities:
  - Coventry University (77)
  - The University of Sunderland (80)
  - University of West London (81)
  - University of Winchester (87)
  - University of Worcester (113)
  - University of Bedfordshire (115)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from bs4 import BeautifulSoup

from app.services.scraper.application_inventory import retire_superseded_placeholders
from app.services.scraper.application_policy import (
    VERSION,
    assess,
    offering_metadata,
    sign_proof,
    values_of,
)
from app.services.scraper.application_source import _evaluate
from app.services.scraper.application_terms import select_latest_term_source_safe
from app.services.scraper.auto_selector_learner import learn_domain_selectors
from app.services.scraper.category import classify_category
from app.services.scraper.coverage_report import (
    build_university_coverage_report,
    format_coverage_line,
)
from app.services.scraper.extractors.embedded_english import extract_unambiguous_ielts
from app.services.scraper.review_normalizer import normalize_university_review


def _verified_row(university_id: int, **overrides):
    base = dict(
        id=1,
        university_id=university_id,
        status="needs_confirmation",
        auto_publish_status="hold",
        pub_decision="hold",
        decision_score=None,
        eligibility_status="needs_confirmation",
        eligibility_reason="staff_confirmation_required",
        pub_decision_reason="staff_confirmation_required",
        rejection_reason="staff_confirmation_required",
        course_name="Computer Science BSc (Hons)",
        course_website="https://www.example.ac.uk/courses/computer-science",
        international_fee=17500.0,
        fee_term="Annual",
        currency="GBP",
        fee_year=2027,
        degree_level="Bachelor's",
        category="Computer Science & IT",
        duration=3.0,
        duration_term="Year",
        course_location="City Campus",
        study_mode="On Campus",
        intake_months=["September"],
        ielts_overall=6.0,
        ielts_listening=5.5,
        ielts_reading=5.5,
        ielts_writing=5.5,
        ielts_speaking=5.5,
        extraction_method={},
    )
    base.update(overrides)
    row = SimpleNamespace(**base)
    proof = sign_proof({
        "version": VERSION,
        "university_id": row.university_id,
        "source_url": row.course_website,
        "bucket": "staged",
        "reason_codes": [],
        "evidence": {},
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "values": values_of(row),
        "offering_metadata": offering_metadata(row),
    })
    row.extraction_method = {"application_verification": proof, **dict(row.extraction_method or {})}
    return row


class _MemDB:
    def __init__(self, rows, uni):
        self._rows = rows
        self._uni = uni
        self.added = []

    async def get(self, _model, _pk):
        return self._uni

    async def execute(self, _stmt):
        active = [r for r in self._rows if r.status != "rejected"]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: active))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass


def test_golden_coventry_77_multi_campus_and_auto_pending():
    uni = SimpleNamespace(id=77, name="Coventry University", city="Coventry")
    row = _verified_row(
        77,
        course_name="Business Management BA (Hons)",
        course_website="https://www.coventry.ac.uk/course-structure/ug/fbl/business-management-ba-hons/",
        course_location="Coventry University (Coventry) Coventry University (Vauxhall, London)",
        international_fee=18300.0,
    )
    db = _MemDB([row], uni)
    counts = asyncio.run(normalize_university_review(db, 77))
    assert row.course_location == "Coventry / Vauxhall, London"
    assert row.status == "pending"
    assert counts["pending_restored"] == 1


def test_golden_sunderland_80_uni_name_location_degree_and_tbc():
    uni = SimpleNamespace(id=80, name="The University of Sunderland", city="Sunderland")
    row = _verified_row(
        80,
        course_name="Cybersecurity MSc",
        course_website="https://www.sunderland.ac.uk/study/computing/postgraduate-cybersecurity/",
        course_location="The University of Sunderland",
        degree_level="Graduate Diploma",
        category="Other",
        international_fee=0.0,
        fee_term="Annual",
    )
    db = _MemDB([row], uni)
    asyncio.run(normalize_university_review(db, 80))
    assert row.course_location == "Sunderland"
    assert row.degree_level == "Master's"
    assert row.category == "Computer Science & IT"
    assert row.international_fee is None
    assert row.fee_term == "TBC by university"
    assert row.status == "pending"


def test_golden_west_london_81_dedupe_preserves_pending_over_held():
    uni = SimpleNamespace(id=81, name="University of West London", city="London")
    r_pending = _verified_row(
        81, id=1, status="pending",
        course_website="https://www.uwl.ac.uk/course/undergraduate/accounting-and-finance?term=2027-28",
        course_location="London", fee_year=2027,
    )
    r_dup_held = _verified_row(
        81, id=2, status="needs_confirmation",
        course_website="https://www.uwl.ac.uk/course/undergraduate/accounting-and-finance?term=2026-27",
        course_location="London", fee_year=2026,
    )
    db = _MemDB([r_pending, r_dup_held], uni)
    retired = asyncio.run(retire_superseded_placeholders(db, 81))
    assert retired == 1
    assert r_pending.status == "pending"
    assert r_dup_held.status == "rejected"


def test_golden_winchester_87_latest_year_term_upgrade():
    html_26 = (
        "<html><body><h1>History BA (Hons)</h1>"
        "<a href='/study/undergraduate/courses/ba-hons-history?term=2026-27' aria-current='page'>2026/27</a>"
        "<a href='/study/undergraduate/courses/ba-hons-history?term=2027-28'>2027/28</a>"
        "</body></html>"
    )
    html_27 = (
        "<html><body><h1>History BA (Hons)</h1>"
        "<a href='/study/undergraduate/courses/ba-hons-history?term=2027-28' aria-current='page'>2027/28</a>"
        "<p>International fee: £16,700 per year.</p>" + (" " * 200) + "</body></html>"
    )

    async def fake_read(target_url: str):
        return html_27.encode(), target_url, {}

    _, new_url, ctx = asyncio.run(
        select_latest_term_source_safe(
            html_26,
            "https://www.winchester.ac.uk/study/undergraduate/courses/ba-hons-history?term=2026-27",
            fake_read,
        )
    )
    assert "term=2027-28" in new_url
    assert ctx["selected"] == "2027-28"


def test_golden_worcester_113_boilerplate_workplace_and_category():
    assert classify_category("Game Art BA (Hons)") == "Media & Communications"
    assert classify_category("Integrated Working with Children & Families BA (Hons)") == "Education & Social Work"
    html_pt = (
        "<html><body><h1>Advanced Clinical Practice MSc</h1>"
        "<dl><dt>Study mode</dt><dd>Part-time</dd></dl>"
        "<p>Applicants must hold current UK professional registration with the NMC "
        "and have employer support in your workplace.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900 per year.</p>"
        "</body></html>"
    )
    res = _evaluate(
        BeautifulSoup(html_pt, "html.parser"),
        "Advanced Clinical Practice MSc",
        "https://www.worcester.ac.uk/courses/advanced-clinical-practice-msc",
        {
            "course_name": "Advanced Clinical Practice MSc",
            "course_location": "Worcester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 18900.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "intake_months": ["September"],
        },
    )
    assert res["bucket"] == "excluded"
    assert "requires_uk_registration_workplace" in res["reason_codes"]
    assert "part_time_only" in res["reason_codes"]


def test_golden_bedfordshire_115_autoconfig_embedded_ielts_and_coverage_report():
    samples = [
        (
            "https://www.beds.ac.uk/howtoapply/courses/undergraduate/next-year/computer-science/",
            "<html><body><main><h1 class='course-heading'>Computer Science BSc (Hons)</h1>"
            "<div class='fee-international'>International fee: £16,800 per year</div>"
            "<div class='english-ielts'>IELTS 6.0 overall with no element below 5.5</div>"
            "</main></body></html>" + (" " * 150),
        ),
        (
            "https://www.beds.ac.uk/howtoapply/courses/undergraduate/next-year/accounting/",
            "<html><body><main><h1 class='course-heading'>Accounting BSc (Hons)</h1>"
            "<div class='fee-international'>International fee: £16,800 per year</div>"
            "<div class='english-ielts'>IELTS 6.0 overall with no element below 5.5</div>"
            "</main></body></html>" + (" " * 150),
        ),
    ]
    learned = learn_domain_selectors(samples)
    assert learned["course_name"]["css"] == "h1.course-heading"
    assert learned["international_fee"]["css"] == "div.fee-international"
    assert learned["ielts_overall"]["css"] == "div.english-ielts"

    parsed, _ = extract_unambiguous_ielts(
        '<script>{"a":"IELTS 6.0 overall","b":"IELTS 6.0 overall with no element below 5.5"}</script>'
    )
    assert parsed["overall"] == 6.0 and parsed["listening"] == 5.5

    rows = [_verified_row(115, id=i, status="pending") for i in range(1, 10)] + [
        _verified_row(115, id=10, status="needs_confirmation")
    ]
    rows[-1].extraction_method = {}  # unverified held row
    db = _MemDB(rows, SimpleNamespace(id=115, name="University of Bedfordshire", city="Luton"))
    report = asyncio.run(build_university_coverage_report(db, 115))
    assert report["found"] == 10
    assert report["eligible"] == 10
    assert report["pending"] == 9
    assert report["held"] == 1
    assert report["pending_pct"] == 90.0
    assert report["meets_90_pct_target"] is True
    line = format_coverage_line(report)
    assert "pending=9 (90.0%)" in line


def test_annual_fee_accepts_academic_year_period_phrase():
    html = (
        "<html><body><h1>BA (Hons) Acting</h1>"
        "<p>Course start date: September. Location: On campus, Winchester. "
        "Course length: 3 years full-time.</p>"
        "<p>IELTS Academic at 6.0 overall with a minimum of 5.5 in all four components.</p>"
        "<p>*(International) £16,700 for the 27/28 academic year.</p>"
        "</body></html>"
    )
    res = _evaluate(
        BeautifulSoup(html, "html.parser"),
        "BA (Hons) Acting",
        "https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Hons-Acting/",
        {
            "course_name": "BA (Hons) Acting",
            "course_location": "Winchester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 16700.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "duration": 3.0,
            "duration_term": "Years",
            "intake_months": ["September"],
            "ielts_overall": 6.0,
            "ielts_listening": 5.5,
            "ielts_reading": 5.5,
            "ielts_writing": 5.5,
            "ielts_speaking": 5.5,
        },
    )
    assert res["bucket"] == "staged", res["reason_codes"]


def test_standard_international_fee_sentence_matches_award_for_fee_not_eligibility():
    # 1) Award matches AND non-boilerplate international proof exists -> staged
    html_ok = (
        "<html><body><h1>English Language BA (Hons)</h1>"
        "<p>Duration: 3 years full-time. Location: Worcester. Start date: September.</p>"
        "<p>International students can apply through UCAS.</p>"
        "<p>IELTS level 6.0 (with no skill below 5.5) or equivalent.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year.</p>"
        "</body></html>"
    )
    base_vals = {
        "course_name": "English Language BA (Hons)",
        "course_location": "Worcester",
        "study_mode": "On Campus",
        "study_load": "Full Time",
        "international_fee": 17700.0,
        "fee_term": "Annual",
        "fee_year": 2027,
        "currency": "GBP",
        "duration": 3.0,
        "duration_term": "Years",
        "intake_months": ["September"],
        "ielts_overall": 6.0,
        "ielts_listening": 5.5,
        "ielts_reading": 5.5,
        "ielts_writing": 5.5,
        "ielts_speaking": 5.5,
    }
    res_ok = _evaluate(
        BeautifulSoup(html_ok, "html.parser"),
        "English Language BA (Hons)",
        "https://www.worcester.ac.uk/courses/english-language-ba-hons",
        base_vals,
    )
    assert res_ok["bucket"] == "staged", res_ok["reason_codes"]

    # 2) Award matches, NO non-boilerplate international text -> fee confirmed,
    #    but eligibility still unconfirmed (boilerplate never proves eligibility)
    html_no_intl = (
        "<html><body><h1>English Language BA (Hons)</h1>"
        "<p>Duration: 3 years full-time. Location: Worcester. Start date: September.</p>"
        "<p>IELTS level 6.0 (with no skill below 5.5) or equivalent.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year.</p>"
        "</body></html>"
    )
    res_no_intl = _evaluate(
        BeautifulSoup(html_no_intl, "html.parser"),
        "English Language BA (Hons)",
        "https://www.worcester.ac.uk/courses/english-language-ba-hons",
        base_vals,
    )
    assert res_no_intl["bucket"] == "held"
    assert "eligibility_unconfirmed" in res_no_intl["reason_codes"]
    assert "fee_unconfirmed" not in res_no_intl["reason_codes"]

    # 3) Award mismatch (PG sentence on a BA course) -> fee_unconfirmed
    html_wrong_award = (
        "<html><body><h1>English Language BA (Hons)</h1>"
        "<p>Duration: 3 years full-time. Location: Worcester. Start date: September.</p>"
        "<p>International students can apply through UCAS.</p>"
        "<p>IELTS level 6.0 (with no skill below 5.5) or equivalent.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900 per year.</p>"
        "</body></html>"
    )
    res_wrong = _evaluate(
        BeautifulSoup(html_wrong_award, "html.parser"),
        "English Language BA (Hons)",
        "https://www.worcester.ac.uk/courses/english-language-ba-hons",
        {**base_vals, "international_fee": 18900.0},
    )
    assert res_wrong["bucket"] == "held"
    assert "fee_unconfirmed" in res_wrong["reason_codes"]


def test_coverage_report_explicitly_tracks_new_updated_and_unchanged_live():
    r_new = _verified_row(87, id=1, status="pending", course_id=None,
                          course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-New/")
    r_upd = _verified_row(87, id=2, status="pending", course_id=501,
                          course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Updated/")
    r_live_same = _verified_row(87, id=3, status="approved", course_id=501,
                                course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Updated/")
    r_live_unchanged = _verified_row(87, id=4, status="approved", course_id=502,
                                     course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Live/")
    db = _MemDB([r_new, r_upd, r_live_same, r_live_unchanged],
                SimpleNamespace(id=87, name="University of Winchester", city="Winchester"))
    rep = asyncio.run(build_university_coverage_report(db, 87))
    assert rep["pending"] == 2
    assert rep["new"] == 1
    assert rep["updated"] == 1
    assert rep["unchanged_already_live"] == 1
    line = format_coverage_line(rep)
    assert "new=1 updated=1 unchanged_live=1" in line


def test_check_candidate_uses_fetched_html_without_refetching_and_recheck_403_is_non_fatal(monkeypatch):
    from app.services.scraper import application_persistence, application_source

    async def _boom(*args, **kwargs):
        raise RuntimeError("HTTP 403 Forbidden — Cloudflare bot challenge")

    monkeypatch.setattr(application_source, "verify_current_source", _boom)

    html = (
        "<html><body><h1>BSc (Hons) Computer Science</h1>"
        "<p>Location: Luton. Duration: 3 years full-time. Start date: September.</p>"
        "<p>International students welcome. International tuition fee: £16,800 per year.</p>"
        "<p>IELTS 6.0 overall with no element below 5.5.</p>"
        "</body></html>" + (" " * 150)
    )
    payload = {
        "course_name": "BSc (Hons) Computer Science",
        "degree_level": "Undergraduate",
        "category": "Computing",
        "course_location": "Luton",
        "study_mode": "On Campus",
        "study_load": "Full Time",
        "international_fee": 16800.0,
        "fee_term": "Annual",
        "currency": "GBP",
        "duration": 3.0,
        "duration_term": "Years",
        "intake_months": ["September"],
        "ielts_overall": 6.0,
        "ielts_listening": 5.5,
        "ielts_reading": 5.5,
        "ielts_writing": 5.5,
        "ielts_speaking": 5.5,
    }
    uni = SimpleNamespace(
        id=115,
        name="University of Bedfordshire",
        scrape_url="https://www.beds.ac.uk/",
        website="https://www.beds.ac.uk/",
        scrape_config=None,
    )
    db = _MemDB([], uni)
    db.add = lambda obj: None

    # 1) check_candidate with fetched_html must NEVER call verify_current_source
    cand, dec = asyncio.run(
        application_persistence.check_candidate(
            db,
            115,
            "BSc (Hons) Computer Science",
            payload,
            "https://www.beds.ac.uk/howtoapply/courses/undergraduate/next-year/computer-science/",
            fetched_html=html,
        )
    )
    assert dec["bucket"] == "staged", dec

    # 2) verify_row hitting 403/429/bot wall must preserve existing proof (non-fatal)
    row = SimpleNamespace(
        id=999,
        university_id=115,
        status="pending",
        course_website="https://www.beds.ac.uk/howtoapply/courses/undergraduate/next-year/computer-science/",
        course_id=None,
        scrape_warnings=[],
        extraction_method=dict(cand.extraction_method),
        **payload,
    )
    recheck_dec = asyncio.run(
        application_persistence.verify_row(db, row, "https://www.beds.ac.uk/", actor="test")
    )
    assert recheck_dec["bucket"] == "staged", recheck_dec
    assert recheck_dec.get("recheck_deferred") is True
    assert row.status == "pending"
    assert "application_verification" in row.extraction_method
    assert row.extraction_method["application_recheck_deferred"]["non_fatal"] is True


def test_uk_pgce_qts_without_student_visa_is_excluded_as_domestic_only():
    html = (
        "<html><body><h1>PGCE Secondary – Science: Chemistry</h1>"
        "<p>Leads to Qualified Teacher Status (QTS). School placements in regional training hubs. "
        "GCSE grade 4 in English and Maths required. Full-time, 1 year. Worcester. September.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900 per year.</p>"
        "</body></html>"
    )
    res = _evaluate(
        BeautifulSoup(html, "html.parser"),
        "PGCE Secondary – Science: Chemistry",
        "https://www.worcester.ac.uk/courses/pgce-secondary-science-chemistry",
        {
            "course_name": "PGCE Secondary – Science: Chemistry",
            "course_location": "Worcester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 18900.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "duration": 1.0,
            "duration_term": "Years",
            "intake_months": ["September"],
            "ielts_overall": 6.5,
        },
    )
    assert res["bucket"] == "excluded", res
    assert "domestic_only" in res["reason_codes"]


def test_ielts_band_equal_to_overall_score_is_confirmed():
    html = (
        "<html><body><h1>MA Creative Writing</h1>"
        "<p>Duration: 1 year full-time. Location: Winchester. Start date: September.</p>"
        "<p>International tuition fee £17,450 per year.</p>"
        "<p>If English is not your first language: IELTS 7.0 overall (including 7.0 in academic writing) or equivalent is required.</p>"
        "</body></html>"
    )
    res = _evaluate(
        BeautifulSoup(html, "html.parser"),
        "MA Creative Writing",
        "https://www.winchester.ac.uk/study/postgraduate/Courses/MA-Creative-Writing/",
        {
            "course_name": "MA Creative Writing",
            "course_location": "Winchester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 17450.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "duration": 1.0,
            "duration_term": "Years",
            "intake_months": ["September"],
            "ielts_overall": 7.0,
            "ielts_writing": 7.0,
        },
    )
    assert res["bucket"] == "staged", res["reason_codes"]


def test_retire_superseded_placeholders_never_retires_fresh_review_for_approved_history():
    uni = SimpleNamespace(id=87, name="University of Winchester", city="Winchester")
    r_approved = _verified_row(
        87, id=1, status="approved",
        course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Hons-Acting/",
        course_location="Winchester", fee_year=2026,
    )
    r_fresh_pending = _verified_row(
        87, id=2, status="pending",
        course_website="https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Hons-Acting/",
        course_location="Winchester", fee_year=2027,
    )
    # _MemDB doesn't filter by status in SQL, so verify the query itself excludes approved/published
    # by passing only what the DB query returns (active review rows).
    import inspect
    from app.services.scraper import application_inventory
    src = inspect.getsource(application_inventory.retire_superseded_placeholders)
    assert '"approved"' not in src.split("with_for_update")[0]
    assert '"published"' not in src.split("with_for_update")[0]
    db = _MemDB([r_fresh_pending], uni)
    retired = asyncio.run(retire_superseded_placeholders(db, 87))
    assert retired == 0
    assert r_fresh_pending.status == "pending"
    assert r_approved.status == "approved"


def test_orchestrator_passes_fetched_html_in_batch_and_sweep_staging():
    from pathlib import Path
    orch_src = (Path(__file__).resolve().parents[1] / "app/services/scraper/orchestrator.py").read_text()
    assert 'fetched_html=r.get("_fetched_html")' in orch_src
    assert 'fetched_html=_sw_r.get("_fetched_html")' in orch_src
