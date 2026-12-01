"""Campus evidence must cover every existing ARU course layout, never chrome."""
import json

import pytest

from app.services.scraper.extractors import location
from app.services.scraper.extractors.aru_course_delivery import course_location_evidence

URL = "https://www.aru.ac.uk/study/postgraduate/example-award"
NAV = '<nav><a href="/student-life/life-on-campus/london-campus">London</a></nav>'


def research(places=None):
    places = places if places is not None else (
        '<a href="/student-life/life-on-campus/cambridge-campus">Cambridge</a>, '
        '<a href="/student-life/life-on-campus/chelmsford-campus">Chelmsford</a>')
    return (
        f'<html><head><link rel="canonical" href="{URL}"></head>'
        '<body class="type-course-postgraduate-research">' + NAV +
        '<section class="course-summary"><div class="course-summary__text">'
        '<h1 class="course-summary__heading">Example award MPhil, PhD</h1>'
        f'<p class="course-summary__locations">{places}</p></div></section>'
        '<aside><p class="course-summary__locations">London</p></aside></body></html>'
    )


def option(identity="full", campus="Cambridge", mode="FullTime"):
    return {"Id": identity, "ModeOfStudy": {"KisCode": mode},
            "Location": [{"ShortName": campus}], "TuitionFees": []}


def legacy(options=None):
    data = {"CoursePageTitle": "Example Award",
            "CourseOptions": options if options is not None else [option()]}
    return (
        f'<link rel="canonical" href="{URL}">' + NAV +
        '<div id="course-wrapper"><h1>MA Example Award</h1></div>'
        '<script>var configOptions = ' + json.dumps(data) + ';</script>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("html,expected,method", [
    (research(), "Cambridge, Chelmsford", "location.aru_research_summary"),
    (legacy(), "Cambridge", "location.aru_course_options"),
])
async def test_real_extractor_reads_course_owned_campuses_and_literal_quotes(html, expected, method):
    results = await location.extract(html, URL)
    assert len(results) == 1
    assert results[0].normalized == {"course_location": expected}
    assert results[0].method == method
    assert "London" not in results[0].snippet
    if method.endswith("course_options"):
        assert results[0].snippet in html
        assert json.loads("{" + results[0].snippet + "}")["Location"] == option()["Location"]
    else:
        assert results[0].snippet == "Cambridge , Chelmsford"


@pytest.mark.asyncio
@pytest.mark.parametrize("query,expected", [("", "Cambridge"), ("?option=part", "Chelmsford")])
async def test_legacy_location_uses_the_same_selected_option_as_fees_and_delivery(query, expected):
    html = legacy([option(), option("part", "Chelmsford", "PartTime")])
    assert (await location.extract(html, URL + query))[0].value == expected


@pytest.mark.asyncio
async def test_all_eligible_full_time_campuses_are_preserved_with_a_contiguous_quote():
    html = legacy([option(), option("second", "Chelmsford")])
    result = (await location.extract(html, URL))[0]
    assert result.value == "Cambridge, Chelmsford"
    assert result.snippet in html
    assert '"Cambridge"' in result.snippet and '"Chelmsford"' in result.snippet


@pytest.mark.asyncio
async def test_duplicate_locations_do_not_expand_the_quote_across_unselected_options():
    full, part = option(), option("part", mode="PartTime")
    full["Modules"] = "Unrelated module text " * 500
    html = legacy([full, part])
    result = (await location.extract(html, URL))[0]
    assert result.value == "Cambridge"
    assert len(result.snippet) < 100
    assert "Modules" not in result.snippet
    assert result.snippet in html


@pytest.mark.asyncio
@pytest.mark.parametrize("html", [
    legacy([option(campus="All locations")]),
    legacy([option(campus="Unknown")]),
    legacy().replace('href="' + URL, 'href="' + URL + "-other", 1),
    legacy().replace("<h1>MA Example Award", "<h1>MA Another Award"),
    legacy().replace("var configOptions = ", "var unrelatedOptions = "),
    research().replace("course-summary__locations", "related-locations"),
    research().replace('href="' + URL, 'href="' + URL + "-other", 1),
    research().replace('<section class="course-summary">', '<section class="related-course">'),
    research().replace(">Cambridge<", ">Unknown<"),
])
async def test_invalid_or_unowned_locations_do_not_fall_back_to_navigation(html):
    assert await location.extract(html, URL) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("html", [
    legacy([option(campus="Distance learning")]),
    research('<a href="/student-life/life-on-campus/distance-learning">Distance learning</a>'),
])
async def test_online_delivery_never_invents_a_physical_campus(html):
    result = await location.extract(html, URL)
    assert len(result) == 1 and result[0].value is None


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["?mode=online", "?option=unknown", "?courseOption=other"])
async def test_unresolved_research_option_cannot_borrow_summary_campuses(query):
    assert await location.extract(research(), URL + query) == []


@pytest.mark.parametrize("html", [legacy(), research()])
def test_foreign_host_cannot_claim_aru_location_authority(html):
    assert course_location_evidence(html, URL.replace("aru.ac.uk", "aru.ac.uk.evil.example"))[0] is False
