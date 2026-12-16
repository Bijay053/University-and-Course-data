"""Unit tests for generic whole-page international eligibility & partner-delivery checks."""
from app.services.scraper.international_eligibility import (
    PARTNER_DELIVERY_HOLD_REASON,
    detect_international_ineligibility,
    detect_partner_delivery,
)


def test_visa_sponsorship_unavailable_in_key_facts_and_json():
    html_visible = """
    <html><body>
      <main>
        <h1>Musical Theatre BA (Hons)</h1>
        <section class="key-facts">
          <p>This course is not available to students who require visa sponsorship.</p>
        </section>
      </main>
    </body></html>
    """
    hit = detect_international_ineligibility(html_visible, is_html=True)
    assert hit is not None
    assert hit["reason"] == "visa_sponsorship_unavailable"
    assert "not available to students who require visa sponsorship" in hit["quote"].lower()

    # Also catches it when ONLY present in course-option JSON <script>
    html_json_only = """
    <html><body>
      <main><h1>Musical Theatre BA (Hons)</h1></main>
      <script id="course-options" type="application/json">
        {"options":[{"location":"The Factory London","note":"This course is not available to students who require visa sponsorship."}]}
      </script>
    </body></html>
    """
    hit_json = detect_international_ineligibility(html_json_only, is_html=True)
    assert hit_json is not None
    assert hit_json["reason"] == "visa_sponsorship_unavailable"
    assert "not available to students who require visa sponsorship" in hit_json["quote"].lower()


def test_other_explicit_ineligibility_phrases():
    cases = [
        ("If you are applying as an International Student, you are not eligible to apply for this course.", "international_not_eligible"),
        ("This programme is open to UK/home applicants only.", "domestic_only"),
        ("Please note the University cannot sponsor a Student visa for this programme.", "visa_sponsorship_unavailable"),
        ("Applicants must be currently working in a relevant UK healthcare setting.", "employment_required"),
    ]
    for txt, expected in cases:
        hit = detect_international_ineligibility(txt, is_html=False)
        assert hit is not None, f"missed: {txt}"
        assert hit["reason"] == expected


def test_tutor_bio_currently_working_not_false_positive():
    txt = "You will be taught by industry professionals currently working in the industry."
    assert detect_international_ineligibility(txt, is_html=False) is None


def test_partner_delivery_holds_without_explicit_intl_confirmation():
    # Generic CMS standard fee boilerplate must NOT count as international confirmation
    html = """
    <html><body><main>
      <h1>Dental Technology FdSc</h1>
      <p>The academic elements of the course are delivered at Birmingham Metropolitan College, one of our dedicated partner institutions.</p>
      <p>The standard tuition fee for full-time international students enrolling on BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year.</p>
    </main></body></html>
    """
    res = detect_partner_delivery(
        "Birmingham Metropolitan College",
        html,
        university_name="University of Worcester",
        is_html=True,
    )
    assert res is not None
    assert res["is_partner"] is True
    assert res["hold"] is True
    assert res["reason"] == PARTNER_DELIVERY_HOLD_REASON

    # Own university campus with study-abroad partner institution mention must NOT be flagged
    abroad_html = """
    <html><body><main>
      <h1>Biological Sciences (Biology) BSc (Hons)</h1>
      <p>Broaden your academic horizons by studying abroad for a semester or a whole year in one of our partner institutions.</p>
    </main></body></html>
    """
    assert detect_partner_delivery(
        "Worcester",
        abroad_html,
        university_name="University of Worcester",
        is_html=True,
    ) is None

    # Own university campus must NOT be flagged as partner delivery
    own_html = "<html><body><main><h1>Accounting BSc</h1><p>Taught at St John's Campus, Worcester.</p></main></body></html>"
    assert detect_partner_delivery(
        "St John's Campus, Worcester",
        own_html,
        university_name="University of Worcester",
        is_html=True,
    ) is None

    # Partner delivery WITH explicit international confirmation clears hold
    conf_html = """
    <html><body><main>
      <h1>Partner Degree BA</h1>
      <p>Delivered at Partner College. International students can apply for this course and student visa sponsorship is available.</p>
    </main></body></html>
    """
    res_conf = detect_partner_delivery(
        "Partner College",
        conf_html,
        university_name="University of Worcester",
        is_html=True,
    )
    assert res_conf is not None
    assert res_conf["hold"] is False
    assert res_conf["confirmed_international"] is True
