"""Real isolated PostgreSQL checks; no production data or source requests."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update, text

from app.models import Course, ScrapedCourse, University
from app.services.scraper.application_policy import assess
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: F401
from tests.test_application_eligibility_policy import URL, HOME, VALUES, page


async def provider(factory):
    async with factory() as db:
        db.add(University(id=113, name="Application Policy Test", city="Test",
                          country="United Kingdom", scrape_url=HOME, scrape_config={}))
        # The shared fixture seeds id=1 explicitly; advance only this private
        # schema's sequence before exercising real auto-generated identities.
        await db.execute(text("SELECT setval(pg_get_serial_sequence('scraped_courses','id'), "
                              "(SELECT COALESCE(MAX(id),1) FROM scraped_courses))"))
        await db.commit()


def record(url=URL, html=None):
    from app.services.scraper.application_source import verify_html
    proof = verify_html(html or page(), url, HOME, VALUES, university_id=113)
    return ScrapedCourse(**VALUES, university_id=113, scrape_job_id="application-test",
        course_website=url, status="pending", extraction_method={"application_verification": proof})


@pytest.mark.asyncio
async def test_real_orm_updates_cannot_reopen_a_hold_or_change_verified_option(store):
    await provider(store)
    async with store() as db:
        row = record()
        db.add(row)
        await db.commit()
        assert row.status == "pending"
        row.international_fee = 1575
        await db.commit()
        assert row.status == "needs_confirmation"
        assert "offering_changed_since_verification" in row.eligibility_reason
        row.status, row.auto_publish_status = "pending", "ready"
        await db.commit()
        assert row.status == "needs_confirmation" and row.auto_publish_status == "hold"
        row.international_fee = 18000
        await db.commit()
        assert row.status == "needs_confirmation"
        assert row.eligibility_reason == "staff_confirmation_required"


@pytest.mark.asyncio
async def test_raw_sql_repair_is_fenced_and_preserves_published_data(store):
    from app.services.scraper.approval_guidance import synchronize_updated_guidance
    from app.services.scraper.approve_course import approve_scraped_course, ApprovalValidationError
    await provider(store)
    async with store() as db:
        live = Course(university_id=113, name="Already published", status="active")
        row = record()
        db.add_all([live, row])
        await db.commit()
        changed = await db.execute(update(ScrapedCourse).where(
            ScrapedCourse.id == row.id).values(international_fee=1575).returning(ScrapedCourse.id))
        await synchronize_updated_guidance(db, changed)
        await db.commit()
        await db.refresh(row)
        assert row.status == "needs_confirmation"
        assert live.status == "active"
        with pytest.raises(ApprovalValidationError, match="Publication blocked"):
            await approve_scraped_course(db, row, actor="owner")


@pytest.mark.asyncio
async def test_all_234_urls_and_182_legacy_reviews_are_preserved_and_accounted(store):
    from app.services.scraper.application_inventory import finalize_inventory
    from app.services.application_review import list_review
    await provider(store)
    urls = [f"https://www.example.ac.uk/courses/award-{n}" for n in range(234)]
    async with store() as db:
        # Simulate pre-policy legacy records, not writes through the new policy.
        await db.execute(ScrapedCourse.__table__.insert(), [{
            "university_id": 113, "scrape_job_id": "old-review", "course_name": f"Stored award {n}",
            "course_website": url, "canonical_course_url": url, "status": "pending",
            "course_location": "Original staff location", "international_fee": 1575,
        } for n, url in enumerate(urls[:182])])
        await db.commit()
        before = (await db.execute(select(ScrapedCourse.id, ScrapedCourse.course_name,
            ScrapedCourse.course_location, ScrapedCourse.international_fee).where(
                ScrapedCourse.university_id == 113).order_by(ScrapedCourse.id))).all()
        inventory = [{"url": url, "name": f"Catalogue award {n}", "outcome": "selected"}
                     for n, url in enumerate(urls)]
        coverage = await finalize_inventory(db, 113, "full-review", inventory, {})
        await db.commit()
        assert coverage["buckets"] == {"staged": 0, "held": 234, "excluded": 0}
        assert coverage["unaccounted"] == 0 and coverage["complete"]
        assert not coverage["verification_complete"]
        after = (await db.execute(select(ScrapedCourse.id, ScrapedCourse.course_name,
            ScrapedCourse.course_location, ScrapedCourse.international_fee).where(
                ScrapedCourse.id.in_([r.id for r in before])).order_by(ScrapedCourse.id))).all()
        assert before == after
        assert (await db.scalar(select(func.count()).select_from(ScrapedCourse).where(
            ScrapedCourse.university_id == 113, ScrapedCourse.status == "needs_confirmation"))) == 234
        review = await list_review(db, 113, limit=200)
        assert review["held"] == 234 and review["excluded"] == 0
        assert review["reasonCounts"]["campus_unconfirmed"] == 234


@pytest.mark.asyncio
async def test_confirmed_ineligible_course_is_excluded_and_every_actor_is_blocked(store):
    from app.services.scraper.approve_course import approve_scraped_course, ApprovalValidationError
    await provider(store)
    async with store() as db:
        row = record(html=page(**{"Delivery": "Online only"}))
        db.add(row)
        await db.commit()
        assert row.status == "excluded"
        assert assess(row)["reason_codes"] == ["online_only"]
        for actor in ("system", "owner", "admin"):
            with pytest.raises(ApprovalValidationError):
                await approve_scraped_course(db, row, actor=actor)


@pytest.mark.asyncio
async def test_staff_confirmation_rechecks_source_then_only_releases_into_review(store, monkeypatch):
    from app.routers.application_review import _recheck
    from app.services.scraper import application_source
    await provider(store)
    async with store() as db:
        row = record()
        row.extraction_method = {}
        db.add(row)
        await db.commit()
        assert row.status == "needs_confirmation"
        from app.services.scraper.application_source import verify_html
        current = verify_html(page(), URL, HOME, VALUES, university_id=113)
        reader = AsyncMock(return_value=current)
        monkeypatch.setattr(application_source, "verify_current_source", reader)
        result = await _recheck(row.id, 113, db, {"id": 1}, confirm=True)
        assert result["published"] is False
        assert result["status"] == "pending" and result["bucket"] == "staged"
        assert row.auto_publish_status == "review" and row.pub_decision == "needs_review"
        assert await db.scalar(select(func.count()).select_from(Course).where(Course.university_id == 113)) == 0
        reader.assert_awaited_once()


@pytest.mark.asyncio
async def test_assistant_explains_actual_exclusions_and_holds_without_research(store):
    from app.services.assistant_application_review import handle
    await provider(store)
    async with store() as db:
        a = record()
        a.extraction_method = {}
        b = record(url=URL + "-online", html=page(**{"Delivery": "Online only"}))
        db.add_all([a, b])
        await db.commit()
    saved = AsyncMock()
    service = SimpleNamespace(AsyncSessionLocal=store, now=lambda: datetime.now(timezone.utc),
                              save_research_reply=saved)
    assert await handle(service, "thread", "turn", "run", {"university_id": 113},
                        "show courses on hold and why")
    reply = saved.call_args.args[3]
    assert reply["matchedCount"] == 1
    assert "campus_unconfirmed" in reply["content"]
    assert reply["actions"] == []
    assert await handle(service, "thread", "turn", "run", {"university_id": 113},
                        "why was Computing MSc excluded?")
    assert "online_only" in saved.call_args.args[3]["content"]
