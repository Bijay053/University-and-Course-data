"""Review-wide "bug" reports repair malformed field values without a row selector."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import assistant_field_anomalies as anomalies
from app.services import scrape_assistant as service
from app.services.assistant_field_edits import handle_field_edit

ROWS = [
    {"id": 1, "name": "Law with Politics", "url": "https://www.worcester.ac.uk/courses/law", "location": "Sep 2027 - Worcester", "intakes": ["September"]},
    {"id": 2, "name": "Nursing", "url": "https://www.worcester.ac.uk/courses/nursing", "location": "ep 2027 - Worcester", "intakes": ["September"]},
    {"id": 3, "name": "iPGCE", "url": "https://www.worcester.ac.uk/courses/ipgce", "location": "Sep 2027 -", "intakes": ["September"]},
    {"id": 4, "name": "Biology", "url": "https://www.worcester.ac.uk/courses/biology", "location": "Worcester", "intakes": ["September"]},
    {"id": 5, "name": "Circus", "url": "https://www.worcester.ac.uk/courses/circus", "location": "West Midlands Circus Centre", "intakes": ["Rolling"]},
]
PROMPT = "fix the intakes bug why there is location mention on it"


@pytest.mark.parametrize("value,bad", [
    ("Worcester", False), ("The Factory London", False), ("Online", False),
    ("Sydney, Melbourne", False), ("Ballarat (Mt Helen)", False),
    ("Sep 2027 - Worcester", True), ("ep 2027 - Worcester", True), ("Sep 2027 -", True),
    ("Worcester £9,535", True), ("Apply now Worcester", True), ("x" * 130, True),
])
def test_location_problems(value, bad):
    assert bool(anomalies.location_problem(value)) is bad


def test_other_field_problems():
    assert anomalies.problem("intake_months", ["Rolling"])
    assert not anomalies.problem("intake_months", ["September", "January"])
    assert anomalies.problem("international_fee", 0)
    assert not anomalies.problem("international_fee", 16500)
    assert anomalies.problem("ielts_overall", 6.3)
    assert not anomalies.problem("ielts_overall", 6.5)
    assert anomalies.problem("study_mode", "Apply online now")
    assert not anomalies.problem("study_mode", "Full-time")


def test_cleanup_only_removes_text():
    assert anomalies.cleaned("course_location", "Sep 2027 - Worcester") == "Worcester"
    assert anomalies.cleaned("course_location", "Sep 2027 -") is None
    assert anomalies.cleaned("course_location", "Worcester") is None


def test_find_selects_only_malformed_rows():
    found = anomalies.find(ROWS, {"course_location", "intake_months"})
    assert {(f["id"], f["field"]) for f in found} == {
        (1, "course_location"), (2, "course_location"), (3, "course_location"), (5, "intake_months")}


@pytest.mark.parametrize("prompt", [PROMPT, "locations have dates in them, fix it in all courses"])
def test_bug_report_detected(prompt):
    assert anomalies.bug_report_requested(prompt)


def _fake(save):
    return SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)


def _ctx(rows):
    return {"samples": rows, "home": "https://www.worcester.ac.uk", "name": "University of Worcester",
            "versions": {str(r["id"]): "v" for r in rows}, "config_version": "c",
            "university_id": 113, "job": {"id": "job"}}


@pytest.mark.asyncio
async def test_bug_report_cleans_derivable_values_and_rechecks_the_rest(monkeypatch):
    from app.services import assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": True}))
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=True))

    async def apply(_s, _t, _turn, _run, ctx, items):
        return items, {**ctx["versions"], **{str(i["id"]): "new" for i in items}}
    monkeypatch.setattr(anomalies, "apply_cleanups", apply)
    save = AsyncMock()
    assert await handle_field_edit(_fake(save), "t", "turn", "run", _ctx(ROWS), PROMPT, [])
    reply = save.call_args.args[3]
    assert "Cleaned 1 value" in reply["content"] or "Cleaned" in reply["content"]
    action, = reply["actions"]
    # Row 1 was cleaned directly; 2 (lost month initial) and 3 (date only) need
    # a source recheck; 5 has a non-month intake. Clean row 4 is untouched.
    assert sorted(action["_ids"]) == [2, 3, 5]
    assert action["fields"] == ["course_location", "intake_months"]
    assert action["_officialFieldRecheck"] == ["course_location", "intake_months"]
    assert 4 not in action["_ids"]


@pytest.mark.asyncio
async def test_bug_report_without_malformed_rows_explains_instead_of_asking_for_row(monkeypatch):
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=True))
    save = AsyncMock()
    assert await handle_field_edit(_fake(save), "t", "turn", "run", _ctx([ROWS[3]]), PROMPT, [])
    reply = save.call_args.args[3]
    assert reply["actions"] == []
    assert "no malformed" in reply["content"] and "row number" not in reply["content"].split(".")[0]


@pytest.mark.asyncio
async def test_non_automatic_accounts_get_everything_as_a_recheck(monkeypatch):
    from app.services import assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": True}))
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=False))
    apply = AsyncMock(return_value=([], {}))
    monkeypatch.setattr(anomalies, "apply_cleanups", apply)
    save = AsyncMock()
    assert await handle_field_edit(_fake(save), "t", "turn", "run", _ctx(ROWS), PROMPT, [])
    assert apply.call_args.args[5] == []
    assert sorted(save.call_args.args[3]["actions"][0]["_ids"]) == [1, 2, 3, 5]
