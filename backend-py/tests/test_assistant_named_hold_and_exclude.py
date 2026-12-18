"""Tests for generic named-row / condition-based hold & exclude assistant actions,
plus IELTS 'for each of the four individual components' verification and variant study_load."""
from types import SimpleNamespace

import pytest

from app.services import assistant_pending_removal as removal
from app.services.scraper.full_page_evidence import extract_structured_variant_fee
from app.services.scraper.requirement_status import build_requirement_status


def _uwl_like_samples():
    rows = [
        {"id": 47312, "name": "Executive MSc Aviation Data Analytics Management", "url": "https://www.uwl.ac.uk/course/postgraduate/aviation-data-analytics-management", "fee": 12500.0, "status": "pending"},
        {"id": 47333, "name": "LLM Entertainment Law", "url": "https://www.uwl.ac.uk/course/postgraduate/entertainment-law", "fee": 17750.0, "status": "pending"},
        {"id": 61798, "name": "FdSc Architectural Design Technology (work-based day-release)", "url": "https://www.uwl.ac.uk/course/undergraduate/fdsc-architectural-design-and-technology", "fee": None, "status": "pending"},
        {"id": 61829, "name": "FdSc Construction Project Management (work-based day-release)", "url": "https://www.uwl.ac.uk/course/undergraduate/fdsc-construction-project-management", "fee": None, "status": "pending"},
    ]
    # Add 15 no-fee pending rows (>10 to prove no 10-row cap)
    for i in range(15):
        rid = 62100 + i
        rows.append({
            "id": rid,
            "name": f"MSc Clinical Nursing Track {i}",
            "url": f"https://www.uwl.ac.uk/course/postgraduate/nursing-{i}",
            "fee": None,
            "status": "pending",
        })
    # Add an approved row that must never be touched
    rows.append({
        "id": 99901,
        "name": "BA (Hons) Approved Course",
        "url": "https://www.uwl.ac.uk/course/undergraduate/approved",
        "fee": None,
        "status": "approved",
    })
    return rows


def test_exclude_many_named_rows_by_hash_id_over_ten_rows():
    samples = _uwl_like_samples()
    ids_str = " ".join(f"#{62100 + i}" for i in range(15))
    prompt = f"Exclude these 15 named pending rows with evidence. Reason: no international option. Rows: {ids_str}"
    assert removal.requested(prompt)
    plan = removal.plan_actions(prompt, samples, [])
    assert len(plan["exclude"]) == 15
    assert plan["hold"] == []
    assert "no international option" in plan["exclude_reason"]


def test_combined_short_hold_and_exclude_without_row_ids():
    samples = _uwl_like_samples()
    prompt = (
        "for the 15 west london rows with no international fee, do HOLD not exclude. "
        "uni page says when no fee shown the fee is not yet available, it does not say not for international. "
        "so hold reason international eligibility / fee unconfirmed. "
        "only exclude the 2 work-based day-release FdSc and Executive MSc Aviation Data Analytics (part-time only)."
    )
    assert removal.requested(prompt)
    plan = removal.plan_actions(prompt, samples, [])
    excl_ids = {r["id"] for r in plan["exclude"]}
    hold_ids = {r["id"] for r in plan["hold"]}
    assert excl_ids == {47312, 61798, 61829}
    assert hold_ids == {62100 + i for i in range(15)}
    assert 47333 not in excl_ids and 47333 not in hold_ids  # fee-bearing pending untouched
    assert 99901 not in excl_ids and 99901 not in hold_ids  # approved untouched
    assert "international eligibility / fee unconfirmed" in plan["hold_reason"].lower()


