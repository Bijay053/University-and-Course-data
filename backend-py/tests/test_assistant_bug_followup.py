"""A bare "solve this bug" reply continues the previous staff message's field."""
from unittest.mock import AsyncMock

import pytest

from app.services import assistant_field_anomalies as anomalies
from app.services.assistant_bug_followup import QUESTION, bare_followup, resolve
from app.services.assistant_field_edits import handle_field_edit
from tests.test_assistant_field_anomalies import ROWS, _ctx, _fake


def _thread(*staff, assistant="I checked Law with Politics: its fee £9,535 looks wrong."):
    messages = []
    for text in staff:
        messages += [{"role": "user", "content": text}, {"role": "assistant", "content": assistant}]
    return messages[:-1]


@pytest.mark.parametrize("prompt", [
    "solve this bug", "Fix it", "fix this.", "please fix that issue", "ok solve it",
    "can you fix this bug please?", "sort this out", "resolve the problem",
])
def test_bare_followups_detected(prompt):
    assert bare_followup(prompt)


@pytest.mark.parametrize("prompt", [
    "fix the location bug", "fix Nursing", "fix it to Worcester", "solve this bug for row 3",
    "why is this wrong?", "fix https://www.worcester.ac.uk/courses/law", "",
])
def test_specific_requests_are_not_bare(prompt):
    assert not bare_followup(prompt)


def test_reuses_earlier_staff_field_only():
    prior = "why is there a date in the location for Law with Politics?"
    result = resolve("solve this bug", _thread(prior, "solve this bug"))
    assert result["state"] == "resolved"
    assert result["fields"] == {"course_location"}
    # The course name, values and assistant claims are never carried over.
    assert "Law" not in result["prompt"] and "9,535" not in result["prompt"]
    assert "fee" not in result["prompt"]


def test_keeps_every_field_from_the_earlier_symptom_report():
    result = resolve("fix it", _thread("fix the intakes bug why there is location mention on it", "fix it"))
    assert result["fields"] == {"intake_months", "course_location"}


def test_assistant_text_cannot_supply_the_field():
    messages = _thread("something looks off here", "solve this bug",
                       assistant="The location and fee values look wrong.")
    assert resolve("solve this bug", messages) == {"state": "ambiguous", "question": QUESTION}


def test_no_earlier_staff_message_asks_one_question():
    assert resolve("fix it", [{"role": "user", "content": "fix it"}])["state"] == "ambiguous"


def test_repeated_bare_replies_continue_the_same_issue():
    messages = _thread("the intake column shows Rolling", "fix it", "solve this bug please")
    assert resolve("solve this bug please", messages)["fields"] == {"intake_months"}


def test_negated_fields_are_not_reused():
    result = resolve("fix it", _thread("the location is wrong, don't touch the fee", "fix it"))
    assert result["fields"] == {"course_location"}


@pytest.mark.parametrize("prior,expected", [
    ("The location contains a date; keep international fees unchanged", {"course_location"}),
    ("location has dates, leave IELTS untouched", {"course_location"}),
    ("fix the intakes but do not change the fees", {"intake_months"}),
    ("fix every location bug except the fee", {"course_location"}),
    ("fix the location and fee bug, keep the fee as is", {"course_location"}),
])
def test_preserved_fields_are_never_inherited(prior, expected):
    assert resolve("fix it", _thread(prior, "fix it"))["fields"] == expected


def test_only_protected_fields_asks_instead_of_guessing():
    assert resolve("fix it", _thread("keep the fees unchanged", "fix it"))["state"] == "ambiguous"


@pytest.mark.asyncio
async def test_protected_malformed_fee_is_neither_selected_nor_queued(monkeypatch):
    from app.services import assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": True}))
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=True))
    monkeypatch.setattr(anomalies, "apply_cleanups", AsyncMock(return_value=([], {})))
    rows = [{**r, "fee": 0} for r in ROWS]  # every fee is malformed
    messages = _thread("The location contains a date; keep international fees unchanged", "fix it")
    followup = resolve("fix it", messages)
    save = AsyncMock()
    assert await handle_field_edit(_fake(save), "t", "turn", "run", _ctx(rows), followup["prompt"], messages)
    action = save.call_args.args[3]["actions"][0]
    assert action["fields"] == ["course_location"]
    assert "international_fee" not in action.get("_officialFieldRecheck", [])
    assert sorted(action["_ids"]) == [1, 2, 3]


def test_unrelated_prompt_is_ignored():
    assert resolve("fix the fee for Nursing", _thread("location bug", "fix the fee for Nursing")) is None


@pytest.mark.asyncio
async def test_followup_runs_review_wide_bug_repair(monkeypatch):
    from app.services import assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": True}))
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=False))
    monkeypatch.setattr(anomalies, "apply_cleanups", AsyncMock(return_value=([], {})))
    messages = _thread("why is there a date in the location for Law with Politics?", "solve this bug")
    followup = resolve("solve this bug", messages)
    save = AsyncMock()
    assert await handle_field_edit(_fake(save), "t", "turn", "run", _ctx(ROWS), followup["prompt"], messages)
    action = save.call_args.args[3]["actions"][0]
    # Every malformed location in the review, not only the course named earlier.
    assert sorted(action["_ids"]) == [1, 2, 3]
    assert action["fields"] == ["course_location"]


# Dispatch-level: the real investigate() routing, with a stored thread.
from app.models.scrape_assistant import ScrapeAssistantThread  # noqa: E402
from app.services import scrape_assistant as service  # noqa: E402
from tests.test_assistant_intake_consolidation import seed_thread  # noqa: E402
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: E402,F401


async def _dispatch(store, monkeypatch, prior, reply):
    await seed_thread(store)
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.status, thread.run_id = "queued", None
        thread.messages = [
            {"role": "user", "content": prior},
            {"role": "assistant", "content": "Nursing MSc fee £9,535 and location look wrong.", "actions": []},
            {"role": "user", "content": reply, "autoRun": True, "turnId": "turn",
             "createdAt": service.now().isoformat()},
        ]
        await db.commit()
    monkeypatch.setattr(service, "context", AsyncMock(return_value={"job": {"id": "source"}, "samples": []}))
    monkeypatch.setattr(service, "_investigate",
                        AsyncMock(side_effect=AssertionError("must not fall through to research")))
    from app.services import assistant_intake_review
    monkeypatch.setattr(assistant_intake_review, "handle",
                        AsyncMock(side_effect=AssertionError("intake continuation must not inherit scope")))
    from app.services import assistant_field_edits
    edit = AsyncMock(return_value=True)
    monkeypatch.setattr(assistant_field_edits, "handle_field_edit", edit)
    await service.investigate("eligibility", "turn")
    return edit


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["Fix the intake bug", "fix the intakes for Nursing MSc"])
@pytest.mark.parametrize("reply", ["fix it", "solve this bug"])
async def test_dispatch_runs_field_only_review_wide_repair(store, monkeypatch, prior, reply):
    edit = await _dispatch(store, monkeypatch, prior, reply)
    prompt = edit.await_args.args[5]
    assert prompt == "Fix the intake bug across this review. Do not discover or import courses."
    assert "Nursing" not in prompt


@pytest.mark.asyncio
async def test_dispatch_asks_one_question_when_earlier_message_names_no_field(store, monkeypatch):
    edit = await _dispatch(store, monkeypatch, "something is off with these courses", "solve this bug")
    edit.assert_not_awaited()
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        assert thread.status == "ready", thread.error
        assert thread.messages[-1]["role"] == "assistant"
        assert thread.messages[-1]["content"] == QUESTION
