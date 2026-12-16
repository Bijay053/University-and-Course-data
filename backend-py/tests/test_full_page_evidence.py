"""Unit tests for generic entity-decoded full-page fee and IELTS evidence extraction."""
from app.services.scraper.full_page_evidence import (
    extract_full_page_text,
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
