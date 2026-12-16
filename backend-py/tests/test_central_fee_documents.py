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
