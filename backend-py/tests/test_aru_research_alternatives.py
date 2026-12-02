"""Research policy matching requires the course's complete own English rule."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_research_alternatives import course_requirements
from tests.test_aru_alternative_english import POLICY

URL = "https://www.aru.ac.uk/study/postgraduate/school-of-education"
NAME = "School of Education MPhil, PhD"
QUOTE = (
    "If English is not your first language, you'll require a minimum IELTS score of 6.5, "
    "with a minimum of 5.5 in each component (or equivalent test). "
    "If you don't meet our English language requirements, we offer a range of courses."
)


def page(quote=QUOTE, name=NAME, title="School of Education - MPhil, PhD - ARU"):
    return (
        f'<html><head><title>{title}</title><link rel="canonical" href="{URL}"></head>'
        f'<body class="type-course-postgraduate-research"><h1>{name}</h1>'
        '<section class="accordion--course-details accordion"><div class="accordion__section">'
        '<h2>Entry requirements</h2><div class="accordion__content">'
        '<p>A Bachelor degree or <a href="/international/entry-requirements">equivalent</a>.</p>'
        f'<p>{quote}</p></div></div></section></body></html>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    NAME, "Nursing MPhil, PhD", "Allied Health and Social Care MPhil, PhD",
    "Business PhD - School of Management MPhil, PhD",
    "Business PhD - School of Economics, Finance and Law MPhil, PhD",
])
async def test_exact_research_course_rule_matches_published_postgraduate_alternatives(name):
    aru._POLICIES.clear()
    title = name.removeprefix("Business PhD - ") + " - ARU"
    html = page(name=name, title=title)
    payload = {
        "course_name": name, "ielts_overall": 6.5, "ielts_writing": 5.5,
        "pte_overall": 60, "toefl_overall": 80, "status": "pending",
        "international_fee": 17500, "course_location": "Cambridge",
        "extraction_method": {"ielts_overall": "english.course_owned", "course_location": "labelled"},
    }
    before = deepcopy(payload)
    evidence = [{"field_key": "ielts_overall", "value": 6.5, "snippet": QUOTE}]
    assert await aru.recover(html, URL, payload, evidence, AsyncMock(return_value=POLICY))
    assert payload["pte_overall"] == 61 and payload["toefl_overall"] == 88
    assert all(payload[f"pte_{skill}"] == 59 for skill in ("listening", "reading", "writing", "speaking"))
    assert [payload[f"toefl_{skill}"] for skill in ("listening", "reading", "writing", "speaking")] == [17, 18, 17, 20]
    for field, value in before.items():
        if field not in ("pte_overall", "toefl_overall", "extraction_method"):
            assert payload[field] == value
    assert payload["extraction_method"]["ielts_overall"] == "english.course_owned"
    assert evidence[0]["snippet"] == QUOTE
    assert len(evidence) == 13
    assert all(e["snippet"] in POLICY and e["source_url"] == aru.POLICY_URL for e in evidence[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("html,name", [
    (page(QUOTE.replace("6.5", "7.0")), NAME),
    (page(QUOTE.replace("5.5", "6.0")), NAME),
    (page(QUOTE.replace(", with a minimum of 5.5 in each component", "")), NAME),
    (page(QUOTE.replace("(or equivalent test)", "IELTS only")), NAME),
    (page(QUOTE + " PTE Academic 69 is required."), NAME),
    (page(QUOTE + " However a higher score may be required."), NAME),
    (page(QUOTE + "</p><p>PTE Academic 69 is required."), NAME),
    (page(QUOTE + "</p><p>We do not accept TOEFL."), NAME),
    (page(QUOTE + "</p><p>IELTS 7.0 is required for this route."), NAME),
    (page(QUOTE + "</p><p>English scores of 7.0 may be required."), NAME),
    (page().replace("type-course-postgraduate-research", "type-course-postgraduate"), NAME),
    (page().replace("Entry requirements", "Suggested courses"), NAME),
    (page().replace(URL, URL + "-another"), NAME),
    (page(), "Other Course MPhil, PhD"),
    (page(name="Business PhD - School of Management MPhil, PhD"), "Business PhD - School of Management MPhil, PhD"),
])
async def test_research_exceptions_and_unbound_pages_never_replace_values(html, name):
    aru._POLICIES.clear()
    payload = {"course_name": name, "pte_overall": 60, "toefl_overall": 80}
    before = deepcopy(payload)
    assert not await aru.recover(html, URL, payload, [], AsyncMock(return_value=POLICY))
    assert payload == before


def test_navigation_and_related_content_cannot_supply_the_rule():
    html = page(quote="No course-owned English scores are published.").replace(
        "</body>", f"<aside><h2>Entry requirements</h2><p>{QUOTE}</p></aside></body>")
    assert course_requirements(html, URL, NAME) is None


@pytest.mark.asyncio
async def test_complete_owned_research_rule_does_not_need_an_academic_policy_link():
    aru._POLICIES.clear()
    html = page().replace("/international/entry-requirements", "/international")
    payload = {"course_name": NAME}
    assert await aru.recover(html, URL, payload, [], AsyncMock(return_value=POLICY))
    assert payload["pte_overall"] == 61 and payload["toefl_overall"] == 88


@pytest.mark.asyncio
async def test_incomplete_policy_never_partially_applies_unverified_alternatives():
    aru._POLICIES.clear()
    payload = {"course_name": NAME, "pte_overall": 60, "toefl_overall": 80}
    before = deepcopy(payload)
    policy = POLICY.replace("Pearson PTE Academic 61", "Other exam 61")
    assert not await aru.recover(page(), URL, payload, [], AsyncMock(return_value=policy))
    assert payload == before
