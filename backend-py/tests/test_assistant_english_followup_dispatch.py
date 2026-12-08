"""The misspelled English-score repair and its "all courses" answer, end to end.

Drives the real ``investigate`` dispatch, the real automatic dispatcher and the
real confirmation route against a disposable PostgreSQL schema. Only external
transport (official-source probes) and the durable bulk-fix queue boundary are
replaced, so no production database, network or worker is touched.
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models import Course, ScrapedCourse, ScrapeRuntimeJob, University
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.user import User
from app.services import scrape_assistant as service
from app.services.assistant_short_requests import ALTERNATIVE_ENGLISH_FIELDS

PROMPT = "there is error english requirment score review all and fix it"
PTE_FIELDS = sorted(f for f in ALTERNATIVE_ENGLISH_FIELDS if f.startswith("pte_"))
TOEFL_FIELDS = sorted(f for f in ALTERNATIVE_ENGLISH_FIELDS if f.startswith("toefl_"))
COMBINED_ALT_FIELDS = sorted(ALTERNATIVE_ENGLISH_FIELDS)
AWARD_CHOICE = {"title": "English degree course - BA (Hons)",
                "url": "https://www.example.edu/courses/english-ba"}
ACTOR = 1
CATALOGUE_KINDS = {"scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue"}


async def seed(store):
    """Pending cohort for job ``source`` plus rows that must never be selected."""
    async with store() as db:
        db.add(User(id=ACTOR, email="english@example.test", password_hash="fixture-only",
                    is_active=True, is_super_admin=True))
        db.add(ScrapeRuntimeJob(runtime_job_id="other", university_id=1, job_type="scrape",
                                status="completed", total_found=1, imported=1))
        row = await db.get(ScrapedCourse, 1)
        row.ielts_overall, row.ielts_writing = 6.0, 5.5
        row.course_location = "Cambridge"
        extra = [
            (2, "source", "Nursing (Adult) BSc (Hons)", "pending", 6.5),
            (3, "source", "Law LLB (Hons)", "pending", None),
            (4, "source", "Approved Business BA", "approved", 6.0),
            (5, "source", "Rejected Online MBA", "rejected", 6.5),
            (6, "other", "Other review course", "pending", 6.0),
        ]
        for id_, job, name, status, ielts in extra:
            db.add(ScrapedCourse(id=id_, university_id=1, scrape_job_id=job, course_name=name,
                                 status=status, ielts_overall=ielts, international_fee=15000,
                                 course_location="Chelmsford",
                                 course_website=f"https://www.example.edu/courses/{id_}"))
        db.add(Course(university_id=1, name="Published Psychology BSc", status="active",
                      course_website="https://www.example.edu/courses/psychology"))
        await db.commit()


async def snapshot(store):
    async with store() as db:
        rows = (await db.execute(select(ScrapedCourse).order_by(ScrapedCourse.id))).scalars().all()
        courses = (await db.execute(select(Course).order_by(Course.id))).scalars().all()
        uni = await db.get(University, 1)
        return ({r.id: (r.status, service.row_version(r)) for r in rows},
                [(c.id, c.name, c.status, c.course_website) for c in courses],
                service.fingerprint(uni.scrape_config or {}))


async def queue_thread(store, history, engine, *, auto=True):
    async with store() as db:
        messages = [dict(m) for m in history]
        last = messages[-1]
        last.update({"turnId": "turn", "autoRun": auto, "_engine": engine,
                     "createdAt": service.now().isoformat()})
        db.add(ScrapeAssistantThread(id="english", job_id="source", actor_id=ACTOR,
                                     turn_id="turn", status="queued", phase="",
                                     activity=[], messages=messages))
        await db.commit()


def history(first=PROMPT, reply="all courses"):
    return [
        {"role": "user", "content": first},
        {"role": "assistant", "content": "Which English course do you mean?",
         "courseChoices": [AWARD_CHOICE], "courseRequest": first},
        {"role": "user", "content": reply},
    ]


@pytest.fixture
def harness(store, monkeypatch):
    """Real dispatch with external transport and queue boundaries recorded."""
    from app.config import settings
    from app.routers import scrape
    from app.services import assistant_source_cache, assistant_provider_repair, live_scrape_diagnostics
    from app.services.scrape_assistant_autorun import autorun
    from app.services.scrape_agent_v2 import access, runtime

    calls = SimpleNamespace(bulk=[], scrape=[], probes=[], fallback=[], verified=True)
    monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", str(ACTOR))
    monkeypatch.setattr(access, "enabled_for", lambda *args: True)
    monkeypatch.setattr(service, "run_automatic_action", autorun)

    async def probe(*args, **kwargs):
        calls.probes.append(args)
        return ({"verified": True, "url": "https://www.example.edu/courses/1"} if calls.verified
                else {"verified": False, "reason": "Protection challenge"})
    monkeypatch.setattr(assistant_source_cache, "cached_source", probe)

    async def offline(url, home):
        raise AssertionError("Official sources must be read through the mocked source cache")
    monkeypatch.setattr(service, "inspect_source", offline)
    monkeypatch.setattr(assistant_provider_repair, "handle", _false)
    monkeypatch.setattr(live_scrape_diagnostics, "handle", _false)

    async def fallback(*args, **kwargs):
        calls.fallback.append(args)
    monkeypatch.setattr(service, "_investigate", fallback)
    monkeypatch.setattr(runtime, "investigate", fallback)

    async def no_model(**kwargs):
        raise AssertionError("A resolved English repair must not ask the model")
    monkeypatch.setattr(service, "chat_json", no_model)

    async def start_bulk(body, db, actor):
        calls.bulk.append(body)
        db.add(ScrapeRuntimeJob(runtime_job_id=f"fix-{len(calls.bulk)}", university_id=1,
                                job_type="bulk_fix", status="queued",
                                total_found=len(body.ids), current=0))
        await db.flush()
        return {"jobId": f"fix-{len(calls.bulk)}"}
    monkeypatch.setattr(scrape, "start_bulk_fix_job", start_bulk)

    async def start_scrape(*args, **kwargs):
        calls.scrape.append(args)
        raise AssertionError("An English-score repair must never start a catalogue job")
    monkeypatch.setattr(scrape, "start_scrape", start_scrape)
    return calls


async def _false(*args, **kwargs):
    return False


async def final_thread(store):
    async with store() as db:
        return await db.get(ScrapeAssistantThread, "english")


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first,reply", [
    (PROMPT, None),
    (PROMPT, "all courses"),
    (PROMPT, "All pending courses."),
])
async def test_english_followup_dispatches_one_pending_only_english_repair(
        store, harness, engine, first, reply):
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun
    await seed(store)
    before, published, config = await snapshot(store)
    messages = history(first, reply) if reply else [{"role": "user", "content": first}]
    await queue_thread(store, messages, engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert not reply_message.get("courseChoices"), "English-award clarification must not repeat"
    action, = reply_message["actions"]
    assert action["kind"] == "fix_fields" and action["kind"] not in CATALOGUE_KINDS
    assert action["fields"] == ["english_requirements"]
    assert action["_ids"] == [1, 2, 3]
    assert {r["id"] for r in action["courseScope"]} == {1, 2, 3}
    assert action["_versions"] == {str(i): before[i][1] for i in (1, 2, 3)}
    assert action["_configVersion"] == config
    assert action["automaticPending"] and not action["requiresConfirmation"]
    assert action["state"] == "running" and action["jobId"] == "fix-1"
    assert "_values" not in action and "_requestedUrls" not in action

    body, = harness.bulk
    assert body.ids == [1, 2, 3] and body.university_id == 1 and body.source_job_id == "source"
    assert body.target_fields == ["english_requirements"]
    assert body.force_fields == ["english_requirements"] and not body.missing_only_fields
    assert harness.scrape == [] and harness.fallback == []
    assert harness.probes, "Repairs must pass the official-source gate"

    # Repeated polling, a replayed dispatcher and a replayed investigation
    # must observe the same job rather than queue a duplicate repair.
    for _ in range(3):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    await service.investigate("english", "turn")
    assert len(harness.bulk) == 1
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [job.runtime_job_id for job in jobs] == ["fix-1"]

    # Dispatch itself writes no course data: statuses, every field of every
    # row (selected, approved, rejected, other review) and published courses.
    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first", [
    PROMPT + " but leave Nursing unchanged",
    PROMPT + " do not update",
    PROMPT + " https://www.example.edu/courses/3",
    PROMPT + " set IELTS to 6",
    "Preview English requirements for all courses.",
])
async def test_all_courses_never_widens_a_constrained_english_request(store, harness, engine, first):
    await seed(store)
    before, published, _ = await snapshot(store)
    await queue_thread(store, history(first), engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    actions = [a for m in thread.messages for a in m.get("actions", [])]
    assert not any(a.get("kind") == "fix_fields" and a.get("_ids") == [1, 2, 3]
                   and a.get("fields") == ["english_requirements"] for a in actions)
    assert not any(a.get("kind") in CATALOGUE_KINDS for a in actions)
    assert harness.bulk == [] and harness.scrape == []
    after, published_after, _ = await snapshot(store)
    assert after == before and published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_unavailable_official_sources_queue_nothing(store, harness, engine):
    harness.verified = False
    await seed(store)
    before, published, _ = await snapshot(store)
    await queue_thread(store, history(), engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
    assert thread.messages[-1].get("actions", []) == []
    assert not thread.messages[-1].get("courseChoices")
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []
    assert (await snapshot(store))[:2] == (before, published)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_turn_without_automatic_execution_leaves_a_proposal_only(store, harness, engine):
    await seed(store)
    before, published, _ = await snapshot(store)
    await queue_thread(store, history(), engine, auto=False)

    await service.investigate("english", "turn")

    action, = (await final_thread(store)).messages[-1]["actions"]
    assert action["kind"] == "fix_fields" and action["_ids"] == [1, 2, 3]
    assert action["fields"] == ["english_requirements"]
    assert action["state"] == "proposed" and not action.get("jobId")
    assert harness.bulk == [] and harness.scrape == []
    assert (await snapshot(store))[:2] == (before, published)


# Reuse the repository's disposable PostgreSQL schema fixtures.
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: E402,F401


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_unveriified_complaint_repairs_source_status_not_numeric_format(store, harness, engine):
    from app.services.scraper.requirement_status import build_requirement_status
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun

    await seed(store)
    async with store() as db:
        verified = await db.get(ScrapedCourse, 2)
        for field in ("listening", "speaking", "writing", "reading"):
            setattr(verified, "ielts_" + field, 6.0)
        verified.requirement_status = build_requirement_status(verified, evidence=[
            {"field_key": "ielts_" + field, "snippet": "Minimum 6.0 in each IELTS component",
             "source_url": verified.course_website, "method": "heuristic_heading",
             "decision_status": "selected"}
            for field in ("listening", "speaking", "writing", "reading")
        ])
        assert verified.requirement_status["englishComponents"]["state"] == "verified"
        await db.commit()
    before = await snapshot(store)
    await queue_thread(store, [{"role": "user", "content":
                              "still all ielts is not verified fix unveriified one"}], engine)
    await service.investigate("english", "turn")
    thread = await final_thread(store)
    action, = thread.messages[-1]["actions"]
    assert action["kind"] == "fix_fields"
    assert action["_ids"] == [1, 3]  # Valid numeric scores do not prove verification.
    assert action["fields"] == ["ielts_overall"]
    assert action["state"] == "running"
    body, = harness.bulk
    assert body.ids == [1, 3] and body.target_fields == ["ielts_overall"]
    assert body.smart is False and body.force_fields == []
    assert harness.fallback == [] and harness.scrape == [] and harness.probes
    for _ in range(2):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    assert len(harness.bulk) == 1
    assert await snapshot(store) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first,reply,expected_fields,forbidden_prefix", [
    ("Fix PTE requirements", "all courses", PTE_FIELDS, "toefl_"),
    ("Update PTE scores", "All pending courses.", PTE_FIELDS, "toefl_"),
    ("Fix TOEFL requirements", "all courses", TOEFL_FIELDS, "pte_"),
    ("Update TOEFL scores", "All pending courses.", TOEFL_FIELDS, "pte_"),
])
async def test_pte_or_toefl_all_courses_followup_targets_only_that_test(
        store, harness, engine, first, reply, expected_fields, forbidden_prefix):
    from app.routers.scrape import _targeted_reextract_fields
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun

    await seed(store)
    before, published, config = await snapshot(store)
    await queue_thread(store, history(first, reply), engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert not reply_message.get("courseChoices")
    action, = reply_message["actions"]
    assert action["kind"] == "fix_fields" and action["kind"] not in CATALOGUE_KINDS
    assert action["fields"] == expected_fields
    assert "english_requirements" not in action["fields"]
    assert not any(f.startswith(("ielts_", forbidden_prefix)) for f in action["fields"])
    assert not action.get("_officialIeltsRecheck")
    assert action["_ids"] == [1, 2, 3]
    assert {r["id"] for r in action["courseScope"]} == {1, 2, 3}
    assert action["_versions"] == {str(i): before[i][1] for i in (1, 2, 3)}
    assert action["_configVersion"] == config
    assert action["automaticPending"] and not action["requiresConfirmation"]
    assert action["state"] == "running" and action["jobId"] == "fix-1"
    assert "_values" not in action and "_requestedUrls" not in action

    body, = harness.bulk
    assert body.ids == [1, 2, 3] and body.university_id == 1 and body.source_job_id == "source"
    assert body.target_fields == expected_fields
    assert body.force_fields == expected_fields and not body.missing_only_fields
    assert _targeted_reextract_fields(body.target_fields) == set(expected_fields)
    assert harness.scrape == [] and harness.fallback == []
    assert harness.probes, "Repairs must pass the official-source gate"

    for _ in range(3):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    await service.investigate("english", "turn")
    assert len(harness.bulk) == 1
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [job.runtime_job_id for job in jobs] == ["fix-1"]

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first,reply", [
    ("how can PTE TOEFL for IELTS 6 AND 6.5 same fix this", "all courses"),
    ("how can PTE\tTOEFL for IELTS 6 AND 6.5 same fix this", "all courses"),
    ("Why are PTE and TOEFL scores for IELTS 6 and 6.5 the same? Fix this.", "All pending courses."),
    ("How are TOEFL/PTE requirements at IELTS 6.0 and IELTS 6.5 same, correct them", "all courses"),
])
async def test_combined_pte_toefl_equivalency_all_courses_followup_targets_only_alternative_fields(
        store, harness, engine, first, reply):
    from app.routers.scrape import _targeted_reextract_fields
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun

    assert len(COMBINED_ALT_FIELDS) == 12
    await seed(store)
    before, published, config = await snapshot(store)
    await queue_thread(store, history(first, reply), engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert not reply_message.get("courseChoices")
    action, = reply_message["actions"]
    assert action["kind"] == "fix_fields" and action["kind"] not in CATALOGUE_KINDS
    assert action["fields"] == COMBINED_ALT_FIELDS
    assert len(action["fields"]) == 12
    assert "english_requirements" not in action["fields"]
    assert not any(f.startswith("ielts_") for f in action["fields"])
    assert not action.get("_officialIeltsRecheck")
    assert action["_ids"] == [1, 2, 3]
    assert {r["id"] for r in action["courseScope"]} == {1, 2, 3}
    assert action["_versions"] == {str(i): before[i][1] for i in (1, 2, 3)}
    assert action["_configVersion"] == config
    assert action["automaticPending"] and not action["requiresConfirmation"]
    assert action["state"] == "running" and action["jobId"] == "fix-1"
    assert "_values" not in action and "_requestedUrls" not in action

    body, = harness.bulk
    assert body.ids == [1, 2, 3] and body.university_id == 1 and body.source_job_id == "source"
    assert body.target_fields == COMBINED_ALT_FIELDS
    assert body.force_fields == COMBINED_ALT_FIELDS and not body.missing_only_fields
    assert _targeted_reextract_fields(body.target_fields) == set(ALTERNATIVE_ENGLISH_FIELDS)
    assert not any(f.startswith("ielts_") for f in body.target_fields)
    assert "english_requirements" not in body.target_fields
    assert harness.scrape == [] and harness.fallback == []
    assert harness.probes, "Repairs must pass the official-source gate"

    for _ in range(3):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    await service.investigate("english", "turn")
    assert len(harness.bulk) == 1
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [job.runtime_job_id for job in jobs] == ["fix-1"]

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first", [
    "Fix PTE requirements but leave Nursing unchanged",
    "Fix PTE requirements do not update",
    "Fix PTE requirements https://www.example.edu/courses/3",
    "Fix PTE requirements set PTE to 60",
    "Preview PTE requirements for all courses.",
    "Update TOEFL scores but leave Nursing unchanged",
    "Read-only: Update TOEFL scores",
    "Update TOEFL scores https://www.example.edu/courses/3",
    "Update TOEFL scores set TOEFL to 80",
    "Read-only: how can PTE TOEFL for IELTS 6 AND 6.5 same fix this",
    "how can PTE TOEFL for IELTS 6 AND 6.5 same fix this but leave Nursing unchanged",
    "how can PTE TOEFL for IELTS 6 AND 6.5 same fix this set PTE to 60",
    "Why are PTE and TOEFL scores for IELTS 6 and 6.5 the same?",
])
async def test_all_courses_never_widens_a_constrained_pte_or_toefl_request(
        store, harness, engine, first):
    await seed(store)
    before, published, _ = await snapshot(store)
    await queue_thread(store, history(first), engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    actions = [a for m in thread.messages for a in m.get("actions", [])]
    assert not any(a.get("kind") == "fix_fields" and a.get("_ids") == [1, 2, 3] for a in actions)
    assert not any(a.get("kind") in CATALOGUE_KINDS for a in actions)
    assert harness.bulk == [] and harness.scrape == []
    after, published_after, _ = await snapshot(store)
    assert after == before and published_after == published


async def seed_many(store, count: int):
    """Seed ``count`` pending rows for job ``source`` plus non-selected rows."""
    async with store() as db:
        db.add(User(id=ACTOR, email="english@example.test", password_hash="fixture-only",
                    is_active=True, is_super_admin=True))
        db.add(ScrapeRuntimeJob(runtime_job_id="other", university_id=1, job_type="scrape",
                                status="completed", total_found=1, imported=1))
        row = await db.get(ScrapedCourse, 1)
        row.ielts_overall, row.ielts_writing = 6.0, 5.5
        row.course_location = "Cambridge"
        pending_rows = [
            ScrapedCourse(
                id=i, university_id=1, scrape_job_id="source",
                course_name=f"Course {i} BSc (Hons)", status="pending",
                ielts_overall=6.0 if i % 2 == 0 else None,
                international_fee=15000, course_location="Chelmsford",
                course_website=f"https://www.example.edu/courses/{i}",
            )
            for i in range(2, count + 1)
        ]
        non_selected = [
            ScrapedCourse(
                id=count + 1, university_id=1, scrape_job_id="source",
                course_name="Approved Business BA", status="approved",
                ielts_overall=6.0, international_fee=15000, course_location="Chelmsford",
                course_website=f"https://www.example.edu/courses/{count + 1}",
            ),
            ScrapedCourse(
                id=count + 2, university_id=1, scrape_job_id="source",
                course_name="Rejected Online MBA", status="rejected",
                ielts_overall=6.5, international_fee=15000, course_location="Chelmsford",
                course_website=f"https://www.example.edu/courses/{count + 2}",
            ),
            ScrapedCourse(
                id=count + 3, university_id=1, scrape_job_id="other",
                course_name="Other review course", status="pending",
                ielts_overall=6.0, international_fee=15000, course_location="Chelmsford",
                course_website=f"https://www.example.edu/courses/{count + 3}",
            ),
        ]
        db.add_all(pending_rows)
        db.add_all(non_selected)
        db.add(Course(university_id=1, name="Published Psychology BSc", status="active",
                      course_website="https://www.example.edu/courses/psychology"))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_full_size_english_followup_dispatches_one_fenced_job_and_chunks_in_worker(
        store, monkeypatch, engine):
    """A 337-row review queues one fenced English-only job and chunks it in 5-row batches."""
    from contextlib import asynccontextmanager
    from app.config import settings
    from app.routers import scrape
    from app.routers.scrape_assistant import get_assistant
    from app.services import assistant_source_cache, assistant_provider_repair, live_scrape_diagnostics
    from app.services.scrape_agent_v2 import access, runtime
    from app.services.scrape_assistant_autorun import autorun
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 337
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)
    before, published, config = await snapshot(store)

    # Exercise the real start_bulk_fix_job so StartBulkFixBody validation,
    # request_payload persistence and dedup run end-to-end; mock only Celery/Redis.
    monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", str(ACTOR))
    monkeypatch.setattr(access, "enabled_for", lambda *args: True)
    monkeypatch.setattr(service, "run_automatic_action", autorun)
    probes = []
    async def probe(*args, **kwargs):
        probes.append(args)
        return {"verified": True, "url": "https://www.example.edu/courses/1"}
    monkeypatch.setattr(assistant_source_cache, "cached_source", probe)
    async def offline(url, home):
        raise AssertionError("Official sources must be read through the mocked source cache")
    monkeypatch.setattr(service, "inspect_source", offline)
    monkeypatch.setattr(assistant_provider_repair, "handle", _false)
    monkeypatch.setattr(live_scrape_diagnostics, "handle", _false)
    async def no_fallback(*args, **kwargs):
        raise AssertionError("A resolved full-size English repair must not fall back")
    monkeypatch.setattr(service, "_investigate", no_fallback)
    monkeypatch.setattr(runtime, "investigate", no_fallback)
    async def no_model(**kwargs):
        raise AssertionError("A resolved full-size English repair must not ask the model")
    monkeypatch.setattr(service, "chat_json", no_model)
    async def no_scrape(*args, **kwargs):
        raise AssertionError("An English-score repair must never start a catalogue job")
    monkeypatch.setattr(scrape, "start_scrape", no_scrape)

    delayed = []
    locked = []
    monkeypatch.setattr(scrape_tasks.bulk_fix_staged_courses, "delay", delayed.append)
    monkeypatch.setattr(scrape_tasks, "set_initial_dispatch_lock", locked.append)

    await queue_thread(store, history(PROMPT, "all courses"), engine)
    await service.investigate("english", "turn")

    thread = await final_thread(store)
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert not reply_message.get("courseChoices")
    action, = reply_message["actions"]
    assert action["kind"] == "fix_fields" and action["kind"] not in CATALOGUE_KINDS
    assert action["fields"] == ["english_requirements"]
    assert action["courseCount"] == pending_count
    assert action["_ids"] == expected_ids
    assert {r["id"] for r in action["courseScope"]} == set(expected_ids)
    assert len(action["_versions"]) == pending_count
    assert action["_configVersion"] == config
    assert action["automaticPending"] and not action["requiresConfirmation"]
    assert action["state"] == "running" and action["jobId"]
    job_id = action["jobId"]

    assert delayed == [job_id]
    assert locked == [job_id]
    assert 1 <= len(probes) <= 6, "Source gate must stay bounded rather than probing all 337 rows"

    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [j.runtime_job_id for j in jobs] == [job_id]
    queued_job = jobs[0]
    assert queued_job.total_found == pending_count
    assert queued_job.request_payload["courseIds"] == expected_ids
    assert queued_job.request_payload["sourceJobId"] == "source"
    assert queued_job.request_payload["targetFields"] == ["english_requirements"]
    assert queued_job.request_payload["forceFields"] == ["english_requirements"]
    assert queued_job.request_payload["missingOnlyFields"] == []
    assert queued_job.request_payload["smart"] is True

    # Repeated polling, replayed autorun and replayed investigate must not queue a second job.
    for _ in range(3):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    await service.investigate("english", "turn")
    assert delayed == [job_id]
    async with store() as db:
        jobs_after_poll = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [j.runtime_job_id for j in jobs_after_poll] == [job_id]

    # Run the real worker chunk loop against the queued job.
    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    chunks = []
    async def fake_smart_batch(body, db):
        chunks.append(body)
        return {
            "results": [
                {"id": cid, "ok": True, "attempted": True,
                 "updated_fields": [], "refreshed_evidence_fields": []}
                for cid in body.ids
            ]
        }

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    await scrape_tasks._async_bulk_fix(job_id)

    assert len(chunks) == 68
    assert [len(chunk.ids) for chunk in chunks] == [5] * 67 + [2]
    assert [cid for chunk in chunks for cid in chunk.ids] == expected_ids
    for chunk in chunks:
        assert chunk.university_id == 1
        assert chunk.target_fields == ["english_requirements"]
        assert chunk.force_fields == ["english_requirements"]
        assert chunk.missing_only_fields == []
        assert chunk.smart is True

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    assert finished.status == "completed"
    assert finished.current == pending_count
    assert finished.approval_summary["counts"]["queued"] == 0
    assert finished.approval_summary["counts"]["failed"] == 0

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("allowed_users", ["", "999"])
async def test_full_size_english_followup_leaves_proposal_when_staff_automation_disabled(
        store, harness, monkeypatch, engine, allowed_users):
    """Over 10 rows requires the per-staff automation setting; without it, leave a proposal."""
    from app.config import settings
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun

    pending_count = 337
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)
    before, published, config = await snapshot(store)
    monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", allowed_users)

    await queue_thread(store, history(PROMPT, "all courses"), engine, auto=True)
    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
    action, = thread.messages[-1]["actions"]
    assert action["kind"] == "fix_fields"
    assert action["fields"] == ["english_requirements"]
    assert action["courseCount"] == pending_count
    assert action["_ids"] == expected_ids
    assert action["_configVersion"] == config
    assert action["requiresConfirmation"] is True
    assert not action.get("automaticPending")
    assert action["state"] == "proposed" and not action.get("jobId")
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []

    # Repeated polling and autorun must still not dispatch the unapproved proposal.
    for _ in range(2):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    assert harness.bulk == []
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert jobs == []

    after, published_after, _ = await snapshot(store)
    assert after == before and published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_english_followup_over_row_limit_stops_with_clear_message_and_queues_nothing(
        store, harness, engine):
    """A review exceeding the 2,000-row safety limit stops with a clear message and queues nothing."""
    from app.routers.scrape_assistant import get_assistant
    from app.services.scrape_assistant_autorun import autorun

    await seed_many(store, service.REVIEW_ROW_LIMIT + 1)
    await queue_thread(store, history(PROMPT, "all courses"), engine, auto=True)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
    assert thread.error is None
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert reply_message.get("actions", []) == []
    assert not reply_message.get("courseChoices")
    assert "2,000" in reply_message["content"]
    assert "no repair was queued" in reply_message["content"].lower()
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []
    assert harness.probes == []

    for _ in range(2):
        async with store() as db:
            await get_assistant("source", db, {"id": ACTOR})
    await autorun("english", "turn")
    assert harness.bulk == []
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert jobs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_document_review_over_row_limit_shows_clear_message(
        store, harness, engine):
    """Oversized document reviews raise ReviewRowLimitError and surface a clear 2,000-row reply."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services import assistant_document_review

    total = service.REVIEW_ROW_LIMIT + 1
    await seed_many(store, total)
    message = {
        "role": "user",
        "turnId": "turn",
        "content": "Check IELTS requirements from https://example.edu/english.pdf for all pending courses",
        "_documentToken": "doc-token",
    }
    assert assistant_document_review.requested(message)

    # Exercise assistant_document_review.review()'s own row-limit guard directly
    # (even when a caller supplies a context with >2,000 eligible IDs).
    oversized_ctx = {
        "university_id": 1,
        "eligible_ids": list(range(1, total + 1)),
        "home": "https://example.edu",
        "name": "Example University",
    }
    fake_service = SimpleNamespace(
        AsyncSessionLocal=store,
        REVIEW_STATUSES=service.REVIEW_STATUSES,
        context=AsyncMock(return_value=oversized_ctx),
        now=service.now,
        save_research_reply=AsyncMock(),
    )
    fake_thread = SimpleNamespace(job_id="source", actor_id=ACTOR)
    with pytest.raises(service.ReviewRowLimitError) as exc_info:
        await assistant_document_review.review(
            "english", "turn", "run-1", fake_thread, message, _service=fake_service,
        )
    assert "2,000" in str(exc_info.value)

    # End-to-end through investigate(): user receives the specific 2,000-row reply,
    # not a generic failure message, and nothing is queued or probed.
    await queue_thread(store, [message], engine, auto=True)
    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
    assert thread.error is None
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert reply_message.get("actions", []) == []
    assert "2,000" in reply_message["content"]
    assert "failed" not in reply_message["content"].lower()
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []
    assert harness.probes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
