"""Short staff prompts can strip named labels from pending course locations without re-scraping."""
import pytest
from sqlalchemy import select

from app.models import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.models.course import Course
from app.models.evidence import ScrapedFieldEvidence
from app.models.scrape_assistant import ScrapeAssistantThread
from app.services import scrape_assistant as service
from app.services.assistant_staff_locations import handle
from app.services.assistant_staff_values import location_removal, location_without, parse
from tests.test_assistant_eligibility import seed_thread, snapshot
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: F401

PROMPT = "remove Distance learning, Blended learning from Course Location"


@pytest.mark.parametrize("prompt,parts", [
    (PROMPT, ("Distance learning", "Blended learning")),
    ("Remove Blended learning and Distance learning from course locations.", ("Blended learning", "Distance learning")),
    ("please delete Online from location in all courses", ("Online",)),
])
def test_short_removal_prompts_parse_to_literal_labels(prompt, parts):
    assert location_removal(prompt) == parts
    request = parse(prompt)
    assert request and request.remove_parts == parts and not request.error


@pytest.mark.parametrize("prompt", [
    "remove these courses from the review",
    "remove https://example.edu/x from location",
    "remove Online courses",
    "set location Sydney on all courses",
])
def test_other_prompts_are_not_location_removals(prompt):
    assert location_removal(prompt) is None


def test_only_whole_labels_are_removed():
    parts = ("Distance learning", "Blended learning")
    assert location_without("Blended learning, Cambridge, Chelmsford", parts) == "Cambridge, Chelmsford"
    assert location_without("Cambridge Theological Federation, Distance learning", parts) == "Cambridge Theological Federation"
    assert location_without("Blended learning", parts) is None
    assert location_without("Distance learning Centre, Cambridge", parts) == "Distance learning Centre, Cambridge"


@pytest.mark.asyncio
async def test_removal_applies_to_pending_rows_only_with_audit_and_undo(store):
    from app.routers.scrape_assistant import confirm_action, ConfirmBody
    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "Blended learning, Cambridge, Chelmsford"
        row.extraction_method = {"course_location": "original-source"}
        db.add(ScrapedFieldEvidence(scraped_course_id=1, field_key="course_location", selected=True,
                                    validation_status="verified", source_url="https://example.edu/course",
                                    normalized_value="Blended learning, Cambridge, Chelmsford",
                                    snippet="Location: Blended learning, Cambridge, Chelmsford"))
        for i, location in ((2, "Cambridge"), (3, "Blended learning"), (4, None)):
            db.add(ScrapedCourse(id=i, university_id=1, scrape_job_id="source",
                                 course_name=f"Master Example {i}", status="pending", course_location=location))
        for i in range(5, 17):
            db.add(ScrapedCourse(id=i, university_id=1, scrape_job_id="source", course_name=f"Master Bulk {i}",
                                 status="pending", course_location="Distance learning, Chelmsford"))
        db.add(Course(id=991, university_id=1, name="Master Published", status="active",
                      course_location="Blended learning, Cambridge"))
        await db.commit()
    assert await handle(service, "eligibility", "turn", "owner", await snapshot(store), PROMPT, [])
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).course_location == "Cambridge, Chelmsford"
        assert (await db.get(ScrapedCourse, 2)).course_location == "Cambridge"
        assert (await db.get(ScrapedCourse, 3)).course_location is None
        assert (await db.get(ScrapedCourse, 4)).course_location is None
        for i in range(5, 17):
            assert (await db.get(ScrapedCourse, i)).course_location == "Chelmsford"
        assert (await db.get(Course, 991)).course_location == "Blended learning, Cambridge"
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        action, undo = thread.messages[-1]["actions"]
        assert action["state"] == "completed" and action["courseCount"] == 14
        assert thread.messages[-1]["content"] == (
            "Removed Distance learning, Blended learning from Course Location in 14 courses. 1 course now has no location.")
        audits = (await db.execute(select(CourseAuditLog))).scalars().all()
        assert len(audits) == 14 and all(a.field_key == "course_location" for a in audits)
        await confirm_action("source", undo["id"], ConfirmBody(confirm=True), db, {"id": 77})
        row = await db.get(ScrapedCourse, 1)
        assert row.course_location == "Blended learning, Cambridge, Chelmsford"
        assert row.extraction_method["course_location"] == "original-source"
        assert (await db.get(ScrapedCourse, 3)).course_location == "Blended learning"
