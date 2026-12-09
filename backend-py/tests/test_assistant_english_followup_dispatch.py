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


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("first,intervening,assistant_reply,reply", [
    (
        "Fix PTE requirements",
        "What are the tuition fees for Nursing?",
        "Nursing tuition is listed as 15000. Should I fix PTE for all courses?",
        "all courses",
    ),
    (
        "Update TOEFL scores",
        "Which campuses are listed in this review?",
        "Cambridge and Chelmsford are listed. Should I update TOEFL for all courses?",
        "All pending courses.",
    ),
    (
        "Fix PTE requirements",
        "Fix fees for Nursing",
        "Which courses should I check?",
        "all courses",
    ),
    (
        "how can PTE TOEFL for IELTS 6 AND 6.5 same fix this",
        "Why is Law missing an intake?",
        "Law has no intake listed yet.",
        "all courses",
    ),
])
async def test_all_courses_after_unrelated_topic_does_not_reuse_earlier_pte_or_toefl_request(
        store, harness, engine, first, intervening, assistant_reply, reply):
    await seed(store)
    before, published, _ = await snapshot(store)
    messages = [
        {"role": "user", "content": first},
        {"role": "assistant", "content": "Which English course do you mean?",
         "courseChoices": [AWARD_CHOICE], "courseRequest": first},
        {"role": "user", "content": intervening},
        {"role": "assistant", "content": assistant_reply},
        {"role": "user", "content": reply},
    ]
    await queue_thread(store, messages, engine)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    actions = [a for m in thread.messages for a in m.get("actions", [])]
    assert not any(a.get("kind") == "fix_fields" for a in actions)
    assert not any(a.get("kind") in CATALOGUE_KINDS for a in actions)
    assert harness.bulk == [] and harness.scrape == [] and harness.probes == []
    assert len(harness.fallback) == 1
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert jobs == []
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
async def test_full_size_combined_pte_toefl_followup_chunks_in_worker_without_widening_to_ielts(
        store, monkeypatch, engine):
    """A 337-row combined PTE/TOEFL follow-up preserves all 12 alt-English fields across 5-row chunks."""
    from contextlib import asynccontextmanager
    from app.config import settings
    from app.routers import scrape
    from app.routers.scrape import _targeted_reextract_fields
    from app.routers.scrape_assistant import get_assistant
    from app.services import assistant_source_cache, assistant_provider_repair, live_scrape_diagnostics
    from app.services.scrape_agent_v2 import access, runtime
    from app.services.scrape_assistant_autorun import autorun
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    assert len(COMBINED_ALT_FIELDS) == 12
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
        raise AssertionError("A resolved full-size PTE/TOEFL repair must not fall back")
    monkeypatch.setattr(service, "_investigate", no_fallback)
    monkeypatch.setattr(runtime, "investigate", no_fallback)
    async def no_model(**kwargs):
        raise AssertionError("A resolved full-size PTE/TOEFL repair must not ask the model")
    monkeypatch.setattr(service, "chat_json", no_model)
    async def no_scrape(*args, **kwargs):
        raise AssertionError("A PTE/TOEFL repair must never start a catalogue job")
    monkeypatch.setattr(scrape, "start_scrape", no_scrape)

    delayed = []
    locked = []
    monkeypatch.setattr(scrape_tasks.bulk_fix_staged_courses, "delay", delayed.append)
    monkeypatch.setattr(scrape_tasks, "set_initial_dispatch_lock", locked.append)

    equivalency_prompt = "how can PTE TOEFL for IELTS 6 AND 6.5 same fix this"
    await queue_thread(store, history(equivalency_prompt, "all courses"), engine)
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
    assert action["courseCount"] == pending_count
    assert action["_ids"] == expected_ids
    assert {r["id"] for r in action["courseScope"]} == set(expected_ids)
    assert len(action["_versions"]) == pending_count
    assert action["_configVersion"] == config
    assert action["automaticPending"] and not action["requiresConfirmation"]
    assert action["state"] == "running" and action["jobId"]
    assert "_values" not in action and "_requestedUrls" not in action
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
    assert queued_job.request_payload["targetFields"] == COMBINED_ALT_FIELDS
    assert queued_job.request_payload["forceFields"] == COMBINED_ALT_FIELDS
    assert queued_job.request_payload["missingOnlyFields"] == []
    assert queued_job.request_payload["smart"] is True
    assert "english_requirements" not in queued_job.request_payload["targetFields"]
    assert not any(f.startswith("ielts_") for f in queued_job.request_payload["targetFields"])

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
        assert chunk.target_fields == COMBINED_ALT_FIELDS
        assert len(chunk.target_fields) == 12
        assert chunk.force_fields == COMBINED_ALT_FIELDS
        assert chunk.missing_only_fields == []
        assert chunk.smart is True
        assert "english_requirements" not in chunk.target_fields
        assert not any(f.startswith("ielts_") for f in chunk.target_fields)
        assert "english_requirements" not in chunk.force_fields
        assert not any(f.startswith("ielts_") for f in chunk.force_fields)
        assert _targeted_reextract_fields(chunk.target_fields) == set(ALTERNATIVE_ENGLISH_FIELDS)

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


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_mode", ["stop_requested", "worker_cancelled"])
async def test_interrupted_large_english_repair_resumes_remaining_chunks_without_widening_fields(
        store, monkeypatch, interrupt_mode):
    """Mid-run stop or cancellation resumes only remaining 5-course chunks with english_requirements only."""
    import asyncio
    from contextlib import asynccontextmanager
    from app.config import settings
    from app.routers import scrape
    from app.services import (
        assistant_provider_repair,
        assistant_source_cache,
        live_scrape_diagnostics,
    )
    from app.services.scrape_agent_v2 import access, runtime
    from app.services.scrape_assistant_autorun import autorun
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 337
    interrupt_after_chunks = 20
    interrupt_at_rows = interrupt_after_chunks * 5  # 100
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)
    before, published, _ = await snapshot(store)

    monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", str(ACTOR))
    monkeypatch.setattr(access, "enabled_for", lambda *args: True)
    monkeypatch.setattr(service, "run_automatic_action", autorun)
    async def probe(*args, **kwargs):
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

    await queue_thread(store, history(PROMPT, "all courses"), "v2", auto=True)
    await service.investigate("english", "turn")

    thread = await final_thread(store)
    action, = thread.messages[-1]["actions"]
    job_id = action["jobId"]
    assert delayed == [job_id]
    assert locked == [job_id]

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    def expected_outcome(cid: int) -> str:
        if cid % 7 == 0:
            return "completed"
        if cid % 11 == 0:
            return "source_unchecked"
        if cid % 13 == 0:
            return "failed"
        return "no_progress"

    def make_result(cid: int) -> dict:
        kind = expected_outcome(cid)
        if kind == "completed":
            return {
                "id": cid, "ok": True, "attempted": True,
                "updated_fields": ["english_requirements"],
                "refreshed_evidence_fields": [],
            }
        if kind == "source_unchecked":
            return {
                "id": cid, "ok": False, "source_unchecked": True,
                "reason_code": "source_timeout",
                "error": "Source check reached its time budget; this source remains unchecked.",
            }
        if kind == "failed":
            return {"id": cid, "ok": False, "error": "Upstream 503"}
        return {
            "id": cid, "ok": True, "attempted": True,
            "updated_fields": [], "refreshed_evidence_fields": [],
        }

    first_run_chunks = []
    resumed_run_chunks = []
    phase = "first"

    async def fake_smart_batch(body, db):
        if phase == "first":
            if interrupt_mode == "worker_cancelled" and len(first_run_chunks) == interrupt_after_chunks:
                raise asyncio.CancelledError("Simulated worker termination mid-chunk")
            first_run_chunks.append(body)
            result = {"results": [make_result(cid) for cid in body.ids]}
            if interrupt_mode == "stop_requested" and len(first_run_chunks) == interrupt_after_chunks:
                async with store() as stop_db:
                    row = await stop_db.get(ScrapeRuntimeJob, job_id)
                    row.stop_requested = True
                    await stop_db.commit()
            return result
        resumed_run_chunks.append(body)
        return {"results": [make_result(cid) for cid in body.ids]}

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    if interrupt_mode == "worker_cancelled":
        with pytest.raises(asyncio.CancelledError):
            await scrape_tasks._async_bulk_fix(job_id)
    else:
        await scrape_tasks._async_bulk_fix(job_id)

    # Verify exact mid-run checkpoint after the first 20 five-course chunks (100 rows).
    assert len(first_run_chunks) == interrupt_after_chunks
    first_ids = [cid for chunk in first_run_chunks for cid in chunk.ids]
    assert first_ids == expected_ids[:interrupt_at_rows]

    def count_outcomes(cids):
        outcomes = [expected_outcome(c) for c in cids]
        comp = sum(o == "completed" for o in outcomes)
        unchecked = sum(o == "source_unchecked" for o in outcomes)
        fail = sum(o == "failed" for o in outcomes)
        no_prog = sum(o == "no_progress" for o in outcomes) + unchecked
        return comp, no_prog, fail, unchecked

    mid_comp, mid_no_prog, mid_fail, mid_unchecked = count_outcomes(first_ids)
    async with store() as db:
        paused = await db.get(ScrapeRuntimeJob, job_id)
    assert paused.current == interrupt_at_rows
    assert len(paused.approval_summary["results"]) == interrupt_at_rows
    if interrupt_mode == "stop_requested":
        assert paused.status == "stopped"
        assert paused.approval_summary["counts"]["remaining"] == pending_count - interrupt_at_rows
    else:
        assert paused.status == "running"
    assert paused.approval_summary["counts"]["completed"] == mid_comp
    assert paused.approval_summary["counts"]["noProgress"] == mid_no_prog
    assert paused.approval_summary["counts"]["failed"] == mid_fail
    assert paused.approval_summary["counts"]["sourceUnchecked"] == mid_unchecked

    # Re-queue the interrupted job and resume _async_bulk_fix.
    async with store() as db:
        requeued = await db.get(ScrapeRuntimeJob, job_id)
        requeued.status = "queued"
        requeued.stop_requested = False
        requeued.completed_at = None
        requeued.error_message = None
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    # Resumed run processes ONLY the remaining 237 IDs in 48 chunks (47x5 + 2) with zero overlap.
    assert len(resumed_run_chunks) == 48
    assert [len(chunk.ids) for chunk in resumed_run_chunks] == [5] * 47 + [2]
    resumed_ids = [cid for chunk in resumed_run_chunks for cid in chunk.ids]
    assert resumed_ids == expected_ids[interrupt_at_rows:]
    assert set(first_ids).isdisjoint(resumed_ids)

    for chunk in [*first_run_chunks, *resumed_run_chunks]:
        assert chunk.university_id == 1
        assert chunk.target_fields == ["english_requirements"]
        assert chunk.force_fields == ["english_requirements"]
        assert chunk.missing_only_fields == []
        assert chunk.smart is True

    # Verify final persisted counts and results match all 337 courses exactly.
    all_comp, all_no_prog, all_fail, all_unchecked = count_outcomes(expected_ids)
    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    assert finished.status == "completed_with_errors"
    assert finished.current == pending_count
    assert finished.imported == all_comp
    assert finished.skipped == all_no_prog
    assert finished.errors == all_fail
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": all_comp,
        "noProgress": all_no_prog,
        "failed": all_fail,
        "sourceUnchecked": all_unchecked,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    assert [item["id"] for item in finished.approval_summary["results"]] == expected_ids

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "v2"])
@pytest.mark.parametrize("mode", ["auto_false", "staff_automation_disabled"])
async def test_manual_approval_of_combined_pte_toefl_proposal_keeps_ielts_untouched(
        store, harness, monkeypatch, engine, mode):
    """Manual confirmation of a combined PTE/TOEFL proposal queues only the 12 alt-English fields."""
    from app.config import settings
    from app.routers.scrape import _targeted_reextract_fields
    from app.routers.scrape_assistant import ConfirmBody, confirm_action

    if mode == "auto_false":
        await seed(store)
        expected_ids = [1, 2, 3]
        messages = history("how can PTE TOEFL for IELTS 6 AND 6.5 same fix this", "all courses")
        auto_flag = False
    else:
        await seed_many(store, 12)
        expected_ids = list(range(1, 13))
        monkeypatch.setattr(settings, "scrape_assistant_auto_pending_user_ids", "")
        messages = history(
            "Why are PTE and TOEFL scores for IELTS 6 and 6.5 the same? Fix this.",
            "All pending courses.",
        )
        auto_flag = True

    before, published, config = await snapshot(store)
    await queue_thread(store, messages, engine, auto=auto_flag)

    await service.investigate("english", "turn")

    thread = await final_thread(store)
    assert thread.status == "ready"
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
    assert action["_ids"] == expected_ids
    assert {r["id"] for r in action["courseScope"]} == set(expected_ids)
    assert action["_configVersion"] == config
    if mode == "staff_automation_disabled":
        assert action["requiresConfirmation"] is True
        assert not action.get("automaticPending")
    assert action["state"] == "proposed" and not action.get("jobId")
    assert harness.bulk == [] and harness.scrape == [] and harness.fallback == []

    # Confirm the proposal through the real confirmation route.
    async with store() as db:
        confirmed = await confirm_action(
            "source", action["id"], ConfirmBody(confirm=True), db, {"id": ACTOR},
        )
    confirmed_action = next(
        a for m in confirmed["messages"] for a in m.get("actions", []) if a["id"] == action["id"]
    )
    assert confirmed_action["state"] == "running"
    assert confirmed_action["jobId"] == "fix-1"
    assert confirmed_action["fields"] == COMBINED_ALT_FIELDS

    body, = harness.bulk
    assert body.ids == expected_ids
    assert body.university_id == 1 and body.source_job_id == "source"
    assert body.target_fields == COMBINED_ALT_FIELDS
    assert body.force_fields == COMBINED_ALT_FIELDS
    assert body.missing_only_fields == []
    assert body.smart is True
    assert _targeted_reextract_fields(body.target_fields) == set(ALTERNATIVE_ENGLISH_FIELDS)
    assert not any(f.startswith("ielts_") for f in body.target_fields)
    assert "english_requirements" not in body.target_fields
    assert harness.scrape == [] and harness.fallback == []
    assert harness.probes, "Manual confirmation must still pass the official-source gate"

    # Re-confirming the same action is idempotent and never queues a second job.
    async with store() as db:
        await confirm_action(
            "source", action["id"], ConfirmBody(confirm=True), db, {"id": ACTOR},
        )
    assert len(harness.bulk) == 1
    async with store() as db:
        jobs = (await db.execute(select(ScrapeRuntimeJob).where(
            ScrapeRuntimeJob.job_type == "bulk_fix"))).scalars().all()
    assert [job.runtime_job_id for job in jobs] == ["fix-1"]

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_mode", ["stop_requested", "worker_cancelled"])
async def test_interrupted_bulk_fix_preserves_force_reasons_and_missing_only_fields_on_resume(
        store, monkeypatch, interrupt_mode):
    """Mid-run stop or worker cancellation preserves forceReasons and missingOnlyFields on every resumed chunk."""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 27
    interrupt_after_chunks = 2
    interrupt_at_rows = interrupt_after_chunks * 5  # 10
    expected_ids = list(range(1, pending_count + 1))
    expected_target_fields = ["english_requirements", "course_location", "international_fee"]
    expected_force_fields = ["english_requirements", "international_fee"]
    expected_force_reasons = {
        "english_requirements": "Staff reported incorrect IELTS band mapping on official page",
        "international_fee": "Staff confirmed 2026 international tuition table changed",
    }
    expected_missing_only_fields = ["course_location"]

    await seed_many(store, pending_count)
    before, published, _ = await snapshot(store)

    delayed = []
    locked = []
    monkeypatch.setattr(scrape_tasks.bulk_fix_staged_courses, "delay", delayed.append)
    monkeypatch.setattr(scrape_tasks, "set_initial_dispatch_lock", locked.append)

    async with store() as db:
        started = await scrape.start_bulk_fix_job(
            scrape.StartBulkFixBody(
                ids=expected_ids,
                universityId=1,
                smart=True,
                sourceJobId="source",
                targetFields=expected_target_fields,
                forceFields=expected_force_fields,
                forceReasons=expected_force_reasons,
                missingOnlyFields=expected_missing_only_fields,
            ),
            db,
            {"id": ACTOR},
        )
    job_id = started["jobId"]
    assert delayed == [job_id]
    assert locked == [job_id]

    async with store() as db:
        queued = await db.get(ScrapeRuntimeJob, job_id)
    assert queued.request_payload["targetFields"] == expected_target_fields
    assert queued.request_payload["forceFields"] == expected_force_fields
    assert queued.request_payload["forceReasons"] == expected_force_reasons
    assert queued.request_payload["missingOnlyFields"] == expected_missing_only_fields

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    first_run_chunks = []
    resumed_run_chunks = []
    phase = "first"

    async def fake_smart_batch(body, db):
        if phase == "first":
            if interrupt_mode == "worker_cancelled" and len(first_run_chunks) == interrupt_after_chunks:
                raise asyncio.CancelledError("Simulated worker termination mid-chunk")
            first_run_chunks.append(body)
            result = {
                "results": [
                    {
                        "id": cid, "ok": True, "attempted": True,
                        "updated_fields": ["english_requirements"],
                        "refreshed_evidence_fields": [],
                    }
                    for cid in body.ids
                ]
            }
            if interrupt_mode == "stop_requested" and len(first_run_chunks) == interrupt_after_chunks:
                async with store() as stop_db:
                    row = await stop_db.get(ScrapeRuntimeJob, job_id)
                    row.stop_requested = True
                    await stop_db.commit()
            return result
        resumed_run_chunks.append(body)
        return {
            "results": [
                {
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["course_location"],
                    "refreshed_evidence_fields": [],
                }
                for cid in body.ids
            ]
        }

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    if interrupt_mode == "worker_cancelled":
        with pytest.raises(asyncio.CancelledError):
            await scrape_tasks._async_bulk_fix(job_id)
    else:
        await scrape_tasks._async_bulk_fix(job_id)

    assert len(first_run_chunks) == interrupt_after_chunks
    first_ids = [cid for chunk in first_run_chunks for cid in chunk.ids]
    assert first_ids == expected_ids[:interrupt_at_rows]

    async with store() as db:
        paused = await db.get(ScrapeRuntimeJob, job_id)
    assert paused.current == interrupt_at_rows
    assert paused.request_payload["forceReasons"] == expected_force_reasons
    assert paused.request_payload["missingOnlyFields"] == expected_missing_only_fields
    if interrupt_mode == "stop_requested":
        assert paused.status == "stopped"
        async with store() as db:
            requeued = await db.get(ScrapeRuntimeJob, job_id)
            requeued.status = "queued"
            requeued.stop_requested = False
            requeued.completed_at = None
            requeued.error_message = None
            await db.commit()
    else:
        assert paused.status == "running"
        async with store() as db:
            stale = await db.get(ScrapeRuntimeJob, job_id)
            stale.heartbeat_at = datetime.now(timezone.utc) - timedelta(
                minutes=scrape_tasks._BULK_FIX_STALE_HEARTBEAT_MINUTES + 1
            )
            await db.commit()
        recovered = await scrape_tasks._async_requeue_abandoned_bulk_fixes()
        assert recovered == [job_id]

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    assert len(resumed_run_chunks) == 4
    assert [len(chunk.ids) for chunk in resumed_run_chunks] == [5, 5, 5, 2]
    resumed_ids = [cid for chunk in resumed_run_chunks for cid in chunk.ids]
    assert resumed_ids == expected_ids[interrupt_at_rows:]
    assert set(first_ids).isdisjoint(resumed_ids)

    for chunk in [*first_run_chunks, *resumed_run_chunks]:
        assert chunk.university_id == 1
        assert chunk.target_fields == sorted(expected_target_fields)
        assert chunk.force_fields == sorted(expected_force_fields)
        assert chunk.force_reasons == expected_force_reasons
        assert chunk.missing_only_fields == expected_missing_only_fields
        assert chunk.smart is True

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    assert finished.status == "completed"
    assert finished.current == pending_count
    assert finished.request_payload["forceReasons"] == expected_force_reasons
    assert finished.request_payload["missingOnlyFields"] == expected_missing_only_fields
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": pending_count,
        "noProgress": 0,
        "failed": 0,
        "sourceUnchecked": 0,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    assert [item["id"] for item in finished.approval_summary["results"]] == expected_ids

    after, published_after, _ = await snapshot(store)
    assert after == before
    assert published_after == published


