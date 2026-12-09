"""Tests-first suite for official central English/fee pages and multi-row fee tables.

Covers:
1. Official central English page explicitly mapping course level/award -> staged with central source_url + snippet.
2. Official central English page with PTE/TOEFL alongside IELTS -> staged.
3. Non-official (third-party) central page domain -> rejected / held.
4. Course page contradicting central English page -> held (course page wins / conflict).
5. Central English page with unmappable subject-specific exceptions ("some courses require higher") -> held.
6. Central English page with named exception list ("except Nursing and Midwifery"):
   - Nursing course -> held.
   - Non-exception course (Computer Science) -> staged.
7. Multi-row scholarship/fee table (Gross Fee | Scholarship | Fee After Scholarship):
   - Exact award row with gross international annual fee -> staged.
   - Candidate carrying discounted net fee after scholarship -> held.
   - Ambiguous multi-row table (two conflicting fees for the same award) -> held.
8. Official central fees page explicitly mapping level/award -> staged with central source_url + snippet.
9. Course page contradicting central fees page -> held.
"""
from __future__ import annotations

from app.services.scraper import application_source


COURSE_NO_IELTS_HTML = """
<!doctype html>
<html>
<head><title>BSc (Hons) Computer Science - University of Bedfordshire</title></head>
<body>
<main>
  <h1>BSc (Hons) Computer Science</h1>
  <div class="key-facts">
    <p>Study mode: Full-time, On Campus</p>
    <p>Location: Luton</p>
    <p>Start date: September 2026</p>
    <p>Duration: 3 years full-time</p>
  </div>
  <section id="fees">
    <h2>International fees</h2>
    <p>The full-time standard undergraduate international tuition fee for 2026/27 is £16,900 per year.</p>
  </section>
</main>
</body>
</html>
"""

CENTRAL_ENGLISH_CLEAN_HTML = """
<!doctype html>
<html>
<head><title>English Language Requirements - University of Bedfordshire</title></head>
<body>
<main>
  <h1>English Language Requirements</h1>
  <section>
    <h2>Undergraduate degrees</h2>
    <p>All undergraduate degrees require IELTS 6.0 overall with 5.5 in each component (or PTE Academic 59 overall, TOEFL iBT 72 overall).</p>
  </section>
  <section>
    <h2>Postgraduate taught degrees</h2>
    <p>All postgraduate taught degrees require IELTS 6.5 overall with 5.5 in each component.</p>
  </section>
</main>
</body>
</html>
"""

CENTRAL_ENGLISH_UNMAPPABLE_EXC_HTML = """
<!doctype html>
<html>
<body>
<main>
  <h1>English Language Requirements</h1>
  <p>Most undergraduate degrees require IELTS 6.0 overall with 5.5 in each component, though some courses require higher scores depending on subject.</p>
</main>
</body>
</html>
"""

CENTRAL_ENGLISH_NAMED_EXC_HTML = """
<!doctype html>
<html>
<body>
<main>
  <h1>English Language Requirements</h1>
  <p>All undergraduate degrees require IELTS 6.0 overall with 5.5 in each component, except Nursing, Midwifery, and Social Work.</p>
</main>
</body>
</html>
"""

COURSE_CONTRADICTING_IELTS_HTML = """
<!doctype html>
<html>
<head><title>BSc (Hons) Computer Science - University of Bedfordshire</title></head>
<body>
<main>
  <h1>BSc (Hons) Computer Science</h1>
  <p>Study mode: Full-time, On Campus</p>
  <p>Location: Luton</p>
  <p>Start date: September 2026</p>
  <p>Duration: 3 years full-time</p>
  <p>International tuition fee for 2026/27 is £16,900 per year.</p>
  <p>Entry requirements: IELTS 7.0 overall with no element below 6.5.</p>
</main>
</body>
</html>
"""

SUNDERLAND_MULTI_ROW_TABLE_HTML = """
<!doctype html>
<html>
<head><title>LLM Commercial Law and International Trade - University of Sunderland</title></head>
<body>
<main>
  <h1>LLM Commercial Law and International Trade</h1>
  <p>Study mode: Full-time, On Campus</p>
  <p>Location: Sunderland</p>
  <p>Start date: September 2026</p>
  <p>Duration: 1 year full-time</p>
  <p>English requirements: IELTS 6.0 overall with no element below 5.5.</p>
  <section id="fees">
    <h2>International Tuition Fees 2026/27</h2>
    <table>
      <thead>
        <tr>
          <th>Course</th>
          <th>Full-time International Annual Fee</th>
          <th>International Scholarship</th>
          <th>Fee After Scholarship</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>MBA Master of Business Administration</td>
          <td>£20,500</td>
          <td>£1,000</td>
          <td>£19,500</td>
        </tr>
        <tr>
          <td>LLM Commercial Law and International Trade</td>
          <td>£18,500</td>
          <td>£1,000</td>
          <td>£17,500</td>
        </tr>
        <tr>
          <td>MA Marketing</td>
          <td>£19,500</td>
          <td>£1,000</td>
          <td>£18,500</td>
        </tr>
      </tbody>
    </table>
  </section>
</main>
</body>
</html>
"""

