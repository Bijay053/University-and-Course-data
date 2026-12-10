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
    from app.models.academic_level_option import AcademicLevelOption
    async with factory() as db:
        db.add(University(id=113, name="Application Policy Test", city="Test",
                          country="United Kingdom", scrape_url=HOME, scrape_config={}))
        for key, name in (
            ("bachelors_equivalent", "Bachelor's Degree"),
            ("high_school_equivalent", "High School / Year 12"),
            ("masters_equivalent", "Master's Degree"),
        ):
            existing = (await db.execute(
                select(AcademicLevelOption).where(AcademicLevelOption.mapping_key == key)
            )).scalar_one_or_none()
            if existing is None:
                db.add(AcademicLevelOption(name=name, mapping_key=key))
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
async def test_recheck_confirm_approve_publishes_across_db_reloads_with_declarative_rules(store, monkeypatch):
    """Recheck -> confirm -> approve must publish cleanly across real DB reloads
    even when declarative YAML populates duration as a string ('3') and term rules
    bind fee_year=2027, while a real value change still blocks publication."""
    from datetime import date
    from app.routers.application_review import _recheck
    from app.services import official_source_redirects
    from app.services.scraper import application_persistence, application_terms as terms
    from app.services.scraper.approve_course import ApprovalValidationError, approve_scraped_course
    from app.services.scraper.config.schema import DeclarativeFieldRule

    await provider(store)
    orig_next = terms.next_intake
    monkeypatch.setattr(terms, "next_intake", lambda v, e=(), **kw: orig_next(v, e, today=date(2026, 12, 10)))

    def _term_html(term, starts, fee):
        radios = "".join(
            f'<input name="year-of-entry" type="radio" value="{URL}?term={t}"'
            f'{" checked" if t == term else ""}><label>{t}</label>'
            for t in ("2026-27", "2027-28")
        )
        return (
            page(**{"Intakes": starts, "International tuition fee": "", "Duration": ""})
            + radios
            + '<div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>'
            + f"<table><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr>"
              f"<tr><td>International</td><td>£{fee} per year</td><td>Not available</td></tr></table>"
        )

    reader = AsyncMock(side_effect=lambda url, *_: (
        (_term_html("2027-28", "September 2027 November 2027 January 2028", "18,045")
         if "2027-28" in url else _term_html("2026-27", "January 2027 March 2027", "17,600")).encode(),
        url,
        "text/html",
    ))
    monkeypatch.setattr(official_source_redirects, "read_official_source", reader)
    rules = SimpleNamespace(extraction=SimpleNamespace(declarative_rules=[
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time", override=True),
        DeclarativeFieldRule(field="duration", type="heading_sibling",
                             label_regex="^duration\\b", value_regex="\\b\\d+\\s*years?\\b",
                             prefer_span="\\b\\d+\\s*years?\\s*full[- ]?time\\b", override=True),
    ]))
    monkeypatch.setattr(application_persistence, "_load_live_uni_config", lambda *a, **kw: rules)

    async with store() as db:
        row = ScrapedCourse(
            **{**VALUES, "intake_months": ["September", "November", "January"],
               "international_fee": None, "fee_year": None, "duration": None, "duration_term": None},
            university_id=113, scrape_job_id="application-test",
            course_website=URL, status="needs_confirmation",
            extraction_method={"application_candidate_evidence": [{
                "field_key": "intake_months", "source_url": URL,
                "snippet": "September 2027 November 2027 January 2028",
                "selected": True, "method": "regex",
            }]},
        )
        db.add(row)
        await db.commit()
        row_id = row.id

    # 1. Recheck (persists fee=18045, fee_year=2027, duration=3)
    async with store() as db:
        r1 = await _recheck(row_id, 113, db, {"id": 1}, confirm=False)
        assert r1["status"] == "needs_confirmation"
        assert r1["reasonCodes"] == ["staff_confirmation_required"]

    # 2. Confirm in a fresh DB session (row.duration reloaded from Postgres as float 3.0)
    async with store() as db:
        r2 = await _recheck(row_id, 113, db, {"id": 1}, confirm=True)
        assert r2["status"] == "pending" and r2["bucket"] == "staged"

    # 3. Approve in a fresh DB session -> publishes cleanly
    async with store() as db:
        row = await db.get(ScrapedCourse, row_id)
        assert row.duration == 3.0 and row.international_fee == 18045.0 and row.fee_year == 2027
        assert assess(row)["bucket"] == "staged"
        published = await approve_scraped_course(db, row, actor="owner")
        await db.commit()
        assert published is not None
        assert await db.scalar(select(func.count()).select_from(Course).where(Course.university_id == 113)) == 1

    # 4. Real change after verification still blocks strictly
    async with store() as db:
        row2 = await db.get(ScrapedCourse, row_id)
        row2.status = "pending"
        row2.duration = 4.0
        with pytest.raises(ApprovalValidationError, match="offering_changed_since_verification"):
            await approve_scraped_course(db, row2, actor="owner")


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
