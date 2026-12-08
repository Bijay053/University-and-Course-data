"""Location complaints resolve pending rows and retain dated official proof."""
from datetime import datetime, timedelta, timezone
import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models import ScrapedCourse, ScrapeRuntimeJob, University
from app.models.audit import CourseAuditLog
from app.models.evidence import ScrapedFieldEvidence
from app.models.page_snapshot import PageSnapshot
from app.models.scrape_assistant import ScrapeAssistantThread
from app.services import scrape_assistant as service
from app.services import assistant_saved_location_sources as saved
from app.services.snapshot_store import build_s3_key
from tests.test_assistant_saved_intakes import metadata
from tests.test_bedfordshire_intakes import URL, NAME, page
from tests.test_scrape_prompt_assistant import store, assistant_postgres, prompt_thread


ROWS = [
    {"id": 1, "name": NAME, "url": URL, "location": "All locations", "status": "pending"},
    {"id": 2, "name": "Nursing MSc", "url": URL + "nursing/", "location": "All locations", "status": "pending"},
    {"id": 3, "name": "Business BA", "url": URL + "business/", "location": "Luton", "status": "pending"},
]


@pytest.mark.parametrize("prompt", [
    "what is this all locations fix this bug",
    "Fix the Course Location values showing All locations in this review",
    "please correct All locations for all Bedfordshire courses",
])
def test_plain_location_complaints_need_no_row_numbers(prompt):
    assert [r["id"] for r in saved.requested_rows(
        prompt, ROWS, "University of Bedfordshire")] == [1, 2]


@pytest.mark.parametrize("prompt,expected", [
    ("Fix All locations for row 1; leave row 2 unchanged", [1]),
    ("Fix All locations for all courses; leave row 2 unchanged", [1]),
    ("Fix All locations for all courses; keep Nursing MSc untouched", [1]),
    (f"Fix All locations for all courses; preserve {ROWS[1]['url']} as is", [1]),
    (f"Fix All locations for all courses; leave {ROWS[1]['url']}#fees unchanged", [1]),
    ("Fix All locations for row 1; do not change row 2", [1]),
    ("Leave row 2 unchanged; fix All locations for all courses", [1]),
    ("Fix All locations for row 1; leave row 1 unchanged", []),
    ("Fix All locations for row 999; leave row 2 unchanged", []),
    ("Fix All locations for an unknown degree; leave Nursing MSc unchanged", []),
    (f"Fix All locations for {ROWS[0]['url']}; keep row 2 alone", [1]),
    (f"Fix All locations for {ROWS[0]['name']}; leave Nursing MSc unchanged", [1]),
])
def test_placeholder_repairs_never_expand_into_preserved_courses(prompt, expected):
    assert [r["id"] for r in saved.requested_rows(
        prompt, ROWS, "University of Bedfordshire")] == expected


@pytest.mark.parametrize("prompt", [
    "Only explain why All locations is shown",
    "Do not fix All locations",
    "Set all locations to Sydney",
    "Fix all location fees",
])
def test_readonly_literals_and_unmatched_names_never_broaden_scope(prompt):
    assert saved.requested_rows(prompt, ROWS) is None


def test_explicit_course_and_row_requests_stay_scoped():
    assert [r["id"] for r in saved.requested_rows(
        f"Fix All locations for {NAME}", ROWS)] == [1]
    assert [r["id"] for r in saved.requested_rows(
        "Fix All locations for row 2", ROWS)] == [2]
    assert saved.requested_rows("Fix All locations for row 9999", ROWS) == []
    assert saved.requested_rows(
        "Fix All locations for an imaginary unrelated course", ROWS) == []


def test_short_retry_keeps_the_actual_users_uninterrupted_location_scope():
    original = "what is this all locations fix this bug"
    messages = [
        {"role": "user", "content": original},
        {"role": "assistant", "content": "Source access failed"},
        {"role": "user", "content": "fix this bug"},
    ]
    assert saved.resolve_request("fix it", messages) == original


FOLLOWUP = "there are other courses with same issue"
HEALTHCARE = "Associate Continuing Healthcare Practitioner Fdsc"
HEALTHCARE_COMPLAINT = f"{HEALTHCARE} still All locations"
STAFF_EDIT = "For row 3: set course location to Luton campus."


