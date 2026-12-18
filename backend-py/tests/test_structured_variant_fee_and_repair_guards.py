"""Regression tests for structured variant-JSON fee extraction, never-wipe-to-null
repair guards, and AI-fallback country-currency enforcement."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from bs4 import BeautifulSoup

from app.services.scraper.full_page_evidence import (
    extract_latest_international_fee,
    extract_structured_variant_fee,
)
from app.services.scraper.application_source import verify_html
from app.services.scraper.extractors import ai_fallback


UWL_ENTERTAINMENT_LAW_HTML = """
<html><head></head><body>
<h1>LLM Entertainment Law</h1>
<p>Funding: International {{ formatCurrencyValue(currentVariantData.field_p_cv_int_main_fee.name) }} per year</p>
<script type="application/json" data-drupal-selector="drupal-settings-json">
{
  "variants_ids": ["126865", "126867"],
  "variants_data": {
    "126865": {
      "id": 126865,
      "field_p_cv_study_options": [{"target_id": 33, "name": "Full-time"}],
      "field_p_cv_start_year_month": {"target_id": 1898, "name": "September 2027"},
      "field_p_cv_duration": {"target_id": 46, "name": "1 year"},
      "field_p_cv_int_main_fee": {"target_id": 2042, "name": "17750"},
      "field_p_cv_uk_eu_main_fee": {"target_id": 961, "name": "11200"},
      "field_p_cv_fee_per_year": true
    },
    "126867": {
      "id": 126867,
      "field_p_cv_study_options": [{"target_id": 34, "name": "Part-time"}],
      "field_p_cv_start_year_month": {"target_id": 1898, "name": "September 2027"},
      "field_p_cv_duration": {"target_id": 52, "name": "2 years"},
      "field_p_cv_int_main_fee": {"target_id": 2043, "name": "8875"},
      "field_p_cv_uk_eu_main_fee": {"target_id": 2044, "name": "5600"},
      "field_p_cv_fee_per_year": true
    }
  }
}
</script>
</body></html>
"""

UWL_PART_TIME_FALSE_FEE_HTML = """
<html><body>
<h1>Executive MSc Aviation Data Analytics Management</h1>
<script type="application/json" data-drupal-selector="drupal-settings-json">
{
  "variants_ids": ["126509"],
  "variants_data": {
    "126509": {
      "id": 126509,
      "field_p_cv_study_options": [{"target_id": 34, "name": "Part-time"}],
      "field_p_cv_start_year_month": {"target_id": 1898, "name": "September 2027"},
      "field_p_cv_int_main_fee": false,
      "field_p_cv_uk_eu_main_fee": false,
      "field_p_cv_fee_per_year": false
    }
  }
}
</script>
</body></html>
"""


def test_extract_structured_variant_fee_reads_full_time_gbp_and_year():
    url = "https://www.uwl.ac.uk/course/postgraduate/entertainment-law"
    hit = extract_structured_variant_fee(UWL_ENTERTAINMENT_LAW_HTML, url)
    assert hit is not None
    assert hit["international_fee"] == 17750.0
    assert hit["currency"] == "GBP"
    assert hit["fee_year"] == 2027
    assert hit["fee_term"] == "Annual"
    assert "Full-time" in hit["snippet"]
    assert "2027" in hit["snippet"]

    # Also returned through extract_latest_international_fee when visible text has Vue template
    hit2 = extract_latest_international_fee(
        "LLM Entertainment Law Funding: International {{ formatCurrencyValue(...) }}",
        url,
        raw_html=UWL_ENTERTAINMENT_LAW_HTML,
    )
    assert hit2 is not None
    assert hit2["international_fee"] == 17750.0
    assert hit2["currency"] == "GBP"
    assert hit2["fee_year"] == 2027


def test_extract_structured_variant_fee_ignores_false_and_part_time_only():
    url = "https://www.uwl.ac.uk/course/postgraduate/aviation-data-analytics-management"
    assert extract_structured_variant_fee(UWL_PART_TIME_FALSE_FEE_HTML, url) is None


def test_repair_never_wipes_existing_non_null_fee_to_null():
    html = """
    <html><body>
    <h1>LLM Entertainment Law</h1>
    <p>Full-time on campus study in London for international students. IELTS 6.5 overall.</p>
    </body></html>
    """
    resolved: dict = {}
    res = verify_html(
        html,
        "https://www.uwl.ac.uk/course/postgraduate/entertainment-law",
        "https://www.uwl.ac.uk",
        {
            "course_name": "LLM Entertainment Law",
            "international_fee": 17750.0,
            "currency": "GBP",
            "fee_term": "Annual",
            "study_load": "Full Time",
            "study_mode": "On Campus",
            "course_location": "West London campus",
            "ielts_overall": 6.5,
        },
        university_id=81,
        resolved_out=resolved,
    )
    assert "international_fee" not in resolved or resolved["international_fee"] is not None
    assert resolved.get("fee_term") != "TBC by university"
    assert "fee" not in (res.get("tbc_fields") or [])


def test_verify_html_extracts_uwl_variants_data_fee_year_and_gbp():
    resolved: dict = {}
    verify_html(
        UWL_ENTERTAINMENT_LAW_HTML,
        "https://www.uwl.ac.uk/course/postgraduate/entertainment-law",
        "https://www.uwl.ac.uk",
        {
            "course_name": "LLM Entertainment Law",
            "international_fee": None,
            "currency": "GBP",
            "fee_term": None,
            "fee_year": None,
            "study_load": "Full Time",
            "study_mode": "On Campus",
            "course_location": "West London campus",
            "ielts_overall": 6.5,
        },
        university_id=81,
        resolved_out=resolved,
    )
    assert resolved.get("international_fee") == 17750.0
    assert resolved.get("currency") == "GBP"
    assert resolved.get("fee_year") == 2027
    assert resolved.get("fee_term") == "Annual"


def test_ai_fallback_never_sets_aud_against_uk_country_even_if_aud_in_text():
    class FakeResp:
        skipped = False
        skip_reason = None
        text = '{"fee_currency": "AUD"}'
        cost_usd = 0.0

    html = (
        "<html><body><p>International students from Australia (AUD) and worldwide study "
        "full-time on campus in London at the University of West London for the MSc degree programme.</p></body></html>"
    )
    with patch.object(ai_fallback.gemini_client, "generate", new=AsyncMock(return_value=FakeResp())):
        out = asyncio.run(
            ai_fallback.fill_missing(
                {"international_fee": 17750},
                html=html,
                url="https://www.uwl.ac.uk/course/postgraduate/entertainment-law",
                fields=["fee_currency"],
                country="United Kingdom",
            )
        )
    assert out.get("fee_currency") == "GBP"