async def test_fee_preview_over_row_limit_shows_clear_message(
        store, harness, engine):
    """Oversized fee previews raise ReviewRowLimitError and surface a clear 2,000-row reply."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services import assistant_fee_preview

    total = service.REVIEW_ROW_LIMIT + 1
    await seed_many(store, total)
    prompt = "Prepare a fee preview for all pending courses, do not apply"
    assert assistant_fee_preview.requested(prompt)

    # Exercise assistant_fee_preview.handle()'s own row-limit guard directly.
    oversized_ctx = {
        "home": "https://example.edu",
        "samples": [
            {"id": i, "name": f"Course {i}", "url": f"https://example.edu/courses/course-{i}"}
            for i in range(1, total + 1)
        ],
    }
    fake_service = SimpleNamespace(
        now=service.now,
        save_research_reply=AsyncMock(),
        inspect_source=AsyncMock(),
    )
    with pytest.raises(service.ReviewRowLimitError) as exc_info:
        await assistant_fee_preview.handle(
            fake_service, "english", "turn", "run-1", oversized_ctx, prompt,
        )
    assert "2,000" in str(exc_info.value)
    assert fake_service.inspect_source.await_count == 0

    # End-to-end through investigate(): user receives the specific 2,000-row reply,
    # not a generic failure message, and nothing is queued or probed.
    await queue_thread(store, [{"role": "user", "turnId": "turn", "content": prompt}], engine, auto=True)
    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
    assert thread.error is None
    reply_message = thread.messages[-1]
    assert reply_message["role"] == "assistant"
    assert reply_message.get("actions", []) == []
    assert "2,000" in reply_message["content"]
    assert "failed" not in reply_message["content"].lower()
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []
    assert harness.probes == []
