"""A staff removal command is the authority; source verification is not required."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.user import User
from app.services import assistant_pending_removal as removal, assistant_pending_automation
from app.services import scrape_assistant as service
from tests.test_assistant_non_course import prepare, URL
from tests.test_scrape_prompt_assistant import store, assistant_postgres

ROWS = [
    {"id": 1, "name": "Foundation Years", "url": URL},
    {"id": 2, "name": "Computing Foundation Degree FdSc", "url": URL + "-degree"},
]
SHORT = "remove it from pending course list"
HISTORY = [
    {"role": "user", "content": URL + "\nthis is not course page remove it"},
    {"role": "assistant", "content": "Foundation Years (row 1) remains pending. Removal is not an available automated action."},
    {"role": "user", "content": SHORT},
]


@pytest.mark.parametrize("prompt", [
    SHORT, "Remove it.", "Please remove this entry from the pending review.",
    "Remove Foundation Years from the pending course list.",
    "Delete row 1 from this pending review.", "Could you remove it from the pending list?",
    URL + "\nthis is not course page remove it",
    URL + "\nThis is not a course. Remove it from this pending review.",
])
def test_direct_pending_removal_commands(prompt):
    assert removal.requested(prompt)


@pytest.mark.parametrize("prompt", [
    "Why won't it remove Foundation Years from the pending list?",
    "How do I remove Foundation Years from the pending list?",
    "Should I remove Foundation Years from the pending list?",
    "Do not remove it from the pending course list.",
    "Don't delete Foundation Years from this pending review.",
    "Only explain why I should remove Foundation Years from the pending list.",
    "Preview removing Foundation Years from the pending list.",
    "Remove Foundation Years from pending list; don't run any changes.",
    "Fix location and study mode for Foundation Years.",
    "Remove all domestic-only courses",
    "Remove intake dates from course names for all pending courses",
    "Strip dates from titles of courses in this pending review",
])
def test_questions_negations_previews_and_conditional_filters_do_not_remove(prompt):
    assert not removal.requested(prompt)


def test_short_followup_resolves_the_identified_pending_entry():
    assert removal.resolve(SHORT, ROWS, HISTORY) == ROWS[:1]
    assert removal.resolve("Remove it.", ROWS, HISTORY[:-1]) == ROWS[:1]
    assert removal.resolve("Could you remove it from the pending list?", ROWS, HISTORY[:-1]) == ROWS[:1]
    for prompt in ("Remove row 1 from the pending list.", "Remove Foundation Years from the pending list.",
                   URL + "\nThis is not a course page. Remove it."):
        assert removal.resolve(prompt, ROWS, HISTORY[:-1]) == ROWS[:1]


def test_unmatched_explicit_targets_never_fall_back_to_the_previous_course():
    for prompt in ("Remove row 999 from the pending list.", "Remove Imaginary Course from pending list.",
                   URL + "-unknown\nRemove it from pending list."):
        assert removal.resolve(prompt, ROWS, HISTORY) == []
    assert removal.resolve("Remove row 1 " + ROWS[1]["url"] + " from pending list.", ROWS, HISTORY) == []


def test_ambiguous_history_and_older_topics_do_not_remove_an_arbitrary_course():
    assert removal.resolve(SHORT, ROWS, []) == []
    history = HISTORY[:2] + [
        {"role": "user", "content": "What about row 999 in the other review?"},
        {"role": "assistant", "content": "Row 999 belongs to another review."},
        {"role": "user", "content": SHORT},
    ]
    assert removal.resolve(SHORT, ROWS, history) == []
    history[-2]["content"] = "The courses are row 1 and row 2."
    assert removal.resolve(SHORT, ROWS, history) == []
    overlapping = ROWS + [{"id": 3, "name": "Foundation Years Information", "url": URL + "-info"}]
    assert removal.resolve("Remove Foundation Years Information from pending list.", overlapping, []) == []


def test_preserved_courses_are_not_removed():
    assert removal.resolve(SHORT + ". Leave Foundation Years unchanged.", ROWS, HISTORY) == []
    assert removal.resolve("Remove row 1 from pending list. Keep Computing Foundation Degree FdSc unchanged.",
                           ROWS, []) == ROWS[:1]


async def direct_setup(store, monkeypatch):
    ctx = await prepare(store, monkeypatch)
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = deepcopy(HISTORY)
        thread.messages = [{**m, "createdAt": service.now().isoformat()} for m in thread.messages]
        # Direct staff requests do not depend on an AI auto-run experiment.
        thread.messages[-1].update(turnId="turn", autoRun=False)
        await db.commit()
    monkeypatch.setattr(assistant_pending_automation, "enabled", lambda *_: False)
    checked = AsyncMock(side_effect=AssertionError("No official-source read is allowed"))
    monkeypatch.setattr(service, "inspect_source", checked)
    return ctx, checked


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["current", "legacy"])
async def test_short_followup_removes_immediately_without_source_check_or_confirmation(store, monkeypatch, entrypoint):
    ctx, checked = await direct_setup(store, monkeypatch)
    monkeypatch.setattr(service, "context", AsyncMock(return_value=ctx))
    from app.services.scraper.config import context as config_context
    monkeypatch.setattr(config_context, "set_uni_config", lambda _: None)
    async with store() as db:
        unchanged = service.row_version(await db.get(ScrapedCourse, 2))
        if entrypoint == "current":
            thread = await db.get(ScrapeAssistantThread, "eligibility")
            thread.status, thread.run_id = "queued", None
            await db.commit()
    if entrypoint == "current":
        await service.investigate("eligibility", "turn")
    else:
        await service._investigate("eligibility", "turn", "owner")
    checked.assert_not_awaited()
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        assert row.status == "rejected" and row.international_fee == 9790
        assert row.rejection_reason.startswith("staff_requested_pending_removal:")
        assert service.row_version(await db.get(ScrapedCourse, 2)) == unchanged
        assert len((await db.execute(select(ScrapedCourse))).scalars().all()) == 2
        assert len((await db.execute(select(CourseAuditLog))).scalars().all()) == 1
        reply = (await db.get(ScrapeAssistantThread, "eligibility")).messages[-1]
        assert "Removed 1 pending entry" in reply["content"] and not reply["sources"]
        action, undo = reply["actions"]
        assert action["kind"] == "remove_pending" and action["state"] == "completed"
        assert not action["requiresConfirmation"] and action["_removalBasis"] == "staff_request"
        assert action["courseResults"][0]["id"] == 1
        assert undo["kind"] == "undo_exclusion" and undo["state"] == "proposed"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["approved", "edited", "permission", "turn", "owner", "other_job", "university"])
async def test_pending_ownership_permission_and_version_checks_still_apply(store, monkeypatch, change):
    ctx, checked = await direct_setup(store, monkeypatch)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        if change == "approved":
            row.status = "approved"
        elif change == "edited":
            row.course_name = "A staff-edited name"
        elif change == "permission":
            (await db.get(User, 77)).is_active = False
        elif change == "turn":
            thread.turn_id = "new-turn"
        elif change == "owner":
            thread.run_id = "another-owner"
        elif change == "other_job":
            row.scrape_job_id = "another-review"
        elif change == "university":
            ctx["university_id"] = 999
        await db.commit()
    await removal.handle(service, "eligibility", "turn", "owner", ctx, SHORT)
    checked.assert_not_awaited()
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).status != "rejected"
        assert not (await db.execute(select(CourseAuditLog))).scalars().all()


@pytest.mark.asyncio
async def test_direct_removal_is_idempotent_and_undo_restores_pending_state(store, monkeypatch):
    from app.routers.auth import _payload_for, _perm_keys
    from app.routers.scrape_assistant import ConfirmBody, confirm_action
    ctx, checked = await direct_setup(store, monkeypatch)
    await removal.handle(service, "eligibility", "turn", "owner", ctx, SHORT)
    await removal.handle(service, "eligibility", "turn", "owner", ctx, SHORT)
    async with store() as db:
        assert len((await db.execute(select(CourseAuditLog))).scalars().all()) == 1
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        undo = thread.messages[-1]["actions"][1]
        user = await db.get(User, 77)
        await confirm_action("source", undo["id"], ConfirmBody(confirm=True), db, _payload_for(user, _perm_keys(user)))
    checked.assert_not_awaited()
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        assert row.status == "pending" and row.rejection_reason is None and row.reviewed_at is None
        assert row.course_name == "Foundation Years" and row.international_fee == 9790


@pytest.mark.parametrize("prompt", [
    "remove online only courses from pending courses list",
    "Remove online-only courses from the pending list",
])
def test_online_only_category_goes_to_online_exclusion_not_named_removal(prompt):
    from app.services.assistant_pending_removal import requested
    from app.services.assistant_online_exclusion import intent
    assert not requested(prompt)
    assert intent(prompt, []) and intent(prompt, [])["execute"]


@pytest.mark.asyncio
async def test_online_only_category_uses_stored_mode_without_fetching(monkeypatch):
    from types import SimpleNamespace
    from app.services import assistant_eligibility, assistant_online_exclusion
    rows = [{"id": 1, "name": "A", "url": "https://x/a", "studyMode": "Online"},
            {"id": 2, "name": "B", "url": "https://x/b", "studyMode": "On Campus"},
            {"id": 3, "name": "C", "url": "https://x/c", "studyMode": "Blended"}]
    calls, persisted = [], []

    async def context(job_id, *, provider_wide=False):
        calls.append(provider_wide)
        return {"samples": rows, "job": {"id": job_id}, "versions": {}}

    async def no_fetch(*args, **kwargs):
        raise AssertionError("category removal must not fetch course pages")

    async def persist(service, thread_id, turn_id, run_id, ctx, selected, results, **kw):
        persisted.append((ctx.get("_storedMode"), [r["id"] for r in selected], results))
    monkeypatch.setattr(assistant_online_exclusion, "check", no_fetch)
    monkeypatch.setattr(assistant_eligibility, "persist", persist)
    service = SimpleNamespace(context=context)
    await assistant_eligibility.run(service, "t", "turn", "run",
                                    {"samples": [], "job": {"id": "job"}, "_eligibilityKind": "online"},
                                    "remove online only courses from pending courses list")
    assert calls == [True]
    stored, ids, results = persisted[0]
    assert stored and ids == [1, 2, 3]
    assert results[1][1] == "checked" and results[1][0]
    assert results[2] == (None, "on_campus") and results[3] == (None, "mixed_mode")


def test_named_or_verify_requests_still_use_official_pages():
    from app.services.assistant_online_exclusion import stored_mode_results
    rows = [{"id": 1, "studyMode": "Online"}, {"id": 2, "studyMode": "On Campus"}]
    assert stored_mode_results("remove online only courses", rows, rows)
    assert stored_mode_results("check all pending courses and exclude online-only courses", rows, rows) is None
    assert stored_mode_results("remove online-only course https://x/a", rows[:1], rows) is None
