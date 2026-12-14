"""Stage 3 unit tests: agnostic extractors, embedded JSON IELTS, category taxonomy, and first-run auto-config."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.services.scraper.auto_selector_learner import (
    learn_domain_selectors,
    persist_learned_selectors,
)
from app.services.scraper.category import classify_category
from app.services.scraper.extractors.embedded_english import extract_unambiguous_ielts
from app.services.scraper.field_normalizers import normalize_multi_campus_location


_SAMPLE_PAGES = [
    (
        "https://www.newuni.ac.uk/courses/computer-science",
        "<html><body><main>"
        "<h1 class='course-title'>Computer Science BSc (Hons)</h1>"
        "<div class='intl-fee-box'>International fee: £17,500 per year</div>"
        "<div class='ielts-entry'>IELTS 6.0 overall with no element below 5.5</div>"
        "<span class='course-duration'>3 years full-time</span>"
        "<span class='campus-location'>City Campus</span>"
        "<span class='intake-start'>September, January</span>"
        "</main></body></html>"
        + (" " * 120),
    ),
    (
        "https://www.newuni.ac.uk/courses/accounting-finance",
        "<html><body><main>"
        "<h1 class='course-title'>Accounting and Finance BA (Hons)</h1>"
        "<div class='intl-fee-box'>International fee: £16,900 per year</div>"
        "<div class='ielts-entry'>IELTS 6.5 overall with no component below 6.0</div>"
        "<span class='course-duration'>3 years full-time</span>"
        "<span class='campus-location'>City Campus</span>"
        "<span class='intake-start'>September</span>"
        "</main></body></html>"
        + (" " * 120),
    ),
    (
        "https://www.newuni.ac.uk/courses/data-science-msc",
        "<html><body><main>"
        "<h1 class='course-title'>Data Science MSc</h1>"
        "<div class='intl-fee-box'>International fee: £18,900 per year</div>"
        "<div class='ielts-entry'>IELTS 6.5 overall with no band below 5.5</div>"
        "<span class='course-duration'>1 year full-time</span>"
        "<span class='campus-location'>Riverside Campus</span>"
        "<span class='intake-start'>September, February</span>"
        "</main></body></html>"
        + (" " * 120),
    ),
]


def test_first_run_auto_selector_learner_infers_and_persists_domain_rules():
    learned = learn_domain_selectors(_SAMPLE_PAGES)
    assert learned["course_name"]["css"] == "h1.course-title"
    assert learned["international_fee"]["css"] == "div.intl-fee-box"
    assert learned["ielts_overall"]["css"] == "div.ielts-entry"
    assert learned["duration"]["css"] == "span.course-duration"
    assert learned["course_location"]["css"] == "span.campus-location"
    assert learned["intake_months"]["css"] == "span.intake-start"

    uni = SimpleNamespace(id=999, scrape_config={"auto_config": {"extraction_rules": {"course_name": {"css": "h1.manual"}}}})

    class _FakeDB:
        committed = False
        async def get(self, _model, _pk):
            return uni
        async def commit(self):
            self.committed = True

    db = _FakeDB()
    merged = asyncio.run(persist_learned_selectors(db, 999, learned))
    assert db.committed is True
    # Existing manual rule is preserved, newly learned fields are merged in
    assert merged["course_name"]["css"] == "h1.manual"
    assert merged["international_fee"]["css"] == "div.intl-fee-box"
    assert uni.scrape_config["auto_config"]["_auto_generated"] is True


def test_embedded_english_prefers_most_specific_profile_for_same_overall_and_fails_closed_on_conflict():
    html_same = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        '{"summary":"IELTS 6.0 overall","detail":"IELTS 6.0 overall with no element below 5.5"}'
        '</script></body></html>'
    )
    parsed, snip = extract_unambiguous_ielts(html_same)
    assert parsed["overall"] == 6.0
    assert parsed["writing"] == 5.5
    assert snip

    html_conflict = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        '{"a":"IELTS 6.0 overall","b":"IELTS 7.0 overall"}'
        '</script></body></html>'
    )
    parsed_c, snip_c = extract_unambiguous_ielts(html_conflict)
    assert parsed_c == {}
    assert snip_c is None


def test_agnostic_category_taxonomy_eliminates_other_on_common_titles():
    assert classify_category("Sport and Exercise Science BSc (Hons)") == "Medicine & Health"
    assert classify_category("Quantity Surveying BSc (Hons)") == "Architecture, Building & Design"
    assert classify_category("Game Art BA (Hons)") == "Media & Communications"
    assert classify_category("Cybersecurity MSc") == "Computer Science & IT"
    assert classify_category("Early Years Education BA (Hons)") == "Education & Social Work"
    assert classify_category("Drama and Acting BA (Hons)") == "Arts, Humanities & Social Sciences"
    assert classify_category("Nutrition and Dietetics BSc (Hons)") == "Medicine & Health"


def test_multi_campus_location_formatting():
    assert normalize_multi_campus_location(
        "Coventry University (Coventry) Coventry University (Vauxhall, London)"
    ) == "Coventry / Vauxhall, London"
