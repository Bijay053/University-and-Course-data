"""Stage 2 unit tests: generic latest-year selection & universal eligibility rules."""
from __future__ import annotations

import asyncio
from bs4 import BeautifulSoup

from app.services.scraper.application_source import _evaluate
from app.services.scraper.application_terms import (
    select_latest_term_source_safe,
    term_context,
)


def _eval(html: str, values: dict, url: str = "https://www.example.ac.uk/courses/test"):
    root = BeautifulSoup(html, "html.parser")
    return _evaluate(
        root,
        values.get("course_name", "Test Course"),
        url,
        values,
        title_name=values.get("course_name", "Test Course"),
        raw_text=root.get_text(" ", strip=True),
    )


def test_latest_term_detects_slug_year_path_year_and_verbose_year_of_entry_select():
    # 1. Year-suffixed slug upgrade (-2026 -> -2027)
    html_2026 = (
        "<html><body><h1>Accounting BSc (Hons)</h1>"
        "<a href='/courses/accounting-bsc-2026' aria-current='page'>2026/27</a>"
        "<a href='/courses/accounting-bsc-2027'>2027/28</a>"
        "</body></html>"
    )
    html_2027 = (
        "<html><body><h1>Accounting BSc (Hons)</h1>"
        "<a href='/courses/accounting-bsc-2026'>2026/27</a>"
        "<a href='/courses/accounting-bsc-2027' aria-current='page'>2027/28</a>"
        "<p>International fee: £17,700 per year for 2027/28.</p>"
        + (" " * 200)
        + "</body></html>"
    )

    async def fake_read(target_url: str):
        assert target_url.endswith("/courses/accounting-bsc-2027")
        return html_2027.encode(), target_url, {}

    new_html, new_url, ctx = asyncio.run(
        select_latest_term_source_safe(
            html_2026,
            "https://www.example.ac.uk/courses/accounting-bsc-2026",
            fake_read,
        )
    )
    assert new_url.endswith("/courses/accounting-bsc-2027")
    assert ctx["selected"] == "2027"
    assert "17,700" in new_html

    # 2. Verbose "Year of entry" <select> options ("2026/27 entry", "2027/28 entry")
    select_html = (
        "<html><body><label for='yoe'>Year of entry</label>"
        "<select id='yoe' name='entry_year'>"
        "<option value='2026-27' selected>2026/27 entry (September 2026)</option>"
        "<option value='2027-28'>2027/28 entry (September 2027)</option>"
        "</select></body></html>"
    )
    sctx = term_context(select_html, "https://www.example.ac.uk/courses/nursing")
    assert sctx["has_terms"] is True
    assert sctx["selected"] == "2026-27"
    assert "2027-28" in sctx["offered"]
    assert any("entry_year=2027-28" in u for u in sctx["offered"]["2027-28"])


def test_generic_standard_fee_boilerplate_does_not_prove_full_time_or_international():
    html = (
        "<html><body><h1>Advanced Clinical Practice MSc</h1>"
        "<dl><dt>Study mode</dt><dd>Part-time</dd><dt>Location</dt><dd>Main Campus</dd></dl>"
        "<p>The standard tuition fee for full-time international students enrolling on "
        "MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900 per year.</p>"
        "</body></html>"
    )
    res = _eval(
        html,
        {
            "course_name": "Advanced Clinical Practice MSc",
            "course_location": "Main Campus",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 18900.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "intake_months": ["September"],
        },
    )
    assert res["bucket"] == "excluded"
    assert "part_time_only" in res["reason_codes"]


def test_uk_registration_workplace_and_partner_franchise_excluded():
    html_nmc = (
        "<html><body><h1>Community Practitioner Nurse Prescribing</h1>"
        "<p>Applicants must hold current UK professional registration with the NMC "
        "and have employer support and a clinical supervisor in your workplace.</p>"
        "<p>Full-time on campus. International fee £16,000.</p></body></html>"
    )
    res_nmc = _eval(
        html_nmc,
        {
            "course_name": "Community Practitioner Nurse Prescribing",
            "course_location": "Worcester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "international_fee": 16000.0,
            "fee_term": "Annual",
            "currency": "GBP",
            "intake_months": ["September"],
        },
    )
    assert res_nmc["bucket"] == "excluded"
    assert "requires_uk_registration_workplace" in res_nmc["reason_codes"]

    html_partner = (
        "<html><body><h1>Business Management FdA</h1>"
        "<p>Delivered in partnership with a partner college at Birmingham Metropolitan College. "
        "Full-time on campus. Home fee £9,535.</p></body></html>"
    )
    res_partner = _eval(
        html_partner,
        {
            "course_name": "Business Management FdA",
            "course_location": "Birmingham Metropolitan College",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "intake_months": ["September"],
        },
    )
    assert res_partner["bucket"] == "excluded"
    assert "domestic_only" in res_partner["reason_codes"]


def test_tbc_fee_international_course_passes_as_eligible():
    html = (
        "<html><body><h1>Data Science MSc</h1>"
        "<dl>"
        "<dt>Student market</dt><dd>Home and International</dd>"
        "<dt>Study load</dt><dd>Full-time</dd>"
        "<dt>Study mode</dt><dd>On campus</dd>"
        "<dt>Location</dt><dd>Worcester</dd>"
        "<dt>Duration</dt><dd>1 year</dd>"
        "<dt>Start dates</dt><dd>September 2027</dd>"
        "<dt>English language</dt><dd>IELTS 6.5 overall with no element below 5.5</dd>"
        "</dl>"
        "<table><tr><th>International tuition fee</th><td>To be confirmed for 2027/28</td></tr></table>"
        "</body></html>"
    )
    res = _eval(
        html,
        {
            "course_name": "Data Science MSc",
            "course_location": "Worcester",
            "study_mode": "On Campus",
            "study_load": "Full Time",
            "duration": 1.0,
            "duration_term": "Year",
            "international_fee": None,
            "fee_term": "TBC by university",
            "currency": "GBP",
            "fee_year": 2027,
            "intake_months": ["September"],
            "ielts_overall": 6.5,
            "ielts_listening": 5.5,
            "ielts_reading": 5.5,
            "ielts_writing": 5.5,
            "ielts_speaking": 5.5,
        },
    )
    assert res["bucket"] == "staged"
    assert res["reason_codes"] == []
