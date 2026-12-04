"""Scottish 'Fee Status × academic year' tables (Abertay layout)."""
import asyncio

from app.services.scraper.extractors import fee

URL = "https://www.abertay.ac.uk/course-search/postgraduate-taught/fintech/"


def _page(intl_cells: str, home: bool = True, heading: str = "International") -> str:
    home_rows = (
        "<tr><td>Scotland</td><td>£7,900</td><td>£8,300</td></tr>"
        "<tr><td>England/Wales/N Ireland/Rep of Ireland</td><td>£10,400</td><td>£10,400</td></tr>"
        if home else ""
    )
    return (
        f"<h3>{heading}</h3><p>International includes applicants from EU countries.</p>"
        "<h3>Annual Tuition Fees</h3><table><tbody>"
        "<tr><td>Fee Status</td><td>2026/27</td><td>2027/28</td></tr>"
        f"{home_rows}<tr><td>International</td>{intl_cells}</tr>"
        "</tbody></table>"
    )


def _run(html: str):
    return asyncio.run(fee.extract(html, URL))


def test_selects_international_row_not_first_home_amount():
    r = _run(_page("<td>£18,950</td><td>£18,950*</td>"))
    assert [(x.value, x.method) for x in r] == [(18950, "fee.table_row")]
    assert r[0].normalized["currency"] == "GBP"
    assert r[0].normalized["fee_year"] == 2027


def test_latest_published_year_wins_and_tbc_is_skipped():
    r = _run(_page("<td>£19,000</td><td>£20,500</td>"))
    assert r[0].value == 20500 and r[0].normalized["fee_year"] == 2027
    r = _run(_page("<td>£19,000</td><td>TBC</td>"))
    assert r[0].value == 19000 and r[0].normalized["fee_year"] == 2026


def test_unpublished_international_row_is_not_no_offering_or_home_fee():
    r = _run(_page("<td>TBC</td><td>TBC</td>"))
    assert all(x.field_key != "fee_table_confirmed_no_international" for x in r)
    assert all(x.value not in (7900, 8300, 10400) for x in r)


def test_layout_requires_home_status_rows():
    assert fee._fee_status_year_table(
        [["Fee Status", "2026/27"], ["International", "£18,950"]]
    ) is None