def test_named_still_all_locations_complaint_does_not_select_other_rows():
    rows = [ROWS[0], {**ROWS[1], "name": HEALTHCARE}]
    assert [r["id"] for r in saved.requested_rows(HEALTHCARE_COMPLAINT, rows)] == [2]
    assert saved.requested_rows(HEALTHCARE_COMPLAINT, ROWS) == []


@pytest.mark.parametrize("prompt", [
    FOLLOWUP, "Fix the other courses with the same problem",
    "Other pending records have the same bug too.",
])
def test_other_courses_inherits_placeholder_not_staff_value(prompt):
    history = [
        {"role": "user", "content": HEALTHCARE_COMPLAINT},
        {"role": "assistant", "content": "Source access blocked"},
        {"role": "user", "content": STAFF_EDIT},
        {"role": "assistant", "content": "Saved Luton campus"},
    ]
    normalized = saved.resolve_request(prompt, history)
    assert "Luton campus" not in normalized
    assert [r["id"] for r in saved.requested_rows(normalized, ROWS)] == [1, 2]
    assert saved.resolve_request("fix it", history + [
        {"role": "user", "content": prompt},
    ]) == normalized


@pytest.mark.parametrize("history", [
    [{"role": "assistant", "content": "Fix All locations across the review"}],
    [{"role": "user", "content": STAFF_EDIT}],
    [{"role": "user", "content": HEALTHCARE_COMPLAINT},
     {"role": "user", "content": "Fix all fees"}],
    [{"role": "user", "content": "Fix All locations; keep Nursing MSc unchanged"}],
    [{"role": "user", "content": "Read-only: fix All locations"}],
])
def test_other_courses_does_not_inherit_unrelated_or_restricted_history(history):
    assert saved.resolve_request(FOLLOWUP, history) == FOLLOWUP


@pytest.mark.asyncio
@pytest.mark.parametrize("engine,fresh_first", [("legacy", True), ("v2", True), ("v2", False)])
async def test_other_courses_checks_placeholder_cohort_before_either_engine(
    store, monkeypatch, engine, fresh_first,
):
    from app.services import snapshot_store
    from app.services.scrape_agent_v2 import runtime

    async def unexpected(*args, **kwargs):
        raise AssertionError("Location follow-up must not call generic research or retry a blocked page")

    monkeypatch.setattr(service, "inspect_source", unexpected)
    monkeypatch.setattr(service, "_investigate", unexpected)
    monkeypatch.setattr(runtime, "investigate", unexpected)
    download = AsyncMock(return_value=page().encode())
    monkeypatch.setattr(snapshot_store, "download_snapshot", download)
    thread_id, turn_id = await prompt_thread(store, FOLLOWUP)
    async with store() as db:
        uni = await db.get(University, 1)
        uni.name, uni.scrape_url = "University of Bedfordshire", "https://www.beds.ac.uk"
        row = await db.get(ScrapedCourse, 1)
        row.course_name, row.course_website, row.course_location = NAME, URL, "All locations"
        db.add(ScrapeRuntimeJob(runtime_job_id="another-review", university_id=1,
                               job_type="scrape", status="completed"))
        await db.flush()
        db.add_all([
            ScrapedCourse(id=2, university_id=1, scrape_job_id="source", status="pending",
                course_name=ROWS[1]["name"], course_website=ROWS[1]["url"], course_location="All locations"),
            ScrapedCourse(id=3, university_id=1, scrape_job_id="source", status="pending",
                course_name=HEALTHCARE, course_location="Luton campus",
                extraction_method={"course_location": "staff-provided"}),
            ScrapedCourse(id=4, university_id=1, scrape_job_id="another-review", status="pending",
                course_name="Other review", course_location="All locations"),
            ScrapedCourse(id=5, university_id=1, scrape_job_id="source", status="excluded",
                course_name="Excluded course", course_location="All locations"),
            PageSnapshot(**metadata(fetched_at=datetime.now(timezone.utc) -
                                    timedelta(hours=0 if fresh_first else 30))),
            PageSnapshot(**metadata(id=992, course_url=ROWS[1]["url"],
                url_hash=hashlib.sha256(ROWS[1]["url"].encode()).hexdigest()[:16],
                storage_path=build_s3_key(1, "source", ROWS[1]["url"], "html"),
                fetched_at=datetime.now(timezone.utc)-timedelta(hours=30))),
        ])
        thread = await db.get(ScrapeAssistantThread, thread_id)
        thread.messages = [
            {"role": "user", "content": HEALTHCARE_COMPLAINT},
            {"role": "assistant", "content": "Source access blocked"},
            {"role": "user", "content": STAFF_EDIT},
            {"role": "assistant", "content": "Saved Luton campus"},
            {**thread.messages[-1], "_engine":engine},
        ]
        await db.commit()
    await service.investigate(thread_id, turn_id)
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, thread_id)
        reply = thread.messages[-1]
        assert thread.status == "ready"
        assert "Assessed 2 pending location placeholders" in reply["content"]
        assert f"{1 if fresh_first else 2} unverified and unchanged" in reply["content"]
        assert "24-hour automatic-repair limit" in reply["content"]
        if fresh_first:
            action, = reply["actions"]
            assert action["_ids"] == [1]
            assert action["fields"] == ["course_location"]
            assert action["state"] == "proposed" and action["requiresConfirmation"] is True
        else:
            assert not reply["actions"]
        assert [(r.id, r.course_location) for r in (await db.execute(
            select(ScrapedCourse).order_by(ScrapedCourse.id))).scalars()] == [
                (1, "All locations"), (2, "All locations"), (3, "Luton campus"),
                (4, "All locations"), (5, "All locations"),
            ]
    assert download.await_count == int(fresh_first)


