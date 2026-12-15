"""Generic verifier + extractor regression tests for:
1. Structured course facts evidence (ignoring testimonials, quotes, accommodation & marketing blurbs)
2. International eligibility confirmation (course fee/entry OR central international admissions page)
3. Workplace-based exclusion for apprenticeships & Assistant Practitioner (never held)
"""
from __future__ import annotations

from app.services.scraper.application_source import verify_html
from app.services.scraper.extractors.study_mode import classify_study_mode


def _base_payload(**overrides):
    p = {
        "course_name": "Theatre, Acting and Performance BA (Hons)",
        "degree_level": "Bachelor",
        "category": "Creative Arts & Design",
        "course_location": "Worcester",
        "intake_months": ["September"],
        "international_fee": 17700.0,
        "currency": "GBP",
        "fee_term": "Annual",
        "fee_year": 2027,
        "duration": 3.0,
        "duration_term": "Year",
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
    p.update(overrides)
    return p


def test_ignores_testimonial_and_accommodation_evidence_and_confirms_eligibility():
    html = """
    <html><head><title>Theatre, Acting and Performance BA (Hons) | University of Example</title></head>
    <body><main>
      <h1>Theatre, Acting and Performance</h1>
      <section class="key-facts">
        <p>Start date and location: Sep 2027 - Worcester</p>
        <p>Duration: 3 years full-time (part-time option available)</p>
        <p>Fees: UK and EU £10,050 | International £17,700</p>
      </section>
      <section class="student-testimonials">
        <blockquote>“It was the best three years of my life and it is fantastic that the hard work paid off.”</blockquote>
      </section>
      <section class="accommodation">
        <p>Accommodation guarantee. We have rooms on campus to suit every budget including en-suite halls.</p>
      </section>
      <section id="fees-and-entry">
        <p>The standard tuition fee for full-time international students enrolling on BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year.</p>
        <p>If English is not your first language you will need to show that you have language skills at IELTS level 6.0 (with no skill below 5.5) or equivalent. For country specific information see our international student pages.</p>
      </section>
    </main></body></html>
    """
    noisy_candidate_ev = [
        {
            "field_key": "duration",
            "snippet": "“It was the best three years of my life and it is fantastic that the hard work",
            "source_url": "https://www.example.ac.uk/courses/theatre-acting-and-performance-ba-hons",
            "extraction_method": "regex",
            "selected": True,
        },
        {
            "field_key": "study_mode",
            "snippet": "tion guarantee. We have rooms on campus to suit every budget includin",
            "source_url": "https://www.example.ac.uk/courses/theatre-acting-and-performance-ba-hons",
            "extraction_method": "study_mode:rule",
            "selected": True,
        },
        {
            "field_key": "international_fee",
            "snippet": "nal students The standard tuition fee for full-time international students enrolling on BA/BSc/LLB degrees and FdA/FdSc degrees in the academic year 2027/28 is £17,700 per year. Tuition fees are revie",
            "source_url": "https://www.example.ac.uk/courses/theatre-acting-and-performance-ba-hons",
            "extraction_method": "fee:rule",
            "selected": True,
        },
    ]
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/theatre-acting-and-performance-ba-hons",
        "https://www.example.ac.uk",
        _base_payload(),
        university_id=113,
        candidate_evidence=noisy_candidate_ev,
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} {proof['reason_codes']}"
    assert "best three years" not in proof["evidence"]["duration"]["snippet"].lower()
    assert "3 years" in proof["evidence"]["duration"]["snippet"].lower()
    assert "rooms on campus" not in proof["evidence"]["study_mode"]["snippet"].lower()
    assert proof["evidence"].get("student_market"), "Expected grounded international eligibility evidence"


def test_central_international_page_confirms_standard_full_time_on_campus_degree():
    course_html = """
    <html><head><title>History BA (Hons) | University of Example</title></head>
    <body><main>
      <h1>History BA (Hons)</h1>
      <dl>
        <dt>Location</dt><dd>Main Campus</dd>
        <dt>Duration</dt><dd>3 years full-time</dd>
        <dt>Start date</dt><dd>September 2027</dd>
      </dl>
      <p>Tuition fees for 2027/28 are to be confirmed by the university.</p>
    </main></body></html>
    """
    central_html = """
    <html><body><main>
      <h2>International students entry requirements</h2>
      <p>International students applying for undergraduate BA/BSc degrees require IELTS 6.0 overall with no element below 5.5.</p>
    </main></body></html>
    """
    payload = _base_payload(
        course_name="History BA (Hons)",
        course_location="Main Campus",
        international_fee=None,
        fee_term="TBC by university",
        fee_year=None,
    )
    proof = verify_html(
        course_html,
        "https://www.example.ac.uk/courses/history-ba-hons",
        "https://www.example.ac.uk",
        payload,
        university_id=113,
        central_sources=[{
            "kind": "english",
            "url": "https://www.example.ac.uk/international/entry-requirements",
            "html": central_html,
        }],
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} {proof['reason_codes']}"
    assert proof["evidence"]["student_market"]["source_url"] == "https://www.example.ac.uk/international/entry-requirements"


