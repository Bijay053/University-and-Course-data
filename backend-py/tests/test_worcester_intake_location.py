"""Worcester combined "Start date and location" facts and loan-date noise."""
import asyncio

from app.services.scraper.extractors import intake
from app.services.scraper.extractors.location import _normalise, _from_text_block


def _months(html, url):
    results = asyncio.run(intake.extract(html, url))
    return results[0].value if results else None


def test_intake_date_prefix_is_not_a_location():
    assert _normalise("Sep 2027 - Worcester") == "Worcester"
    assert _normalise("Sep 2027 - University of Worcester") == "University of Worcester"
    assert _normalise("Jan 2027 - Worcester, Sep 2027 - Worcester") == "Worcester"
    assert _normalise("Sep 2027 -") is None
    assert _normalise("Sydney, Melbourne") == "Sydney, Melbourne"
    assert _normalise("Hobart Semester 1") == "Hobart"


def test_collapsed_label_does_not_eat_month_initial():
    text = "Key facts Start date and locationSep 2027 - Worcester Fees UK £9,535"
    assert _from_text_block(text) == "Worcester"


def test_postgraduate_loan_cutoff_is_not_an_intake():
    html = (
        "<html><body><h1>Computer Science MSc</h1><p>Postgraduate loans The Government "
        "will provide a loan of up to £12,858 if your course starts on or after "
        "1 August 2025 per eligible student.</p><h3>Semester 1</h3><p>Module A</p>"
        "<h3>Semester 2</h3><p>Module B</p></body></html>"
    )
    assert _months(html, "https://www.worcester.ac.uk/courses/computing-msc") is None


def test_au_semester_fallback_still_applies_outside_uk():
    html = "<html><body><h1>Bachelor of Arts</h1><p>Available Semester 1 and Semester 2</p></body></html>"
    assert _months(html, "https://www.example.edu.au/courses/ba") == ["February", "July"]
