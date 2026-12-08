import pytest
from sqlalchemy import select

from app.models import ScrapedCourse
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.audit import CourseAuditLog
from app.models import ScrapeFeedback
from app.services import assistant_stored_category as category
from app.services import scrape_assistant as service
from app.services.assistant_pending_removal import requested as pending_removal_requested
from tests.test_assistant_eligibility import seed_thread, store, assistant_postgres  # noqa: F401


@pytest.mark.parametrize("prompt", [
    "remove Part time only courses from pending courses list",
    "Remove part-time only courses",
    "exclude part time only courses from the pending list",
])
def test_part_time_category_is_not_a_named_entry_removal(prompt):
    assert category.category(prompt) == "part_time"
    assert not pending_removal_requested(prompt)


@pytest.mark.parametrize("prompt", [
    "check pages and remove part time only courses",
    "remove part time only course https://example.edu/a",
    "why are part time only courses still pending",
    "remove Building Surveying from pending list",
    "remove part time only courses from pending courses list, read-only",
    "remove part time only courses in Nursing",
    "remove part time only courses from pending courses list, only Nursing",
    "remove part time only courses; preview only",
    "remove part time only courses except Nursing",
    "remove part time only courses from pending courses list?",
    "remove part time only courses; publish the rest",
])
def test_specific_or_check_requests_keep_other_routes(prompt):
    assert category.category(prompt) is None


@pytest.mark.asyncio
async def test_removes_only_stored_part_time_rows_with_undo(store):
    await seed_thread(store)
    async with store() as db:
        first = await db.get(ScrapedCourse, 1)
        first.study_mode, first.study_load = "On Campus", "Part Time"
        db.add(ScrapedCourse(id=2, university_id=1, scrape_job_id="older", course_name="Full",
                             status="pending", study_mode="On Campus", study_load="Full Time",
                             course_website="https://www.example.edu/full"))
        db.add(ScrapedCourse(id=3, university_id=1, scrape_job_id="older", course_name="Mixed",
                             status="pending", study_mode="Full-time, Part-time",
                             course_website="https://www.example.edu/mixed"))
        db.add(ScrapedCourse(id=4, university_id=1, scrape_job_id="older", course_name="PT older job",
                             status="pending", study_mode="Part-time",
                             course_website="https://www.example.edu/pt"))
        db.add(ScrapedCourse(id=5, university_id=1, scrape_job_id="older", course_name="Approved PT",
                             status="approved", study_mode="Part-time",
                             course_website="https://www.example.edu/approved"))
        await db.commit()
    prompt = "remove Part time only courses from pending courses list"
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[-1], "content": prompt}]
        await db.commit()
    assert await category.handle(service, "eligibility", "turn", "owner", {"university_id": 1}, prompt)
    async with store() as db:
        rows = {r.id: r for r in (await db.execute(select(ScrapedCourse))).scalars()}
        assert rows[1].status == "rejected" and rows[4].status == "rejected"
        assert rows[2].status == "pending" and rows[3].status == "pending"
        assert rows[5].status == "approved"
        assert rows[1].international_fee == 9790
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        reply = thread.messages[-1]
        assert reply["content"] == "Removed 2 part-time only courses from the pending list. Undo is available."
        assert reply["actions"][0]["kind"] == "undo_exclusion"
        assert {u["id"] for u in reply["actions"][0]["_undo"]} == {1, 4}
        assert thread.status == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,stored_prompt,auto_run", [
    ("remove part time only courses from pending courses list, read-only", None, True),
    ("remove part time only courses; preview only", None, True),
    ("remove part time only courses in Nursing", None, True),
    ("remove part time only courses from pending courses list, only Nursing", None, True),
    ("remove part time only courses except Nursing", None, True),
    ("remove part time only courses", None, False),
    ("remove part time only courses", "remove part time only courses, read-only", True),
    ("remove part time only courses", "remove part time only courses in Nursing", True),
])
async def test_unsupported_or_unauthorized_requests_preserve_all_records(
    store, prompt, stored_prompt, auto_run,
):
    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.study_mode, row.study_load = "On Campus", "Part Time"
        row.course_name = "Nursing MSc"
        db.add(ScrapedCourse(
            id=2, university_id=1, scrape_job_id="older", course_name="Engineering MSc",
            status="pending", study_mode="Part-time", course_website="https://www.example.edu/engineering",
        ))
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[-1], "content": stored_prompt or prompt, "autoRun": auto_run}]
        await db.commit()
        before = {r.id: service.row_version(r)
                  for r in (await db.execute(select(ScrapedCourse))).scalars()}
        messages_before = thread.messages
    assert not await category.handle(
        service, "eligibility", "turn", "owner", {"university_id": 1}, prompt,
    )
    async with store() as db:
        after = {r.id: service.row_version(r)
                 for r in (await db.execute(select(ScrapedCourse))).scalars()}
        assert after == before
        assert (await db.execute(select(CourseAuditLog))).scalars().all() == []
        assert (await db.execute(select(ScrapeFeedback))).scalars().all() == []
        assert (await db.get(ScrapeAssistantThread, "eligibility")).messages == messages_before