@pytest.mark.asyncio
async def test_overlapping_resume_offset_deduplicates_results_and_counts(store, monkeypatch):
    """Resuming _async_bulk_fix at an overlapping offset replaces prior course entries without inflating counts."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 17
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = "bulk-fix-overlap-1"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": True,
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"
    first_chunks = []
    resumed_chunks = []

    def make_result(cid: int, *, replay: bool) -> dict:
        # On the overlapping replay, course 7 transitions from failed -> completed
        # and course 8 transitions from source_unchecked -> no_progress so we prove
        # both replacement in place and exact count recomputation.
        if cid == 7:
            if replay:
                return {"id": cid, "ok": True, "attempted": True,
                        "updated_fields": ["english_requirements"],
                        "refreshed_evidence_fields": []}
            return {"id": cid, "ok": False, "error": "Transient upstream 503"}
        if cid == 8:
            if replay:
                return {"id": cid, "ok": True, "attempted": True,
                        "updated_fields": [], "refreshed_evidence_fields": []}
            return {"id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked."}
        if cid in (2, 6, 12, 16):
            return {"id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": []}
        if cid == 14:
            return {"id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked."}
        if cid == 15:
            return {"id": cid, "ok": False, "error": "Permanent 404"}
        return {"id": cid, "ok": True, "attempted": True,
                "updated_fields": [], "refreshed_evidence_fields": []}

    async def fake_smart_batch(body, db):
        if phase == "first":
            first_chunks.append(body)
            result = {"results": [make_result(cid, replay=False) for cid in body.ids]}
            if len(first_chunks) == 2:
                async with store() as stop_db:
                    row = await stop_db.get(ScrapeRuntimeJob, job_id)
                    row.stop_requested = True
                    await stop_db.commit()
            return result
        resumed_chunks.append(body)
        return {"results": [make_result(cid, replay=True) for cid in body.ids]}

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    # First run completes chunks 1..2 (IDs 1..10) and stops cleanly at current=10.
    await scrape_tasks._async_bulk_fix(job_id)
    assert [cid for c in first_chunks for cid in c.ids] == list(range(1, 11))

    # Rewind current to 5 (overlapping IDs 6..10 already recorded in approval_summary["results"])
    # and resume the job.
    async with store() as db:
        row = await db.get(ScrapeRuntimeJob, job_id)
        assert row.status == "stopped" and row.current == 10
        assert [item["id"] for item in row.approval_summary["results"]] == list(range(1, 11))
        row.status = "queued"
        row.stop_requested = False
        row.completed_at = None
        row.error_message = None
        row.current = 5
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    assert [cid for c in resumed_chunks for cid in c.ids] == list(range(6, 18))

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    results = finished.approval_summary["results"]
    # Exact 17 unique course entries in original order — no duplicates for replayed IDs 6..10.
    assert [item["id"] for item in results] == expected_ids
    by_id = {item["id"]: item for item in results}
    assert by_id[7]["outcome"] == "completed"
    assert by_id[8]["outcome"] == "no_progress"
    assert by_id[14]["outcome"] == "source_unchecked"
    assert by_id[15]["outcome"] == "failed"

    # Expected final counts across all 17 courses:
    # completed: {2, 6, 7, 12, 16} -> 5
    # failed: {15} -> 1
    # source_unchecked: {14} -> 1 (also counted in noProgress)
    # noProgress: remaining 11 courses (10 plain no_progress + 1 source_unchecked)
    assert finished.status == "completed_with_errors"
    assert finished.current == pending_count
    assert finished.imported == 5
    assert finished.skipped == 11
    assert finished.errors == 1
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 5,
        "noProgress": 11,
        "failed": 1,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
async def test_immediate_stop_on_resume_aligns_db_columns_with_deduplicated_counts(store, monkeypatch):
    """When stop_requested is already true on resume, DB count columns match deduplicated approval_summary counts."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    # Seed duplicate prior results (7 raw entries across 5 unique courses) alongside
    # intentionally stale top-level DB columns and counts. Deduplication leaves:
    # - id 1: failed -> completed (1 completed)
    # - id 2: completed (2 completed)
    # - id 3: source_unchecked -> no_progress (1 noProgress)
    # - id 4: source_unchecked (2 noProgress, 1 sourceUnchecked)
    # - id 5: failed (1 failed)
    job_id = "bulk-fix-immediate-stop-1"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            stop_requested=True,
            total_found=pending_count,
            current=5,
            imported=9,
            skipped=8,
            errors=7,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": True,
            },
            approval_summary={
                "counts": {
                    "queued": 7,
                    "running": 0,
                    "completed": 9,
                    "noProgress": 8,
                    "failed": 7,
                    "sourceUnchecked": 4,
                },
                "results": [
                    {"id": 1, "ok": False, "outcome": "failed", "error": "Transient 503"},
                    {"id": 2, "ok": True, "outcome": "completed", "updated_fields": ["english_requirements"]},
                    {"id": 3, "ok": False, "outcome": "source_unchecked", "source_unchecked": True},
                    {"id": 1, "ok": True, "outcome": "completed", "updated_fields": ["english_requirements"]},
                    {"id": 4, "ok": False, "outcome": "source_unchecked", "source_unchecked": True},
                    {"id": 3, "ok": True, "outcome": "no_progress", "updated_fields": []},
                    {"id": 5, "ok": False, "outcome": "failed", "error": "Permanent 404"},
                ],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    async def no_batch_should_run(*args, **kwargs):
        raise AssertionError("No chunk should execute when stop_requested is already true on resume")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", no_batch_should_run)
    monkeypatch.setattr(scrape, "re_extract_staged", no_batch_should_run)

    await scrape_tasks._async_bulk_fix(job_id)

    async with store() as db:
        stopped = await db.get(ScrapeRuntimeJob, job_id)

    assert stopped.status == "stopped"
    assert stopped.current == 5
    assert [item["id"] for item in stopped.approval_summary["results"]] == [1, 2, 3, 4, 5]
    assert stopped.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 2,
        "noProgress": 2,
        "failed": 1,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 7,
    }
    assert stopped.imported == stopped.approval_summary["counts"]["completed"] == 2
    assert stopped.skipped == stopped.approval_summary["counts"]["noProgress"] == 2
    assert stopped.errors == stopped.approval_summary["counts"]["failed"] == 1


