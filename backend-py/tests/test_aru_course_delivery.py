import pytest

from app.services.scraper.extractors.aru_course_delivery import course_delivery
from app.services.scraper.extractors.study_mode import extract
from app.services.scraper.guards import is_online_only_for_staging

URL = "https://www.aru.ac.uk/study/postgraduate/physiotherapy"
CAMPUS = ('<a class="utopian-course-options__item" '
          'href="/student-life/life-on-campus/cambridge-campus">Cambridge</a>')
BLENDED = '<a class="utopian-course-options__item">Blended learning</a>'
ONLINE = '<span class="utopian-course-options__item">Online</span>'
FACTS = '<dl class="utopian-course-options__list"><dt>Location</dt><dd>{}</dd></dl>'


def page(items=BLENDED + CAMPUS, *, tabs=False):
    facts = '<div class="utopian-course-options">' + FACTS.format(items) + '</div>'
    if tabs:
        facts = ('<div id="core-option-aria" class="utopian-tabs-container__tab-panel--open">'
                 + facts + '</div>')
    else:
        facts = '<div class="course-content">' + facts + '</div>'
    return (
        '<link rel="canonical" href="' + URL + '"><nav>Distance learning Online payment</nav>'
        '<div id="utopian-course-container-id"><div id="utopian-course-overview">'
        '<h1>Physiotherapy (Pre-Reg)</h1></div>' + facts + '</div>'
        '<footer>Online learning</footer>'
    )


@pytest.mark.parametrize("tabs", [False, True])
@pytest.mark.asyncio
async def test_owned_blended_fact_prevents_false_online_fee_rejection(tabs):
    results = await extract(page(tabs=tabs), URL)
    assert len(results) == 1
    assert results[0].normalized == {"study_mode": "Blended"}
    assert results[0].method == "study_mode:course_header_fact"
    payload = {"international_fee": 22700, "currency": "GBP", "fee_year": 2027,
               "fee_term": "Annual", **results[0].normalized}
    assert not is_online_only_for_staging("Physiotherapy (Pre-Reg)", payload, URL, partial=True)


@pytest.mark.parametrize("items,expected", [
    (CAMPUS, "On Campus"), (ONLINE, "Online"), (ONLINE + CAMPUS, "Blended"),
    (BLENDED, "Blended"),
])
def test_same_owned_fact_keeps_real_delivery_distinctions(items, expected):
    assert course_delivery(page(items), URL)[1] == expected
    assert is_online_only_for_staging(
        "Physiotherapy (Pre-Reg)", {"study_mode": expected}, URL, partial=True
    ) == (expected == "Online")


@pytest.mark.parametrize("alter", [
    lambda h: h.replace("<h1>", "<h2>").replace("</h1>", "</h2>"),
    lambda h: h.replace("<dt>Location</dt>", "<dt>Other information</dt>"),
    lambda h: h.replace("<dt>Location</dt>", "<dt>Location</dt><dd>Online</dd><dt>Location</dt>"),
    lambda h: h.replace('id="utopian-course-container-id"', 'id="related-course"'),
    lambda h: h.replace('href="' + URL + '"', 'href="' + URL + '-other"'),
    lambda h: h.replace("</dl>", "</dl>" + FACTS.format(ONLINE)),
])
def test_missing_ambiguous_or_wrong_course_facts_do_not_prove_blended(alter):
    assert course_delivery(alter(page()), URL)[1] is None


def test_hidden_option_and_related_cards_cannot_override_current_fact():
    html = page().replace(
        '</div><footer>',
        '<aside>' + FACTS.format(ONLINE) + '</aside></div><footer>',
    )
    assert course_delivery(html, URL)[1] == "Blended"
    hidden = page(tabs=True).replace(
        "utopian-tabs-container__tab-panel--open", "utopian-tabs-container__tab-panel--hidden"
    )
    assert course_delivery(hidden, URL)[1] is None


def test_other_university_and_host_suffix_are_not_aru_authority():
    for url in (URL.replace("www.aru.ac.uk", "example.edu"),
                URL.replace("www.aru.ac.uk", "www.aru.ac.uk.example.edu")):
        assert course_delivery(page(), url) == (False, None, "")
