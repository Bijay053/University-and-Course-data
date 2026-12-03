from types import SimpleNamespace
import json
from unittest.mock import AsyncMock

import pytest

from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_course_english import entry_source, recover, scores
from app.services.scraper.extractors.aru_alternative_recovery import recover_course_alternatives_only
from app.services.scraper.requirement_status import build_requirement_status
from tests.test_aru_alternative_english import POLICY

GUID = "0eed1a46-125d-4011-a696-b82d92c970bb"
URL = "https://www.aru.ac.uk/study/postgraduate/postgraduate-diploma-nursing-mental-health"
NAME = "Postgraduate Diploma Nursing (Mental Health)"
QUOTE = ("Applicants for whom English is not their first language can demonstrate proficiency "
         "via an Occupational English Test with a grade of C+ in writing and B in the "
         "reading, listening and speaking sections or an English Language Testing System "
         "(IELTS) test with an overall score of 7.0 and at least a 6.5 in the writing section "
         "and at least a 7.0 in the reading, listening and speaking sections.")


def page(name=NAME, award="PG Dip", *, extra=""):
    return (f"<html><title>{name} - {award} - ARU</title>"
            f'<div id="utopian-course-container-id"><div id="utopian-course-overview"><h1>{name}</h1></div>'
            '<section id="entry_requirements"><h2>Entry requirements</h2>'
            '<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
            'Standard entry requirements</span>'
            f'<div class="entry-requirements_astra-data"><input type="hidden" value="{GUID}"></div>'
            f"</div>{extra}</section></div><aside>IELTS 9 with 9 in each band</aside></html>")


@pytest.fixture(autouse=True)
def clear_policy_cache():
    aru._POLICIES.clear()
    yield
    aru._POLICIES.clear()


def test_nursing_named_components_are_not_inferred_from_oet_or_overall():
    assert scores(QUOTE) == {"ielts_overall": 7, "ielts_writing": 6.5,
                             "ielts_reading": 7, "ielts_listening": 7, "ielts_speaking": 7}


def test_modern_identity_uses_exact_own_course_schema_not_a_marketing_title_substring():
    html = page("Nursing (Adult)", "BSc (Hons)").replace(
        "<title>Nursing (Adult) - BSc (Hons) - ARU</title>",
        "<title>Adult nursing degree course - BSc (Hons) - ARU</title>")
    schema = '<script type="application/ld+json">' + json.dumps({
        "@type": "Course", "name": "Nursing (Adult)",
        "educationalCredentialAwarded": "BSc (Hons)"}) + "</script>"
    assert entry_source(html, URL) is None
    assert entry_source(html + schema, URL)
    assert entry_source(html + schema.replace("Nursing (Adult)", "Nursing (Child)"), URL) is None


def test_alternative_and_conditional_ielts_profiles_are_not_flattened():
    assert scores("IELTS 6.5 with 5.5 in each band, or IELTS 6 with 6 in each band") is None
    assert scores("IELTS 7 with 6.5 in each band except Writing") is None


@pytest.mark.asyncio
async def test_real_repair_payload_and_verification_status_cover_all_five_nursing_scores():
    endpoint = entry_source(page(), URL)
    fetch = AsyncMock(side_effect=lambda url: page() if url == URL else f"<p>{QUOTE}</p>")
    result = await recover_course_alternatives_only(URL, NAME, aru.FIELDS, fetch=fetch)
    assert result and not result.get("error")
    assert set(result["payload"]) == set(aru.FIELDS) | {"extraction_method"}
    assert all(e["source_url"] == endpoint and e["snippet"] == QUOTE
               and e["decision_status"] == "selected" for e in result["evidence"])
    row = SimpleNamespace(**result["payload"])
    state = build_requirement_status(row, evidence=result["evidence"], source_url=URL)
    assert state["englishComponents"]["state"] == "verified"
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_pharmaceutical_science_requires_own_overall_and_explicit_policy_referral():
    name = "Pharmaceutical Science"
    url = "https://www.aru.ac.uk/study/postgraduate/pharmaceutical-science"
    extra = ('<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
             'English language requirements</span><p>Meet our <a href="/international/entry-requirements">'
             'English language requirements for postgraduate courses</a>.</p></div>')
    html = page(name, "MSc", extra=extra)
    fetch = AsyncMock(side_effect=lambda u: POLICY if u == aru.POLICY_URL else "<p>IELTS 6.5</p>")
    result = await recover(html, url, name + " - MSc", fetch)
    assert result and result["payload"]["ielts_overall"] == 6.5
    assert all(result["payload"][f] == 5.5 for f in aru.FIELDS if f != "ielts_overall")
    assert await recover(page(name, "MSc"), url, name + " - MSc", fetch) is None


