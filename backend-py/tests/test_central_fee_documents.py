"""Unit tests for generic central fee spreadsheets (XLSX/CSV) and placement-variant duration."""
import io
import openpyxl

from app.services.accuracy_gate import _sane_duration_months
from app.services.scraper.central_fee_documents import (
    match_course_in_fee_rows,
    parse_fee_spreadsheet_bytes,
    pick_newest_fee_document_urls,
)
from app.services.scraper.full_page_evidence import (
    extract_full_time_duration,
    has_placement_year_variant,
)


def _sample_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "International Tuition"
    ws.append(["UNIVERSITY OF WORCESTER TUITION FEES - INTERNATIONAL STUDENTS (NON-EU)"])
    ws.append(["ACADEMIC YEAR 2026-27"])
    ws.append(["Type", "Mode of Study", "Award", "Description", "Fee £"])
    ws.append(["Undergraduate", "Full time", "Pre-Masters", "Pre-Masters in Business", 15300])
    ws.append(["Postgraduate", "Full time", "MPhil & PhD", "MPhil & PhD per annum", 18400])
    ws.append(["Postgraduate", "Full time", "Masters Degree", "MA / MSc\xa0/ MBA / LLM / MRes (see exceptions)", 18400])
    ws.append(["Postgraduate", "Full time", "Masters Degree", "MSc Physician Associate - per annum", 23100])
    ws.append(["Postgraduate", "Full time", "PGCE", "PGCE", 18400])
    ws.append(["Postgraduate", "Part time", "MPhil & PhD", "MPhil & PhD per annum", 9200])
    ws.append(["Undergraduate", "Sandwich year", "Honours Degree", "Sandwich year in UK", "10% of course fee"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_xlsx_and_match_specific_course_over_generic_award():
    url = "https://www.worcester.ac.uk/documents/26-27-International.xlsx"
    rows = parse_fee_spreadsheet_bytes(_sample_xlsx_bytes(), url)
    # Part-time and percentage rows must be excluded
    assert all(r["fee"] != 9200 for r in rows)
    assert all(r["fee_year"] == 2026 for r in rows)

    pa = match_course_in_fee_rows(rows, course_name="Physician Associate MSc", degree_level="Master's")
    assert pa is not None and pa["international_fee"] == 23100.0 and pa["source"] == "central_document"

    phd = match_course_in_fee_rows(rows, course_name="Biological Sciences MPhil and PhD", degree_level="Doctorate")
    assert phd is not None and phd["international_fee"] == 18400.0 and phd["source"] == "central_document"

    pm = match_course_in_fee_rows(rows, course_name="Pre-masters in Business", degree_level="Pathway")
    assert pm is not None and pm["international_fee"] == 15300.0

    crim = match_course_in_fee_rows(rows, course_name="Applied Criminology MA", degree_level="Master's")
    assert crim is not None and crim["international_fee"] == 18400.0


def test_placement_variant_duration_adds_one_year():
    page_text = "Duration\nFull-time: 1 year\n"
    url = "https://www.worcester.ac.uk/courses/logistics-and-supply-chain-management-msc"
    assert has_placement_year_variant("Logistics and Supply Chain Management MSc (with 12 Month Placement)") is True
    d_place = extract_full_time_duration(
        page_text, url, course_name="Logistics and Supply Chain Management MSc (with 12 Month Placement)"
    )
    assert d_place is not None and d_place["duration"] == 2.0 and d_place["duration_term"] == "Year"

    d_base = extract_full_time_duration(
        page_text, url, course_name="Logistics and Supply Chain Management MSc"
    )
    assert d_base is not None and d_base["duration"] == 1.0 and d_base["duration_term"] == "Year"


def test_topup_url_recognised_by_accuracy_gate():
    ok, _ = _sane_duration_months(
        1.0, "Year", "Integrated Working with Children & Families", "Bachelor's",
        "https://www.worcester.ac.uk/courses/integrated-working-with-children-families-ba-hons-top-up-degree",
    )
    assert ok is True


def test_newest_fee_document_url_wins():
    urls = [
        "https://www.worcester.ac.uk/documents/26-27-International.xlsx",
        "https://www.worcester.ac.uk/documents/27-28-International.xlsx",
    ]
    assert pick_newest_fee_document_urls(urls)[0].endswith("27-28-International.xlsx")


def test_banner_and_open_day_images_filtered_in_vision_and_gate():
    from app.services.accuracy_gate import _BANNER_IMAGE_URL_RE
    from app.services.scraper.per_course_vision import _extract_img_candidates

    bad_url = "https://www.worcester.ac.uk/images/banner-images/virtual-open-day-banner.x9aff2efb.jpg?crop=760,640"
    assert _BANNER_IMAGE_URL_RE.search(bad_url) is not None
    html = f'<div><h2>Entry Requirements</h2><img src="{bad_url}" alt="Open Day"/><img src="/docs/ielts-table.png" alt="IELTS"/></div>'
    candidates, _tier0 = _extract_img_candidates(html, "https://www.worcester.ac.uk/courses/test")
    urls = [u for u, _alt in candidates]
    assert bad_url not in urls
    assert "https://www.worcester.ac.uk/docs/ielts-table.png" in urls


def test_generic_intake_and_around_duration_extractors():
    from app.services.scraper.full_page_evidence import (
        extract_full_page_intakes,
        extract_full_time_duration,
    )

    u = "https://www.worcester.ac.uk/courses/cultural-studies-ma"
    txt_cs = "Duration\nFull-time: Around 13 months, from early September\n"
    d = extract_full_time_duration(txt_cs, u)
    assert d is not None and d["duration"] == 13.0 and d["duration_term"] == "Month"
    i_cs = extract_full_page_intakes(txt_cs, u)
    assert i_cs is not None and i_cs["intake_months"] == ["September"]

    txt_spa = "As a full-time student you will study across two semesters, starting in September and finishing in the following September."
    i_spa = extract_full_page_intakes(txt_spa, "https://www.worcester.ac.uk/courses/sport-performance-analysis-msc")
    assert i_spa is not None and i_spa["intake_months"] == ["September"]

    html_dom = '<a class="btn" href="/apply">Apply for September enrolment</a>'
    i_dom = extract_full_page_intakes("Apply for September enrolment", "https://www.worcester.ac.uk/courses/understanding-domestic", raw_html=html_dom)
    assert i_dom is not None and i_dom["intake_months"] == ["September"]

    html_pm = '<a href="/apply1">Apply now - full time (January)</a><a href="/apply2">Apply now - full time (September)</a><a href="/apply3">Apply part time (May)</a>'
    i_pm = extract_full_page_intakes("", "https://www.worcester.ac.uk/courses/pre-masters-in-business", raw_html=html_pm)
    assert i_pm is not None and i_pm["intake_months"] == ["January", "September"]


def test_named_course_scope_lock_and_course_options_and_ielts_no_less_than_in_component():
    from app.services.assistant_document_review import requested
    from app.services.scraper.full_page_evidence import (
        extract_course_options_intakes_and_durations,
        extract_full_page_intakes,
        extract_verified_ielts,
    )

    # A) Named courses must NOT trigger full-university IELTS guidance sweep
    msg = {
        "content": (
            "Repair these 2 named rows: (1) Understanding Domestic Abuse and Sexual Violence MA - set IELTS bands 5.5 each; "
            "(2) Human Resource Management MSc (https://www.worcester.ac.uk/courses/msc-human-resource-management) - fix intake."
        )
    }
    assert requested(msg) is False

    # C1) Course-options list + intakeData JSON captures ALL start months & per-intake durations
    opt_text = (
        "Jan 2027 - Worcester, Full-time (part-time option available)\n"
        "Sep 2027 - Worcester, Full-time (part-time option available)\n"
        "Jan 2028 - Worcester, Full-time (part-time option available)\n"
    )
    opt_html = (
        '{"label":"Jan 2027","intakeData":{"duration":18,"durationMode":"Months"}},'
        '{"label":"Sep 2027","intakeData":{"duration":1,"durationMode":"Year"}}'
    )
    url = "https://www.worcester.ac.uk/courses/msc-human-resource-management"
    opts = extract_course_options_intakes_and_durations(opt_html, opt_text, url)
    assert opts is not None
    assert opts["intake_months"] == ["January", "September"]
    assert opts["per_intake_durations"] == {"January": "18 Month", "September": "1 Year"}
    ih = extract_full_page_intakes(opt_text, url, raw_html=opt_html)
    assert ih is not None and ih["intake_months"] == ["January", "September"]

    # C2) "no less than 5.5 in component" (missing "each") still extracts all 4 bands
    dom_txt = "The IELTS score for international applicants is 6.5 (with no less than 5.5 in component)."
    eh = extract_verified_ielts(dom_txt, "https://www.worcester.ac.uk/courses/understanding-domestic")
    assert eh is not None
    assert eh["ielts_overall"] == 6.5
    assert eh["ielts_listening"] == 5.5 and eh["ielts_speaking"] == 5.5

    # C3) Independent reader verifies both "no less than 5.5 in component" and "Jan 2027 / Sep 2027"
    from app.services.assistant_independent_reader import regex_values
    assert {"ielts_listening": 5.5} in regex_values("ielts_listening", dom_txt, {})
    assert {"intake_months": ["January", "September"]} in regex_values("intake_months", opt_text, {})


def test_inspect_source_preserves_aspnet_page_wrapper_form():
    import asyncio
    from app.services.scrape_assistant_tools import inspect_source

    html = (
        '<!DOCTYPE html><html><head><title>Understanding Domestic Abuse MA</title></head>'
        '<body><form id="form1" method="post">'
        '<main><h1>Understanding Domestic Abuse and Sexual Violence MA/PGCert/PGDip</h1>'
        '<p>This postgraduate course equips practitioners with specialist skills for working with '
        'survivors of domestic abuse and sexual violence across health and social care settings.</p>'
        '<p>The IELTS score for international applicants is 6.5 (with no less than 5.5 in component).</p>'
        '</main></form></body></html>'
    ).encode("utf-8")
    res = asyncio.run(inspect_source(
        "https://www.worcester.ac.uk/courses/understanding-domestic-and-sexual-violence-mapg-certpg-dip",
        "https://www.worcester.ac.uk",
        raw_body=html,
    ))
    assert res["verified"] is True
    assert "6.5" in (res.get("_fullText") or "") and "5.5" in (res.get("_fullText") or "")

    # Also verify english_test.py extracts all 4 bands from "no less than 5.5 in component"
    from app.services.scraper.extractors.english_test import extract as extract_english
    evs = asyncio.run(extract_english(
        html.decode("utf-8"),
        "https://www.worcester.ac.uk/courses/understanding-domestic-and-sexual-violence-mapg-certpg-dip",
    ))
    by_key = {e.field_key: e.normalized for e in evs}
    ielts = by_key.get("ielts_overall") or {}
    assert ielts.get("ielts_overall") == 6.5
    assert ielts.get("ielts_listening") == 5.5
    assert ielts.get("ielts_reading") == 5.5
    assert ielts.get("ielts_writing") == 5.5
    assert ielts.get("ielts_speaking") == 5.5


def test_named_row_scoping_relative_paths_and_fee_extractor_rejects_per_module_and_home():
    from app.services.assistant_eligibility import scope
    from app.services.assistant_field_edits import evidence_edit_fields
    from app.services.scraper.full_page_evidence import extract_latest_international_fee

    samples = [
        {"id": 65423, "name": "Film MRes", "url": "https://www.worcester.ac.uk/courses/film-mres", "status": "pending"},
        {"id": 65434, "name": "Sociology MRes", "url": "https://www.worcester.ac.uk/courses/sociology-mres", "status": "pending"},
        {"id": 65424, "name": "History MRes", "url": "https://www.worcester.ac.uk/courses/history-mres", "status": "pending"},
        {"id": 65429, "name": "Media and Culture MRes", "url": "https://www.worcester.ac.uk/courses/media-and-culture-mres", "status": "pending"},
        {"id": 65437, "name": "International Business and Management Studies MRes", "url": "https://www.worcester.ac.uk/courses/international-business-and-management-studies-msc-by-research-202527", "status": "pending"},
        {"id": 61511, "name": "Human Resource Management MSc", "url": "https://www.worcester.ac.uk/courses/msc-human-resource-management", "status": "pending"},
        {"id": 61375, "name": "Cyber Security MSc", "url": "https://www.worcester.ac.uk/courses/cyber-security-msc", "status": "pending"},
        {"id": 61394, "name": "Filmmaking BA (Hons)", "url": "https://www.worcester.ac.uk/courses/filmmaking-ba-hons", "status": "pending"},
    ]
    prompt = (
        'Field repair: international fee is wrong on 6 named pending Worcester rows. Act only on these rows. '
        'Each official course page says: "The standard fee for full-time international students enrolling on '
        'MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900". '
        '1) Film MRes (courses/film-mres): 1575 -> 18900. '
        '2) Sociology MRes (courses/sociology-mres): 1575 -> 18900. '
        '3) History MRes (courses/history-mres): 1575 -> 18900. '
        '4) Media and Culture MRes (courses/media-and-culture-mres): 1575 -> 18900. '
        '5) International Business and Management Studies MRes: 18400 -> 18900. '
        '6) Human Resource Management MSc (#61511) (overwritten during intake repair): 9730 -> 18900.'
    )
    matched = scope(prompt, samples)
    assert {r["id"] for r in matched} == {65423, 65434, 65424, 65429, 65437, 61511}
    assert evidence_edit_fields(prompt) == {"international_fee"}

    # Fee extractor must reject £1,575 per 15-credit module (part-time) and £9,730 UK/home,
    # and pick £18,900 (2027/28) over £18,400 (2026/27) and yearless International £18,400.
    page_text = (
        "UK and EU £9,730. International £18,400.\n"
        "The standard tuition fees for part-time international students enrolling on MA/MSc/MBA/MRes/PG Cert/PG Dip "
        "degrees in the academic year 2027/28 are £1,575 per 15-credit module, £3,150 per 30-credit module.\n"
        "In 2026/27 the standard fee for full-time international students enrolling on MA/MSc/MBA and MRes degrees is £18,400 per year.\n"
        "The standard fee for full-time international students enrolling on MA/MSc/MBA and MRes degrees in the academic year 2027/28 is £18,900."
    )
    fee = extract_latest_international_fee(
        page_text, "https://www.worcester.ac.uk/courses/film-mres",
        course_name="Film MRes", degree_level="Postgraduate",
    )
    assert fee is not None
    assert fee["international_fee"] == 18900.0
    assert fee["fee_year"] == 2027
    assert fee["currency"] == "GBP"