def test_ielts_for_each_of_the_four_individual_components_verifies():
    row = SimpleNamespace(
        academic_score=None,
        other_requirement=None,
        ielts_overall=6.5,
        ielts_listening=5.5,
        ielts_reading=5.5,
        ielts_writing=5.5,
        ielts_speaking=5.5,
        extraction_method={},
    )
    ev = [{
        "field_key": "ielts_overall",
        "source_url": "https://www.uwl.ac.uk/course/postgraduate/entertainment-law",
        "method": "regex",
        "snippet": (
            "6.5 IELTS or above You need to meet our English language requirement of 6.5 overall "
            "score for IELTS, with a minimum of 5.5 for each of the four individual components "
            "(Reading, Writing, Speaking and Listening)."
        ),
    }]
    status = build_requirement_status(
        row,
        evidence=ev,
        source_url="https://www.uwl.ac.uk/course/postgraduate/entertainment-law",
    )
    assert status["englishComponents"]["state"] == "verified"
    assert status["englishComponents"]["source"] == "course"

    ev_ug = [{
        "field_key": "ielts_overall",
        "source_url": "https://www.uwl.ac.uk/course/undergraduate/composition",
        "method": "regex",
        "snippet": (
            "6.0 IELTS or above You need to meet our English language requirement – "
            "a minimum of IELTS 5.5 for each of the four individual components (Reading, Writing, Speaking and Listening)."
        ),
    }]
    row_ug = SimpleNamespace(**{**row.__dict__, "ielts_overall": 6.0})
    status_ug = build_requirement_status(
        row_ug,
        evidence=ev_ug,
        source_url="https://www.uwl.ac.uk/course/undergraduate/composition",
    )
    assert status_ug["englishComponents"]["state"] == "verified"
    assert status_ug["englishComponents"]["source"] == "course"

    from app.services.scraper.full_page_evidence import extract_verified_ielts
    for text in (
        "6.5 IELTS or above You need to meet our English language requirement - "
        "a minimum of IELTS 6.5 or above, with 6.0 or above for each of the 4 individual components (Reading, Writing, Speaking and Listening).",
        "6.5 IELTS or above You need to meet our English language requirement - "
        "a minimum of IELTS 6.0 for each of the 4 individual components (Reading, Writing, Speaking and Listening).",
    ):
        ext = extract_verified_ielts(text, "https://www.uwl.ac.uk/course/undergraduate/english-creative-writing-and-film")
        assert ext is not None
        assert ext["ielts_overall"] == 6.5
        assert ext["ielts_listening"] == 6.0
        assert ext["ielts_reading"] == 6.0
        assert ext["ielts_writing"] == 6.0
        assert ext["ielts_speaking"] == 6.0
        row_6 = SimpleNamespace(**{**row.__dict__, "ielts_overall": 6.5, "ielts_listening": 6.0, "ielts_reading": 6.0, "ielts_writing": 6.0, "ielts_speaking": 6.0})
        st_6 = build_requirement_status(
            row_6,
            evidence=[{"field_key": "ielts_overall", "source_url": "https://www.uwl.ac.uk/course/undergraduate/english-creative-writing-and-film", "method": "regex", "snippet": text}],
            source_url="https://www.uwl.ac.uk/course/undergraduate/english-creative-writing-and-film",
        )
        assert st_6["englishComponents"]["state"] == "verified"


def test_structured_variant_fee_exposes_full_time_study_load():
    html = """
    <html><head><script type="application/json">
    {"variants_data": [
      {"field_p_cv_study_option": "Full-time", "field_p_cv_start_year_month": "September 2027",
       "field_p_cv_int_main_fee": "17750", "field_p_cv_fee_per_year": true}
    ]}
    </script></head><body></body></html>
    """
    res = extract_structured_variant_fee(
        html, "https://www.uwl.ac.uk/course/postgraduate/dementia-studies-contemporary-approaches-practice"
    )
    assert res is not None
    assert res["international_fee"] == 17750.0
    assert res["fee_year"] == 2027
    assert res["currency"] == "GBP"
    assert res["study_load"] == "Full Time"