@pytest.mark.parametrize("intervening", [
    "Fix all course fees", "Check Nursing MSc",
    "Do not fix All locations", "Read-only comparison of All locations",
])
def test_other_topics_and_readonly_never_revive_old_location_repairs(intervening):
    assert saved.resolve_request("fix it", [
        {"role": "user", "content": "fix All locations"},
        {"role": "user", "content": intervening},
    ]) == "fix it"


@pytest.mark.asyncio
async def test_real_field_router_uses_saved_locations_before_a_live_source_gate(monkeypatch):
    from app.services.assistant_field_edits import handle_field_edit
    prepare = AsyncMock(return_value=True)
    monkeypatch.setattr(saved, "prepare_review", prepare)
    api = SimpleNamespace(inspect_source=AsyncMock(
        side_effect=AssertionError("Must not repeat blocked website checks")))
    ctx = {"samples": ROWS, "name": "University of Bedfordshire"}
    assert await handle_field_edit(
        api, "thread", "turn", "run", ctx, "what is this all locations fix this bug")
    assert [r["id"] for r in prepare.call_args.args[-1]] == [1, 2]
    api.inspect_source.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_clean_review_does_not_expand_back_to_all_valid_locations():
    from app.services.assistant_field_edits import handle_field_edit
    api = SimpleNamespace(now=service.now, save_research_reply=AsyncMock(),
                          inspect_source=AsyncMock(side_effect=AssertionError("No source request needed")))
    assert await handle_field_edit(
        api, "thread", "turn", "run", {"samples": ROWS[2:]},
        "fix All locations in this review")
    reply = api.save_research_reply.call_args.args[3]
    assert "No matching pending location placeholders" in reply["content"]
    assert not reply["actions"]
    api.inspect_source.assert_not_awaited()


@pytest.mark.asyncio
async def test_captured_campus_is_owned_and_not_labelled_as_a_live_check(monkeypatch):
    from app.services import snapshot_store
    download = AsyncMock(return_value=page().encode())
    monkeypatch.setattr(snapshot_store, "download_snapshot", download)
    snapshot = SimpleNamespace(**metadata())
    fact = await saved.captured_location(snapshot, ROWS[0])
    assert fact["value"] == "Luton campus"
    assert fact["quote"] in page()
    assert fact["capturedAt"] == snapshot.fetched_at.isoformat()
    assert fact["sha256"] == hashlib.sha256(page().encode()).hexdigest()
    assert await saved.captured_location(snapshot, {**ROWS[0], "name": "Other course"}) is None


