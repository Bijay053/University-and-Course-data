"""Missing-location requests must not become populated-location refreshes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import scrape_assistant as service
from app.services.assistant_field_edits import handle_field_edit, field_recheck_options
from app.services.assistant_short_requests import parse, resolve, missing_location_requested, location_missing
from app.services.assistant_source_fields import missing_payload

URL = "https://www.aru.ac.uk/study/postgraduate/school-of-allied-health"
CAPTURED = URL + "\n\nwhy Course Location is missing fix it\n\nalso fix all the Course Location missing"
ROWS = [
    {"id": 1, "name": "Allied Health", "url": URL, "location": None},
    {"id": 2, "name": "Engineering", "url": "https://www.aru.ac.uk/courses/engineering", "location": "Chelmsford"},
    {"id": 3, "name": "Nursing", "url": "https://www.aru.ac.uk/courses/nursing", "location": ""},
    {"id": 4, "name": "Law", "url": "https://www.aru.ac.uk/courses/law", "location": "  "},
    {"id": 5, "name": "Unknown sample", "url": "https://www.aru.ac.uk/courses/unknown"},
    {"id": 6, "name": "Location placeholder", "url": "https://www.aru.ac.uk/courses/placeholder", "location": "All locations"},
]


@pytest.mark.parametrize("prompt", [
    CAPTURED, "Fix missing course locations", "Fix all the Course Location missing",
    "Fix all courses with missing locations", "Update blank campuses in this review",
    "Correct empty course locations", "Fix course locations that are missing",
])
def test_missing_location_condition_is_recognized(prompt):
    assert missing_location_requested(prompt)
    from app.services.assistant_action_scope import action_forbidden
    assert action_forbidden(prompt, "scan_catalogue")


@pytest.mark.parametrize("prompt", [
    "Fix all course locations", "Correct incorrect campus locations",
    "https://example.edu/missing/location\nFix location for Engineering",
    "Fix fees; do not change missing locations", "Check fees but don't update missing campuses",
])
def test_unqualified_location_rechecks_and_negative_clauses_are_not_missing_only(prompt):
    assert not missing_location_requested(prompt)


@pytest.mark.parametrize("prompt", [
    "Fix missing course locations", "Fix all the Course Location missing",
    "Fix all courses with missing locations", "Update blank campuses in this review",
    "Correct empty course locations", "Fix course locations that are missing",
])
def test_short_commands_select_only_known_blank_locations(prompt):
    request = parse(prompt)
    assert request is not None and request["missing_only"]
    assert request["fields"] == {"course_location"}
    assert [r["id"] for r in resolve(request, ROWS)["rows"]] == [1, 3, 4]


@pytest.mark.parametrize("prompt,expected", [
    (CAPTURED, [1, 3, 4]),
    ("Fix missing course location for Nursing", [3]),
    ("Fix missing course location for Engineering", []),
    ("Fix missing course locations", [1, 3, 4]),
    ("Fix missing course locations in this review; leave Nursing unchanged", [1, 4]),
    (ROWS[1]["url"] + "\nFix missing course location", []),
    (ROWS[1]["url"] + "\nFix its missing course location; also fix all missing course locations", [1, 3, 4]),
])
@pytest.mark.asyncio
async def test_exact_display_probe_and_execution_scope_excludes_populated_locations(monkeypatch, prompt, expected):
    from app.services import assistant_source_cache
    async def inspect(_service, _thread, _turn, _run, url, *_args, **_kwargs):
        assert url in {r["url"] for r in ROWS if r["id"] in expected}
        return {"verified": True}
    cached = AsyncMock(side_effect=inspect)
    monkeypatch.setattr(assistant_source_cache, "cached_source", cached)
    save = AsyncMock()
    ctx = {"samples": ROWS, "home": "https://www.aru.ac.uk", "name": "Anglia Ruskin University",
           "versions": {str(r["id"]): "version" for r in ROWS}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    assert await handle_field_edit(fake, "thread", "turn", "run", ctx, prompt, [])
    reply = save.call_args.args[3]
    if not expected:
        assert reply["actions"] == []
        assert "missing course location" in reply["content"]
        cached.assert_not_awaited()
        return
    action, = reply["actions"]
    assert action["_ids"] == expected
    assert [r["id"] for r in action["courseScope"]] == expected
    assert action["courseCount"] == len(expected)
    assert action["fields"] == action["_missingOnlyFields"] == ["course_location"]
    assert action["_officialFieldRecheck"] == []
    assert field_recheck_options(action) == {}
    assert cached.await_count > 0


@pytest.mark.asyncio
async def test_no_missing_locations_never_queues_an_all_course_fallback(monkeypatch):
    from app.services import assistant_source_cache
    inspect = AsyncMock(side_effect=AssertionError("A filled cohort must never be fetched"))
    monkeypatch.setattr(assistant_source_cache, "cached_source", inspect)
    save = AsyncMock()
    ctx = {"samples": [ROWS[1]], "home": "https://www.aru.ac.uk", "name": "ARU",
           "versions": {"2": "v"}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    assert await handle_field_edit(fake, "t", "turn", "run", ctx, CAPTURED, [])
    assert save.call_args.args[3]["actions"] == []
    inspect.assert_not_awaited()


def test_unknown_keys_and_nonblank_placeholders_are_not_missing():
    assert not location_missing({})
    assert not location_missing({"location": "All locations"})
    assert not location_missing({"location": "Online"})
    assert location_missing({"location": None})
    assert location_missing({"location": "\n "})


def test_write_fence_preserves_a_campus_filled_after_selection_and_its_delivery():
    from app.routers.scrape import _targeted_reextract_fields
    payload = {"course_location": "Chelmsford", "study_mode": "On Campus", "delivery_mode": "on_campus"}
    row = SimpleNamespace(course_location="Cambridge", study_mode="Online", delivery_mode="online")
    assert missing_payload(payload, row, ["course_location"], _targeted_reextract_fields) == {}
    row.course_location = "Chelmsford"
    assert missing_payload(payload, row, ["course_location"], _targeted_reextract_fields) == {}
    row.course_location = " "
    assert missing_payload(payload, row, ["course_location"], _targeted_reextract_fields) == payload