def test_apprenticeship_and_assistant_practitioner_excluded_as_workplace_based():
    for title, slug in (
        ("Physiotherapy Degree Apprenticeship BSc (Hons)", "physiotherapy-degree-apprenticeship"),
        ("Assistant Practitioner (Health and Social Care)", "assistant-practitioner-health-and-social-care"),
        ("Social Worker Degree Apprenticeship BA (Hons)", "social-worker-degree-apprenticeship"),
    ):
        html = f"""
        <html><body><main>
          <h1>{title}</h1>
          <dl>
            <dt>Location</dt><dd>Worcester</dd>
            <dt>Duration</dt><dd>3 years full-time</dd>
            <dt>Start date</dt><dd>September</dd>
          </dl>
          <p>The standard tuition fee for full-time international students is £17,700 per year.</p>
          <p>IELTS 6.0 with no skill below 5.5.</p>
        </main></body></html>
        """
        proof = verify_html(
            html,
            f"https://www.example.ac.uk/courses/{slug}",
            "https://www.example.ac.uk",
            _base_payload(course_name=title),
            university_id=113,
        )
        assert proof["bucket"] == "excluded", f"{title}: expected excluded, got {proof['bucket']} {proof['reason_codes']}"
        assert "workplace_based" in proof["reason_codes"]


def test_classify_study_mode_ignores_accommodation_rooms_on_campus():
    html = """
    <html><body><main>
      <h1>Drama BA (Hons)</h1>
      <p>Accommodation guarantee. We have rooms on campus to suit every budget including en-suite halls.</p>
    </main></body></html>
    """
    mode, snippet, _ = classify_study_mode(html)
    assert not snippet or "rooms on campus" not in snippet.lower()


def test_filter_menu_mobile_id_does_not_trigger_selected_entry_term_unconfirmed():
    from app.services.scraper.application_terms import term_context, validate_term
    html = """
    <html><body><main>
      <h1>Financial Economics MSc</h1>
      <select id="filterMenuMobile1" class="filterMenuMobile">
        <option value="#about">About the course</option>
        <option value="#careers">Careers</option>
      </select>
      <p>Start dates: January, March, May, July, November</p>
    </main></body></html>
    """
    url = "https://www.example.ac.uk/courses/financial-economics"
    ctx = term_context(html, url)
    assert ctx["has_terms"] is False
    assert validate_term(html, url, {"intake_months": ["January"], "fee_year": None})["has_terms"] is False


def test_multi_term_page_picks_latest_term_and_only_holds_on_fee_conflict():
    import pytest
    from app.services.scraper.application_terms import TermConflict, validate_term
    url = "https://www.example.ac.uk/courses/computing-msc"
    html = f"""
    <html><body><main>
      <h1>Computing MSc</h1>
      <label for="year">Year of entry</label>
      <select id="year" name="year">
        <option value="2026-27">2026-27</option>
        <option value="2027-28">2027-28</option>
      </select>
      <h3>Start dates</h3><p>September 2026, January 2027, September 2027</p>
    </main></body></html>
    """
    ctx = validate_term(html, url, {"intake_months": ["September"], "fee_year": 2027})
    assert ctx["selected"] == "2027-28"
    with pytest.raises(TermConflict, match="fee_year_term_conflict"):
        validate_term(html, url, {"intake_months": ["September"], "fee_year": 2026})


def test_director_tbc_policy_stages_missing_fields_without_guessing_and_keeps_restrictions_strict():
    html = """
    <html><head><title>History BA (Hons) | University of Example</title></head>
    <body><main>
      <h1>History BA (Hons)</h1>
      <p>Full-time on-campus undergraduate degree programme.</p>
    </main></body></html>
    """
    payload = _base_payload(
        course_name="History BA (Hons)",
        course_location=None,
        intake_months=None,
        international_fee=None,
        fee_term=None,
        fee_year=None,
        duration=None,
        duration_term=None,
        ielts_overall=None,
        ielts_listening=None,
        ielts_reading=None,
        ielts_writing=None,
        ielts_speaking=None,
    )
    resolved = {}
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/history-ba-hons",
        "https://www.example.ac.uk",
        payload,
        university_id=113,
        central_checked=True,
        uni_city=None,
        resolved_out=resolved,
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} {proof['reason_codes']}"
    assert set(proof["tbc_fields"]) == {"fee", "intake", "duration", "campus", "english"}
    assert resolved["fee_term"] == "TBC by university"
    assert proof["values"]["duration"] is None  # never guessed from award


