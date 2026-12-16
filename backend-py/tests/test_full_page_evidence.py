"""Unit tests for generic entity-decoded full-page fee and IELTS evidence extraction."""
from app.services.scraper.full_page_evidence import (
    extract_full_page_text,
    extract_full_time_duration,
    extract_international_study_mode,
    extract_latest_international_fee,
    extract_verified_ielts,
)


def test_decodes_pound_entity_and_picks_latest_year_fee():
    html = """
    <main>
      <h1>Artificial Intelligence MSc</h1>
      <div class="accordion-panel" hidden>
        <h3>International students 2026/27</h3>
        <p>The standard fee for full-time international students enrolling on MA/MSc/MBA and MRes degrees in the academic year 2026/27 is &pound;18,400 per year.</p>
        <h3>2027/28</h3>
        <p>The standard fee for full-time international students enrolling on MA/MSc/MBA and MRes degrees in the academic year 2027/28 is &pound;18,900 per year.</p>
        <p>International Scholarships and Discounts available of up to &pound;3,000.</p>
      </div>
    </main>
    """
    text = extract_full_page_text(html)
    res = extract_latest_international_fee(
        text,
        "https://www.worcester.ac.uk/courses/artificial-intelligence-msc",
        course_name="Artificial Intelligence MSc",
        degree_level="Master's",
    )
    assert res is not None
    assert res["international_fee"] == 18900.0
    assert res["currency"] == "GBP"
    assert res["fee_term"] == "Annual"
    assert res["fee_year"] == 2027
    assert res["source"] == "course"
    assert "18,900" in res["snippet"]


def test_extracts_ielts_overall_and_no_element_below_bands():
    html = """
    <main>
      <div class="tab-content" aria-hidden="true">
        <p>International applicants must achieve an IELTS score of 6.5 overall, with no element below 5.5.</p>
      </div>
    </main>
    """
    text = extract_full_page_text(html)
    res = extract_verified_ielts(
        text,
        "https://www.worcester.ac.uk/courses/education-ma",
        course_name="Education MA",
        degree_level="Master's",
    )
    assert res is not None
    assert res["ielts_overall"] == 6.5
    assert res["ielts_listening"] == 5.5
    assert res["ielts_reading"] == 5.5
    assert res["ielts_writing"] == 5.5
    assert res["ielts_speaking"] == 5.5
    assert res["overall_only"] is False


def test_extracts_overall_only_ielts_without_inventing_bands():
    html = """
    <main>
      <p>The IELTS score for international applicants is 6.0.</p>
    </main>
    """
    text = extract_full_page_text(html)
    res = extract_verified_ielts(
        text,
        "https://www.worcester.ac.uk/courses/creative-media-ma",
        course_name="Creative Media MA",
        degree_level="Master's",
    )
    assert res is not None
    assert res["ielts_overall"] == 6.0
    assert res["ielts_listening"] is None
    assert res["overall_only"] is True


def test_extracts_no_less_than_in_any_component_and_minimum_score_in_every_component():
    t1 = extract_full_page_text(
        "<p>Postgraduate courses usually require a minimum IELTS of 6.5 (with no less than 5.5 in any component).</p>"
    )
    r1 = extract_verified_ielts(t1, "https://example.edu/english", course_name="Computing MSc", degree_level="Master's", is_central=True)
    assert r1 is not None and r1["ielts_overall"] == 6.5 and r1["ielts_listening"] == 5.5 and r1["overall_only"] is False

    t2 = extract_full_page_text(
        "<p>For MPhil/PhD this is an IELTS score of 6.5 with a minimum score of 6.0 in every component.</p>"
    )
    r2 = extract_verified_ielts(t2, "https://example.edu/phd", course_name="Biology PhD", degree_level="Doctorate")
    assert r2 is not None and r2["ielts_overall"] == 6.5 and r2["ielts_writing"] == 6.0 and r2["overall_only"] is False


def test_education_ma_acceptance_json_escaped_accordion_fee_duration_and_visa_mode():
    """Required acceptance test: courses/education-ma JSON-escaped IELTS accordion,
    2026/27 £18,400 fee, Full-time: 18 months duration, and student-visa On Campus mode."""
    html = r'''
    <html><body>
      <main>
        <h1>Education MA</h1>
        <div class="key-facts">International &pound;18,400</div>
        <div class="tab-fees">
          <p>In 2026/27 standard fee for full-time international students enrolling on MA/MSc/MBA and MRes degrees is &pound;18,400 per year.</p>
        </div>
        <div class="duration">
          <h3>Duration</h3>
          <p>Full-time: 18 months</p>
          <p>Part-time: 3 years</p>
        </div>
        <p>Please note that, if you are an international student on a student visa you will not be permitted to study any modules online as part of this course. All modules must be attended in person to meet the Student Route visa requirements.</p>
      </main>
      <script id="__NEXT_DATA__" type="application/json">
        {"accordion":"\u003Cp\u003EIf English is not your first language you will need to show that you have language skills at IELTS level 6.5 or equivalent.\u003C\u002Fp\u003E"}
      </script>
    </body></html>
    '''
    text = extract_full_page_text(html)
    url = "https://www.worcester.ac.uk/courses/education-ma"
    ielts = extract_verified_ielts(text, url, course_name="Education MA", degree_level="Master's")
    assert ielts is not None
    assert ielts["ielts_overall"] == 6.5
    assert ielts["source"] == "course"
    assert "IELTS level 6.5" in ielts["snippet"]

    fee = extract_latest_international_fee(text, url, course_name="Education MA", degree_level="Master's")
    assert fee is not None
    assert fee["international_fee"] == 18400.0
    assert fee["fee_year"] == 2026
    assert fee["source"] == "course"

    dur = extract_full_time_duration(text, url)
    assert dur is not None
    assert dur["duration"] == 18.0
    assert dur["duration_term"] == "Month"

    mode = extract_international_study_mode(text, url)
    assert mode is not None
    assert mode["study_mode"] == "On Campus"