@pytest.mark.asyncio
async def test_course_specific_higher_rule_cannot_borrow_standard_components():
    html = page("Advanced Practice", "MSc")
    fetch = AsyncMock(return_value="<p>IELTS 7.0 overall</p>")
    assert await recover(html, URL, "Advanced Practice MSc", fetch) is None


@pytest.mark.asyncio
async def test_own_standard_referral_and_current_constraints_support_all_seventeen_fields():
    from app.services.scraper.extractors.aru_alternative_recovery import ENGLISH_FIELDS
    name = "Pharmaceutical Science"
    url = "https://www.aru.ac.uk/study/postgraduate/pharmaceutical-science"
    extra = ('<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
             'English language requirements</span><a href="/international/entry-requirements">'
             'English language requirements for postgraduate courses</a></div>')
    html = page(name, "MSc", extra=extra)
    fetch = AsyncMock(side_effect=lambda u: html if u == url else
                      POLICY if u == aru.POLICY_URL else "<p>IELTS 6.5</p>")
    result = await recover_course_alternatives_only(url, name + " - MSc", ENGLISH_FIELDS, fetch=fetch)
    assert result and not result.get("error")
    assert len(result["evidence"]) == 17
    assert result["payload"]["pte_overall"] == 61
    assert result["payload"]["toefl_overall"] == 88
    assert result["payload"]["ielts_overall"] == 6.5


@pytest.mark.asyncio
async def test_a_higher_current_course_rule_cannot_fall_through_to_standard_policy():
    name = "Pharmaceutical Science"
    url = "https://www.aru.ac.uk/study/postgraduate/pharmaceutical-science"
    extra = ('<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
             'English language requirements</span><a href="/international/entry-requirements">'
             'English language requirements for postgraduate courses</a></div>')
    html = page(name, "MSc", extra=extra)
    fetch = AsyncMock(side_effect=lambda u: html if u == url else
                      POLICY if u == aru.POLICY_URL else "<p>IELTS 7.0 overall</p>")
    result = await recover_course_alternatives_only(url, name, aru.FIELDS, fetch=fetch)
    # The course's own higher overall is corrected; the standard policy's
    # 5.5 components are never borrowed for it.
    assert set(result["payload"]) == {"ielts_overall", "extraction_method"}
    assert result["payload"]["ielts_overall"] == 7.0
    assert [e["field_key"] for e in result["evidence"]] == ["ielts_overall"]


@pytest.mark.asyncio
async def test_current_legacy_widget_can_prove_higher_components_without_the_standard_policy():
    from tests.test_aru_embedded_english import page as legacy_page, URL as legacy_url
    html = legacy_page()
    quote = "IELTS 6.5 with no element lower than 6.5 (Academic level)."
    body = json.dumps([{"AcademicYear": "2026/7", "GroupItems": [
        {"GroupName": "Main", "Text": [quote]}]}])
    fetch = AsyncMock(side_effect=lambda u: html if u == legacy_url else
                      POLICY if u == aru.POLICY_URL else body)
    result = await recover_course_alternatives_only(legacy_url, "Illustration", aru.FIELDS, fetch=fetch)
    assert result and not result.get("error")
    assert all(result["payload"][field] == 6.5 for field in aru.FIELDS)
    assert all("/api/coursewidget/multipleentryrequirements?" in e["source_url"]
               and e["snippet"] == quote for e in result["evidence"])