def test_director_tbc_policy_uses_single_campus_city_and_central_english_bands():
    course_html = """
    <html><body><main>
      <h1>Computer Science BSc (Hons)</h1>
      <p>Full-time on-campus degree.</p>
    </main></body></html>
    """
    central_eng = """
    <html><body><main>
      <h2>Undergraduate English Language Requirements</h2>
      <p>All undergraduate bachelor degrees require IELTS 6.0 overall with no band below 5.5.</p>
    </main></body></html>
    """
    payload = _base_payload(
        course_name="Computer Science BSc (Hons)",
        course_location=None,
        intake_months=None,
        international_fee=None,
        fee_term=None,
        fee_year=None,
        duration=None,
        duration_term=None,
        ielts_overall=None,
        ielts_listening=None,
        ielts_reading=None,
        ielts_writing=None,
        ielts_speaking=None,
    )
    resolved = {}
    proof = verify_html(
        course_html,
        "https://www.example.ac.uk/courses/computer-science-bsc-hons",
        "https://www.example.ac.uk",
        payload,
        university_id=113,
        central_sources=[{
            "kind": "english",
            "url": "https://www.example.ac.uk/international/english",
            "html": central_eng,
        }],
        central_checked=True,
        uni_city="Worcester",
        resolved_out=resolved,
    )
    assert proof["bucket"] == "staged", f"Expected staged, got {proof['bucket']} {proof['reason_codes']}"
    assert resolved["course_location"] == "Worcester"
    assert resolved["ielts_overall"] == 6.0
    assert resolved["ielts_listening"] == 5.5
    assert resolved["ielts_writing"] == 5.5
    assert "campus" not in proof["tbc_fields"]
    assert "english" not in proof["tbc_fields"]
    assert set(proof["tbc_fields"]) == {"fee", "intake", "duration"}


def test_home_fee_never_stored_as_international_and_falls_back_to_tbc():
    html = """
    <html><body><main>
      <h1>Physician Associate MSc</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>2 years full-time</dd>
        <dt>Start date</dt><dd>September</dd>
      </dl>
      <p>UK students: The fees for 2027/28 are not yet confirmed. For 2026/27, the standard tuition fee for full-time UK students enrolling on this course is £11,250 per year.</p>
      <p>International students require IELTS 7.0 overall with no band below 6.5.</p>
    </main></body></html>
    """
    payload = _base_payload(
        course_name="Physician Associate MSc",
        degree_level="Master's",
        international_fee=11250.0,
        currency="GBP",
        fee_term="Annual",
        fee_year=2026,
        duration=2.0,
        ielts_overall=7.0,
        ielts_listening=6.5,
        ielts_reading=6.5,
        ielts_writing=6.5,
        ielts_speaking=6.5,
    )
    resolved = {}
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/physician-associate-msc",
        "https://www.example.ac.uk",
        payload,
        university_id=113,
        candidate_evidence=[{
            "field_key": "international_fee",
            "snippet": "For 2026/27, the standard tuition fee for full-time UK students enrolling on this course is £11,250 per year.",
            "source_url": "https://www.example.ac.uk/courses/physician-associate-msc",
            "method": "regex",
            "selected": True,
        }],
        central_checked=True,
        uni_city="Worcester",
        resolved_out=resolved,
    )
    assert proof["bucket"] == "staged", f"Expected staged with Fee TBC, got {proof['bucket']} {proof['reason_codes']}"
    assert "fee" in proof["tbc_fields"]
    assert resolved["international_fee"] is None
    assert resolved["fee_term"] == "TBC by university"


def test_fee_sanity_check_flags_below_13000_gbp_full_degree_for_review():
    html = """
    <html><body><main>
      <h1>Management MSc</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
        <dt>Start date</dt><dd>September</dd>
      </dl>
      <p>International tuition fees: £10,500 per year for full-time international students.</p>
      <p>IELTS 6.0 overall with no band below 5.5.</p>
    </main></body></html>
    """
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/management-msc",
        "https://www.example.ac.uk",
        _base_payload(course_name="Management MSc", degree_level="Master's", international_fee=10500.0, duration=1.0),
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
    )
    assert proof["bucket"] == "held"
    assert "fee_sanity_review_required" in proof["reason_codes"]


