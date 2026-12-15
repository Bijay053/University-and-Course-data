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


def test_worcester_international_student_guidance_and_winchester_academic_year_fee():
    # 1) Worcester: leftover fee text after boilerplate strip must not short-circuit
    #    course_specific_text international student guidance
    html_w = (
        "<html><body><h1>Theatre, Acting and Performance BA (Hons)</h1>"
        "<p>Duration: 3 years full-time. Location: Worcester. Start date: September.</p>"
        "<p>IELTS level 6.0 (with no skill below 5.5). For country specific information see our international student pages.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year. "
        "Tuition fees are reviewed annually and may increase each year.</p>"
        "</body></html>"
    )
    res_w = _evaluate(
        BeautifulSoup(html_w, "html.parser"),
        "Theatre, Acting and Performance BA (Hons)",
        "https://www.worcester.ac.uk/courses/theatre-acting-and-performance-ba-hons",
        {
            "course_name": "Theatre, Acting and Performance BA (Hons)",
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
        },
    )
    assert res_w["bucket"] == "staged", res_w["reason_codes"]

    # 2) Winchester: "for the 27/28 academic year" confirms Annual fee_term
    html_winch = (
        "<html><body><h1>BA (Hons) Sociology</h1>"
        "<p>Start date: September. Location: On campus, Winchester. 3 years full-time.</p>"
        "<p>International students welcome. IELTS 6.0 overall with 5.5 in all components.</p>"
        "<p>*(International) £16,700 for the 27/28 academic year.</p>"
        "</body></html>"
    )
    res_winch = _evaluate(
        BeautifulSoup(html_winch, "html.parser"),
        "BA (Hons) Sociology",
        "https://www.winchester.ac.uk/study/undergraduate/Courses/BA-Hons-Sociology/",
        {
            "course_name": "BA (Hons) Sociology",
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
    assert res_winch["bucket"] == "staged", res_winch["reason_codes"]


def test_generic_verifier_central_english_award_fee_tbc_and_pgce_exclusion():
    from app.services.scraper.application_source import verify_html

    # 1. Eligible UG course with award-matched standard fee + central English (overall + bands) + central intakes
    course_html = (
        "<html><body><main><h1>Accounting &amp; Finance BSc (Hons)</h1>"
        "<p>Location: City Campus. Study mode: Full-time on campus. Duration: 3 years full-time.</p>"
        "<p>The standard tuition fee for full-time international students enrolling on BA/BSc (Hons) "
        "degrees in the academic year 2027/28 is £17,700 per year.</p>"
        "</main></body></html>"
    )
    central = [
        {
            "kind": "english",
            "url": "https://www.example.ac.uk/international/english-language-requirements",
            "html": (
                "<html><body><main><h2>Undergraduate English language requirements</h2>"
                "<p>Most undergraduate courses require IELTS 6.0 overall with no element below 5.5 "
                "(check the individual course page for exceptions).</p>"
                "<p>Main intake start dates: September and January.</p></main></body></html>"
            ),
        }
    ]
    proof = verify_html(
        course_html,
        "https://www.example.ac.uk/courses/accounting-and-finance",
        "https://www.example.ac.uk",
        {
            "course_name": "Accounting and Finance BSc (Hons)",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "international_fee": 17700.0,
            "currency": "GBP",
            "fee_term": "Annual",
            "fee_year": 2027,
            "duration": 3,
            "duration_term": "Years",
            "ielts_overall": 6.0,
            "ielts_listening": 5.5,
            "ielts_reading": 5.5,
            "ielts_writing": 5.5,
            "ielts_speaking": 5.5,
            "study_mode": "on campus",
            "study_load": "full-time",
            "degree_level": "Bachelor's",
            "category": "Business & Management",
        },
        university_id=113,
        central_sources=central,
    )
    assert proof["bucket"] == "staged", proof["reason_codes"]

    # 2. Eligible course with no published fee passes with fee blank + TBC by university
    tbc_html = (
        "<html><body><main><h1>Data Science MSc</h1>"
        "<p>International students welcome. Full-time on campus at City Campus. "
        "Start date: September. Duration: 1 year full-time. IELTS 6.5 overall with 6.0 in each band.</p>"
        "</main></body></html>"
    )
    proof_tbc = verify_html(
        tbc_html,
        "https://www.example.ac.uk/courses/data-science-msc",
        "https://www.example.ac.uk",
        {
            "course_name": "Data Science MSc",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "international_fee": None,
            "fee_term": "TBC by university",
            "duration": 1,
            "duration_term": "Year",
            "ielts_overall": 6.5,
            "ielts_listening": 6.0,
            "ielts_reading": 6.0,
            "ielts_writing": 6.0,
            "ielts_speaking": 6.0,
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "degree_level": "Master's",
            "category": "Computer Science & IT",
        },
        university_id=80,
    )
    assert proof_tbc["bucket"] == "staged", proof_tbc["reason_codes"]

    # 3. Salaried / School Direct / Assessment Only / iPGCE / home-only PGCEs are excluded,
    #    while full-time on-campus PGCEs with a published international fee (or no home-only restriction) are staged
    pgce_salaried_html = (
        "<html><body><main><h1>School Direct (Salaried) PGCE Primary with QTS</h1>"
        "<p>School-based salaried teacher training with placements across schools leading to Qualified Teacher Status. "
        "Full-time on campus at City Campus. Start: September. Duration: 1 year.</p>"
        "</main></body></html>"
    )
    proof_pgce = verify_html(
        pgce_salaried_html,
        "https://www.example.ac.uk/courses/pgce-primary-salaried",
        "https://www.example.ac.uk",
        {
            "course_name": "School Direct (Salaried) PGCE Primary with QTS",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "duration": 1,
            "duration_term": "Year",
            "study_mode": "On Campus",
            "study_load": "Full Time",
        },
        university_id=113,
    )
    assert proof_pgce["bucket"] == "excluded"
    assert "workplace_based" in proof_pgce["reason_codes"]

    pgce_eligible_html = (
        "<html><body><main><h1>PGCE Secondary Mathematics with QTS</h1>"
        "<p>Location: City Campus. Study mode: Full-time on campus. Start date: September. Duration: 1 year full-time.</p>"
        "<p>Includes school placements leading to Qualified Teacher Status (QTS). "
        "International tuition fee for 2027/28: £18,900 per year for full-time international students. "
        "IELTS 6.5 overall with 6.0 in each band.</p>"
        "</main></body></html>"
    )
    proof_pgce_eligible = verify_html(
        pgce_eligible_html,
        "https://www.example.ac.uk/courses/pgce-secondary-mathematics",
        "https://www.example.ac.uk",
        {
            "course_name": "PGCE Secondary Mathematics with QTS",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "international_fee": 18900.0,
            "currency": "GBP",
            "fee_term": "Annual",
            "fee_year": 2027,
            "duration": 1,
            "duration_term": "Year",
            "ielts_overall": 6.5,
            "ielts_listening": 6.0,
            "ielts_reading": 6.0,
            "ielts_writing": 6.0,
            "ielts_speaking": 6.0,
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "degree_level": "Postgraduate",
            "category": "Education & Teaching",
        },
        university_id=113,
    )
    assert proof_pgce_eligible["bucket"] == "staged", proof_pgce_eligible["reason_codes"]

    pgce_home_only_html = (
        "<html><body><main><h1>PGCE Primary with QTS</h1>"
        "<p>This course is only available to UK home students. "
        "Full-time on campus at City Campus. Start: September. Duration: 1 year.</p>"
        "</main></body></html>"
    )
    proof_pgce_home = verify_html(
        pgce_home_only_html,
        "https://www.example.ac.uk/courses/pgce-primary-home",
        "https://www.example.ac.uk",
        {
            "course_name": "PGCE Primary with QTS",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "duration": 1,
            "duration_term": "Year",
            "study_mode": "On Campus",
            "study_load": "Full Time",
        },
        university_id=113,
    )
    assert proof_pgce_home["bucket"] == "excluded"
    assert "domestic_only" in proof_pgce_home["reason_codes"]

    ipgce_html = (
        "<html><body><main><h1>International PGCE (iPGCE)</h1>"
        "<p>Distance learning teacher training. Duration: 1 year.</p>"
        "</main></body></html>"
    )
    proof_ipgce = verify_html(
        ipgce_html,
        "https://www.example.ac.uk/courses/ipgce",
        "https://www.example.ac.uk",
        {
            "course_name": "International PGCE (iPGCE)",
            "course_location": "Online",
            "intake_months": ["September"],
            "duration": 1,
            "duration_term": "Year",
            "study_mode": "Online",
            "study_load": "Full Time",
        },
        university_id=113,
    )
    assert proof_ipgce["bucket"] == "excluded"
    assert "online_only" in proof_ipgce["reason_codes"]


def test_tbc_fee_normalization_preserves_hmac_proof_and_central_sources_merge(monkeypatch):
    from app.services.scraper import application_persistence as ap
    from app.services.scraper.application_central import verify_central_intakes
    from app.services.scraper.application_policy import apply_policy
    from app.services.scraper.application_source import verify_html

    # 1) TBC-fee course with fee_term=None, international_fee=None: check_candidate
    #    must normalize candidate.fee_term = "TBC by university" AND re-sign proof
    #    so apply_policy passes without offering_changed_since_verification.
    tbc_html = (
        "<html><body><main><h1>Data Science MSc</h1>"
        "<p>International students welcome. Full-time on campus at City Campus. "
        "Start date: September. Duration: 1 year full-time. "
        "IELTS 6.5 overall with 6.0 in each band. Tuition fees to be confirmed.</p>"
        "</main></body></html>" + (" " * 120)
    )
    uni = SimpleNamespace(
        id=9991,
        name="Example University",
        website="https://www.example.ac.uk",
        scrape_url="https://www.example.ac.uk/courses",
        scrape_config={},
    )
    db = _MemDB([], uni)
    cand, decision = asyncio.run(
        ap.check_candidate(
            db,
            9991,
            "Data Science MSc",
            {
                "course_location": "City Campus",
                "intake_months": ["September"],
                "international_fee": None,
                "fee_term": None,
                "duration": 1,
                "duration_term": "Year",
                "ielts_overall": 6.5,
                "ielts_listening": 6.0,
                "ielts_reading": 6.0,
                "ielts_writing": 6.0,
                "ielts_speaking": 6.0,
                "study_mode": "On Campus",
                "study_load": "Full Time",
                "degree_level": "Master's",
                "category": "Computer Science & IT",
            },
            "https://www.example.ac.uk/courses/data-science-msc",
            fetched_html=tbc_html,
        )
    )
    assert decision["bucket"] == "staged", decision
    assert cand.fee_term == "TBC by university"
    recheck = apply_policy(cand)
    assert recheck["bucket"] == "staged", recheck
    assert "offering_changed_since_verification" not in recheck["reason_codes"]

    # 2) _resolve_central_sources merges supplied fees page with configured English page
    ap._CENTRAL_SOURCES_CACHE.pop(9992, None)
    uni_merge = SimpleNamespace(
        id=9992,
        scrape_config={"uniPages": {"requirementsPage": "https://www.example.ac.uk/english"}},
    )
    async def _fake_fetch(u: str) -> str:
        return "<html><body><p>English requirements: IELTS 6.0 overall with 5.5 in each band.</p>" + (" " * 200) + "</body></html>"

    monkeypatch.setattr("app.services.scraper.http_fetcher.fetch_html", _fake_fetch)
    merged = asyncio.run(
        ap._resolve_central_sources(
            uni_merge,
            None,
            supplied=[{"kind": "fees", "url": "https://www.example.ac.uk/fees", "html": "<html>fees" + (" " * 200) + "</html>"}],
        )
    )
    kinds = {s["kind"] for s in merged}
    assert "fees" in kinds and "english" in kinds

    # 3) Implicit TBC fallback must NOT accept amount=None when the page publishes an international fee
    pub_fee_html = (
        "<html><body><main><h1>Accounting BSc (Hons)</h1>"
        "<p>International students welcome. Full-time on campus at City Campus. "
        "Start date: September. Duration: 3 years full-time. IELTS 6.0 overall with 5.5 in all bands.</p>"
        "<p>International tuition fee: £18,500 per year.</p>"
        "</main></body></html>"
    )
    proof_pub = verify_html(
        pub_fee_html,
        "https://www.example.ac.uk/courses/accounting",
        "https://www.example.ac.uk",
        {
            "course_name": "Accounting BSc (Hons)",
            "course_location": "City Campus",
            "intake_months": ["September"],
            "international_fee": None,
            "fee_term": None,
            "duration": 3,
            "duration_term": "Years",
            "ielts_overall": 6.0,
            "ielts_listening": 5.5,
            "ielts_reading": 5.5,
            "ielts_writing": 5.5,
            "ielts_speaking": 5.5,
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "degree_level": "Bachelor's",
            "category": "Business & Management",
        },
        university_id=9991,
    )
    assert proof_pub["bucket"] == "held"
    assert "fee_unconfirmed" in proof_pub["reason_codes"]

    # 4) verify_central_intakes must not match modal verb "may" as the month May
    modal_sources = [{
        "kind": "dates",
        "url": "https://www.example.ac.uk/dates",
        "html": "<html><body><p>Academic year term dates may vary by faculty.</p></body></html>",
    }]
    assert verify_central_intakes(modal_sources, "https://www.example.ac.uk", ["May"]) is None
    real_may_sources = [{
        "kind": "dates",
        "url": "https://www.example.ac.uk/dates",
        "html": "<html><body><p>Main intake start dates: September, January, and May.</p></body></html>",
    }]
    assert verify_central_intakes(real_may_sources, "https://www.example.ac.uk", ["May"]) is not None