@pytest.mark.asyncio
async def test_legacy_duplicate_results_cleaned_up_on_resume(store, monkeypatch):
    """Resuming _async_bulk_fix collapses pre-existing duplicate course entries and recomputes counts."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 8
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    # Seed a legacy job whose persisted approval_summary already has duplicate entries
    # for IDs 1, 2, and 4 plus inflated counts and DB columns before resuming at current=5.
    job_id = "bulk-fix-legacy-dupes-1"
    legacy_results = [
        {"id": 1, "ok": False, "outcome": "failed", "error": "First-attempt 503"},
        {"id": 2, "ok": True, "updated_fields": ["english_requirements"]},  # legacy shape without outcome
        {"id": 3, "ok": False, "outcome": "source_unchecked", "source_unchecked": True},
        {"id": 4, "ok": False, "outcome": "failed", "error": "Attempt 1 timeout"},
        {"id": 5, "ok": True, "outcome": "already_resolved", "attempted": False},
        # Duplicate entries appended by older worker runs; latest entry per course ID must win.
        {"id": 1, "ok": True, "outcome": "completed", "updated_fields": ["english_requirements"]},
        {"id": 2, "ok": True, "outcome": "no_progress", "updated_fields": []},
        {"id": 4, "ok": False, "outcome": "failed", "error": "Attempt 2 404"},
    ]
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=5,
            imported=9,
            skipped=7,
            errors=4,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": True,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": True,
                "counts": {
                    "queued": 3,
                    "running": 0,
                    "completed": 9,
                    "noProgress": 7,
                    "failed": 4,
                    "sourceUnchecked": 3,
                },
                "results": legacy_results,
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    resumed_chunks = []

    async def fake_smart_batch(body, db):
        resumed_chunks.append(body)
        out = []
        for cid in body.ids:
            if cid == 6:
                out.append({"id": cid, "ok": True, "attempted": True,
                            "updated_fields": ["english_requirements"],
                            "refreshed_evidence_fields": []})
            elif cid == 7:
                out.append({"id": cid, "ok": False, "source_unchecked": True,
                            "reason_code": "source_timeout",
                            "error": "Source check reached its time budget; this source remains unchecked."})
            else:
                out.append({"id": cid, "ok": True, "attempted": True,
                            "updated_fields": [], "refreshed_evidence_fields": []})
        return {"results": out}

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    await scrape_tasks._async_bulk_fix(job_id)

    # Only the remaining tail (IDs 6..8) should be dispatched on resume.
    assert [cid for chunk in resumed_chunks for cid in chunk.ids] == [6, 7, 8]

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    results = finished.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids

    by_id = {item["id"]: item for item in results}
    assert by_id[1]["outcome"] == "completed"
    assert by_id[2]["outcome"] == "no_progress"
    assert by_id[3]["outcome"] == "source_unchecked"
    assert by_id[4]["outcome"] == "failed" and by_id[4]["error"] == "Attempt 2 404"
    assert by_id[5]["outcome"] == "already_resolved"
    assert by_id[6]["outcome"] == "completed"
    assert by_id[7]["outcome"] == "source_unchecked"
    assert by_id[8]["outcome"] == "no_progress"

    # Expected unique counts across all 8 courses:
    # completed: {1, 6} -> 2
    # failed: {4} -> 1
    # sourceUnchecked: {3, 7} -> 2 (also counted in noProgress)
    # noProgress: {2, 3, 5, 7, 8} -> 5
    assert finished.status == "completed_with_errors"
    assert finished.current == pending_count
    assert finished.imported == 2
    assert finished.skipped == 5
    assert finished.errors == 1
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 2,
        "noProgress": 5,
        "failed": 1,
        "sourceUnchecked": 2,
        "alreadyResolved": 1,
        "skipped": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_chunk_exception_replayed_on_resume_keeps_accurate_counts(
    store, monkeypatch, smart
):
    """A crashed chunk synthesizes failed entries that are replaced cleanly when replayed on resume."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = f"bulk-fix-chunk-crash-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    crash_chunk_two = {"active": True}
    dispatched_chunks: list[list[int]] = []

    async def fake_batch(body, db):
        dispatched_chunks.append(list(body.ids))
        if body.ids == [6, 7, 8, 9, 10] and crash_chunk_two["active"]:
            raise RuntimeError("transient batch crash")
        out = []
        for cid in body.ids:
            if cid in {1, 2, 6, 7, 8, 11}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid in {4, 10}:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            elif cid == 5:
                out.append({"id": cid, "ok": False, "error": "Official page returned 404"})
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # First run: chunk 2 ([6..10]) crashes and synthesizes 5 failed entries.
    await scrape_tasks._async_bulk_fix(job_id)

    assert dispatched_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12]]
    async with store() as db:
        after_crash = await db.get(ScrapeRuntimeJob, job_id)
    crash_results = after_crash.approval_summary["results"]
    assert [item["id"] for item in crash_results] == expected_ids
    crash_by_id = {item["id"]: item for item in crash_results}
    for cid in (6, 7, 8, 9, 10):
        assert crash_by_id[cid]["ok"] is False
        assert crash_by_id[cid]["outcome"] == "failed"
        assert crash_by_id[cid]["error"] == "transient batch crash"
    # Across the first run: completed={1,2,11} (3), failed={5,6,7,8,9,10} (6),
    # sourceUnchecked={4} (1), noProgress={3,4,12} (3).
    assert after_crash.status == "completed_with_errors"
    assert after_crash.imported == 3
    assert after_crash.skipped == 3
    assert after_crash.errors == 6
    assert after_crash.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 3,
        "failed": 6,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
    }

    # Rewind to chunk 2 (offset=5) and replay on resume with chunk 2 now succeeding.
    crash_chunk_two["active"] = False
    dispatched_chunks.clear()
    async with store() as db:
        job_to_resume = await db.get(ScrapeRuntimeJob, job_id)
        job_to_resume.status = "queued"
        job_to_resume.current = 5
        job_to_resume.completed_at = None
        await db.commit()

    await scrape_tasks._async_bulk_fix(job_id)

    assert dispatched_chunks == [[6, 7, 8, 9, 10], [11, 12]]
    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    final_results = finished.approval_summary["results"]
    assert [item["id"] for item in final_results] == expected_ids
    final_by_id = {item["id"]: item for item in final_results}
    assert final_by_id[6]["outcome"] == "completed"
    assert final_by_id[7]["outcome"] == "completed"
    assert final_by_id[8]["outcome"] == "completed"
    assert final_by_id[9]["outcome"] == "no_progress"
    assert final_by_id[10]["outcome"] == "source_unchecked"
    assert final_by_id[5]["outcome"] == "failed"
    for cid in (6, 7, 8, 9, 10):
        assert "transient batch crash" not in str(final_by_id[cid].get("error") or "")

    # Unique final outcomes across all 12 courses:
    # completed: {1, 2, 6, 7, 8, 11} -> 6
    # failed: {5} -> 1
    # sourceUnchecked: {4, 10} -> 2
    # noProgress: {3, 4, 9, 10, 12} -> 5
    assert finished.status == "completed_with_errors"
    assert finished.current == pending_count
    assert finished.imported == 6
    assert finished.skipped == 5
    assert finished.errors == 1
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 6,
        "noProgress": 5,
        "failed": 1,
        "sourceUnchecked": 2,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_chunk_exception_replay_clears_error_status_when_all_failures_resolve(
    store, monkeypatch, smart
):
    """Replaying a crashed chunk that was the sole source of errors transitions status to completed with errors == 0."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = f"bulk-fix-chunk-crash-clear-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    crash_chunk_two = {"active": True}
    dispatched_chunks: list[list[int]] = []

    async def fake_batch(body, db):
        dispatched_chunks.append(list(body.ids))
        if body.ids == [6, 7, 8, 9, 10] and crash_chunk_two["active"]:
            raise RuntimeError("transient batch crash")
        out = []
        for cid in body.ids:
            if cid in {1, 2, 5, 6, 7, 8, 9, 11}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid == 4:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # First run: chunk 2 ([6..10]) crashes and is the sole source of failures.
    await scrape_tasks._async_bulk_fix(job_id)

    assert dispatched_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12]]
    async with store() as db:
        after_crash = await db.get(ScrapeRuntimeJob, job_id)
    crash_results = after_crash.approval_summary["results"]
    assert [item["id"] for item in crash_results] == expected_ids
    crash_by_id = {item["id"]: item for item in crash_results}
    for cid in (6, 7, 8, 9, 10):
        assert crash_by_id[cid]["ok"] is False
        assert crash_by_id[cid]["outcome"] == "failed"
        assert crash_by_id[cid]["error"] == "transient batch crash"
    # Across the first run: completed={1,2,5,11} (4), failed={6,7,8,9,10} (5),
    # sourceUnchecked={4} (1), noProgress={3,4,12} (3).
    assert after_crash.status == "completed_with_errors"
    assert after_crash.current == pending_count
    assert after_crash.imported == 4
    assert after_crash.skipped == 3
    assert after_crash.errors == 5
    assert after_crash.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 4,
        "noProgress": 3,
        "failed": 5,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
    }

    # Rewind to chunk 2 (offset=5) and replay cleanly with every course succeeding.
    crash_chunk_two["active"] = False
    dispatched_chunks.clear()
    async with store() as db:
        job_to_resume = await db.get(ScrapeRuntimeJob, job_id)
        job_to_resume.status = "queued"
        job_to_resume.current = 5
        job_to_resume.completed_at = None
        await db.commit()

    await scrape_tasks._async_bulk_fix(job_id)

    assert dispatched_chunks == [[6, 7, 8, 9, 10], [11, 12]]
    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    final_results = finished.approval_summary["results"]
    assert [item["id"] for item in final_results] == expected_ids
    final_by_id = {item["id"]: item for item in final_results}
    for cid in (6, 7, 8, 9):
        assert final_by_id[cid]["ok"] is True
        assert final_by_id[cid]["outcome"] == "completed"
        assert "transient batch crash" not in str(final_by_id[cid].get("error") or "")
    assert final_by_id[10]["ok"] is True
    assert final_by_id[10]["outcome"] == "no_progress"
    assert "transient batch crash" not in str(final_by_id[10].get("error") or "")

    # Unique final outcomes across all 12 courses:
    # completed: {1, 2, 5, 6, 7, 8, 9, 11} -> 8
    # failed: {} -> 0
    # sourceUnchecked: {4} -> 1
    # noProgress: {3, 4, 10, 12} -> 4
    assert finished.status == "completed"
    assert finished.current == pending_count
    assert finished.imported == 8
    assert finished.skipped == 4
    assert finished.errors == 0
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 8,
        "noProgress": 4,
        "failed": 0,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
async def test_malformed_legacy_results_handled_safely_on_resume(store, monkeypatch):
    """Resuming _async_bulk_fix tolerates missing/non-int IDs and missing outcome keys without crashing."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 7
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = "bulk-fix-malformed-legacy-1"
    legacy_results = [
        # Malformed entries: missing id, non-integer string id, unconvertible id, None id,
        # and non-dict element — all lacking an explicit outcome key.
        {"ok": False, "error": "Legacy worker error without id"},
        {"id": "not-an-int", "ok": True, "updated_fields": ["english_requirements"]},
        {"id": ["bad-id"], "ok": True, "refreshed_evidence_fields": ["english_requirements"]},
        {"id": None, "ok": True},
        "corrupt-non-dict-entry",
        # Normal course IDs (1..5), including legacy entries without an outcome key.
        {"id": 1, "ok": True, "updated_fields": ["english_requirements"]},
        {"id": 2, "ok": False, "error": "Legacy 500 without outcome"},
        {"id": 3, "ok": True, "updated_fields": [], "refreshed_evidence_fields": []},
        {"id": 4, "ok": False, "outcome": "source_unchecked", "source_unchecked": True},
        {"id": 5, "ok": True, "outcome": "completed", "updated_fields": ["english_requirements"]},
    ]
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=5,
            imported=99,
            skipped=88,
            errors=77,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": True,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": True,
                "counts": {
                    "queued": 2,
                    "running": 0,
                    "completed": 99,
                    "noProgress": 88,
                    "failed": 77,
                    "sourceUnchecked": 10,
                },
                "results": legacy_results,
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    resumed_chunks = []

    async def fake_smart_batch(body, db):
        resumed_chunks.append(body)
        out = []
        for cid in body.ids:
            if cid == 6:
                out.append({
                    "id": cid,
                    "ok": True,
                    "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            else:
                out.append({
                    "id": cid,
                    "ok": True,
                    "attempted": True,
                    "updated_fields": [],
                    "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def no_plain_reextract(*args, **kwargs):
        raise AssertionError("Smart bulk fix should dispatch through run_smart_batch")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", no_plain_reextract)

    await scrape_tasks._async_bulk_fix(job_id)

    # Only the remaining tail (IDs 6..7) should be dispatched on resume.
    assert [cid for chunk in resumed_chunks for cid in chunk.ids] == [6, 7]

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
    results = finished.approval_summary["results"]
    assert all(isinstance(item, dict) for item in results)
    assert len(results) == 11

    normal_ids = [
        item["id"]
        for item in results
        if isinstance(item.get("id"), int) and item["id"] > 0
    ]
    assert normal_ids == expected_ids

    # Expected counts across all 11 dict entries (4 malformed legacy + 7 normal):
    # completed: "not-an-int", ["bad-id"], 1, 5, 6 -> 5
    # failed: missing-id, 2 -> 2
    # sourceUnchecked: 4 -> 1 (also counted in noProgress)
    # noProgress: None-id, 3, 4, 7 -> 4
    assert finished.status == "completed_with_errors"
    assert finished.current == pending_count
    assert finished.imported == 5
    assert finished.skipped == 4
    assert finished.errors == 2
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 5,
        "noProgress": 4,
        "failed": 2,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_stop_requested_during_crashed_chunk_halts_cleanly(
    store, monkeypatch, smart
):
    """A stop request written during a crashing batch is still observed after rollback and halts remaining chunks."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_6_before = await db.get(ScrapedCourse, 6)
        original_ielts_6 = course_6_before.ielts_overall

    job_id = f"bulk-fix-crash-stop-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    dispatched_chunks: list[list[int]] = []

    async def fake_batch(body, db):
        dispatched_chunks.append(list(body.ids))
        if body.ids == [6, 7, 8, 9, 10]:
            # Simulate uncommitted in-batch work that must be rolled back on crash.
            course_6 = await db.get(ScrapedCourse, 6)
            course_6.ielts_overall = 9.0
            await db.flush()
            # Simulate a concurrent user stop request committed from another session.
            async with store() as stop_db:
                stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                stop_job.stop_requested = True
                await stop_db.commit()
            raise RuntimeError("batch crash while stopping")
        out = []
        for cid in body.ids:
            if cid in {1, 2, 5}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid == 4:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    await scrape_tasks._async_bulk_fix(job_id)

    # Chunk 3 ([11, 12]) must not be dispatched after stop_requested was set during chunk 2's crash.
    assert dispatched_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]

    async with store() as db:
        stopped = await db.get(ScrapeRuntimeJob, job_id)
        course_6_after = await db.get(ScrapedCourse, 6)

    # Uncommitted work from the crashed chunk was rolled back.
    assert course_6_after.ielts_overall == original_ielts_6

    results = stopped.approval_summary["results"]
    assert [item["id"] for item in results] == list(range(1, 11))
    by_id = {item["id"]: item for item in results}
    for cid in (6, 7, 8, 9, 10):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "batch crash while stopping"

    # Chunk 1: completed={1,2,5} (3), sourceUnchecked={4} (1), noProgress={3,4} (2).
    # Chunk 2 (crashed): failed={6,7,8,9,10} (5). Remaining: {11,12} (2).
    assert stopped.status == "stopped"
    assert stopped.stop_requested is True
    assert stopped.completed_at is not None
    assert stopped.error_message == "Stopped by user"
    assert stopped.current == 10
    assert stopped.imported == 3
    assert stopped.skipped == 2
    assert stopped.errors == 5
    assert stopped.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 2,
        "failed": 5,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_stop_requested_during_final_crashed_chunk_marks_stopped(
    store, monkeypatch, smart
):
    """A stop request written during a crashing final batch marks the job stopped with remaining == 0."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 7
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_6_before = await db.get(ScrapedCourse, 6)
        original_ielts_6 = course_6_before.ielts_overall

    job_id = f"bulk-fix-final-crash-stop-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    dispatched_chunks: list[list[int]] = []

    async def fake_batch(body, db):
        dispatched_chunks.append(list(body.ids))
        if body.ids == [6, 7]:
            # Simulate uncommitted in-batch work that must be rolled back on crash.
            course_6 = await db.get(ScrapedCourse, 6)
            course_6.ielts_overall = 9.0
            await db.flush()
            # Simulate a concurrent user stop request committed from another session.
            async with store() as stop_db:
                stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                stop_job.stop_requested = True
                await stop_db.commit()
            raise RuntimeError("final batch crash while stopping")
        out = []
        for cid in body.ids:
            if cid in {1, 2, 5}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid == 4:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    await scrape_tasks._async_bulk_fix(job_id)

    # Both chunks ran, with chunk 2 ([6, 7]) being the final chunk.
    assert dispatched_chunks == [[1, 2, 3, 4, 5], [6, 7]]

    async with store() as db:
        stopped = await db.get(ScrapeRuntimeJob, job_id)
        course_6_after = await db.get(ScrapedCourse, 6)

    # Uncommitted work from the crashing final chunk was rolled back.
    assert course_6_after.ielts_overall == original_ielts_6

    results = stopped.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids
    by_id = {item["id"]: item for item in results}
    for cid in (6, 7):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "final batch crash while stopping"

    # Post-loop acknowledge_stop() must mark the job stopped (not completed_with_errors)
    # with remaining == 0 and matching DB and approval_summary counts.
    assert stopped.status == "stopped"
    assert stopped.stop_requested is True
    assert stopped.completed_at is not None
    assert stopped.error_message == "Stopped by user"
    assert stopped.current == 7
    assert stopped.imported == 3
    assert stopped.skipped == 2
    assert stopped.errors == 2
    assert stopped.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 2,
        "failed": 2,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_resume_after_stop_during_crashed_chunk_finishes_remaining_courses(
    store, monkeypatch, smart
):
    """Re-queuing a job stopped during a crashing chunk dispatches only remaining courses and keeps counts exact."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 17
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_6_before = await db.get(ScrapedCourse, 6)
        original_ielts_6 = course_6_before.ielts_overall

    job_id = f"bulk-fix-crash-stop-resume-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"
    first_run_chunks: list[list[int]] = []
    resumed_run_bodies = []

    async def fake_batch(body, db):
        if phase == "first":
            first_run_chunks.append(list(body.ids))
            if body.ids == [6, 7, 8, 9, 10]:
                # Simulate uncommitted in-batch work that must be rolled back on crash.
                course_6 = await db.get(ScrapedCourse, 6)
                course_6.ielts_overall = 9.0
                await db.flush()
                # Simulate a concurrent user stop request committed from another session.
                async with store() as stop_db:
                    stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                    stop_job.stop_requested = True
                    await stop_db.commit()
                raise RuntimeError("batch crash while stopping")
        else:
            resumed_run_bodies.append(body)

        out = []
        for cid in body.ids:
            if cid in {1, 2, 5, 11, 12, 15, 16}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid in {4, 13, 17}:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # First run: chunk 1 succeeds, chunk 2 crashes while stop_requested is set, tail stays unprocessed.
    await scrape_tasks._async_bulk_fix(job_id)

    assert first_run_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]

    async with store() as db:
        stopped = await db.get(ScrapeRuntimeJob, job_id)
        course_6_after = await db.get(ScrapedCourse, 6)

    assert course_6_after.ielts_overall == original_ielts_6
    assert stopped.status == "stopped"
    assert stopped.stop_requested is True
    assert stopped.completed_at is not None
    assert stopped.error_message == "Stopped by user"
    assert stopped.current == 10
    assert stopped.imported == 3
    assert stopped.skipped == 2
    assert stopped.errors == 5
    assert stopped.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 2,
        "failed": 5,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 7,
    }

    # Re-queue the stopped job at its persisted offset (current=10) and resume _async_bulk_fix.
    async with store() as db:
        requeued = await db.get(ScrapeRuntimeJob, job_id)
        requeued.status = "queued"
        requeued.stop_requested = False
        requeued.completed_at = None
        requeued.error_message = None
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    # Resumed run must dispatch ONLY the unprocessed tail ([11..15], [16..17]) with identical options.
    assert [list(body.ids) for body in resumed_run_bodies] == [
        [11, 12, 13, 14, 15],
        [16, 17],
    ]
    for body in resumed_run_bodies:
        assert body.university_id == 1
        assert body.target_fields == ["english_requirements"]
        assert body.force_fields == ["english_requirements"]
        assert body.force_reasons == {"english_requirements": "Staff requested English recheck"}
        assert body.missing_only_fields == []
        assert body.smart is smart

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)

    # All 17 courses appear exactly once in order, preserving chunk 2's crashed failures.
    results = finished.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids
    by_id = {item["id"]: item for item in results}
    for cid in (6, 7, 8, 9, 10):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "batch crash while stopping"
    for cid in (1, 2, 5, 11, 12, 15, 16):
        assert by_id[cid]["outcome"] == "completed"
    for cid in (4, 13, 17):
        assert by_id[cid]["outcome"] == "source_unchecked"
    for cid in (3, 14):
        assert by_id[cid]["outcome"] == "no_progress"

    # Chunk 1: completed=3, noProgress=2 (1 sourceUnchecked).
    # Chunk 2 (crashed): failed=5.
    # Chunks 3-4 (resumed): completed=4, noProgress=3 (2 sourceUnchecked).
    # Totals: completed=7, noProgress=5, failed=5, sourceUnchecked=3.
    assert finished.status == "completed_with_errors"
    assert finished.stop_requested is False
    assert finished.completed_at is not None
    assert finished.error_message is None
    assert finished.current == pending_count
    assert finished.imported == 7
    assert finished.skipped == 5
    assert finished.errors == 5
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 7,
        "noProgress": 5,
        "failed": 5,
        "sourceUnchecked": 3,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_repeated_crash_stop_resume_cycles_preserve_failures_and_counts(
    store, monkeypatch, smart
):
    """Repeated crash-stop-resume cycles dispatch only unprocessed tails and keep prior failures and counts exact."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 27
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_6_before = await db.get(ScrapedCourse, 6)
        course_16_before = await db.get(ScrapedCourse, 16)
        original_ielts_6 = course_6_before.ielts_overall
        original_ielts_16 = course_16_before.ielts_overall

    job_id = f"bulk-fix-repeated-crash-stop-resume-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "smart": smart,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"
    first_run_chunks: list[list[int]] = []
    second_run_bodies = []
    third_run_bodies = []

    async def fake_batch(body, db):
        if phase == "first":
            first_run_chunks.append(list(body.ids))
            if body.ids == [6, 7, 8, 9, 10]:
                # Simulate uncommitted in-batch work that must be rolled back on crash.
                course_6 = await db.get(ScrapedCourse, 6)
                course_6.ielts_overall = 9.0
                await db.flush()
                # Simulate a concurrent user stop request committed from another session.
                async with store() as stop_db:
                    stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                    stop_job.stop_requested = True
                    await stop_db.commit()
                raise RuntimeError("first batch crash while stopping")
        elif phase == "second":
            second_run_bodies.append(body)
            if body.ids == [16, 17, 18, 19, 20]:
                # Simulate uncommitted in-batch work that must be rolled back on the second crash.
                course_16 = await db.get(ScrapedCourse, 16)
                course_16.ielts_overall = 8.5
                await db.flush()
                async with store() as stop_db:
                    stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                    stop_job.stop_requested = True
                    await stop_db.commit()
                raise RuntimeError("second batch crash while stopping")
        else:
            third_run_bodies.append(body)

        out = []
        for cid in body.ids:
            if cid in {1, 2, 5, 11, 12, 15, 21, 22, 25, 26}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid in {4, 13, 23, 27}:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # Run 1: chunk 1 succeeds, chunk 2 crashes while stop_requested is set; remaining 17 stay queued.
    await scrape_tasks._async_bulk_fix(job_id)

    assert first_run_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]

    async with store() as db:
        stopped_1 = await db.get(ScrapeRuntimeJob, job_id)
        course_6_after = await db.get(ScrapedCourse, 6)

    assert course_6_after.ielts_overall == original_ielts_6
    assert stopped_1.status == "stopped"
    assert stopped_1.stop_requested is True
    assert stopped_1.completed_at is not None
    assert stopped_1.error_message == "Stopped by user"
    assert stopped_1.current == 10
    assert stopped_1.imported == 3
    assert stopped_1.skipped == 2
    assert stopped_1.errors == 5
    assert stopped_1.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 2,
        "failed": 5,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 17,
    }
    assert [item["id"] for item in stopped_1.approval_summary["results"]] == list(range(1, 11))

    # Re-queue at current=10 and run 2: chunk 3 succeeds, chunk 4 crashes while stop_requested is set.
    async with store() as db:
        requeued_1 = await db.get(ScrapeRuntimeJob, job_id)
        requeued_1.status = "queued"
        requeued_1.stop_requested = False
        requeued_1.completed_at = None
        requeued_1.error_message = None
        await db.commit()

    phase = "second"
    await scrape_tasks._async_bulk_fix(job_id)

    # Run 2 must dispatch only chunks 3 and 4 from the unprocessed tail, then stop before chunk 5.
    assert [list(body.ids) for body in second_run_bodies] == [
        [11, 12, 13, 14, 15],
        [16, 17, 18, 19, 20],
    ]
    for body in second_run_bodies:
        assert body.university_id == 1
        assert body.target_fields == ["english_requirements"]
        assert body.force_fields == ["english_requirements"]
        assert body.force_reasons == {"english_requirements": "Staff requested English recheck"}
        assert body.missing_only_fields == []
        assert body.smart is smart

    async with store() as db:
        stopped_2 = await db.get(ScrapeRuntimeJob, job_id)
        course_16_after = await db.get(ScrapedCourse, 16)

    assert course_16_after.ielts_overall == original_ielts_16
    assert stopped_2.status == "stopped"
    assert stopped_2.stop_requested is True
    assert stopped_2.completed_at is not None
    assert stopped_2.error_message == "Stopped by user"
    assert stopped_2.current == 20
    assert stopped_2.imported == 6
    assert stopped_2.skipped == 4
    assert stopped_2.errors == 10
    assert stopped_2.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 6,
        "noProgress": 4,
        "failed": 10,
        "sourceUnchecked": 2,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 7,
    }
    mid_results = stopped_2.approval_summary["results"]
    assert [item["id"] for item in mid_results] == list(range(1, 21))
    mid_by_id = {item["id"]: item for item in mid_results}
    for cid in (6, 7, 8, 9, 10):
        assert mid_by_id[cid]["ok"] is False
        assert mid_by_id[cid]["outcome"] == "failed"
        assert mid_by_id[cid]["error"] == "first batch crash while stopping"
    for cid in (16, 17, 18, 19, 20):
        assert mid_by_id[cid]["ok"] is False
        assert mid_by_id[cid]["outcome"] == "failed"
        assert mid_by_id[cid]["error"] == "second batch crash while stopping"

    # Re-queue at current=20 and run 3: finish remaining tail ([21..25], [26..27]).
    async with store() as db:
        requeued_2 = await db.get(ScrapeRuntimeJob, job_id)
        requeued_2.status = "queued"
        requeued_2.stop_requested = False
        requeued_2.completed_at = None
        requeued_2.error_message = None
        await db.commit()

    phase = "third"
    await scrape_tasks._async_bulk_fix(job_id)

    assert [list(body.ids) for body in third_run_bodies] == [
        [21, 22, 23, 24, 25],
        [26, 27],
    ]
    for body in third_run_bodies:
        assert body.university_id == 1
        assert body.target_fields == ["english_requirements"]
        assert body.force_fields == ["english_requirements"]
        assert body.force_reasons == {"english_requirements": "Staff requested English recheck"}
        assert body.missing_only_fields == []
        assert body.smart is smart

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)

    # All 27 courses appear exactly once in order, preserving both crashed chunks' failed entries.
    results = finished.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids
    by_id = {item["id"]: item for item in results}
    for cid in (6, 7, 8, 9, 10):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "first batch crash while stopping"
    for cid in (16, 17, 18, 19, 20):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "second batch crash while stopping"
    for cid in (1, 2, 5, 11, 12, 15, 21, 22, 25, 26):
        assert by_id[cid]["outcome"] == "completed"
    for cid in (4, 13, 23, 27):
        assert by_id[cid]["outcome"] == "source_unchecked"
    for cid in (3, 14, 24):
        assert by_id[cid]["outcome"] == "no_progress"

    # Chunk 1: completed=3, noProgress=2 (1 sourceUnchecked).
    # Chunk 2 (crashed in run 1): failed=5.
    # Chunk 3 (resumed run 2): completed=3, noProgress=2 (1 sourceUnchecked).
    # Chunk 4 (crashed in run 2): failed=5.
    # Chunks 5-6 (resumed run 3): completed=4, noProgress=3 (2 sourceUnchecked).
    # Totals: completed=10, noProgress=7, failed=10, sourceUnchecked=4.
    assert finished.status == "completed_with_errors"
    assert finished.stop_requested is False
    assert finished.completed_at is not None
    assert finished.error_message is None
    assert finished.current == pending_count
    assert finished.imported == 10
    assert finished.skipped == 7
    assert finished.errors == 10
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 10,
        "noProgress": 7,
        "failed": 10,
        "sourceUnchecked": 4,
        "alreadyResolved": 0,
        "skipped": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_worker_cancelled_mid_batch_after_prior_crash_resumes_cleanly(
    store, monkeypatch, smart
):
    """Mid-batch asyncio.CancelledError on a resumed bulk fix preserves prior crash failures, offset, and exact counts."""
    import asyncio
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 27
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_6_before = await db.get(ScrapedCourse, 6)
        course_16_before = await db.get(ScrapedCourse, 16)
        original_ielts_6 = course_6_before.ielts_overall
        original_ielts_16 = course_16_before.ielts_overall

    job_id = f"bulk-fix-crash-then-cancelled-resume-{'smart' if smart else 'plain'}"
    expected_metadata = {
        "sourceJobId": "source",
        "targetFields": ["english_requirements"],
        "forceFields": ["english_requirements"],
        "smart": smart,
    }
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                **expected_metadata,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"
    first_run_chunks: list[list[int]] = []
    second_run_bodies = []
    third_run_bodies = []

    completed_ids = {1, 2, 5, 11, 12, 15, 16, 17, 20, 21, 22, 25, 26}
    source_unchecked_ids = {4, 13, 18, 23, 27}

    async def fake_batch(body, db):
        if phase == "first":
            first_run_chunks.append(list(body.ids))
            if body.ids == [6, 7, 8, 9, 10]:
                # Simulate uncommitted in-batch work that must be rolled back on crash.
                course_6 = await db.get(ScrapedCourse, 6)
                course_6.ielts_overall = 9.0
                await db.flush()
                async with store() as stop_db:
                    stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                    stop_job.stop_requested = True
                    await stop_db.commit()
                raise RuntimeError("chunk 2 crash before resume")
        elif phase == "second":
            second_run_bodies.append(body)
            if body.ids == [16, 17, 18, 19, 20]:
                # Simulate uncommitted in-batch work that must be rolled back on worker cancellation.
                course_16 = await db.get(ScrapedCourse, 16)
                course_16.ielts_overall = 8.5
                await db.flush()
                raise asyncio.CancelledError("Simulated worker termination mid-batch")
        else:
            third_run_bodies.append(body)

        out = []
        for cid in body.ids:
            if cid in completed_ids:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid in source_unchecked_ids:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # Run 1: chunk 1 succeeds, chunk 2 crashes into 5 failed entries while stop is requested.
    await scrape_tasks._async_bulk_fix(job_id)

    assert first_run_chunks == [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]]

    async with store() as db:
        stopped_1 = await db.get(ScrapeRuntimeJob, job_id)
        course_6_after = await db.get(ScrapedCourse, 6)

    assert course_6_after.ielts_overall == original_ielts_6
    assert stopped_1.status == "stopped"
    assert stopped_1.current == 10
    assert stopped_1.imported == 3
    assert stopped_1.skipped == 2
    assert stopped_1.errors == 5
    assert stopped_1.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 3,
        "noProgress": 2,
        "failed": 5,
        "sourceUnchecked": 1,
        "alreadyResolved": 0,
        "skipped": 0,
        "remaining": 17,
    }
    assert [item["id"] for item in stopped_1.approval_summary["results"]] == list(range(1, 11))

    # Re-queue at current=10 and run 2: chunk 3 succeeds, chunk 4 raises asyncio.CancelledError mid-batch.
    async with store() as db:
        requeued_1 = await db.get(ScrapeRuntimeJob, job_id)
        requeued_1.status = "queued"
        requeued_1.stop_requested = False
        requeued_1.completed_at = None
        requeued_1.error_message = None
        await db.commit()

    phase = "second"
    with pytest.raises(asyncio.CancelledError):
        await scrape_tasks._async_bulk_fix(job_id)

    assert [list(body.ids) for body in second_run_bodies] == [
        [11, 12, 13, 14, 15],
        [16, 17, 18, 19, 20],
    ]

    async with store() as db:
        cancelled = await db.get(ScrapeRuntimeJob, job_id)
        course_16_after = await db.get(ScrapedCourse, 16)

    assert course_16_after.ielts_overall == original_ielts_16
    assert cancelled.status == "running"
    assert cancelled.stop_requested is False
    assert cancelled.completed_at is None
    assert cancelled.error_message is None
    assert cancelled.current == 15
    assert cancelled.imported == 6
    assert cancelled.skipped == 4
    assert cancelled.errors == 5
    assert cancelled.approval_summary["counts"] == {
        "queued": 7,
        "running": 5,
        "completed": 6,
        "noProgress": 4,
        "failed": 5,
        "sourceUnchecked": 2,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    for key, value in expected_metadata.items():
        assert cancelled.approval_summary[key] == value
    mid_results = cancelled.approval_summary["results"]
    assert [item["id"] for item in mid_results] == list(range(1, 16))
    mid_by_id = {item["id"]: item for item in mid_results}
    for cid in (6, 7, 8, 9, 10):
        assert mid_by_id[cid]["ok"] is False
        assert mid_by_id[cid]["outcome"] == "failed"
        assert mid_by_id[cid]["error"] == "chunk 2 crash before resume"

    # Re-queue at persisted offset current=15 and run 3: finish only unprocessed tail ([16..27]).
    async with store() as db:
        requeued_2 = await db.get(ScrapeRuntimeJob, job_id)
        requeued_2.status = "queued"
        requeued_2.completed_at = None
        requeued_2.error_message = None
        await db.commit()

    phase = "third"
    await scrape_tasks._async_bulk_fix(job_id)

    assert [list(body.ids) for body in third_run_bodies] == [
        [16, 17, 18, 19, 20],
        [21, 22, 23, 24, 25],
        [26, 27],
    ]
    for body in third_run_bodies:
        assert body.university_id == 1
        assert body.target_fields == ["english_requirements"]
        assert body.force_fields == ["english_requirements"]
        assert body.force_reasons == {"english_requirements": "Staff requested English recheck"}
        assert body.missing_only_fields == []
        assert body.smart is smart

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)

    # All 27 courses appear exactly once in order, preserving chunk 2's failed entries without duplicates.
    results = finished.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids
    assert len({item["id"] for item in results}) == pending_count
    by_id = {item["id"]: item for item in results}
    for cid in (6, 7, 8, 9, 10):
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
        assert by_id[cid]["error"] == "chunk 2 crash before resume"
    for cid in completed_ids:
        assert by_id[cid]["outcome"] == "completed"
    for cid in source_unchecked_ids:
        assert by_id[cid]["outcome"] == "source_unchecked"
    for cid in (3, 14, 19, 24):
        assert by_id[cid]["outcome"] == "no_progress"

    # Totals: completed=13, noProgress=9 (4 plain + 5 sourceUnchecked), failed=5, sourceUnchecked=5.
    expected_counts = {
        "queued": 0,
        "running": 0,
        "completed": 13,
        "noProgress": 9,
        "failed": 5,
        "sourceUnchecked": 5,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    assert finished.status == "completed_with_errors"
    assert finished.stop_requested is False
    assert finished.completed_at is not None
    assert finished.error_message is None
    assert finished.current == pending_count
    assert finished.approval_summary["counts"] == expected_counts
    assert finished.imported == expected_counts["completed"]
    assert finished.skipped == expected_counts["noProgress"]
    assert finished.errors == expected_counts["failed"]
    for key, value in expected_metadata.items():
        assert finished.approval_summary[key] == value


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_preserves_approval_summary_metadata_across_chunks_stop_and_resume(
    store, monkeypatch, smart
):
    """_async_bulk_fix merges counts/results without dropping approval_summary metadata on chunk commits, stop, or completion."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    expected_metadata = {
        "sourceJobId": "source",
        "targetFields": ["english_requirements"],
        "forceFields": ["english_requirements"],
        "smart": smart,
        "auditNote": "keep-custom-metadata",
    }

    job_id = f"bulk-fix-summary-metadata-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                **expected_metadata,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    in_flight_summaries: list[dict] = []
    phase = "first"

    async def fake_batch(body, db):
        # Capture the persisted approval_summary written at chunk start (running > 0)
        # and after the previous chunk committed.
        async with store() as inspect_db:
            live_job = await inspect_db.get(ScrapeRuntimeJob, job_id)
            in_flight_summaries.append(dict(live_job.approval_summary or {}))

        if phase == "first" and body.ids == [1, 2, 3, 4, 5]:
            # Request stop during chunk 1 so chunk 1 commits and stop is acknowledged before chunk 2.
            async with store() as stop_db:
                stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                stop_job.stop_requested = True
                await stop_db.commit()

        return {
            "results": [
                {
                    "id": cid,
                    "ok": True,
                    "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                }
                for cid in body.ids
            ]
        }

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # First run: chunk 1 commits, then stop is acknowledged before chunk 2.
    await scrape_tasks._async_bulk_fix(job_id)

    assert len(in_flight_summaries) == 1
    for key, value in expected_metadata.items():
        assert in_flight_summaries[0][key] == value
    assert in_flight_summaries[0]["counts"]["running"] == 5

    async with store() as db:
        stopped = await db.get(ScrapeRuntimeJob, job_id)

    assert stopped.status == "stopped"
    for key, value in expected_metadata.items():
        assert stopped.approval_summary[key] == value
    assert stopped.approval_summary["counts"]["completed"] == 5
    assert stopped.approval_summary["counts"]["remaining"] == 7

    # Resume and run remaining two chunks ([6..10], [11..12]) to completion.
    async with store() as db:
        requeued = await db.get(ScrapeRuntimeJob, job_id)
        requeued.status = "queued"
        requeued.stop_requested = False
        requeued.completed_at = None
        requeued.error_message = None
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    assert len(in_flight_summaries) == 3
    for snapshot in in_flight_summaries:
        for key, value in expected_metadata.items():
            assert snapshot[key] == value
    # Chunk 3 snapshot proves post-chunk-2 commit preserved metadata as well.
    assert in_flight_summaries[2]["counts"]["completed"] == 10
    assert in_flight_summaries[2]["counts"]["running"] == 2

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)

    assert finished.status == "completed"
    for key, value in expected_metadata.items():
        assert finished.approval_summary[key] == value
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": pending_count,
        "noProgress": 0,
        "failed": 0,
        "sourceUnchecked": 0,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    assert [item["id"] for item in finished.approval_summary["results"]] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_job_dict_aligns_no_progress_and_source_unchecked_across_crash_stop_resume(
    store, monkeypatch, smart
):
    """_bulk_fix_job_dict reports identical mutually exclusive noProgress and sourceUnchecked in smart and standard modes across crash/stop/resume."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 17
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = f"bulk-fix-serializer-counts-{'smart' if smart else 'plain'}"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"

    async def fake_batch(body, db):
        if phase == "first" and body.ids == [6, 7, 8, 9, 10]:
            async with store() as stop_db:
                stop_job = await stop_db.get(ScrapeRuntimeJob, job_id)
                stop_job.stop_requested = True
                await stop_db.commit()
            raise RuntimeError("chunk 2 crash during stop")

        out = []
        for cid in body.ids:
            if cid in {3, 14}:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                    "made_progress": False,
                })
            elif cid in {4, 13, 17}:
                out.append({
                    "id": cid, "ok": False, "attempted": True,
                    "source_unchecked": True, "reason_code": "source_timeout",
                    "error": "Official page check reached its time budget.",
                })
            elif cid == 15:
                out.append({
                    "id": cid, "ok": False, "attempted": True,
                    "error": "unexpected extractor error",
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # Run 1: chunk 1 (1..5) succeeds (3 completed, 1 no_progress, 1 source_unchecked),
    # chunk 2 (6..10) crashes into 5 failed entries while stop is requested, then stops.
    await scrape_tasks._async_bulk_fix(job_id)

    async with store() as db:
        stopped_view = await scrape.get_bulk_fix_job(job_id, db, {})

    assert stopped_view["smart"] is smart
    assert stopped_view["status"] == "stopped"
    assert stopped_view["processed"] == 10
    assert stopped_view["completed"] == 3
    assert stopped_view["noProgress"] == 1
    assert stopped_view["sourceUnchecked"] == 1
    assert stopped_view["failed"] == 5
    assert stopped_view["alreadyResolved"] == 0
    assert stopped_view["skipped"] == 0
    assert (
        stopped_view["completed"]
        + stopped_view["noProgress"]
        + stopped_view["alreadyResolved"]
        + stopped_view["skipped"]
        + stopped_view["failed"]
        + stopped_view["sourceUnchecked"]
    ) == stopped_view["processed"]

    # Resume and finish chunks 3-4 ([11..15], [16..17]).
    async with store() as db:
        requeued = await db.get(ScrapeRuntimeJob, job_id)
        requeued.status = "queued"
        requeued.stop_requested = False
        requeued.completed_at = None
        requeued.error_message = None
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    async with store() as db:
        finished_view = await scrape.get_bulk_fix_job(job_id, db, {})

    # Totals across all 17 courses:
    # completed: {1, 2, 5, 11, 12, 16} -> 6
    # noProgress: {3, 14} -> 2 (excludes source_unchecked)
    # sourceUnchecked: {4, 13, 17} -> 3
    # failed: {6, 7, 8, 9, 10, 15} -> 6
    assert finished_view["smart"] is smart
    assert finished_view["status"] == "completed_with_errors"
    assert finished_view["processed"] == 17
    assert finished_view["queued"] == 0
    assert finished_view["running"] == 0
    assert finished_view["completed"] == 6
    assert finished_view["noProgress"] == 2
    assert finished_view["sourceUnchecked"] == 3
    assert finished_view["failed"] == 6
    assert finished_view["alreadyResolved"] == 0
    assert finished_view["skipped"] == 0
    assert (
        finished_view["completed"]
        + finished_view["noProgress"]
        + finished_view["alreadyResolved"]
        + finished_view["skipped"]
        + finished_view["failed"]
        + finished_view["sourceUnchecked"]
    ) == finished_view["processed"]


@pytest.mark.parametrize("smart", [True, False])
def test_bulk_fix_job_dict_counts_only_fallback_preserves_source_unchecked_split(smart):
    """When results are absent (counts-only persisted state), _bulk_fix_job_dict still separates sourceUnchecked from noProgress in both modes."""
    from types import SimpleNamespace
    from app.routers.scrape import _bulk_fix_job_dict

    job = SimpleNamespace(
        runtime_job_id=f"counts-only-{'smart' if smart else 'plain'}",
        request_payload={"smart": smart, "targetFields": ["ielts_overall"]},
        approval_summary={
            "counts": {
                "queued": 2,
                "running": 0,
                "completed": 3,
                "noProgress": 5,
                "failed": 1,
                "sourceUnchecked": 2,
            },
            "results": [],
        },
        status="stopped",
        total_found=11,
        current=9,
        imported=3,
        skipped=5,
        errors=1,
        error_message="Stopped by user",
        created_at=None,
        completed_at=None,
    )
    view = _bulk_fix_job_dict(job)
    assert view["completed"] == 3
    assert view["noProgress"] == 3
    assert view["sourceUnchecked"] == 2
    assert view["failed"] == 1
    assert view["processed"] == 9
    assert view["attempted"] == 9
    assert view["notAttempted"] == 0
    assert view["attempted"] + view["notAttempted"] == view["processed"]
    assert (
        view["completed"]
        + view["noProgress"]
        + view["alreadyResolved"]
        + view["skipped"]
        + view["failed"]
        + view["sourceUnchecked"]
    ) == view["processed"]


def test_bulk_fix_job_dict_reads_persisted_already_resolved_and_skipped_with_results_fallback():
    """_bulk_fix_job_dict reads alreadyResolved and skipped from approval_summary.counts when present, and falls back to results when absent."""
    from types import SimpleNamespace
    from app.routers.scrape import _bulk_fix_job_dict

    counts_only_job = SimpleNamespace(
        runtime_job_id="counts-only-smart-split",
        request_payload={"smart": True, "targetFields": ["ielts_overall"]},
        approval_summary={
            "counts": {
                "queued": 2,
                "running": 0,
                "completed": 2,
                "noProgress": 6,
                "failed": 1,
                "sourceUnchecked": 1,
                "alreadyResolved": 2,
                "skipped": 1,
            },
            "results": [],
        },
        status="stopped",
        total_found=11,
        current=9,
        imported=2,
        skipped=6,
        errors=1,
        error_message="Stopped by user",
        created_at=None,
        completed_at=None,
    )
    view = _bulk_fix_job_dict(counts_only_job)
    assert view["completed"] == 2
    assert view["noProgress"] == 2
    assert view["alreadyResolved"] == 2
    assert view["skipped"] == 1
    assert view["sourceUnchecked"] == 1
    assert view["failed"] == 1
    assert view["processed"] == 9
    assert view["attempted"] == 6
    assert view["notAttempted"] == 3
    assert view["attempted"] + view["notAttempted"] == view["processed"]
    assert (
        view["completed"]
        + view["noProgress"]
        + view["alreadyResolved"]
        + view["skipped"]
        + view["failed"]
        + view["sourceUnchecked"]
    ) == view["processed"]

    legacy_results_job = SimpleNamespace(
        runtime_job_id="legacy-results-fallback",
        request_payload={"smart": True, "targetFields": ["ielts_overall"]},
        approval_summary={
            "counts": {
                "queued": 0,
                "running": 0,
                "completed": 1,
                "noProgress": 4,
                "failed": 0,
                "sourceUnchecked": 1,
            },
            "results": [
                {"id": 1, "ok": True, "attempted": True, "outcome": "completed"},
                {"id": 2, "ok": True, "attempted": False, "outcome": "already_resolved"},
                {"id": 3, "ok": True, "attempted": False, "outcome": "skipped"},
                {"id": 4, "ok": False, "attempted": True, "outcome": "source_unchecked"},
                {"id": 5, "ok": True, "attempted": True, "outcome": "no_progress"},
            ],
        },
        status="completed",
        total_found=5,
        current=5,
        imported=1,
        skipped=4,
        errors=0,
        error_message=None,
        created_at=None,
        completed_at=None,
    )
    legacy_view = _bulk_fix_job_dict(legacy_results_job)
    assert legacy_view["completed"] == 1
    assert legacy_view["noProgress"] == 1
    assert legacy_view["alreadyResolved"] == 1
    assert legacy_view["skipped"] == 1
    assert legacy_view["sourceUnchecked"] == 1
    assert legacy_view["failed"] == 0
    assert legacy_view["processed"] == 5
    assert legacy_view["attempted"] == 3
    assert legacy_view["notAttempted"] == 2
    assert legacy_view["attempted"] + legacy_view["notAttempted"] == legacy_view["processed"]
    assert (
        legacy_view["completed"]
        + legacy_view["noProgress"]
        + legacy_view["alreadyResolved"]
        + legacy_view["skipped"]
        + legacy_view["failed"]
        + legacy_view["sourceUnchecked"]
    ) == legacy_view["processed"]


@pytest.mark.asyncio
async def test_smart_bulk_fix_counts_only_resume_keeps_already_resolved_skipped_and_no_progress_separate(
    store, monkeypatch
):
    """Resuming a smart bulk-fix job from a counts-only snapshot preserves pre-resume alreadyResolved, skipped, sourceUnchecked, and noProgress."""
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 10
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    job_id = "bulk-fix-smart-counts-only-resume"
    async with store() as db:
        # Simulate a smart job paused after chunk 1 (ids 1..5) with a counts-only
        # snapshot (empty results): 1 completed, 1 no_progress, 1 already_resolved,
        # 1 skipped, 1 source_unchecked (aggregate noProgress = 4).
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=5,
            imported=1,
            skipped=4,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": [],
                "forceReasons": {},
                "missingOnlyFields": [],
                "smart": True,
            },
            approval_summary={
                "counts": {
                    "queued": 5,
                    "running": 0,
                    "completed": 1,
                    "noProgress": 4,
                    "failed": 0,
                    "sourceUnchecked": 1,
                    "alreadyResolved": 1,
                    "skipped": 1,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    seen_chunks: list[list[int]] = []

    async def fake_smart_batch(body, db):
        seen_chunks.append(list(body.ids))
        return {
            "results": [
                {
                    "id": 6, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                },
                {
                    "id": 7, "ok": True, "attempted": False,
                    "reason_code": "already_resolved",
                },
                {
                    "id": 8, "ok": True, "attempted": False,
                    "reason_code": "missing_official_url",
                },
                {
                    "id": 9, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                    "made_progress": False,
                },
                {
                    "id": 10, "ok": False, "attempted": True,
                    "source_unchecked": True, "reason_code": "source_timeout",
                    "error": "Official page check reached its time budget.",
                },
            ]
        }

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Standard re_extract_staged should not be called for smart jobs")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(smart_fix, "run_smart_batch", fake_smart_batch)
    monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)

    await scrape_tasks._async_bulk_fix(job_id)

    assert seen_chunks == [[6, 7, 8, 9, 10]]

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
        view = await scrape.get_bulk_fix_job(job_id, db, {})

    assert finished.status == "completed"
    assert finished.current == 10
    assert finished.imported == 2
    assert finished.skipped == 8
    assert finished.errors == 0
    assert [item["id"] for item in finished.approval_summary["results"]] == [6, 7, 8, 9, 10]
    assert finished.approval_summary["counts"] == {
        "queued": 0,
        "running": 0,
        "completed": 2,
        "noProgress": 8,
        "failed": 0,
        "sourceUnchecked": 2,
        "alreadyResolved": 2,
        "skipped": 2,
    }

    assert view["smart"] is True
    assert view["status"] == "completed"
    assert view["processed"] == 10
    assert view["completed"] == 2
    assert view["noProgress"] == 2
    assert view["alreadyResolved"] == 2
    assert view["skipped"] == 2
    assert view["sourceUnchecked"] == 2
    assert view["failed"] == 0
    assert view["attempted"] == 6
    assert view["notAttempted"] == 4
    assert view["attempted"] + view["notAttempted"] == view["processed"]
    assert (
        view["completed"]
        + view["noProgress"]
        + view["alreadyResolved"]
        + view["skipped"]
        + view["failed"]
        + view["sourceUnchecked"]
    ) == view["processed"]


def test_bulk_fix_job_dict_smart_attempted_and_not_attempted_after_counts_only_resumes():
    """_bulk_fix_job_dict keeps attempted + notAttempted == processed for counts-only snapshots, partial-results resumes, and full results."""
    from types import SimpleNamespace
    from app.routers.scrape import _bulk_fix_job_dict

    def _make_job(*, job_id: str, total: int, current: int, counts: dict, results: list[dict]):
        return SimpleNamespace(
            runtime_job_id=job_id,
            request_payload={"smart": True, "targetFields": ["ielts_overall"]},
            approval_summary={"counts": counts, "results": results},
            status="completed" if current == total else "stopped",
            total_found=total,
            current=current,
            imported=counts.get("completed", 0),
            skipped=counts.get("noProgress", 0),
            errors=counts.get("failed", 0),
            error_message=None,
            created_at=None,
            completed_at=None,
        )

    # 1. Partial-results resumed smart job where post-resume results include an
    # unattempted failure (e.g. course_not_found) in addition to already_resolved/skipped.
    partial_resume_job = _make_job(
        job_id="smart-partial-resume-with-unattempted-failure",
        total=10,
        current=10,
        counts={
            "queued": 0,
            "running": 0,
            "completed": 2,
            "noProgress": 7,
            "failed": 1,
            "sourceUnchecked": 1,
            "alreadyResolved": 2,
            "skipped": 2,
        },
        results=[
            {"id": 6, "ok": True, "attempted": True, "outcome": "completed"},
            {"id": 7, "ok": True, "attempted": False, "outcome": "already_resolved"},
            {"id": 8, "ok": True, "attempted": False, "outcome": "skipped"},
            {"id": 9, "ok": True, "attempted": True, "outcome": "no_progress"},
            {"id": 10, "ok": False, "attempted": False, "outcome": "failed"},
        ],
    )
    partial_view = _bulk_fix_job_dict(partial_resume_job)
    assert partial_view["processed"] == 10
    assert partial_view["notAttempted"] == 5  # 2 alreadyResolved + 2 skipped + 1 unattempted failed
    assert partial_view["attempted"] == 5
    assert partial_view["attempted"] + partial_view["notAttempted"] == partial_view["processed"]

    # 2. Counts-only smart snapshot with explicit persisted attempted/notAttempted counters.
    explicit_counts_job = _make_job(
        job_id="smart-counts-only-explicit-attempted",
        total=8,
        current=6,
        counts={
            "queued": 2,
            "running": 0,
            "completed": 1,
            "noProgress": 3,
            "failed": 2,
            "sourceUnchecked": 1,
            "alreadyResolved": 1,
            "skipped": 0,
            "attempted": 4,
            "notAttempted": 2,
        },
        results=[],
    )
    explicit_view = _bulk_fix_job_dict(explicit_counts_job)
    assert explicit_view["processed"] == 6
    assert explicit_view["attempted"] == 4
    assert explicit_view["notAttempted"] == 2
    assert explicit_view["attempted"] + explicit_view["notAttempted"] == explicit_view["processed"]

    # 3. Full-results smart job falls back to exact per-result attempted flags.
    full_results_job = _make_job(
        job_id="smart-full-results-fallback",
        total=4,
        current=4,
        counts={
            "queued": 0,
            "running": 0,
            "completed": 1,
            "noProgress": 2,
            "failed": 1,
            "sourceUnchecked": 1,
            "alreadyResolved": 1,
            "skipped": 0,
        },
        results=[
            {"id": 1, "ok": True, "attempted": True, "outcome": "completed"},
            {"id": 2, "ok": True, "attempted": False, "outcome": "already_resolved"},
            {"id": 3, "ok": False, "attempted": False, "outcome": "source_unchecked"},
            {"id": 4, "ok": False, "attempted": False, "outcome": "failed"},
        ],
    )
    full_view = _bulk_fix_job_dict(full_results_job)
    assert full_view["processed"] == 4
    assert full_view["attempted"] == 1
    assert full_view["notAttempted"] == 3
    assert full_view["attempted"] + full_view["notAttempted"] == full_view["processed"]


@pytest.mark.asyncio
async def test_bulk_fix_task_marks_job_failed_on_worker_cancellation(store, monkeypatch):
    """asyncio.CancelledError inside bulk_fix_staged_courses marks the job failed instead of leaving it running."""
    import asyncio
    from contextlib import asynccontextmanager
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    job_id = "bulk-fix-worker-cancelled"
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=1,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": [1],
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": [],
                "forceReasons": {},
                "missingOnlyFields": [],
                "smart": True,
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    async def cancelled_batch(body, db):
        raise asyncio.CancelledError("Simulated worker cancellation")

    requeue_calls: list[bool] = []
    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    monkeypatch.setattr(scrape_tasks, "_sync_dispose", lambda: None)
    monkeypatch.setattr(scrape_tasks, "_immediate_requeue_hook", lambda: requeue_calls.append(True))
    monkeypatch.setattr(smart_fix, "run_smart_batch", cancelled_batch)

    result = await asyncio.to_thread(scrape_tasks.bulk_fix_staged_courses.run, job_id)

    assert result == {
        "ok": False,
        "id": job_id,
        "error": "BaseException: Simulated worker cancellation",
    }
    assert requeue_calls == [True]

    async with store() as db:
        job = await db.get(ScrapeRuntimeJob, job_id)

    assert job is not None
    assert job.status == "failed"
    assert job.completed_at is not None
    assert job.error_message == "Scraping failed: BaseException: Simulated worker cancellation"


@pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt])
def test_bulk_fix_task_reraises_shutdown_signals(monkeypatch, exc_type):
    """SystemExit and KeyboardInterrupt must still propagate so Celery can shut down cleanly."""
    from app.tasks import scrape_tasks

    async def raise_shutdown(runtime_job_id: str) -> None:
        raise exc_type(1)

    mark_failed_calls: list[tuple[str, str]] = []

    async def fake_mark_failed(runtime_job_id: str, err: str) -> None:
        mark_failed_calls.append((runtime_job_id, err))

    requeue_calls: list[bool] = []
    monkeypatch.setattr(scrape_tasks, "_sync_dispose", lambda: None)
    monkeypatch.setattr(scrape_tasks, "_async_bulk_fix", raise_shutdown)
    monkeypatch.setattr(scrape_tasks, "_mark_failed", fake_mark_failed)
    monkeypatch.setattr(scrape_tasks, "_immediate_requeue_hook", lambda: requeue_calls.append(True))

    with pytest.raises(exc_type):
        scrape_tasks.bulk_fix_staged_courses.run("bulk-fix-shutdown-signal")

    assert mark_failed_calls == []
    assert requeue_calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("smart", [True, False])