@pytest.mark.asyncio
async def test_combined_ielts_and_alternative_request_keeps_higher_legacy_ielts_profile():
    """History-style courses: a higher own IELTS rule must still be written when
    the generic PTE/TOEFL equivalents do not apply; alternatives stay unchanged."""
    from app.services.scraper.extractors.aru_alternative_recovery import FIELDS
    from tests.test_aru_embedded_english import page as legacy_page, URL as legacy_url
    html = legacy_page()
    quote = "IELTS 6.5 with no element lower than 6.5 (Academic level)."
    body = json.dumps([{"AcademicYear": "2026/7", "GroupItems": [
        {"GroupName": "Main", "Text": [quote]}]}])
    fetch = AsyncMock(side_effect=lambda u: html if u == legacy_url else
                      POLICY if u == aru.POLICY_URL else body)
    result = await recover_course_alternatives_only(
        legacy_url, "Illustration", set(aru.FIELDS) | FIELDS, fetch=fetch)
    assert result and not result.get("error")
    assert set(result["payload"]) == set(aru.FIELDS) | {"extraction_method"}
    assert all(result["payload"][field] == 6.5 for field in aru.FIELDS)
    assert not any(e["field_key"] in FIELDS for e in result["evidence"])

def test_only_the_main_award_widget_is_used_even_when_placement_is_open():
    old = f'<div class="entry-requirements_astra-data"><input type="hidden" value="{GUID}"></div>'
    new = ('<button class="utopian-tabs-container__tab--btn-main-award" role="tab" '
           'aria-selected="true" aria-controls="core-entry">PG Dip</button>'
           f'<div id="core-entry" role="tabpanel">{old}</div>'
           '<div id="placement" role="tabpanel" class="utopian-tabs-container__tab-panel--open">'
           + old.replace(GUID, "b0079973-3f9c-4de0-a7e6-6200cf265de3") + "</div>")
    assert entry_source(page().replace(old, new), URL).endswith(GUID)


@pytest.mark.parametrize("change", [
    lambda h: h.replace(GUID, "https://evil.test"),
    lambda h: h.replace('id="entry_requirements"', 'id="related_courses"'),
    lambda h: h.replace("Entry requirements", "Related courses").replace('id="entry_requirements"', 'id="related"'),
    lambda h: h + h,
])
def test_unbound_or_duplicate_course_widgets_are_not_fetched(change):
    assert entry_source(change(page()), URL) is None


@pytest.mark.asyncio
async def test_unrelated_award_and_contradictory_source_scores_are_rejected():
    fetch = AsyncMock(return_value=f"<p>{QUOTE}</p><p>IELTS 8.0 overall with 7.5 in each band.</p>")
    assert await recover(page(), URL, NAME, fetch) is None
    fetch.reset_mock()
    assert await recover(page(), URL, NAME + " MBA", fetch) is None
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_english_requirements_row_request_uses_course_reader_and_leaves_other_tests():
    from app.routers.scrape import _targeted_reextract_fields
    from tests.test_aru_embedded_english import page as legacy_page, URL as legacy_url
    html = legacy_page()
    quote = "IELTS 6.5 with no element lower than 6.5 (Academic level)."
    body = json.dumps([{"AcademicYear": "2026/7", "GroupItems": [
        {"GroupName": "Main", "Text": [quote]}]}])
    fetch = AsyncMock(side_effect=lambda u: html if u == legacy_url else
                      POLICY if u == aru.POLICY_URL else body)
    fields = _targeted_reextract_fields(["english_requirements"])
    assert "duolingo_overall" in fields
    result = await recover_course_alternatives_only(legacy_url, "Illustration", fields, fetch=fetch)
    assert result and not result.get("error")
    assert all(result["payload"][field] == 6.5 for field in aru.FIELDS)
    assert not any(k.startswith(("duolingo", "cambridge")) for k in result["payload"])
    assert await recover_course_alternatives_only(
        legacy_url, "Illustration", {"duolingo_overall", "international_fee", "ielts_overall"},
        fetch=fetch) is None


@pytest.mark.parametrize("quote,bands", [
    ("at least IELTS 7.0 (Academic level with no individual score being lower than 6.5) or equivalent", 6.5),
    ("at least IELTS 6 (Academic level- with no individual score being lower than 5.5) or equivalent", 5.5),
    ("IELTS 6.5 or equivalent, with nothing lower than 5.5 in any of the four elements", 5.5),
])
def test_named_band_floors_apply_to_all_four_components(quote, bands):
    parsed = scores(quote)
    assert parsed["ielts_overall"] in (6.0, 6.5, 7.0)
    assert all(parsed["ielts_" + s] == bands for s in ("listening", "reading", "writing", "speaking"))
    assert scores("IELTS 6.0 with no individual score lower than 6.5") is None


