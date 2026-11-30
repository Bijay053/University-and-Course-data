from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.assistant_field_edits import field_recheck_options, handle_field_edit
from app.services.assistant_missing_fees import missing, requested


@pytest.mark.parametrize("prompt", [
    "fix all courses missing fee", "Fix all missing international tuition fees.",
    "Fill blank fees for all courses.", "Fix all courses without a fee.",
    "Fix fees which are missing for all courses.",
    "Fix missing fees; do not change incorrect fees.",
])
def test_missing_fee_intent(prompt):
    assert requested(prompt)


@pytest.mark.parametrize("prompt", [
    "Correct incorrect fees for all courses.", "Fix missing IELTS and incorrect fees.",
    "Fix fee for https://example.edu/missing-fee", "Fix all courses.",
    "Fix missing fees and incorrect tuition fees.",
])
def test_correction_is_not_missing_only(prompt):
    assert not requested(prompt)


@pytest.mark.parametrize("row,expected", [
    ({"fee": None}, True), ({"fee": 0}, True), ({"fee": -1}, True),
    ({"fee": ""}, True), ({"fee": "0"}, True),
    ({"fee": 19750}, False), ({"fee": "19750"}, False),
    ({}, False), ({"fee": True}, False), ({"fee": "unknown"}, False),
])
def test_missing_value_is_not_a_populated_fee(row, expected):
    assert missing(row) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,ids", [
    ("fix all courses missing fee", [1, 3]),
    ("Fix missing international fee for row 1 only.", [1]),
    ("Fix all courses missing fee; keep row 3 unchanged.", [1]),
])
async def test_only_missing_rows_are_queued_without_forced_rechecks(monkeypatch, prompt, ids):
    from app.services import scrape_assistant as service, assistant_source_cache
    rows = [{"id": n, "name": f"Course {n}", "url": f"https://example.edu/courses/{n}", "fee": value}
            for n, value in ((1, None), (2, 19750), (3, 0))]
    ctx = {"samples": rows, "home": "https://example.edu",
           "versions": {str(r["id"]): "v" for r in rows}, "config_version": "config"}
    probe = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", probe)
    save = AsyncMock()
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    history = [{"role": "user", "content": "Fix the fee for Course 2 only."}]
    assert await handle_field_edit(fake, "thread", "turn", "run", ctx, prompt, history)
    action = save.call_args.args[3]["actions"][0]
    assert action["_ids"] == ids
    assert [r["id"] for r in action["courseScope"]] == ids
    assert action["_officialFieldRecheck"] == []
    assert action["_missingOnlyFields"] == ["international_fee"]
    assert field_recheck_options(action) == {}
    assert action["fields"] == ["international_fee"]
    assert 2 not in action["_ids"]


@pytest.mark.asyncio
async def test_no_missing_fees_is_a_noop_without_sources(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    probe = AsyncMock()
    monkeypatch.setattr(assistant_source_cache, "cached_source", probe)
    save = AsyncMock()
    fake = SimpleNamespace(now=service.now, save_research_reply=save)
    ctx = {"samples": [{"id": 1, "name": "Course 1", "fee": 19750,
                        "url": "https://example.edu/courses/1"}], "home": "https://example.edu"}
    assert await handle_field_edit(fake, "thread", "turn", "run", ctx, "fix all courses missing fee")
    reply = save.call_args.args[3]
    assert reply["actions"] == [] and "no repair was queued" in reply["content"]
    probe.assert_not_awaited()


def test_missing_only_marker_cannot_turn_into_a_forced_recheck():
    assert field_recheck_options({"fields": ["international_fee"],
        "_officialFieldRecheck": ["international_fee"],
        "_missingOnlyFields": ["international_fee"]}) == {}