def test_apply_policy_preserves_explicit_staff_hold():
    from app.services.scraper.application_policy import apply_policy
    row = SimpleNamespace(
        status="needs_confirmation",
        rejection_reason="staff_requested_hold: international eligibility / fee unconfirmed",
        extraction_method={
            "staff_hold": {
                "active": True,
                "reason": "staff_requested_hold: international eligibility / fee unconfirmed",
            }
        },
    )
    decision = apply_policy(row)
    assert decision["bucket"] == "held"
    assert decision["reason_codes"] == ["staff_requested_hold"]
    assert row.status == "needs_confirmation"


@pytest.mark.asyncio
async def test_foundation_pair_structured_variant_duration_and_intake():
    from app.services.scraper.extractors import duration as dur_ext
    from app.services.scraper.extractors import intake as intake_ext

    std_html = """
    <html><head><title>BMus (Hons) Popular Music Performance | UWL</title>
    <script type="application/json">
    {"variants_data":{"117610":{"id":117610,"field_p_cv_study_options":[{"name":"Full-time"}],
      "field_p_cv_start_year_month":{"name":"September 2027"},"field_p_cv_duration":{"name":"3 years"},
      "field_p_cv_int_main_fee":{"name":"17250"}}}}
    </script></head><body>
    <h1>BMus (Hons) Popular Music Performance</h1>
    <p>Duration: {{ studyOption.duration_name }} With Foundation Year Duration: 4 years Start date: {{ startYearMonth.name }}</p>
    </body></html>
    """
    fy_html = """
    <html><head><title>BMus (Hons) Popular Music Performance with Foundation Year | UWL</title>
    <script type="application/json">
    {"variants_data":{"117607":{"id":117607,"field_p_cv_study_options":[{"name":"Full-time"}],
      "field_p_cv_start_year_month":{"name":"September 2027"},"field_p_cv_duration":{"name":"4 years"},
      "field_p_cv_int_main_fee":{"name":"17250"}}}}
    </script></head><body>
    <h1>BMus (Hons) Popular Music Performance with Foundation Year</h1>
    <p>Duration: {{ studyOption.duration_name }} Without Foundation Year Duration: 3 years Start date: {{ startYearMonth.name }}</p>
    </body></html>
    """
    std_dur = await dur_ext.extract(std_html, "https://www.uwl.ac.uk/course/undergraduate/popular-music-performance")
    fy_dur = await dur_ext.extract(fy_html, "https://www.uwl.ac.uk/course/undergraduate/popular-music-performance-foundation-year")
    assert std_dur[0].normalized == {"duration": 3.0, "duration_term": "Year"}
    assert fy_dur[0].normalized == {"duration": 4.0, "duration_term": "Year"}

    std_int = await intake_ext.extract(std_html, "https://www.uwl.ac.uk/course/undergraduate/popular-music-performance")
    fy_int = await intake_ext.extract(fy_html, "https://www.uwl.ac.uk/course/undergraduate/popular-music-performance-foundation-year")
    assert std_int[0].normalized["intake_months"] == ["September"]
    assert fy_int[0].normalized["intake_months"] == ["September"]

    # Plain static HTML without JSON must also ignore the opposite Foundation Year option
    plain_std = """
    <html><head><title>BSc (Hons) Example</title></head><body>
    <h1>BSc (Hons) Example</h1>
    <p>With Foundation Year Duration: 4 years</p>
    <p>Duration: 3 years full-time</p>
    </body></html>
    """
    plain_fy = """
    <html><head><title>BSc (Hons) Example with Foundation Year</title></head><body>
    <h1>BSc (Hons) Example with Foundation Year</h1>
    <p>Without Foundation Year Duration: 3 years</p>
    <p>Duration: 4 years full-time</p>
    </body></html>
    """
    p_std = await dur_ext.extract(plain_std, "https://example.ac.uk/courses/example")
    p_fy = await dur_ext.extract(plain_fy, "https://example.ac.uk/courses/example-foundation-year")
    assert p_std[0].normalized == {"duration": 3.0, "duration_term": "Year"}
    assert p_fy[0].normalized == {"duration": 4.0, "duration_term": "Year"}


