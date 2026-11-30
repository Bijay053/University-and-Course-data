import json

import pytest

from app.services.scraper.extractors.aru_legacy_options import course_facts
from app.services.scraper.extractors.aru_course_delivery import course_delivery

URL = "https://www.aru.ac.uk/study/postgraduate/applied-linguistics-and-tesol"


def option(amount=19750, year=2027, term="full-time, per year", location="Cambridge",
           mode="FullTime", identity="ft"):
    return {"Id": identity, "ModeOfStudy": {"KisCode": mode},
            "Location": [{"ShortName": location}],
            "TuitionFees": [
                {"HeadingTitle": f"Tuition fees for UK students ({year}/28)",
                 "FeeBand": {"Description": f"UK students starting {year}/28 (per year)", "Value": 12275}},
                {"HeadingTitle": f"Tuition fees for international students ({year}/28)",
                 "FeeBand": {"Description": f"International students starting {year}/28 ({term})", "Value": amount}},
            ]}


def page(options=None, title="Applied Linguistics and TESOL", canonical=URL, duplicate=False):
    data = json.dumps({"CoursePageTitle": title, "CourseOptions": options if options is not None else [option()]})
    script = f"<script>var configOptions = {data};</script>"
    return (f'<link rel="canonical" href="{canonical}"><nav>Distance learning</nav>'
            '<div id="course-wrapper"><h1>MA Applied Linguistics and TESOL</h1></div>'
            + script * (2 if duplicate else 1))


def test_owned_json_restores_fee_and_mode_without_nav_contamination():
    handled, facts = course_facts(page(), URL)
    assert handled
    assert {k: facts[k] for k in ("international_fee", "currency", "fee_year", "fee_term", "study_mode")} == {
        "international_fee": 19750, "currency": "GBP", "fee_year": 2027,
        "fee_term": "Annual", "study_mode": "On Campus"}
    assert "19750" in facts["_fee_snippet"] and "2027/28" in facts["_fee_snippet"]
    assert course_delivery(page(), URL)[1] == "On Campus"


def test_latest_published_price_not_largest_and_no_part_time_borrowing():
    old = option(25000, 2026)
    latest = option(19750, 2027, identity="ft-new")
    part = option(9875, 2027, mode="PartTime", identity="pt")
    assert course_facts(page([old, latest, part]), URL)[1]["international_fee"] == 19750
    assert course_facts(page([old, latest, part]), URL+"?option=pt")[1]["international_fee"] == 9875


def test_total_cost_is_not_relabelled_annual():
    facts = course_facts(page([option(24900, term="total cost")]), URL)[1]
    assert facts["fee_term"] == "Full Course" and facts["international_fee"] == 24900


@pytest.mark.parametrize("html,url", [
    (page(canonical="https://www.aru.ac.uk/study/postgraduate/unrelated"), URL),
    (page(title="Unrelated Course"), URL),
    (page(duplicate=True), URL),
    (page([]), URL),
    (page(), URL+"?option=unknown"),
    (page().replace('id="course-wrapper"', 'id="related-course"'), URL),
    (page(), URL.replace("aru.ac.uk", "aru.ac.uk.evil.example")),
    (page().replace("var configOptions = {", "var configOptions = malformed{"), URL),
])
def test_bad_identity_or_ambiguous_document_never_supplies_fees(html, url):
    assert "international_fee" not in course_facts(html, url)[1]


def test_conflicting_latest_fees_fail_closed():
    facts = course_facts(page([option(), option(22000, identity="conflict")]), URL)[1]
    assert facts["study_mode"] == "On Campus" and "international_fee" not in facts


@pytest.mark.parametrize("amount", [0, -1, True, None, float("inf")])
def test_invalid_amount_not_filled(amount):
    assert "international_fee" not in course_facts(page([option(amount)]), URL)[1]


def test_distance_location_does_not_receive_campus_tuition():
    facts = course_facts(page([option(location="Distance learning")]), URL)[1]
    assert facts["study_mode"] == "Online" and "international_fee" not in facts


def test_unscoped_unknown_locations_fail_closed():
    assert course_facts(page([option(location="All locations")]), URL) == (True, {})


@pytest.mark.asyncio
async def test_real_fee_and_mode_extractor_entry_points():
    from app.services.scraper.extractors import fee, study_mode
    result = await fee.extract(page(), URL)
    assert result[0].normalized["international_fee"] == 19750
    assert result[0].method == "fee:aru_course_options"
    assert (await study_mode.extract(page(), URL))[0].value == "On Campus"


def test_modern_page_with_nested_wrapper_keeps_its_existing_fee_parser():
    html = page().replace('<div id="course-wrapper">',
                          '<div id="utopian-course-container-id"></div><div id="course-wrapper">')
    assert course_facts(html, URL) == (False, {})
