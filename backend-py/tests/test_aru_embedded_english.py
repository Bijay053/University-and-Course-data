import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors import english_test

URL = "https://www.aru.ac.uk/study/postgraduate/illustration"
REFERRAL = (
    '<h5>English language requirements</h5><p>If English is not your first language, '
    "you'll need to make sure you meet our "
    '<a href="/international/entry-requirements">English language requirements for postgraduate courses</a>.'
    "</p><p>Check the section 'Standard entry requirements' for IELTS requirements for this course.</p>"
)
POLICY = (
    "Postgraduate courses IELTS (Academic) Overall 6.5 with 5.5 in each of the four "
    "language skills (listening, speaking, reading and writing)"
)


def option(fragment=REFERRAL, year=2026, **kwargs):
    return {
        "Id": "current", "FoundationOption": False,
        "ModeOfStudy": {"KisCode": "FullTime", "ModeOfStudyCode": "FT"},
        "AstraCode": "P1047", "UcasCode": "",
        "EntryRequirementYears": [{"Name": str(year)}],
        "EntryRequirementsInformation": [{
            "HeadingTitle": "Additional information for EU and international students",
            "RichTextContent": [{"RichTextContent": fragment}],
        }], **kwargs,
    }


def page(options=None, title="Illustration", heading="MA Illustration"):
    data = {"CoursePageTitle": title, "CourseOptions": options or [option()]}
    return (
        f"<html><title>Illustration - MA - ARU</title><head><link rel='canonical' href='{URL}'></head>"
        f"<main id='course-wrapper'><h1>{heading}</h1></main>"
        f"<script>var configOptions = {json.dumps(data)};</script></html>"
    )


def fetch_with_widget(overall=6.5, *, year="2026/7", group="Main", raw=None):
    async def fetch(url):
        if "/api/coursewidget/multipleentryrequirements?" in url:
            assert "astraCode=P1047" in url and "academicYears=2026" in url and "moaCode=FT" in url
            return raw if raw is not None else json.dumps([{
                "AcademicYear": year, "GroupItems": [{
                    "GroupName": group,
                    "Text": [f"If English is not your first language you require IELTS {overall}."],
                }],
            }])
        assert url == aru.POLICY_URL
        return POLICY
    return AsyncMock(side_effect=fetch)


def test_multi_award_and_honours_prefixes_keep_exact_legacy_course_identity():
    from bs4 import BeautifulSoup
    from app.services.scraper.extractors.aru_english_admissions import course_options
    for prefix in ("MA, PG Cert", "BA (Hons)"):
        html = page(heading=prefix + " Illustration")
        assert course_options(BeautifulSoup(html, "html.parser"), URL)
    html = page(heading="Related Subject MA Illustration")
    assert not course_options(BeautifulSoup(html, "html.parser"), URL)


@pytest.mark.asyncio
async def test_real_legacy_shape_recovers_only_linked_official_policy():
    aru._POLICIES.clear()
    html = page()
    assert aru.referral(html, URL)["level"] == "postgraduate"
    assert not await english_test.extract(html, URL)
    payload = {"course_name": "MA Illustration", "international_fee": 18825,
               "course_location": "Cambridge", "status": "pending"}
    before = deepcopy(payload)
    evidence = []
    fetch = fetch_with_widget()
    assert await aru.recover(html, URL, payload, evidence, fetch)
    assert any("/api/coursewidget/" in call.args[0] for call in fetch.await_args_list)
    assert {k: payload[k] for k in before} == before
    assert payload["ielts_overall"] == 6.5
    assert all(payload[f] == 5.5 for f in aru.FIELDS[1:])
    assert len(evidence) == 5 and all(e["snippet"] in POLICY for e in evidence)


@pytest.mark.asyncio
async def test_embedded_explicit_requirement_wins_over_generic_referral():
    own = "<p>IELTS 7.0 overall with no band below 6.5.</p>"
    html = page([option(own + REFERRAL)])
    assert aru.referral(html, URL)["requirements"]["overall"] == 7
    assert not await aru.recover(html, URL, {}, [], fetch_with_widget())
    parsed = await english_test.extract(html, URL)
    assert parsed[0].normalized["ielts_overall"] == 7
    assert parsed[0].normalized["ielts_writing"] == 6.5


@pytest.mark.asyncio
async def test_matching_course_owned_overall_can_verify_linked_components_not_replace_it():
    aru._POLICIES.clear()
    own = "<ul><li>If English is not your first language you require IELTS 6.5 (Academic level).</li></ul>"
    html = page([option(own + REFERRAL)])
    scope = aru.referral(html, URL)
    assert scope and scope["requirements"] == {"overall": 6.5}
    payload = {"course_name": "MA Illustration", "ielts_overall": 6.5}
    assert await aru.recover(html, URL, payload, [], fetch_with_widget())
    assert payload["ielts_overall"] == 6.5 and payload["ielts_writing"] == 5.5


def test_latest_applicable_options_do_not_borrow_old_or_foundation_requirements():
    old = option("<h5>English language requirements</h5><p>IELTS 8 overall.</p>", 2025)
    foundation = option("<h5>English language requirements</h5><p>IELTS 5 overall.</p>",
                        2027, FoundationOption=True)
    assert aru.referral(page([option(), old, foundation]), URL)
    assert not aru.referral(page([option(), old, foundation]), URL + "?option=unknown")
    assert aru.referral(page([option(), old, foundation]), URL + "?option=current") is None
    # Duplicate IDs cannot select one option by accident.


@pytest.mark.parametrize("html", [
    page(title="Other Course"),
    page(heading="MSc Illustration"),
    page().replace("var configOptions", "var relatedCourses"),
    page().replace("id='course-wrapper'", "id='related-courses'"),
    page([option(), option("<h5>English language requirements</h5><p>IELTS 8 overall.</p>")]),
    page([option(), {**option(), "EntryRequirementYears": []}]),
    page().replace(URL, URL + "-other"),
    page([option(REFERRAL.replace("postgraduate", "undergraduate"))]),
])
def test_wrong_identity_ambiguous_current_options_and_wrong_level_fail_closed(html):
    assert aru.referral(html, URL) is None


@pytest.mark.parametrize("heading", ["MA Illustration", "Illustration"])
def test_award_prefix_and_suffix_order_do_not_hide_a_matching_course(heading):
    assert aru.referral(page(heading=heading), URL)


def test_unrelated_script_keys_never_supply_requirements():
    html = page([option("")]).replace(
        '"CourseOptions":', '"RelatedCourses": [{"English": ' + json.dumps(REFERRAL) + '}], "CourseOptions":')
    assert not aru.referral(html, URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"overall": 7}, {"year": "2025/6"}, {"group": "Alternatives"},
    {"raw": "{}"}, {"raw": "<html>Access denied</html>"},
])
async def test_course_widget_override_missing_or_wrong_year_cannot_default_to_policy(kwargs):
    aru._POLICIES.clear()
    payload = {"ielts_overall": 7, "international_fee": 12345}
    before = deepcopy(payload)
    assert not await aru.recover(page(), URL, payload, [], fetch_with_widget(**kwargs))
    assert payload == before
