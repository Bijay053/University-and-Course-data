"""Regression tests for generic pending-rows field repair routing.

Ensures a request naming pending rows + fields (e.g. fee, fee year, IELTS bands,
study mode/location/load, eligibility scan — even when the prompt asks to report
excluded/held courses at the end) routes to field repair on those pending rows
rather than held-row verifier recheck or code-repair investigation.
"""
from __future__ import annotations

import re

from app.services.assistant_field_edits import (
    evidence_edit_fields,
    is_pending_field_repair_request,
)
from app.services.assistant_university_scope import existing_course_scope


WEST_LONDON_PROMPT = (
    "Field repair on all 68 PENDING University of West London rows only (do not touch the 261 approved rows). "
    "From each official course page, and UWL's central international fees and English language requirements pages "
    "where the course page is silent: (1) international fee = full-time international ANNUAL fee for the latest "
    "published year, with fee year set (46 rows have no fee, all 68 have no fee year); never home fee or "
    "per-module fee. (2) IELTS overall + reading/writing/listening/speaking, verified with evidence (52 rows unverified). "
    "(3) study mode, campus location (campus or city only) and study load Full Time (9 rows have no mode/location, "
    "31 no study load). (4) Run the international eligibility check on each page: exclude with a quote if the page "
    "says not available to students who need a student visa / UK applicants only / NHS-funded home students only, "
    "or online-only, part-time-only, apprenticeship or work-based. Keep TBC only where the course page and central "
    "pages publish nothing. Reply with counts and the list of excluded/held courses with quotes."
)


def test_pending_field_repair_detected_and_resolves_all_pending_rows():
    from app.services.scrape_assistant import action_proposal

    assert is_pending_field_repair_request(WEST_LONDON_PROMPT) is True
    fields = evidence_edit_fields(WEST_LONDON_PROMPT)
    assert {
        "international_fee",
        "fee_year",
        "ielts_overall",
        "course_location",
        "study_mode",
        "study_load",
    } <= fields
    proposal = action_proposal({"kind": "fix_fields", "fields": sorted(fields)}, [1, 2])
    assert proposal is not None
    assert {"international_fee", "fee_year", "study_load"} <= set(proposal["fields"])

    samples = [
        {"id": 1, "name": "BSc Adult Nursing", "url": "https://www.uwl.ac.uk/course/adult-nursing", "status": "pending"},
        {"id": 2, "name": "MSc Artificial Intelligence", "url": "https://www.uwl.ac.uk/course/ai", "status": "pending"},
    ]
    matched = existing_course_scope(
        WEST_LONDON_PROMPT,
        samples,
        university_name="University of West London",
        home="https://www.uwl.ac.uk",
    )
    assert [r["id"] for r in matched] == [1, 2]


def test_pure_held_recheck_request_is_not_treated_as_pending_field_repair():
    assert is_pending_field_repair_request("Recheck all 27 held courses with verifier") is False
    assert is_pending_field_repair_request("Why are these courses held?") is False
    assert is_pending_field_repair_request("Confirm selected held rows") is False


def test_generic_other_university_numbered_pending_field_repair():
    prompt = "Repair fees and IELTS bands on all 14 pending University of Surrey courses and report any excluded/held courses."
    assert is_pending_field_repair_request(prompt) is True
    samples = [
        {"id": 10, "name": "MSc Finance", "url": "https://www.surrey.ac.uk/courses/finance", "status": "pending"},
        {"id": 11, "name": "BSc Law", "url": "https://www.surrey.ac.uk/courses/law", "status": "pending"},
    ]
    matched = existing_course_scope(
        prompt,
        samples,
        university_name="University of Surrey",
        home="https://www.surrey.ac.uk",
    )
    assert [r["id"] for r in matched] == [10, 11]