def _tabbed(core, foundation, guids=(GUID,)):
    inputs = "".join(f'<div class="entry-requirements_astra-data"><input type="hidden" value="{g}"></div>'
                     for g in guids)
    block = ('<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
             'Standard entry requirements</span><div>{}</div></div>')
    old = f'<div class="entry-requirements_astra-data"><input type="hidden" value="{GUID}"></div>'
    html = page()
    start = html.index('<section id="entry_requirements"')
    end = html.index("</section>", start) + len("</section>")
    section = ('<section id="entry_requirements"><h2>Entry requirements</h2>'
               '<button class="utopian-tabs-container__tab--btn-main-award" role="tab" '
               'aria-selected="true" aria-controls="core">PG Dip</button>'
               '<button class="utopian-tabs-container__tab--btn-foundation" role="tab" '
               'aria-selected="true" aria-controls="fy">With foundation year</button>'
               f'<div id="core" role="tabpanel">{block.format(inputs + core)}</div>'
               f'<div id="fy" role="tabpanel">{block.format(foundation)}</div></section>')
    assert old in html[start:end]
    return html[:start] + section + html[end:]


@pytest.mark.asyncio
async def test_empty_widget_uses_main_award_inline_statement_not_foundation_year():
    html = _tabbed("<ul><li>at least IELTS 7.0 (Academic level with no individual score being lower than 6.5)</li></ul>",
                   "<ul><li>at least IELTS 5.5 (Academic level)</li></ul>")
    fetch = AsyncMock(side_effect=lambda u: POLICY if u == aru.POLICY_URL else "  ")
    result = await recover(html, URL, NAME, fetch)
    assert result["payload"]["ielts_overall"] == 7.0
    assert all(result["payload"]["ielts_" + s] == 6.5 for s in ("listening", "reading", "writing", "speaking"))


@pytest.mark.asyncio
async def test_overall_only_course_statement_is_partial_and_only_when_allowed():
    html = _tabbed("", "<ul><li>at least IELTS 5.5 (Academic level)</li></ul>",
                   guids=(GUID, "b0079973-3f9c-4de0-a7e6-6200cf265de3"))
    fetch = AsyncMock(side_effect=lambda u: POLICY if u == aru.POLICY_URL else
                      ("<ul><li>at least IELTS 7.5 (Academic level)</li></ul>" if u.endswith(GUID) else "\r\n"))
    assert await recover(html, URL, NAME, fetch) is None
    result = await recover(html, URL, NAME, fetch, allow_partial=True)
    assert result["partial"] and result["payload"] == {
        "ielts_overall": 7.5, "extraction_method": {"ielts_overall": "english.aru_course_entry_panel"}}


@pytest.mark.asyncio
async def test_award_tabs_nested_inside_standard_block_use_only_main_award_panel():
    html = page()
    start = html.index('<section id="entry_requirements"')
    end = html.index("</section>", start) + len("</section>")
    widget = f'<div class="entry-requirements_astra-data"><input type="hidden" value="{GUID}"></div>'
    section = ('<section id="entry_requirements"><h2>Entry requirements</h2>'
               '<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
               'Standard entry requirements</span><div class="utopian-tabs-container">'
               '<button class="utopian-tabs-container__tab--btn-main-award" role="tab" '
               'aria-selected="true" aria-controls="core">MSc</button>'
               '<button class="utopian-tabs-container__tab--btn-extra1" role="tab" '
               'aria-selected="true" aria-controls="extra1">PGCert</button>'
               f'<div id="core" role="tabpanel">{widget}<ul><li>at least IELTS 7 (Academic level) '
               'or equivalent such as an OET Score B</li></ul></div>'
               '<div id="extra1" role="tabpanel"><ul><li>at least IELTS 6.0 (Academic level)</li></ul>'
               '</div></div></div></section>')
    html = html[:start] + section + html[end:]
    fetch = AsyncMock(side_effect=lambda u: POLICY if u == aru.POLICY_URL else "")
    assert await recover(html, URL, NAME, fetch) is None
    result = await recover(html, URL, NAME, fetch, allow_partial=True)
    assert result["payload"]["ielts_overall"] == 7.0 and result["partial"]


def test_score_before_ielts_is_the_overall_only():
    assert scores("you should meet the minimum English language requirements (6.5 score in IELTS or equivalent).") == {"ielts_overall": 6.5}
    assert scores("6.5 score in IELTS 7.0 overall") is None or scores("6.5 score in IELTS 7.0 overall") == {"ielts_overall": 7.0}
