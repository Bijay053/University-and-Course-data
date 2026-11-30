"""Short course-name requests retain both fields and exact pending scope."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.assistant_named_delivery_scope import resolve
from app.services.assistant_university_scope import existing_course_scope

ROWS = [
    {"id": 61182, "name": "Mechanical Engineering - MEng (Hons)",
     "url": "https://www.aru.ac.uk/study/undergraduate/mechanical-engineering-meng"},
    {"id": 61184, "name": "Nursing (Adult and Mental Health)",
     "url": "https://www.aru.ac.uk/study/undergraduate/nursing-adult-and-mental-health"},
    {"id": 3, "name": "Mechanical Engineering - BEng (Hons)", "url": "https://www.aru.ac.uk/beng"},
    {"id": 4, "name": "Nursing (Adult)", "url": "https://www.aru.ac.uk/nursing-adult"},
    {"id": 5, "name": "Mental Health MSc", "url": "https://www.aru.ac.uk/mental-health"},
    {"id": 6, "name": "Physiotherapy (Pre-Reg) - MSc", "url": "https://www.aru.ac.uk/physiotherapy"},
]
PROMPT = "Fix location and study mode for Mechanical Engineering MEng and Nursing Adult and Mental Health"


@pytest.mark.parametrize("prompt", [
    PROMPT,
    "Fix location and study mode for Mechanical Engineering - MEng (Hons) and Nursing (Adult and Mental Health)",
    "Please correct campus and delivery mode for nursing adult mental health, mechanical engineering meng.",
    "Fix study mode and location for Mechanical Engineering MEng & Nursing Adult and Mental Health",
])
def test_short_two_course_request_keeps_both_awards_and_internal_and(prompt):
    result = resolve(prompt, ROWS)
    assert result["state"] == "resolved"
    assert {r["id"] for r in result["rows"]} == {61182, 61184}
    assert existing_course_scope(prompt, ROWS) == ROWS[:2]


def test_qualification_ambiguity_never_selects_the_first_engineering_award():
    assert resolve("Fix location and study mode for Mechanical Engineering", ROWS)["state"] == "choice"
    assert existing_course_scope("Fix location and study mode for Mechanical Engineering", ROWS) == []

def test_matching_dated_intake_family_is_not_mistaken_for_different_awards():
    rows = [
        {"id": 7, "name": "Mechanical Engineering MEng (January 2027)",
         "url": "https://www.aru.ac.uk/mechanical-engineering-meng/January-2027"},
        {"id": 8, "name": "Mechanical Engineering MEng (September 2027)",
         "url": "https://www.aru.ac.uk/mechanical-engineering-meng/September-2027"},
    ]
    result = resolve("Fix location and study mode for Mechanical Engineering MEng", rows)
    assert result["state"] == "resolved"
    assert {r["id"] for r in result["rows"]} == {7, 8}


def test_same_title_different_delivery_variant_urls_remain_ambiguous():
    rows = [ROWS[0], {**ROWS[0], "id": 7, "url": "https://www.aru.ac.uk/meng-placement"}]
    assert resolve("Fix location and study mode for Mechanical Engineering MEng", rows)["state"] == "choice"


@pytest.mark.parametrize("name", ["Unknown Programme", "Mechanical Engineering MSc"])
def test_unmatched_companion_never_partially_updates_the_known_course(name):
    result = resolve(f"Fix location and study mode for Nursing Adult and Mental Health and {name}", ROWS)
    assert result == {"state": "unresolved", "rows": []}


@pytest.mark.parametrize("prompt", [
    "Fix locations for all courses.",
    "Fix location and study mode for row 61182 and row 61184.",
    "Fix location for all Cardiff Met courses.",
    "Fix location and study mode for this review.",
    "Fix location for https://www.aru.ac.uk/beng",
    "Do not fix location for Nursing Adult.",
    "Show a preview to fix location for Nursing Adult.",
])
def test_bulk_row_url_and_read_only_requests_keep_existing_routes(prompt):
    assert resolve(prompt, ROWS) is None


@pytest.mark.asyncio
async def test_real_field_handler_builds_one_source_gated_two_field_action(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_field_edits import handle_field_edit, field_recheck_options
    from app.services.assistant_pending_automation import prepare
    ctx = {"samples": ROWS, "name": "Anglia Ruskin University", "home": "https://www.aru.ac.uk",
           "versions": {str(r["id"]): "original" for r in ROWS}, "config_version": "config"}
    inspect = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", inspect)
    save = AsyncMock()
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    assert await handle_field_edit(fake, "thread", "turn", "run", ctx, PROMPT)
    reply = save.call_args.args[3]
    action = reply["actions"][0]
    assert action["kind"] == "fix_fields"
    assert action["_ids"] == [61182, 61184]
    assert action["fields"] == ["course_location", "study_mode"]
    assert field_recheck_options(action)["forceFields"] == ["course_location", "study_mode"]
    assert {r["id"] for r in action["courseScope"]} == {61182, 61184}
    assert set(action["_evidenceUrls"]) == {r["url"] for r in ROWS[:2]}
    assert "_values" not in action and "_requestedUrls" not in action
    prepare(reply, {"autoRun": True, "content": PROMPT},
            SimpleNamespace(scrape_assistant_auto_pending_user_ids="1"), 1)
    assert reply["actions"][0]["automaticPending"]
    assert not reply["actions"][0]["requiresConfirmation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Mechanical Engineering", "Imaginary Programme"])
async def test_ambiguous_or_unknown_names_stop_before_any_source_fetch(name):
    from app.services import scrape_assistant as service
    from app.services.assistant_field_edits import handle_field_edit
    save = AsyncMock()
    fake = SimpleNamespace(now=service.now, save_research_reply=save)
    assert await handle_field_edit(fake, "thread", "turn", "run", {"samples": ROWS},
                                   f"Fix location and study mode for {name}")
    assert save.call_args.args[3]["actions"] == []


@pytest.mark.asyncio
async def test_short_request_still_requires_readable_official_source_evidence(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_field_edits import handle_field_edit
    inspect = AsyncMock(return_value={"verified": False, "error": "Official source unavailable"})
    monkeypatch.setattr(assistant_source_cache, "cached_source", inspect)
    save = AsyncMock()
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    ctx = {"samples": ROWS, "home": "https://www.aru.ac.uk",
           "versions": {str(r["id"]): "original" for r in ROWS}, "config_version": "config"}
    assert await handle_field_edit(fake, "thread", "turn", "run", ctx, PROMPT)
    assert inspect.await_count > 0
    assert save.call_args.args[3]["actions"] == []
