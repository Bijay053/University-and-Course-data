"""Applicant events must not become courses, even with relaxed title checks."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.services.scraper.config import context
from app.services.scraper.guards import (
    LIKELY_DEGREE,
    OBVIOUS_NON_DEGREE,
    UNKNOWN_CANDIDATE,
    classify_course_candidate,
    classify_static_course_page,
    filter_non_degree_candidates,
    is_generic_course_category_name,
    should_stage_course,
)

ROOT = "https://www.aru.ac.uk/study/undergraduate/"
EVENTS = [
    ("applicants", "Applicant Days"),
    ("applicants/cambridge", "Your Applicant Day in Cambridge"),
    ("applicants/writtle", "Your Applicant Day in Writtle"),
    ("applicants/peterborough", "Your Applicant Day in Peterborough"),
    ("applicants/chelmsford", "Your Applicant Day in Chelmsford"),
]


@pytest.mark.parametrize("slug,title", EVENTS + [("applicants", "Applicant Days at ARU")])
def test_events_fail_discovery_static_and_final_staging(monkeypatch, slug, title):
    monkeypatch.setattr(context, "get_uni_config", lambda: SimpleNamespace(
        extraction=SimpleNamespace(staging=SimpleNamespace(skip_degree_qualifier_check=True))))
    url = ROOT + slug
    assert classify_course_candidate(url, title) == (OBVIOUS_NON_DEGREE, "non_course_event_title")
    assert is_generic_course_category_name(title)
    assert classify_static_course_page(url, f"<main><h1>{title}</h1></main>")[:2] == (
        OBVIOUS_NON_DEGREE, "non_course_event_title")
    # Even hallucinated course fields must not turn an event into a degree.
    payload = {"course_name": title, "degree_level": "Bachelor",
               "international_fee": 17700, "study_mode": "On Campus", "duration": 3}
    assert should_stage_course(title, payload, url) == (False, "category_landing_page_event")


@pytest.mark.parametrize("title", [
    "Events Management BSc (Hons)", "Event Management BA (Hons)",
    "Physiotherapy (Pre-Reg) MSc", "MSc Advanced Clinical Practice",
    "BA Applicant Experience", "Day Nursing BSc (Hons)",
])
def test_real_awards_remain_course_candidates(title):
    assert classify_course_candidate(ROOT + "events-management", title)[0] == LIKELY_DEGREE
    assert not is_generic_course_category_name(title)


def test_unknown_subject_and_navigation_mentions_do_not_reject_a_course():
    assert classify_course_candidate(ROOT + "management", "Management")[0] == UNKNOWN_CANDIDATE
    html = "<nav><h1>Applicant Days</h1></nav><main><h1>Management</h1><p>Attend your Applicant Day in Cambridge.</p></main>"
    assert classify_static_course_page(ROOT + "management", html)[0] == UNKNOWN_CANDIDATE
    assert not is_generic_course_category_name("Applicant Day Nursing BSc (Hons)")


def test_owned_course_title_wins_over_event_discovery_link(monkeypatch):
    monkeypatch.setattr(context, "get_uni_config", lambda: None)
    payload = {"course_name": "Events Management BSc (Hons)",
               "international_fee": 17700, "study_mode": "On Campus", "duration": 3}
    accepted, _ = should_stage_course("Applicant Days", payload, ROOT + "events-management")
    assert accepted


def test_aru_recipe_blocks_exact_event_section_only():
    config = yaml.safe_load((Path(__file__).parents[1] / "scraper_config/unis/aru.yaml").read_text())
    patterns = config["discovery"]["block_url_patterns"]
    blocked = lambda url: any(re.search(p, url, re.I) for p in patterns)
    for slug, _ in EVENTS:
        assert blocked(ROOT + slug)
        assert blocked(ROOT + slug + "/?ref=course-search")
    for slug in ("business-management", "applicants-science", "physiotherapy"):
        assert not blocked(ROOT + slug)
    event_section = next(p for p in patterns if "/undergraduate/applicants" in p)
    assert not re.search(event_section, ROOT + "events-management")
    assert not blocked("https://www.aru.ac.uk/study/postgraduate/physiotherapy")


def test_discovery_counts_drop_events_without_staging_skip_inflation():
    links = [{"url": ROOT + slug, "name": title} for slug, title in EVENTS]
    course = {"url": ROOT + "events-management", "name": "Events Management BSc (Hons)"}
    kept, dropped = filter_non_degree_candidates(links + [course])
    assert kept == [course]
    assert len(dropped) == 5
    assert {x["non_degree_reason"] for x in dropped} == {"non_course_event_title"}
