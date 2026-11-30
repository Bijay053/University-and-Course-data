"""Course-owned campuses must agree with ARU's tabbed and untabbed delivery."""
import pytest

from app.services.scraper.extractors import location, study_mode
from app.services.scraper.extractors.aru_course_delivery import course_delivery

BASE = "https://www.aru.ac.uk/study/undergraduate/"
CAMPUS = '<a class="utopian-course-options__item" href="/student-life/life-on-campus/{0}-campus">{1}</a>'


def page(slug, places, *, tabs=False):
    facts = (
        '<div class="utopian-course-options"><dl class="utopian-course-options__list">'
        '<dt>Start date</dt><dd>September 2027</dd><dt>Location</dt><dd>'
        + places + '</dd><dt>Duration</dt><dd>4 years</dd></dl></div>'
    )
    if tabs:
        facts = '<div id="core-option-aria" class="utopian-tabs-container__tab-panel--open">' + facts + '</div>'
    return (
        '<link rel="canonical" href="' + BASE + slug + '">'
        '<nav>Distance learning. Apply online. Location London</nav>'
        '<div id="utopian-course-container-id"><div id="utopian-course-overview">'
        '<h1>' + slug + '</h1></div><div class="course-content">' + facts
        + '<aside class="related-courses"><dl class="utopian-course-options__list">'
        '<dt>Location</dt><dd>Online</dd></dl></aside></div></div>'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tabs", [False, True])
@pytest.mark.parametrize("slug,places,expected", [
    ("nursing-adult-and-mental-health",
     CAMPUS.format("cambridge", "Cambridge") + CAMPUS.format("chelmsford", "Chelmsford"),
     "Cambridge, Chelmsford"),
    ("mechanical-engineering-meng", CAMPUS.format("chelmsford", "Chelmsford"), "Chelmsford"),
])
async def test_named_courses_keep_all_own_campuses_and_on_campus_mode(slug, places, expected, tabs):
    html, url = page(slug, places, tabs=tabs), BASE + slug + "#course-overview"
    campuses = await location.extract(html, url)
    modes = await study_mode.extract(html, url)
    assert campuses[0].normalized == {"course_location": expected}
    assert campuses[0].method == "location.aru_course_header"
    assert modes[0].normalized == {"study_mode": "On Campus"}
    assert modes[0].method == "study_mode:course_header_fact"


@pytest.mark.asyncio
@pytest.mark.parametrize("alter", [
    lambda h: h.replace('<h1>', '<h2>').replace('</h1>', '</h2>'),
    lambda h: h.replace('href="' + BASE, 'href="https://example.edu/study/undergraduate/', 1),
    lambda h: h.replace('<dt>Location</dt>', '<dt>Location</dt><dd>Online</dd><dt>Location</dt>', 1),
    lambda h: h.replace('class="utopian-course-options"', 'class="related-courses"', 1),
    lambda h: h.replace('utopian-tabs-container__tab-panel--open', 'utopian-tabs-container__tab-panel--hidden'),
])
async def test_unowned_or_ambiguous_facts_never_become_a_campus(alter):
    slug = "mechanical-engineering-meng"
    html = alter(page(slug, CAMPUS.format("chelmsford", "Chelmsford"), tabs=True))
    # A hidden options tab, wrong canonical, missing title or duplicate fact
    # must not fall back to campus/navigation text elsewhere on the page.
    result = await location.extract(html, BASE + slug)
    assert result == []


@pytest.mark.asyncio
async def test_real_online_fact_is_not_turned_into_a_physical_campus():
    slug = "genuine-distance-course"
    html = page(slug, '<span class="utopian-course-options__item">Online</span>')
    assert (await location.extract(html, BASE + slug))[0].value is None
    assert (await study_mode.extract(html, BASE + slug))[0].value == "Online"


def test_explicit_blended_fact_remains_blended():
    slug = "mixed-course"
    html = page(slug, '<span class="utopian-course-options__item">Online</span>'
                + CAMPUS.format("chelmsford", "Chelmsford"))
    assert course_delivery(html, BASE + slug)[1] == "Blended"
