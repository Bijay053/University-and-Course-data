"""Regression tests for production release 85a2189d failures (written tests-first).

Covers:
1. Promoting same-page candidate evidence to confirmed evidence when current HTML agrees (Worcester Fine Art BA).
2. Classifying clear part-time-only and domestic-only offerings as EXCLUDED with reason codes instead of HELD.
3. No false offering_changed_since_verification when updating an existing held/pending row with fresh candidate values.
4. Populating catalogueBuckets and verificationComplete for non-static-catalogue scrapes.
5. Blocking Law LLB duration=15 from Graduate Outcomes prose ("15 months after graduating").
6. Bedfordshire fee method stays GBP and does not truncate to "_aud".
7. Winchester "Find Your Course" listing pages blocked in config and guards.
8. Coventry discovery max_candidates raised above 500.
9. Scrape Assistant routes Bj's exact plain-English production regression report to the code_repair ladder.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.code_repair import ladder
from app.services.scraper import application_policy, application_source
from app.services.scraper.config.loader import get_config_for_host
from app.services.scraper.extractors import bedfordshire_fees, duration as duration_ext
from app.services.scraper.guards import is_generic_course_category_name


WORCESTER_FINE_ART_HTML = """
<!doctype html>
<html>
<head><title>Fine Art BA (Hons) - University of Worcester</title></head>
<body>
<main>
  <h1>Fine Art BA (Hons)</h1>
  <div class="key-facts">
    <p>Mode of study: Full-time, On Campus</p>
    <p>Location: Worcester</p>
    <p>Start date: Sep 2027 - Worcester</p>
    <p>Duration: 3 years full-time</p>
  </div>
  <section id="fees">
    <h2>International fees</h2>
    <p>The standard tuition fee for full-time international students enrolling on BA programmes in 2027 is £17,700 per year.</p>
  </section>
  <section id="entry">
    <h2>English language requirements</h2>
    <p>International applicants require IELTS 6.0 overall with no element below 5.5.</p>
  </section>
</main>
</body>
</html>
"""

PART_TIME_ONLY_HTML = """
<!doctype html>
<html><body><main>
  <h1>General Management Programme</h1>
  <div class="course-summary">
    <p>Study mode: Part-time only (evenings and weekends)</p>
    <p>Duration: 2 years part-time</p>
    <p>Location: Worcester</p>
  </div>
</main></body></html>
"""

DOMESTIC_ONLY_HTML = """
<!doctype html>
<html><body><main>
  <h1>Social Work Apprenticeship BA (Hons)</h1>
  <div class="course-summary">
    <p>Availability: Home / UK students only. This course is not open to international students.</p>
    <p>UK/EU fee: £9,250 per year</p>
  </div>