def test_professional_registration_courses_excluded_but_pre_reg_midwifery_kept():
    for title, slug, extra_html in (
        (
            "Midwifery MSc (Shortened) Programme",
            "midwifery-msc-shortened-programme",
            "<p>Applicants must hold current NMC registration as an Adult Nurse.</p>",
        ),
        (
            "PGDip Specialist Community Public Health Nursing",
            "pgdip-specialist-community-public-health-nursing",
            "<p>Open to registered nurses on Part 1 of the NMC register.</p>",
        ),
    ):
        html = f"""
        <html><body><main>
          <h1>{title}</h1>
          <p>Full-time on-campus programme. {extra_html}</p>
        </main></body></html>
        """
        proof = verify_html(
            html,
            f"https://www.example.ac.uk/courses/{slug}",
            "https://www.example.ac.uk",
            _base_payload(course_name=title),
            university_id=113,
            central_checked=True,
        )
        assert proof["bucket"] == "excluded", f"{title}: expected excluded, got {proof['bucket']}"
        assert "requires_uk_registration_workplace" in proof["reason_codes"]

    # Normal pre-registration BSc Midwifery (eligible to register upon graduation) stays eligible!
    pre_reg_html = """
    <html><body><main>
      <h1>BSc (Hons) Midwifery</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>3 years full-time</dd>
        <dt>Start date</dt><dd>September</dd>
      </dl>
      <p>Upon successful completion you are eligible to apply to register with the NMC.</p>
      <p>International students tuition fee £17,700 per year full-time. IELTS 7.0 overall with no band below 6.5.</p>
    </main></body></html>
    """
    pre_proof = verify_html(
        pre_reg_html,
        "https://www.example.ac.uk/courses/midwifery-bsc-hons",
        "https://www.example.ac.uk",
        _base_payload(
            course_name="BSc (Hons) Midwifery",
            ielts_overall=7.0, ielts_listening=6.5, ielts_reading=6.5, ielts_writing=6.5, ielts_speaking=6.5,
        ),
        university_id=113,
        central_checked=True,
    )
    assert pre_proof["bucket"] == "staged", f"Pre-reg Midwifery should stay staged, got {pre_proof['bucket']} {pre_proof['reason_codes']}"


def test_pre_masters_classified_as_foundation_not_masters():
    from app.services.scraper.extractors.degree_level import classify_degree_level
    assert classify_degree_level("Pre-masters in Business")[0] == "Foundation"
    assert classify_degree_level("Pre-Master's in Engineering")[0] == "Foundation"
    assert classify_degree_level("International Foundation Year in Computing")[0] == "Foundation"
    assert classify_degree_level("Business Administration MSc")[0] == "Master's"


def test_typed_boolean_and_numeric_coercion_prevents_insert_typeerror():
    from app.services.scraper.application_policy import coerce_bool, values_of
    from app.services.scraper.stage_course import _clean_model_value

    assert coerce_bool("International Students") is True
    assert coerce_bool("Yes") is True
    assert coerce_bool("Available") is True
    assert coerce_bool("UK students only") is False
    assert coerce_bool("Online only") is False
    assert coerce_bool("not a boolean label") is None

    assert _clean_model_value("international_eligible", "International Students") is True
    assert _clean_model_value("on_campus_available", "On Campus") is True
    assert _clean_model_value("international_eligible", "unknown-label") is None
    assert _clean_model_value("international_fee", "18,045") == 18045.0
    assert _clean_model_value("international_fee", "TBC") is None
    assert _clean_model_value("fee_year", "2027/28") == 2027
    assert _clean_model_value("completeness", "88") == 88

    vals = values_of({"international_eligible": "International Students", "on_campus_available": "Yes"})
    assert vals["international_eligible"] is True
    assert vals["on_campus_available"] is True