AMBIGUOUS_FEE_TABLE_HTML = """
<!doctype html>
<html>
<body>
<main>
  <h1>LLM Commercial Law and International Trade</h1>
  <p>Study mode: Full-time, On Campus</p>
  <p>Location: Sunderland</p>
  <p>Start date: September 2026</p>
  <p>Duration: 1 year full-time</p>
  <p>English requirements: IELTS 6.0 overall with no element below 5.5.</p>
  <table>
    <thead>
      <tr><th>Course</th><th>Full-time International Annual Fee</th></tr>
    </thead>
    <tbody>
      <tr><td>LLM Commercial Law and International Trade (Standard)</td><td>£18,500</td></tr>
      <tr><td>LLM Commercial Law and International Trade (Extended)</td><td>£21,000</td></tr>
    </tbody>
  </table>
</main>
</body>
</html>
"""

WINCHESTER_NO_FEE_COURSE_HTML = """
<!doctype html>
<html>
<head><title>BA (Hons) Accounting and Finance - University of Winchester</title></head>
<body>
<main>
  <h1>BA (Hons) Accounting and Finance</h1>
  <p>Study mode: Full-time, On Campus</p>
  <p>Location: Winchester</p>
  <p>Start date: September 2026</p>
  <p>Duration: 3 years full-time</p>
  <p>English language requirements: IELTS 6.0 overall with 5.5 in each component.</p>
  <p>UK student tuition fee: £9,535 per year.</p>
</main>
</body>
</html>
"""

WINCHESTER_CENTRAL_FEES_HTML = """
<!doctype html>
<html>
<body>
<main>
  <h1>International Tuition Fees 2026/27</h1>
  <table>
    <thead>
      <tr>
        <th>Level</th>
        <th>Full-time International Annual Tuition Fee (2026/27)</th>
      </tr>
    </thead>
    <tbody>
      <tr>
        <td>Undergraduate degrees (BA, BSc, LLB)</td>
        <td>£16,700 per year</td>
      </tr>
      <tr>
        <td>Postgraduate taught degrees (MA, MSc, LLM)</td>
        <td>£17,500 per year</td>
      </tr>
    </tbody>
  </table>
</main>
</body>
</html>
"""


def _base_beds_payload(**overrides):
    data = {
        "course_name": "BSc (Hons) Computer Science",
        "degree_level": "Bachelor",
        "course_location": "Luton",
        "intake_months": ["September"],
        "international_fee": 16900.0,
        "currency": "GBP",
        "fee_term": "Annual",
        "fee_year": 2026,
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
    data.update(overrides)
    return data


def test_1_official_central_english_page_confirms_course_level_evidence():
    central_url = "https://www.beds.ac.uk/international/english-language-requirements/"
    proof = application_source.verify_html(
        COURSE_NO_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_CLEAN_HTML, "kind": "english"}],
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} ({proof['reason_codes']})"
    assert proof["reason_codes"] == []
    ev = proof["evidence"]["ielts_overall"]
    assert ev["source_url"] == central_url
    assert "6.0" in ev["snippet"] and "5.5" in ev["snippet"]


def test_2_official_central_english_confirms_pte_and_toefl_alongside_ielts():
    central_url = "https://www.beds.ac.uk/international/english-language-requirements/"
    proof = application_source.verify_html(
        COURSE_NO_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(pte_overall=59.0, toefl_overall=72.0),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_CLEAN_HTML, "kind": "english"}],
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} ({proof['reason_codes']})"
    assert proof["evidence"]["ielts_overall"]["source_url"] == central_url


def test_3_third_party_central_page_is_rejected_and_held():
    proof = application_source.verify_html(
        COURSE_NO_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(),
        university_id=101,
        central_sources=[{
            "url": "https://www.collegedunia.com/beds-english-requirements",
            "html": CENTRAL_ENGLISH_CLEAN_HTML,
            "kind": "english",
        }],
    )
    assert proof["bucket"] == "held"
    assert "english_unconfirmed" in proof["reason_codes"]


def test_4_course_page_contradicting_central_english_stays_held():
    central_url = "https://www.beds.ac.uk/international/english-language-requirements/"
    proof = application_source.verify_html(
        COURSE_CONTRADICTING_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(ielts_overall=6.0, ielts_listening=5.5, ielts_reading=5.5, ielts_writing=5.5, ielts_speaking=5.5),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_CLEAN_HTML, "kind": "english"}],
    )
    assert proof["bucket"] == "held"
    assert "english_unconfirmed" in proof["reason_codes"]


def test_5_central_english_with_unmappable_subject_exceptions_stays_held():
    central_url = "https://www.beds.ac.uk/international/english-language-requirements/"
    proof = application_source.verify_html(
        COURSE_NO_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_UNMAPPABLE_EXC_HTML, "kind": "english"}],
    )
    assert proof["bucket"] == "held"
    assert "english_unconfirmed" in proof["reason_codes"]