async def test_bulk_fix_worker_cancelled_during_first_chunk_resumes_cleanly(
    store, monkeypatch, smart
):
    """asyncio.CancelledError on chunk 1 (offset 0) rolls back uncommitted writes and resumes cleanly from empty results."""
    import asyncio
    from contextlib import asynccontextmanager
    from app.routers import scrape
    from app.services.scraper import smart_fix
    from app.tasks import scrape_tasks

    pending_count = 12
    expected_ids = list(range(1, pending_count + 1))
    await seed_many(store, pending_count)

    async with store() as db:
        course_1_before = await db.get(ScrapedCourse, 1)
        original_ielts_1 = course_1_before.ielts_overall

    job_id = f"bulk-fix-first-chunk-cancelled-resume-{'smart' if smart else 'plain'}"
    expected_metadata = {
        "sourceJobId": "source",
        "targetFields": ["english_requirements"],
        "forceFields": ["english_requirements"],
        "smart": smart,
    }
    async with store() as db:
        db.add(ScrapeRuntimeJob(
            runtime_job_id=job_id,
            university_id=1,
            university_name="Example University",
            url="https://www.example.edu",
            job_type="bulk_fix",
            status="queued",
            total_found=pending_count,
            current=0,
            imported=0,
            skipped=0,
            errors=0,
            request_payload={
                "courseIds": expected_ids,
                "sourceJobId": "source",
                "targetFields": ["english_requirements"],
                "forceFields": ["english_requirements"],
                "forceReasons": {"english_requirements": "Staff requested English recheck"},
                "missingOnlyFields": [],
                "smart": smart,
            },
            approval_summary={
                **expected_metadata,
                "counts": {
                    "queued": pending_count,
                    "running": 0,
                    "completed": 0,
                    "noProgress": 0,
                    "failed": 0,
                    "sourceUnchecked": 0,
                    "alreadyResolved": 0,
                    "skipped": 0,
                },
                "results": [],
            },
        ))
        await db.commit()

    @asynccontextmanager
    async def noop_resources(**kwargs):
        yield

    phase = "first"
    first_run_chunks: list[list[int]] = []
    resumed_run_bodies = []

    completed_ids = {1, 2, 6, 7, 11}
    source_unchecked_ids = {3, 12}
    failed_ids = {4}
    already_resolved_ids = {5}
    skipped_ids = {8}

    async def fake_batch(body, db):
        if phase == "first":
            first_run_chunks.append(list(body.ids))
            # Flush an uncommitted DB write before worker cancellation on chunk 1.
            course_1 = await db.get(ScrapedCourse, 1)
            course_1.ielts_overall = 9.0
            await db.flush()
            raise asyncio.CancelledError("Simulated worker termination during first chunk")

        resumed_run_bodies.append(body)
        out = []
        for cid in body.ids:
            if cid in completed_ids:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": ["english_requirements"],
                    "refreshed_evidence_fields": [],
                })
            elif cid in source_unchecked_ids:
                out.append({
                    "id": cid, "ok": False, "source_unchecked": True,
                    "reason_code": "source_timeout",
                    "error": "Source check reached its time budget; this source remains unchecked.",
                })
            elif cid in failed_ids:
                out.append({
                    "id": cid, "ok": False,
                    "error": "Permanent fetch error",
                })
            elif cid in already_resolved_ids:
                out.append({
                    "id": cid, "ok": True, "attempted": False,
                    "reason_code": "already_resolved",
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
            elif cid in skipped_ids:
                out.append({
                    "id": cid, "ok": True, "attempted": False,
                    "reason_code": "ineligible",
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
            else:
                out.append({
                    "id": cid, "ok": True, "attempted": True,
                    "updated_fields": [], "refreshed_evidence_fields": [],
                })
        return {"results": out}

    async def wrong_path(*args, **kwargs):
        raise AssertionError("Unexpected batch extractor path invoked")

    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", store)
    monkeypatch.setattr(scrape_tasks, "_task_loop_resources", noop_resources)
    if smart:
        monkeypatch.setattr(smart_fix, "run_smart_batch", fake_batch)
        monkeypatch.setattr(scrape, "re_extract_staged", wrong_path)
    else:
        monkeypatch.setattr(scrape, "re_extract_staged", fake_batch)
        monkeypatch.setattr(smart_fix, "run_smart_batch", wrong_path)

    # Run 1: cancelled on chunk 1 (offset 0) before any chunk results commit.
    with pytest.raises(asyncio.CancelledError):
        await scrape_tasks._async_bulk_fix(job_id)

    assert first_run_chunks == [[1, 2, 3, 4, 5]]

    async with store() as db:
        cancelled = await db.get(ScrapeRuntimeJob, job_id)
        course_1_after = await db.get(ScrapedCourse, 1)

    assert course_1_after.ielts_overall == original_ielts_1
    assert cancelled.status == "running"
    assert cancelled.stop_requested is False
    assert cancelled.completed_at is None
    assert cancelled.error_message is None
    assert cancelled.current == 0
    assert cancelled.imported == 0
    assert cancelled.skipped == 0
    assert cancelled.errors == 0
    assert cancelled.approval_summary["counts"] == {
        "queued": pending_count - 5,
        "running": 5,
        "completed": 0,
        "noProgress": 0,
        "failed": 0,
        "sourceUnchecked": 0,
        "alreadyResolved": 0,
        "skipped": 0,
    }
    assert cancelled.approval_summary["results"] == []
    for key, value in expected_metadata.items():
        assert cancelled.approval_summary[key] == value

    # Re-queue at persisted offset 0 with empty results and resume _async_bulk_fix.
    async with store() as db:
        requeued = await db.get(ScrapeRuntimeJob, job_id)
        requeued.status = "queued"
        requeued.completed_at = None
        requeued.error_message = None
        await db.commit()

    phase = "resumed"
    await scrape_tasks._async_bulk_fix(job_id)

    assert [list(body.ids) for body in resumed_run_bodies] == [
        [1, 2, 3, 4, 5],
        [6, 7, 8, 9, 10],
        [11, 12],
    ]
    for body in resumed_run_bodies:
        assert body.university_id == 1
        assert body.target_fields == ["english_requirements"]
        assert body.force_fields == ["english_requirements"]
        assert body.force_reasons == {"english_requirements": "Staff requested English recheck"}
        assert body.missing_only_fields == []
        assert body.smart is smart

    async with store() as db:
        finished = await db.get(ScrapeRuntimeJob, job_id)
        view = await scrape.get_bulk_fix_job(job_id, db, {})

    results = finished.approval_summary["results"]
    assert [item["id"] for item in results] == expected_ids
    assert len({item["id"] for item in results}) == pending_count
    by_id = {item["id"]: item for item in results}
    for cid in completed_ids:
        assert by_id[cid]["outcome"] == "completed"
    for cid in source_unchecked_ids:
        assert by_id[cid]["outcome"] == "source_unchecked"
    for cid in failed_ids:
        assert by_id[cid]["ok"] is False
        assert by_id[cid]["outcome"] == "failed"
    for cid in already_resolved_ids:
        assert by_id[cid]["outcome"] == ("already_resolved" if smart else "no_progress")
    for cid in skipped_ids:
        assert by_id[cid]["outcome"] == ("skipped" if smart else "no_progress")
    for cid in (9, 10):
        assert by_id[cid]["outcome"] == "no_progress"

    expected_counts = {
        "queued": 0,
        "running": 0,
        "completed": 5,
        "noProgress": 6,
        "failed": 1,
        "sourceUnchecked": 2,
        "alreadyResolved": 1 if smart else 0,
        "skipped": 1 if smart else 0,
    }
    assert finished.status == "completed_with_errors"
    assert finished.stop_requested is False
    assert finished.completed_at is not None
    assert finished.error_message is None
    assert finished.current == pending_count
    assert finished.imported == expected_counts["completed"]
    assert finished.skipped == expected_counts["noProgress"]
    assert finished.errors == expected_counts["failed"]
    assert finished.imported + finished.skipped + finished.errors == finished.current
    assert finished.approval_summary["counts"] == expected_counts
    for key, value in expected_metadata.items():
        assert finished.approval_summary[key] == value

    assert view["status"] == "completed_with_errors"
    assert view["processed"] == pending_count
    assert view["completed"] == 5
    assert view["failed"] == 1
    assert view["sourceUnchecked"] == 2
    assert view["alreadyResolved"] == (1 if smart else 0)
    assert view["skipped"] == (1 if smart else 0)
    assert view["noProgress"] == (2 if smart else 4)