def test_verify_html_derives_degree_level_from_title_awards_and_overrides_pre_masters():
    from app.services.scraper.extractors.degree_level import classify_degree_level

    for title, expected in (
        ("Business Management (Top-up)", "Bachelor's"),
        ("Study a Foundation Year (International Tourism With Hospitality Management)", "Foundation"),
        ("BSc (Hons) Computer Science with Foundation Year", "Bachelor's"),
        ("Pre-masters in Business", "Foundation"),
        ("Data Science MSc", "Master's"),
        ("Law LLM", "Master's"),
        ("Engineering PhD", "Doctorate"),
    ):
        dl, _, _ = classify_degree_level(title, "")
        assert dl == expected, f"{title}: expected {expected}, got {dl}"

    # verify_html derives missing degree_level from title (no degree_level_unconfirmed)
    html = """
    <html><body><main>
      <h1>Business Management (Top-up)</h1>
      <dl>
        <dt>Location</dt><dd>Luton</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
        <dt>Start date</dt><dd>September</dd>
      </dl>
      <p>International tuition fees: £16,500 per year for full-time international students.</p>
      <p>IELTS 6.0 overall with no band below 5.5.</p>
    </main></body></html>
    """
    resolved = {}
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/business-management-top-up",
        "https://www.example.ac.uk",
        {**_base_payload(course_name="Business Management (Top-up)", course_location="Luton", international_fee=16500.0, duration=1.0), "degree_level": None},
        university_id=115,
        central_checked=True,
        uni_city="Luton",
        resolved_out=resolved,
    )
    assert proof["bucket"] == "staged", f"Unexpected hold: {proof['reason_codes']}"
    assert "degree_level_unconfirmed" not in proof["reason_codes"]
    assert resolved["degree_level"] == "Bachelor's"

    # verify_html overrides misclassified Master's on Pre-masters in Business → Foundation
    pm_html = """
    <html><body><main>
      <h1>Pre-masters in Business</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
        <dt>Start date</dt><dd>September</dd>
      </dl>
      <p>IELTS 6.0 overall with no band below 5.5.</p>
    </main></body></html>
    """
    pm_resolved = {}
    pm_proof = verify_html(
        pm_html,
        "https://www.example.ac.uk/courses/pre-masters-in-business",
        "https://www.example.ac.uk",
        {**_base_payload(course_name="Pre-masters in Business", international_fee=None, duration=1.0), "degree_level": "Master's"},
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
        resolved_out=pm_resolved,
    )
    assert pm_proof["bucket"] == "staged"
    assert pm_resolved["degree_level"] == "Foundation"


def test_missing_or_undated_intake_on_multi_term_page_becomes_non_blocking_tbc():
    html = """
    <html><body><main>
      <h1>Public Health MSc</h1>
      <select name="entry_year">
        <option value="?term=2026-27" selected>2026-27</option>
        <option value="?term=2027-28">2027-28</option>
      </select>
      <dl>
        <dt>Location</dt><dd>Coventry</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
      </dl>
      <p>International tuition fees: £18,600 per year for full-time international students.</p>
      <p>IELTS 6.5 overall with no band below 5.5.</p>
    </main></body></html>
    """
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/public-health-msc?term=2026-27",
        "https://www.example.ac.uk",
        _base_payload(
            course_name="Public Health MSc",
            degree_level="Master's",
            course_location="Coventry",
            international_fee=18600.0,
            fee_year=2026,
            duration=1.0,
            intake_months=[],
            ielts_overall=6.5,
        ),
        university_id=77,
        central_checked=True,
        uni_city="Coventry",
    )
    assert proof["bucket"] == "staged", f"Expected staged with Intake TBC, got {proof['bucket']} {proof['reason_codes']}"
    assert "dated_intake_unconfirmed" not in proof["reason_codes"]
    assert "intake" in proof["tbc_fields"]


def test_name_matches_strips_site_pipe_and_parenthetical_slug_suffixes():
    from app.services.scraper.application_source import _name_matches

    assert _name_matches("Applied Biosciences BSc (Hons)", "BSc (Hons) Applied Biosciences | Cu Coventry")
    assert _name_matches("Architecture BSc (Hons)", "BSc (Hons) Architecture | Cu Coventry")
    assert _name_matches(
        "Business Management and Leadership BA (Hons)",
        "Business Management and Leadership BA (Hons) (Business Mgt Leadership)",
    )
    assert not _name_matches("Course finder", "Metrology for Industry Foundation Degree")
    assert not _name_matches("Postgraduate study", "Terrorism, International Crime and Global Security MA")