def test_6_central_english_named_exceptions_hold_exception_subject_and_stage_other():
    central_url = "https://www.beds.ac.uk/international/english-language-requirements/"
    # Non-exception subject -> staged
    cs_proof = application_source.verify_html(
        COURSE_NO_IELTS_HTML,
        "https://www.beds.ac.uk/courses/computer-science/",
        "https://www.beds.ac.uk",
        _base_beds_payload(),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_NAMED_EXC_HTML, "kind": "english"}],
    )
    assert cs_proof["bucket"] == "staged", f"Expected CS staged, got {cs_proof['bucket']} ({cs_proof['reason_codes']})"

    # Exception subject (Nursing) -> held
    nursing_html = COURSE_NO_IELTS_HTML.replace("BSc (Hons) Computer Science", "BSc (Hons) Adult Nursing")
    nursing_proof = application_source.verify_html(
        nursing_html,
        "https://www.beds.ac.uk/courses/adult-nursing/",
        "https://www.beds.ac.uk",
        _base_beds_payload(course_name="BSc (Hons) Adult Nursing"),
        university_id=101,
        central_sources=[{"url": central_url, "html": CENTRAL_ENGLISH_NAMED_EXC_HTML, "kind": "english"}],
    )
    assert nursing_proof["bucket"] == "held"
    assert "english_unconfirmed" in nursing_proof["reason_codes"]


def test_7_multi_row_scholarship_fee_table_picks_exact_gross_fee_and_rejects_discounted_or_ambiguous():
    url = "https://www.sunderland.ac.uk/postgraduate/llm-commercial-law-international-trade"
    base_payload = {
        "course_name": "LLM Commercial Law and International Trade",
        "degree_level": "Master",
        "course_location": "Sunderland",
        "intake_months": ["September"],
        "international_fee": 18500.0,
        "currency": "GBP",
        "fee_term": "Annual",
        "fee_year": 2026,
        "duration": 1.0,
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
    # Gross annual fee £18,500 -> staged
    gross_proof = application_source.verify_html(
        SUNDERLAND_MULTI_ROW_TABLE_HTML, url, "https://www.sunderland.ac.uk", base_payload, university_id=80,
    )
    assert gross_proof["bucket"] == "staged", f"Expected staged, got {gross_proof['bucket']} ({gross_proof['reason_codes']})"
    assert "18,500" in gross_proof["evidence"]["international_fee"]["snippet"]

    # Discounted net fee £17,500 (after scholarship) -> held
    net_proof = application_source.verify_html(
        SUNDERLAND_MULTI_ROW_TABLE_HTML, url, "https://www.sunderland.ac.uk",
        {**base_payload, "international_fee": 17500.0}, university_id=80,
    )
    assert net_proof["bucket"] == "held"
    assert "fee_unconfirmed" in net_proof["reason_codes"]

    # Ambiguous table (two different fees match the same course) -> held
    ambig_proof = application_source.verify_html(
        AMBIGUOUS_FEE_TABLE_HTML, url, "https://www.sunderland.ac.uk", base_payload, university_id=80,
    )
    assert ambig_proof["bucket"] == "held"
    assert "fee_unconfirmed" in ambig_proof["reason_codes"]


def test_8_official_central_fee_page_confirms_award_level_fee_and_holds_on_contradiction():
    central_url = "https://www.winchester.ac.uk/international/fees-and-funding/"
    payload = {
        "course_name": "BA (Hons) Accounting and Finance",
        "degree_level": "Bachelor",
        "course_location": "Winchester",
        "intake_months": ["September"],
        "international_fee": 16700.0,
        "currency": "GBP",
        "fee_term": "Annual",
        "fee_year": 2026,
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
    proof = application_source.verify_html(
        WINCHESTER_NO_FEE_COURSE_HTML,
        "https://www.winchester.ac.uk/study/undergraduate/courses/ba-hons-accounting-and-finance/",
        "https://www.winchester.ac.uk",
        payload,
        university_id=102,
        central_sources=[{"url": central_url, "html": WINCHESTER_CENTRAL_FEES_HTML, "kind": "fees"}],
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} ({proof['reason_codes']})"
    fee_ev = proof["evidence"]["international_fee"]
    assert fee_ev["source_url"] == central_url
    assert "16,700" in fee_ev["snippet"]

    # Contradicting course-page international fee (£19,000 vs central £16,700) -> held
    contradict_html = WINCHESTER_NO_FEE_COURSE_HTML.replace(
        "UK student tuition fee: £9,535 per year.",
        "International tuition fee: £19,000 per year.",
    )
    contradict_proof = application_source.verify_html(
        contradict_html,
        "https://www.winchester.ac.uk/study/undergraduate/courses/ba-hons-accounting-and-finance/",
        "https://www.winchester.ac.uk",
        payload,
        university_id=102,
        central_sources=[{"url": central_url, "html": WINCHESTER_CENTRAL_FEES_HTML, "kind": "fees"}],
    )
    assert contradict_proof["bucket"] == "held"
    assert "fee_unconfirmed" in contradict_proof["reason_codes"]