@pytest.mark.asyncio
async def test_supported_subset_has_preview_and_obeys_account_automation(monkeypatch):
    fact = {"value": "Luton campus", "quote": "official admission JSON",
            "url": URL, "capturedAt": datetime.now(timezone.utc).isoformat(), "snapshotId": 991}
    plans = [
        {**ROWS[0], "status": "supported", "_snapshot": fact,
         "changes": [{"field": "course_location", "oldValue": "All locations", "newValue": "Luton campus"}]},
        {**ROWS[1], "status": "unverified", "reason": "Distinct campus options", "changes": []},
    ]
    monkeypatch.setattr(saved, "saved_plans", AsyncMock(return_value=plans))
    api = SimpleNamespace(now=service.now, action_proposal=service.action_proposal,
                          save_research_reply=AsyncMock())
    ctx = {"job": {"id": "source"}, "university_id": 1, "home": "https://www.beds.ac.uk",
           "versions": {"1": "v", "2": "w"}, "config_version": "c"}
    assert await saved.prepare_review(api, "thread", "turn", "run", ctx, ROWS[:2])
    reply = api.save_research_reply.call_args.args[3]
    assert "1 course-specific location corrections" in reply["content"]
    assert "1 unverified" in reply["content"] and "not fresh website checks" in reply["content"]
    action = reply["actions"][0]
    assert action["_ids"] == [1] and action["fields"] == ["course_location"]
    assert action["requiresConfirmation"] and action["repairPreview"][0]["id"] == 1
    from app.services.assistant_pending_automation import prepare
    from app.services.scrape_assistant_autorun import choose_action
    prepare(reply, {"autoRun": True, "content": "fix all locations bug"},
            SimpleNamespace(scrape_assistant_auto_pending_user_ids="1"), 1)
    assert choose_action(reply["actions"]) is action
    assert action["automaticPending"] and not action["requiresConfirmation"]


@pytest.mark.asyncio
async def test_other_university_keeps_its_existing_source_path(monkeypatch):
    plans = AsyncMock()
    monkeypatch.setattr(saved, "saved_plans", plans)
    ctx = {"job": {"id": "source"}, "university_id": 1, "home": "https://other.ac.uk"}
    assert not await saved.prepare_review(None, "", "", "", ctx, ROWS)
    plans.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_copy_reports_its_age_without_reading_or_repeating_live_checks(store, monkeypatch):
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "All locations"
        row.extraction_method = {"course_location": "location.heading"}
        db.add(PageSnapshot(**metadata(
            fetched_at=datetime.now(timezone.utc) - timedelta(hours=28))))
        await db.commit()
    read = AsyncMock(side_effect=AssertionError("Expired bytes cannot authorize a repair"))
    monkeypatch.setattr(saved, "captured_location", read)
    plans = await saved.saved_plans(
        SimpleNamespace(AsyncSessionLocal=store), "source", 1, ROWS[:1])
    assert len(plans) == 1 and plans[0]["status"] == "unverified"
    assert not plans[0]["changes"]
    assert "24-hour automatic-repair limit" in plans[0]["reason"]
    read.assert_not_awaited()
    from app.services.assistant_field_edits import handle_field_edit
    api = SimpleNamespace(AsyncSessionLocal=store, now=service.now,
        save_research_reply=AsyncMock(),
        inspect_source=AsyncMock(side_effect=AssertionError("Do not retry the blocked live gate")))
    ctx = {"job": {"id": "source"}, "university_id": 1,
           "home": "https://www.beds.ac.uk", "samples": ROWS[:1],
           "name": "University of Bedfordshire"}
    assert await handle_field_edit(api, "thread", "turn", "run", ctx,
                                   "Fix All locations in this review")
    reply = api.save_research_reply.call_args.args[3]
    assert "24-hour automatic-repair limit" in reply["content"]
    assert not reply["actions"]
    api.inspect_source.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failed_saved_source_does_not_hide_other_supported_courses(store, monkeypatch):
    other = ROWS[1]["url"]
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "All locations"
        row.extraction_method = {"course_location": "location.heading"}
        db.add(ScrapedCourse(id=2, university_id=1, scrape_job_id="source",
            course_name=ROWS[1]["name"], course_website=other,
            course_location="All locations", status="pending"))
        db.add(PageSnapshot(**metadata()))
        db.add(PageSnapshot(**metadata(
            id=992, course_url=other, url_hash=hashlib.sha256(other.encode()).hexdigest()[:16],
            storage_path=build_s3_key(1, "source", other, "html"))))
        await db.commit()
    async def read(snapshot, row):
        if row["id"] == 2:
            raise RuntimeError("A single object could not be read")
        return {"value": "Luton campus", "quote": "owned campus fact", "url": URL,
                "capturedAt": snapshot.fetched_at.isoformat(), "snapshotId": snapshot.id}
    monkeypatch.setattr(saved, "captured_location", read)
    plans = await saved.saved_plans(SimpleNamespace(AsyncSessionLocal=store), "source", 1, ROWS[:2])
    assert [p["status"] for p in plans] == ["supported", "unverified"]
    assert plans[1]["changes"] == []
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).course_location == "All locations"
        assert (await db.get(ScrapedCourse, 2)).course_location == "All locations"


