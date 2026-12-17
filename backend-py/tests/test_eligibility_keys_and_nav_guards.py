"""Regression tests for eligibility_exclusion payload keys and non-course info/nav page guards."""
from __future__ import annotations

import pytest

from app.services.scraper.guards import is_blocked_page
from app.services.scraper.payload_contract import validate_payload_keys


def test_eligibility_exclusion_transient_keys_allowed_in_staging_contract():
    validate_payload_keys(
        "stage_course payload",
        [
            "domestic_only",
            "eligibility_exclusion_reason",
            "eligibility_exclusion_quote",
            "international_fee",
        ],
    )


@pytest.mark.parametrize(
    "url,title",
    [
        ("https://www.uwl.ac.uk/study/undergraduate/help-funding", "Help with undergraduate funding"),
        ("https://www.uwl.ac.uk/study/postgraduate/help-funding", "Help with postgraduate funding"),
        (
            "https://www.uwl.ac.uk/study/undergraduate/funding-bursaries-and-scholarships/undergraduate-tuition-fees",
            "Undergraduate tuition fees",
        ),
        (
            "https://www.uwl.ac.uk/study/postgraduate/funding-bursaries-and-scholarships/postgraduate-tuition-fees",
            "your tuition fees",
        ),
        ("https://www.uwl.ac.uk/whats-on?category=343", "Book your place at a postgraduate open day"),
        ("https://www.uwl.ac.uk/study/prospectus", "Postgraduate Prospectus"),
        (
            "https://www.uwl.ac.uk/study/undergraduate/undergraduate-open-days-and-visiting-us",
            "UWL open day or campus tour",
        ),
        ("https://www.uwl.ac.uk/study/undergraduate", "Undergraduate"),
        ("https://www.uwl.ac.uk/study/postgraduate", "Postgraduate"),
    ],
)
def test_non_course_info_and_navigation_pages_are_blocked(url: str, title: str):
    blocked_url, reason_url = is_blocked_page(url, None)
    blocked_title, reason_title = is_blocked_page(None, title)
    assert blocked_url is True, f"URL should be blocked: {url}"
    assert reason_url
    assert blocked_title is True, f"Title should be blocked: {title}"
    assert reason_title


@pytest.mark.parametrize(
    "url,title",
    [
        ("https://www.uwl.ac.uk/course/undergraduate/computer-science", "BSc (Hons) Computer Science"),
        ("https://www.uwl.ac.uk/course/postgraduate/applied-acoustics", "MSc Applied Acoustics"),
        ("https://www.example.edu/courses/bachelor-of-events-management", "Bachelor of Events Management"),
        (
            "https://www.example.edu/courses/undergraduate-certificate-psychology",
            "Undergraduate Certificate of Psychology",
        ),
    ],
)
def test_real_degree_pages_not_blocked_by_info_nav_guards(url: str, title: str):
    blocked, reason = is_blocked_page(url, title)
    assert blocked is False, f"Real degree wrongly blocked ({reason}): {url} / {title}"