def test_catalogue_inventory_js_pagination_joint_honours_and_gap_warning():
    import asyncio, json
    from app.services.scraper.catalogue_inventory import is_joint_honours_hub, read_static_catalogue

    assert is_joint_honours_hub("Animation (Joint Honours)", "https://www.example.ac.uk/courses/animation-joint-honours")
    assert not is_joint_honours_hub("Animation and Filmmaking BA (Hons)", "https://www.example.ac.uk/courses/animation-and-filmmaking-ba-hons")
    assert not is_joint_honours_hub("Psychology and Sociology BA/BSc (Hons)", "https://www.example.ac.uk/courses/psychology-and-sociology-babsc-hons")

    pages_map = {
        "https://www.example.ac.uk/study/find-a-course/home.aspx": (
            '<html><head><script src="/js/course-finder.js"></script></head><body>'
            '<div id="results-count"></div></body></html>'
        ),
        "https://www.example.ac.uk/js/course-finder.js": (
            'function r(){var e="https://api.example.ac.uk",t="/course-search";'
            'fetch(e+t).then(function(){var l="/courses/"+i.sys.slug;updateURLPath("index",1);})}'
        ),
        "https://api.example.ac.uk/course-search": json.dumps({
            "TotalCount": 4, "PageCount": 2, "PageIndex": 0, "PageSize": 2,
            "Items": [
                {"title": "Animation (Joint Honours)", "sys": {"slug": "animation-joint-honours"}},
                {"title": "Animation and Filmmaking BA (Hons)", "sys": {"slug": "animation-and-filmmaking-ba-hons"}},
            ],
        }),
        "https://api.example.ac.uk/course-search?index=1": json.dumps({
            "TotalCount": 4, "PageCount": 2, "PageIndex": 1, "PageSize": 2,
            "Items": [
                {"title": "Animation and Game Art BA (Hons)", "sys": {"slug": "animation-and-game-art-ba-hons"}},
                {"title": "Psychology and Sociology BA/BSc (Hons)", "sys": {"slug": "psychology-and-sociology-babsc-hons"}},
            ],
        }),
    }

    async def fake_fetch(url):
        return pages_map.get(url, "")

    inv = asyncio.run(read_static_catalogue(
        ["https://www.example.ac.uk/study/find-a-course/home.aspx"],
        "https://www.example.ac.uk",
        [r"^https://www\.example\.ac\.uk/courses/[^/?#]+/?$"],
        [],
        max_courses=100,
        fetch=fake_fetch,
    ))
    sel_urls = {x["url"] for x in inv["selected"]}
    assert inv["catalogue_total"] == 4
    assert inv["joint_honours_hubs_skipped"] == 1
    assert len(sel_urls) == 3
    assert "https://www.example.ac.uk/courses/animation-joint-honours" not in sel_urls
    assert "https://www.example.ac.uk/courses/animation-and-filmmaking-ba-hons" in sel_urls
    assert "https://www.example.ac.uk/courses/animation-and-game-art-ba-hons" in sel_urls
    assert "https://www.example.ac.uk/courses/psychology-and-sociology-babsc-hons" in sel_urls
    assert inv["catalogue_gap_pct"] == 0.0
    assert inv["catalogue_gap_warning"] is False

    # Cap at 2 courses -> 33.3% gap (>2%) must trigger catalogue_gap_warning
    capped = asyncio.run(read_static_catalogue(
        ["https://www.example.ac.uk/study/find-a-course/home.aspx"],
        "https://www.example.ac.uk",
        [r"^https://www\.example\.ac\.uk/courses/[^/?#]+/?$"],
        [],
        max_courses=2,
        fetch=fake_fetch,
    ))
    assert capped["catalogue_gap_pct"] > 2.0
    assert capped["catalogue_gap_warning"] is True


def test_ielts_ignores_exit_graduation_requirement_and_keeps_entry():
    import asyncio
    from app.services.scraper.extractors import english_test as eng_ext

    html = (
        "<html><body><main><h1>Criminology and Sociology BA (Hons)</h1>"
        "<p>If English is not your first language you will need to show that you have "
        "language skills at IELTS level 6.0 (with no skill below 5.5) or equivalent.</p>"
        "<p>When you graduate, you will then need to show that you have language skills at "
        "IELTS level 7.0 with no element below 6.5.</p>"
        "</main></body></html>"
    )
    res = asyncio.run(eng_ext.extract(html, "https://www.example.ac.uk/courses/criminology-and-sociology"))
    ielts = next(r for r in res if r.field_key == "ielts_overall")
    assert ielts.value == 6.0
    assert ielts.normalized["ielts_listening"] == 5.5
    assert ielts.normalized["ielts_writing"] == 5.5


def test_duration_keeps_hero_full_time_years_despite_placement_available_badge():
    import asyncio
    from app.services.scraper.extractors import duration as dur_ext

    html = (
        "<html><body><main><h1>English Literature and Theatre BA (Hons)</h1>"
        "<div>Key facts: Fees International £17,700 3 years full-time (part-time option available) "
        "Placement available Study abroad available</div>"
        "<p>The project is flexible, with around 36 hours completed over 12 weeks alongside your studies.</p>"
        "</main></body></html>"
    )
    res = asyncio.run(dur_ext.extract(html, "https://www.example.ac.uk/courses/english-theatre"))
    assert res
    assert res[0].value == 3.0
    assert res[0].normalized["duration_term"] == "Year"