@pytest.mark.asyncio
@pytest.mark.parametrize("source_status", [403, 200])
async def test_unreadable_sources_and_staff_edits_are_not_location_authority(store, monkeypatch, source_status):
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "All locations"
        row.extraction_method = {"course_location": "staff"}
        db.add(PageSnapshot(**metadata(status_code=source_status)))
        await db.commit()
    read = AsyncMock(side_effect=AssertionError("A forbidden source must not be read"))
    monkeypatch.setattr(saved, "captured_location", read)
    plans = await saved.saved_plans(SimpleNamespace(AsyncSessionLocal=store), "source", 1, ROWS[:1])
    if source_status == 403:
        assert plans is None
    else:
        assert plans[0]["status"] == "unverified" and plans[0]["changes"] == []
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", [None, "body", "version", "expired", "staff"])
async def test_actual_approval_is_fenced_and_only_updates_pending_location(store, monkeypatch, tamper):
    from app.services import snapshot_store
    from app.routers.scrape_assistant import confirm_action, ConfirmBody
    from app.routers import scrape
    inspect = AsyncMock(side_effect=AssertionError("No live website request allowed"))
    queue = AsyncMock(side_effect=AssertionError("No discovery or re-extraction allowed"))
    monkeypatch.setattr(service, "inspect_source", inspect)
    monkeypatch.setattr(scrape, "start_bulk_fix_job", queue)
    download = AsyncMock(return_value=page().encode())
    monkeypatch.setattr(snapshot_store, "download_snapshot", download)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_name, row.course_website = NAME, URL
        row.course_location, row.study_mode = "All locations", "On Campus"
        row.international_fee, row.intake_months = 12345, ["January"]
        row.extraction_method = {"course_location": "location.heading", "intake_months": "staff"}
        if tamper == "staff":
            row.extraction_method = {**row.extraction_method, "course_location": "staff"}
        snapshot = PageSnapshot(**metadata())
        db.add(snapshot)
        await db.flush()
        await db.refresh(row)
        fact = await saved.captured_location(snapshot, ROWS[0])
        target = {
            "id": 1, "name": NAME, "url": URL, "status": "supported",
            "changes": [{"field": "course_location", "oldValue": "All locations",
                         "newValue": fact["value"]}],
            "source": {"url": URL, "quote": fact["quote"], "capturedAt": fact["capturedAt"],
                       "origin": "saved_official_html"}, "_snapshot": fact,
        }
        action = service.action_proposal({"kind": "fix_fields", "fields": ["course_location"]}, [1])
        action.update(_versions={"1": service.row_version(row)},
                      _configVersion=service.fingerprint({}),
                      _savedLocationTargets=[target], _savedLocationJobId="source",
                      repairPreview=[target])
        thread = ScrapeAssistantThread(
            id="saved-location", actor_id=7, job_id="source", turn_id="turn", status="ready",
            messages=[{"role": "assistant", "content": "Compare", "actions": [deepcopy(action)]}])
        db.add(thread)
        await db.commit()
        if tamper == "body":
            download.return_value = page().replace("Luton", "Bedford").encode()
        elif tamper == "version":
            row.course_location = "Staff campus"
            await db.commit()
        elif tamper == "expired":
            snapshot.fetched_at = datetime.now(timezone.utc) - timedelta(days=2)
            await db.commit()
        if tamper == "version":
            with pytest.raises(HTTPException):
                await confirm_action("source", action["id"], ConfirmBody(confirm=True), db, {"id": 7})
        else:
            result = await confirm_action("source", action["id"], ConfirmBody(confirm=True), db, {"id": 7})
            assert result["messages"][-1]["actions"][0]["state"] == ("completed" if tamper is None else "error")
        await db.refresh(row)
        assert row.course_location == ("Luton campus" if tamper is None
                                       else "Staff campus" if tamper == "version" else "All locations")
        assert row.international_fee == 12345 and row.intake_months == ["January"]
        assert row.study_mode == "On Campus" and row.status == "pending"
        assert row.extraction_method["intake_months"] == "staff"
        logs = (await db.execute(select(CourseAuditLog).where(
            CourseAuditLog.field_key == "course_location"))).scalars().all()
        assert len(logs) == (1 if tamper is None else 0)
        evidence = (await db.execute(select(ScrapedFieldEvidence).where(
            ScrapedFieldEvidence.field_key == "course_location"))).scalars().all()
        assert len(evidence) == (1 if tamper is None else 0)
    inspect.assert_not_awaited()
    queue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("protection", [
    "leave row 2 unchanged",
    "keep Nursing MSc untouched",
    f"preserve {ROWS[1]['url']}#fees as is",
])
async def test_automatic_saved_location_repair_keeps_protected_rows_unchanged(
        store, monkeypatch, protection):
    from app.config import settings
    from app.models import University, Course, ScrapeRuntimeJob
    from app.models.user import User
    from app.services import snapshot_store
    from app.services.scrape_assistant_autorun import autorun
    from tests.test_scrape_prompt_assistant import prompt_thread

    monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", "1")
    monkeypatch.setattr(service, "run_automatic_action", autorun)
    inspect = AsyncMock(side_effect=AssertionError("No live source read permitted"))
    monkeypatch.setattr(service, "inspect_source", inspect)
    bodies = {}
    async with store() as db:
        university = await db.get(University, 1)
        university.scrape_url = "https://www.beds.ac.uk"
        db.add(User(id=1, email="fixture@example.test", password_hash="fixture-only",
                    is_super_admin=True))
        first = await db.get(ScrapedCourse, 1)
        first.course_name, first.course_website = NAME, URL
        first.course_location = "All locations"
        first.extraction_method = {"course_location": "location.heading"}
        second = ScrapedCourse(
            id=2, university_id=1, scrape_job_id="source",
            course_name=ROWS[1]["name"], course_website=ROWS[1]["url"],
            course_location="All locations", status="pending",
            extraction_method={"course_location": "location.heading"})
        db.add(second)
        for index, row in enumerate(ROWS[:2]):
            body = page().replace(NAME, row["name"]).encode()
            key = build_s3_key(1, "source", row["url"], "html")
            bodies[key] = body
            db.add(PageSnapshot(**metadata(
                id=991 + index, course_url=row["url"], storage_path=key,
                content_length=len(body),
                url_hash=hashlib.sha256(row["url"].encode()).hexdigest()[:16])))
        await db.commit()
        protected_version = service.row_version(second)
    monkeypatch.setattr(snapshot_store, "download_snapshot",
                        AsyncMock(side_effect=lambda key: bodies[key]))
    # Both rows have valid campus evidence: preservation, not a failed source,
    # must prevent the second row from being selected and changed.
    plans = await saved.saved_plans(service, "source", 1, ROWS[:2])
    assert [plan["status"] for plan in plans] == ["supported", "supported"]
    thread_id, turn = await prompt_thread(
        store, f"Fix All locations for all courses; {protection}")
    await service.investigate(thread_id, turn)
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, thread_id)
        action = thread.messages[-1]["actions"][0]
        assert action["state"] == "completed", action
        assert action["_ids"] == [1] and action["automaticPending"]
        first, second = await db.get(ScrapedCourse, 1), await db.get(ScrapedCourse, 2)
        assert first.course_location == "Luton campus"
        assert second.course_location == "All locations"
        assert service.row_version(second) == protected_version
        assert first.status == second.status == "pending"
        assert first.course_id is None and second.course_id is None
        assert (await db.execute(select(Course.id))).scalars().all() == []
        assert (await db.execute(select(ScrapeRuntimeJob.runtime_job_id))).scalars().all() == ["source"]
        logs = (await db.execute(select(CourseAuditLog).where(
            CourseAuditLog.field_key == "course_location"))).scalars().all()
        assert len(logs) == 1
    inspect.assert_not_awaited()
