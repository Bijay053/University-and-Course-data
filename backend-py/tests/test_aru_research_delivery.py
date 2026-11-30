import pytest

from app.services.scraper.extractors.aru_course_delivery import course_delivery
from app.services.scraper.guards import is_online_only_for_staging

URL = "https://www.aru.ac.uk/study/postgraduate/built-environment"
CAMPUS = '<a href="/student-life/life-on-campus/chelmsford-campus">Chelmsford</a>'
ONLINE = '<a href="/student-life/life-on-campus/distance-learning">Distance learning</a>'


def page(locations=CAMPUS):
    return (
        f'<html><head><link rel="canonical" href="{URL}"></head>'
        '<body class="type-course-postgraduate-research"><nav>Distance learning</nav>'
        '<section class="course-summary"><div class="grid-container">'
        '<div class="course-summary__text"><h1 class="course-summary__heading">'
        'Engineering and the Built Environment MPhil, PhD</h1>'
        f'<p class="course-summary__locations">{locations}</p></div></div></section>'
        '<main><div id="feesfunding"><h2>Fees and funding</h2>'
        '<h5 class="entry-requirements__summary-heading">UK students, 2026/27 (per year)</h5>'
        '<p class="entry-requirements__summary">£5,238</p>'
        '<h5 class="entry-requirements__summary-heading">International students, 2026/27 (per year)</h5>'
        '<p class="entry-requirements__summary">£17,500</p>'
        '<h5 class="entry-requirements__summary-heading">International students, 2026/27 (part-time, per year)</h5>'
        '<p class="entry-requirements__summary">£8,750</p>'
        '</div></main></body></html>'
    )


@pytest.mark.parametrize("locations,expected", [
    (CAMPUS, "On Campus"), (ONLINE, "Online"), (CAMPUS + " " + ONLINE, "Blended"),
    (CAMPUS + ', and <a href="/student-life/life-on-campus/cambridge-campus">Cambridge</a>', "On Campus"),
])
def test_owned_research_summary_keeps_delivery_distinctions(locations, expected):
    assert course_delivery(page(locations), URL)[1] == expected


@pytest.mark.parametrize("alter", [
    lambda h: h.replace("course-summary__locations", "related-locations"),
    lambda h: h.replace(CAMPUS, ""),
    lambda h: h.replace(CAMPUS, CAMPUS + "<span>Unknown location</span>"),
    lambda h: h.replace(CAMPUS, CAMPUS + " elsewhere"),
    lambda h: h.replace("chelmsford-campus", "unknown-campus"),
    lambda h: h.replace(">Chelmsford<", ">Unknown<"),
    lambda h: h.replace('href="/student-life', 'href="https://evil.example/student-life'),
    lambda h: h.replace('href="' + URL + '"', 'href="' + URL + '-other"'),
    lambda h: h.replace('class="course-summary"', 'class="related-course-summary"'),
    lambda h: h.replace('<h1 class="course-summary__heading">', '<h1>'),
    lambda h: h.replace('</section>', '</section><section class="course-summary"></section>'),
])
def test_unowned_or_ambiguous_research_locations_do_not_authorize_campus(alter):
    assert course_delivery(alter(page()), URL)[1] is None


def test_foreign_host_cannot_claim_aru_research_markup():
    assert not course_delivery(page(), URL.replace("aru.ac.uk", "aru.ac.uk.evil.example"))[0]


@pytest.mark.asyncio
async def test_research_fee_is_not_blocked_by_a_navigation_online_link():
    from app.services.scraper.extractors import fee, study_mode
    fees = await fee.extract(page(), URL, country="United Kingdom")
    modes = await study_mode.extract(page(), URL)
    assert fees[0].normalized == {
        "international_fee": 17500, "currency": "GBP", "fee_term": "Annual", "fee_year": 2026}
    assert fees[0].method == "fee:aru_research_summary"
    assert "UK students" not in fees[0].snippet and "part-time" not in fees[0].snippet
    assert modes[0].value == "On Campus"
    payload = {**fees[0].normalized, **modes[0].normalized}
    assert not is_online_only_for_staging("Engineering MPhil, PhD", payload, URL, partial=True)


@pytest.mark.asyncio
async def test_latest_own_research_fee_not_uk_or_part_time_price():
    from app.services.scraper.extractors.fee import extract
    extra = (
        '<h5 class="entry-requirements__summary-heading">International students, 2027/28 (per year)</h5>'
        '<p class="entry-requirements__summary">£16,000</p>'
    )
    result = await extract(page().replace('</div></main>', extra+'</div></main>'), URL)
    assert result[0].normalized["international_fee"] == 16000
    assert result[0].normalized["fee_year"] == 2027


@pytest.mark.asyncio
@pytest.mark.parametrize("alter,url", [
    (lambda h: h.replace('id="feesfunding"', 'id="related-fees"'), URL),
    (lambda h: h.replace('£17,500', 'Contact us'), URL),
    (lambda h: h.replace('International students, 2026/27 (per year)', 'UK students, 2026/27 (per year)'), URL),
    (lambda h: h.replace('2026/27', '2026/99'), URL),
    (lambda h: h, URL+"?mode=part-time"),
])
async def test_research_fee_cannot_borrow_unowned_or_inapplicable_prices(alter, url):
    from app.services.scraper.extractors.fee import extract
    assert not await extract(alter(page()), url)