def test_category_and_degree_level_integrated_masters_medicine_and_celta():
    from app.services.scraper.category import classify_category
    from app.services.scraper.extractors.degree_level import classify_degree_level

    assert classify_category("Filmmaking and Screenwriting BA (Hons)") == "Media & Communications"
    assert classify_category("Screenwriting BA (Hons)") == "Media & Communications"

    for title, expected in [
        ("Adult and Mental Health Nursing MNurse", "Master's"),
        ("Pharmacy MPharm (Hons)", "Master's"),
        ("Physics MPhys (Hons)", "Master's"),
        ("Chemistry MChem (Hons)", "Master's"),
        ("Mathematics MMath (Hons)", "Master's"),
        ("Biology MBiol (Hons)", "Master's"),
        ("Medicine MBChB", "MBChB"),
        ("Medicine MBBS", "Bachelor of Medicine"),
        ("CELTA", "Certificate"),
        ("Learning and Teaching in Higher Education (PGCLTHE)", "Graduate Certificate"),
    ]:
        dl, _, _ = classify_degree_level(title, "")
        assert dl == expected, f"{title} -> got {dl!r}, expected {expected!r}"


def test_permanent_year_slug_with_current_facts_is_not_held_as_year_suffixed_source():
    from app.services.scraper.application_source import verify_html

    current_html = """
    <html><body><main>
      <h1>Criminology BA (Hons)</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>3 years full-time</dd>
        <dt>Start date</dt><dd>September 2027</dd>
      </dl>
      <p>International tuition fees for 2027/28: £17,700 per year for full-time international students.</p>
      <p>IELTS 6.0 overall with no band below 5.5.</p>
    </main></body></html>
    """
    proof = verify_html(
        current_html,
        "https://www.example.ac.uk/courses/criminology-ba-hons-2024",
        "https://www.example.ac.uk",
        _base_payload(course_name="Criminology BA (Hons)", course_location="Worcester", international_fee=17700.0, duration=3.0, fee_year=2027),
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
    )
    assert proof["bucket"] == "staged"
    assert proof.get("dated_slug_verified_current") is True

    archived_html = """
    <html><body><main>
      <h1>Criminology BA (Hons)</h1>
      <p>This page is for 2021/22 entry only. Archived course.</p>
    </main></body></html>
    """
    archived_proof = verify_html(
        archived_html,
        "https://www.example.ac.uk/courses/criminology-ba-hons-2021",
        "https://www.example.ac.uk",
        _base_payload(course_name="Criminology BA (Hons)", course_location="Worcester", international_fee=None, duration=3.0, fee_year=None),
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
    )
    assert archived_proof["bucket"] == "held"
    assert "year_suffixed_source" in archived_proof["reason_codes"]


def test_student_visa_eligibility_pgce_included_and_non_visa_excluded():
    from app.services.scraper.application_source import verify_html

    pgce_html = """
    <html><body><main>
      <h1>PGCE Secondary Mathematics with QTS</h1>
      <dl>
        <dt>Location</dt><dd>Worcester</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
        <dt>Start date</dt><dd>September 2027</dd>
      </dl>
      <p>International tuition fees for 2027/28: £18,900 per year for full-time international students.</p>
      <p>Includes school placements and leads to Qualified Teacher Status (QTS). IELTS 6.5 overall with no band below 6.0.</p>
    </main></body></html>
    """
    pgce_proof = verify_html(
        pgce_html,
        "https://www.example.ac.uk/courses/pgce-secondary-mathematics-with-qts",
        "https://www.example.ac.uk",
        _base_payload(course_name="PGCE Secondary Mathematics with QTS", course_location="Worcester", international_fee=18900.0, duration=1.0, fee_year=2027, ielts_overall=6.5, ielts_listening=6.0, ielts_reading=6.0, ielts_writing=6.0, ielts_speaking=6.0),
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
    )
    assert pgce_proof["bucket"] == "staged"

    for title, slug, expected_code in (
        ("International PGCE", "international-pgce", "online_only"),
        ("CELTA", "celta", "short_non_visa_course"),
        ("Subject Knowledge Enhancement", "subject-knowledge-enhancement", "short_non_visa_course"),
        ("Return to Nursing Practice", "return-to-nursing-practice", "requires_uk_registration_workplace"),
        ("Learning and Teaching in Higher Education (PGCLTHE)", "learning-and-teaching-in-higher-education-pgclthe", "workplace_based"),
        ("Assessment Only Route to QTS", "assessment-only-route", "workplace_based"),
        ("Early Years (0-8) Foundation Degree", "early-years-0-8-foundation-degree", "workplace_based"),
        ("Teaching and Learning Support FdA", "teaching-and-learning-support-fda", "workplace_based"),
    ):
        p = verify_html(
            pgce_html.replace("PGCE Secondary Mathematics with QTS", title),
            f"https://www.example.ac.uk/courses/{slug}",
            "https://www.example.ac.uk",
            _base_payload(course_name=title, course_location="Worcester", international_fee=18900.0, duration=1.0, fee_year=2027),
            university_id=113,
            central_checked=True,
            uni_city="Worcester",
        )
        assert p["bucket"] == "excluded", f"{title} expected excluded, got {p['bucket']}"
        assert expected_code in p["reason_codes"], f"{title} expected {expected_code}, got {p['reason_codes']}"