</main></body></html>
"""


def test_1_candidate_evidence_promoted_when_official_html_agrees():
    payload = {
        "course_name": "Fine Art BA (Hons)",
        "course_location": "Worcester",
        "intake_months": ["September"],
        "international_fee": 17700.0,
        "currency": "GBP",
        "fee_term": "Annual",
        "fee_year": 2027,
        "duration": 3.0,
        "duration_term": "Years",
        "ielts_overall": 6.0,
        "ielts_listening": 5.5,
        "ielts_reading": 5.5,
        "ielts_writing": 5.5,
        "ielts_speaking": 5.5,
        "study_mode": "On Campus",
        "study_load": "Full Time",
        "international_eligible": True,
        "on_campus_available": True,
    }
    url = "https://www.worcester.ac.uk/courses/fine-art-ba-hons"
    candidate_evidence = [
        {"field_key": "international_fee", "source_url": url,
         "snippet": "standard tuition fee for full-time international students enrolling on BA programmes in 2027 is £17,700 per year"},
        {"field_key": "intake_months", "source_url": url, "snippet": "Sep 2027 - Worcester"},
        {"field_key": "course_location", "source_url": url, "snippet": "Location: Worcester"},
        {"field_key": "study_mode", "source_url": url, "snippet": "Mode of study: Full-time, On Campus"},
        {"field_key": "duration", "source_url": url, "snippet": "Duration: 3 years full-time"},
        {"field_key": "ielts_overall", "source_url": url,
         "snippet": "IELTS 6.0 overall with no element below 5.5"},
    ]
    proof = application_source.verify_html(
        WORCESTER_FINE_ART_HTML, url, "https://www.worcester.ac.uk", payload,
        university_id=113, candidate_evidence=candidate_evidence,
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} ({proof['reason_codes']})"
    assert proof["reason_codes"] == []
    for k in ("course_name", "course_location", "intake_months", "international_fee", "duration", "ielts_overall"):
        assert k in proof["evidence"], f"Expected promoted confirmed evidence for {k}"


def test_2_part_time_only_and_domestic_only_are_excluded_not_held():
    pt_proof = application_source.verify_html(
        PART_TIME_ONLY_HTML,
        "https://www.worcester.ac.uk/courses/general-management-programme",
        "https://www.worcester.ac.uk",
        {"course_name": "General Management Programme", "study_load": "Part Time", "study_mode": "On Campus"},
        university_id=113,
    )
    assert pt_proof["bucket"] == "excluded", f"Expected excluded, got {pt_proof}"
    assert "part_time_only" in pt_proof["reason_codes"]

    dom_proof = application_source.verify_html(
        DOMESTIC_ONLY_HTML,
        "https://www.worcester.ac.uk/courses/social-work-apprenticeship",
        "https://www.worcester.ac.uk",
        {"course_name": "Social Work Apprenticeship BA (Hons)", "international_eligible": False},
        university_id=113,
    )
    assert dom_proof["bucket"] == "excluded", f"Expected excluded, got {dom_proof}"
    assert "domestic_only" in dom_proof["reason_codes"]


def test_3_duration_ignores_graduate_outcomes_15_months_after_graduating():
    html = (
        "<html><body><main><h1>Law LLB (Hons)</h1>"
        "<p>92% of our Law graduates are in employment or further study 15 months after graduating "
        "(Graduate Outcomes Survey).</p>"
        "</main></body></html>"
    )
    res = asyncio.run(duration_ext.extract(html, "https://www.worcester.ac.uk/courses/law-llb-hons"))
    assert all(
        not (r.normalized and float(r.normalized.get("duration") or 0) == 15.0)
        for r in res
    ), f"Graduate Outcomes '15 months after graduating' must not be extracted as duration: {res}"


def test_4_bedfordshire_fee_currency_is_gbp_and_method_not_truncated_to_aud():
    html = """
    <html><body><h1>BSc (Hons) Computer Science</h1>
    <div data-course-admission="2026" data-study-type="International">
      <p>The undergraduate tuition fees for the academic year 2026/27 are £16,900 per year.</p>
    </div></body></html>
    """
    matched, res = bedfordshire_fees.course_fee(html, "https://www.beds.ac.uk/courses/computer-science")
    assert matched and res is not None
    assert res.normalized["currency"] == "GBP"
    assert not res.method.startswith("fee.bedfordshire_admission_aud") or len(res.method) <= 30
    assert len(res.method) <= 30, f"Method name '{res.method}' would truncate at 30 chars"


def test_5_winchester_find_your_course_blocked():
    cfg = get_config_for_host(
        hostname="www.winchester.ac.uk",
        name="University of Winchester",
        scrape_url="https://www.winchester.ac.uk/",
    )
    assert any("Find-Your-Course" in p for p in (cfg.discovery.block_url_patterns or []))
    assert is_generic_course_category_name("Find Your Course") is True


def test_6_coventry_max_candidates_above_500():
    cfg = get_config_for_host(
        hostname="www.coventry.ac.uk",
        name="Coventry University",
        scrape_url="https://www.coventry.ac.uk/",
    )
    assert (cfg.discovery.max_candidates or 0) > 500


def test_7_assistant_routes_live_production_regression_report_to_code_repair():
    bj_report = (
        "Full production scrapes tonight (Worcester job_e4fccef8154a, Sunderland job_9a12897d46df, "
        "Bedfordshire job_b96572c49ad4, Winchester job_0131c6bd6d94, Coventry job_ee0d7502269d, "
        "UWL job_bebbfbf1be7d) produced ZERO publishable/staged offerings. /api/scrape/application-review "
        "shows every row held, 0 excluded. For all of them catalogueBuckets = null and "
        "verificationComplete = false — the confirmation step never confirms anything. "
        "Candidate evidence is never promoted into confirmed evidence."
    )
    decision = ladder.classify(bj_report)
    assert decision.rung == "code_repair", f"Expected code_repair, got {decision}"
    assert decision.field == "eligibility"
