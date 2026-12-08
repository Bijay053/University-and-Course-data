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
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[-1], "content": PROMPT, "autoRun": True}]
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
        assert (await db.get(ScrapedCourse, 1)).course_location == "Blended learning, Cambridge, Chelmsford"
        assert (await db.get(ScrapedCourse, 3)).course_location == "Blended learning"
        proof = (await db.execute(select(ScrapedFieldEvidence))).scalars().one()
        assert proof.selected and proof.validation_status == "verified"
        assert (await db.execute(select(CourseAuditLog))).scalars().all() == []
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        plan, = thread.messages[-1]["actions"]
        assert plan["state"] == "proposed" and plan["requiresConfirmation"]
        await confirm_action("source", plan["id"], ConfirmBody(confirm=True), db, {"id": 77})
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
            "Prepared removal of Distance learning, Blended learning from Course Location in 14 courses. "
            "Review and confirm the proposed changes. Nothing changed.")
        audits = (await db.execute(select(CourseAuditLog))).scalars().all()
        assert len(audits) == 14 and all(a.field_key == "course_location" for a in audits)
        await confirm_action("source", undo["id"], ConfirmBody(confirm=True), db, {"id": 77})
        row = await db.get(ScrapedCourse, 1)
        assert row.course_location == "Blended learning, Cambridge, Chelmsford"
        assert row.extraction_method["course_location"] == "original-source"
        assert (await db.get(ScrapedCourse, 3)).course_location == "Blended learning"


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,stored_prompt,auto_run", [
    (PROMPT, PROMPT, False),
    (PROMPT + "; read-only", PROMPT + "; read-only", True),
    (PROMPT + "; preview only", PROMPT + "; preview only", True),
    (PROMPT, PROMPT + "; read-only", True),
])
async def test_no_location_or_evidence_mutation_without_saved_execution_authority(
    store, prompt, stored_prompt, auto_run,
):
    from app.services.assistant_staff_locations import _handle_removal
    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "Blended learning, Cambridge"
        row.extraction_method = {"course_location": "original-source"}
        db.add(ScrapedFieldEvidence(
            scraped_course_id=1, field_key="course_location", selected=True,
            validation_status="verified", source_url="https://example.edu/course",
            normalized_value=row.course_location, snippet="Location: Blended learning, Cambridge",
        ))
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[-1], "content": stored_prompt, "autoRun": auto_run}]
        await db.commit()
        before = {c.key: getattr(row, c.key) for c in ScrapedCourse.__table__.columns}
        proof = (await db.execute(select(ScrapedFieldEvidence))).scalars().one()
        proof_before = {c.key: getattr(proof, c.key) for c in ScrapedFieldEvidence.__table__.columns}
    if auto_run:
        assert not await _handle_removal(
            service, "eligibility", "turn", "owner", await snapshot(store), prompt,
            ("Distance learning", "Blended learning"),
        )
    else:
        assert await handle(service, "eligibility", "turn", "owner", await snapshot(store), prompt, [])
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        assert {c.key: getattr(row, c.key) for c in ScrapedCourse.__table__.columns} == before
        proof = (await db.execute(select(ScrapedFieldEvidence))).scalars().one()
        assert {c.key: getattr(proof, c.key) for c in ScrapedFieldEvidence.__table__.columns} == proof_before
        assert (await db.execute(select(CourseAuditLog))).scalars().all() == []
        if not auto_run:
            plan, = (await db.get(ScrapeAssistantThread, "eligibility")).messages[-1]["actions"]
            assert plan["requiresConfirmation"] and plan["state"] == "proposed"


@pytest.mark.asyncio
async def test_small_explicit_automatic_removal_still_applies_without_research(store):
    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_location = "Blended learning, Cambridge"
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[-1], "content": PROMPT, "autoRun": True}]
        await db.commit()
    assert await handle(service, "eligibility", "turn", "owner", await snapshot(store), PROMPT, [])
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).course_location == "Cambridge"
        action, undo = (await db.get(ScrapeAssistantThread, "eligibility")).messages[-1]["actions"]
        assert action["state"] == "completed" and not action["requiresConfirmation"]
        assert undo["kind"] == "undo_staff_location"
        assert len((await db.execute(select(CourseAuditLog))).scalars().all()) == 1