def test_duration_word_numbers_ignore_weeks_per_year_and_career_topup():
    import asyncio
    from app.services.scraper.extractors import duration as dur_ext

    midwifery_html = """
    <html><body><main>
      <h1>Midwifery BSc (Hons)</h1>
      <p>Overview: This is a three year full-time degree, each year is 45 weeks with seven weeks designated holiday.</p>
    </main></body></html>
    """
    res_mid = asyncio.run(dur_ext.extract(midwifery_html, "https://www.example.ac.uk/courses/midwifery-bsc-hons"))
    assert res_mid and res_mid[0].value == 3.0 and res_mid[0].normalized["duration_term"] == "Year"

    physio_html = """
    <html><body><main>
      <h1>Physiotherapy (Pre-registration) MSc</h1>
      <p>The course is studied full-time over two years, with each year comprising 46 weeks of learning to incorporate placements.</p>
    </main></body></html>
    """
    res_phy = asyncio.run(dur_ext.extract(physio_html, "https://www.example.ac.uk/courses/physiotherapy-msc-pre-registration"))
    assert res_phy and res_phy[0].value == 2.0 and res_phy[0].normalized["duration_term"] == "Year"

    na_html = """
    <html><body><main>
      <h1>Nursing Associate FdSc</h1>
      <p>International £17,700 2 years full-time Placement Apply now</p>
      <p>Anyone who has lived or worked abroad for a minimum of three months at any point before starting their programme of study will be asked to provide a police check.</p>
      <p>Students can go into careers as clinical associates and top-up to full BSc Nursing in 18 months.</p>
    </main></body></html>
    """
    res_na = asyncio.run(dur_ext.extract(na_html, "https://www.example.ac.uk/courses/nursing-associate-fdsc"))
    assert res_na and res_na[0].value == 2.0 and res_na[0].normalized["duration_term"] == "Year"

    pgce_sendi_html = """
    <html><body><main>
      <h1>PGCE Primary with SENDI</h1>
      <p>International £18,900 1 year full-time Placement Apply now</p>
      <p>You will train to teach pupils aged 5-11 years across Key Stage 1 and Key Stage 2.</p>
    </main></body></html>
    """
    res_pgce = asyncio.run(dur_ext.extract(pgce_sendi_html, "https://www.example.ac.uk/courses/pgce-primary-education-with-sendi-qts"))
    assert res_pgce and res_pgce[0].value == 1.0 and res_pgce[0].normalized["duration_term"] == "Year"


def test_workplace_required_entry_text_excludes_course():
    from app.services.scraper.application_source import verify_html

    html = """
    <html><body><main>
      <h1>Professional Practice BA (Hons) Top-up Degree</h1>
      <p>Location: Somerset Centre for Integrated Learning. Full-time, 1 year.</p>
      <p>Applicants must have current experience of working in a relevant professional setting.</p>
      <p>International tuition fee 2027/28: £17,700 per year.</p>
    </main></body></html>
    """
    proof = verify_html(
        html,
        "https://www.example.ac.uk/courses/professional-practice-ba-hons-top-up-degree",
        "https://www.example.ac.uk",
        _base_payload(course_name="Professional Practice BA (Hons) Top-up Degree", course_location="Somerset Centre for Integrated Learning", international_fee=17700.0, duration=1.0, fee_year=2027),
        university_id=113,
        central_checked=True,
        uni_city="Worcester",
    )
    assert proof["bucket"] == "excluded"
    assert "workplace_based" in proof["reason_codes"]














