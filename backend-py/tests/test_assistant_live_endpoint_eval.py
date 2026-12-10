"""Live HTTP endpoint evaluation for Scrape Assistant routing & published-course repair.

Runs real staff reports — including BOTH exact production prompts (Test 1: Worcester
job_e4fccef8154a, Test 2: Ulster job_276261fd6824) — through the REAL FastAPI HTTP
endpoint POST /api/scrape/jobs/{job_id}/assistant against a production-like PostgreSQL
snapshot (not a jailed helper function call).
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.main import app
from app.models.code_repair import AssistantCodeRepair
from app.models.course import Course
from app.models.fee import Fee
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.scrape_runtime import ScrapeRuntimeJob, ScrapeRuntimeLog
from app.models.scraped_course import ScrapedCourse
from app.models.university import University
from app.dependencies import get_current_user
from app.services.code_repair import workflow as code_repair_wf

EXACT_ULSTER_PROMPT = (
    'Bug in published Ulster data: "Access to Justice LLM (40504)" (course id {course_id}, '
    "https://www.ulster.ac.uk/courses/202627/access-to-justice-40504) is live as Full Time, "
    'On Campus, 2 years, international fee £10,000. The official page says Attendance: Part-time, '
    'International cost: "Price on application", and "our on campus part-time postgraduate courses '
    'are not open to international (non-EU) students". So this option should be excluded '
    "(part_time_only / not open to international), and the scraper must have mis-read attendance "
    "and taken a home/part-time fee as the international fee. Find the root cause in the Ulster "
    "extraction, fix it so part-time options like this are excluded, check other Ulster courses "
    "with the same pattern, and show me the proposed fix. Do not approve or publish anything."
)

EXACT_WORCESTER_PROMPT = (
    "Every Worcester course from this scrape is stuck in Needs confirmation — 202 held, 0 staged, "
    "0 excluded — even when the official page clearly has everything. Example: Fine Art BA (Hons) "
    'has evidence for the full-time international fee £17,700 ("standard tuition fee for full-time '
    'international students"), Sep 2027 Worcester intake, on campus, full time, IELTS 6.0, but it is '
    "held with no_full_time_on_campus_option, eligibility_unconfirmed, campus_unconfirmed, "
    "intake_unconfirmed, fee_unconfirmed, duration_unconfirmed, english_unconfirmed. Same pattern at "
    "Sunderland (119 held), Bedfordshire (51), Winchester (149), Coventry (347), West London (149). "
    "catalogueBuckets is null and verificationComplete is false for all of them, so the confirmation "
    'step never confirms anything. Also Law LLB got duration 15 from "15 months after graduating". '
    "Diagnose the root cause and fix it so genuinely verified full-time on-campus international "
    "offerings are staged for review, while part-time/online/domestic-only stay excluded and truly "
    "unclear ones stay held. Do not approve or publish anything."
)

EXACT_BEDFORDSHIRE_PROMPT = (
    "This Bedfordshire full scrape finished failed_degraded: 177 courses found, 0 staged, 46 skipped "
    "and 130 extraction errors. Diagnose why extraction failed for most courses (blocked site, fetch "
    "errors, parser errors?), fix the scraper (settings or code) so Bedfordshire courses extract "
    "properly, then re-run and show before/after counts. Only full-time on-campus courses open to "
    "international students should be staged; keep anything unconfirmed held. Do not approve or "
    "publish anything."
)

EXACT_WINCHESTER_PROMPT = (
    "This Winchester full scrape finished failed_degraded: 151 found, 0 staged, 15 excluded "
    "(online_only) and the rest held, mostly fee_unconfirmed (131) plus "
    "english/eligibility/campus/intake unconfirmed. Find out where Winchester publishes its "
    "international tuition fees and English requirements for each course (course page, a central "
    "international fees page or a fee table), fix the scraper so those values are read from the "
    "current official source, then re-run and show before/after counts. Keep anything unconfirmed "
    "held. Do not approve or publish anything."
)

EXACT_COVENTRY_RUNNING_PROMPT_1 = (
    "Watch this Coventry run and fix problems as they appear: I can see international_fee null "
    "and IELTS missing on London campus MBA/MSc courses — fix the scraper so they are read and "
    "exclude online-only courses. Do not approve or publish anything."
)

EXACT_COVENTRY_RUNNING_PROMPT_2 = (
    "Check all pending Coventry courses: re-extract missing international fees and IELTS scores "
    "and exclude online-only, part-time-only and domestic-only courses."
)


@pytest_asyncio.fixture
async def prod_like_snapshot(monkeypatch):
    """Create a production-like PostgreSQL snapshot for Ulster and Worcester jobs."""
    fake_actor = {"id": 9001, "email": "staff@example.com", "role": "super_admin", "permissions": ["scraping.trigger", "scraping.view"]}
    app.dependency_overrides[get_current_user] = lambda: fake_actor

    # Stub only the Celery apply_async dispatch so sandbox LLM runs don't burn money
    # or require Redis/Celery during HTTP routing eval; DB records & HTTP routing are 100% real.
    from app.tasks import code_repair_tasks
    monkeypatch.setattr(code_repair_tasks.run_code_repair, "apply_async", lambda *a, **kw: None)

    tag = uuid.uuid4().hex[:8]
    ulster_job_id = f"job_ulster_eval_{tag}"
    worcester_job_id = f"job_worc_eval_{tag}"
    beds_job_id = f"job_beds_eval_{tag}"
    winch_job_id = f"job_winch_eval_{tag}"
    cov_job_id = f"job_cov_eval_{tag}"
    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        ulster = University(
            name=f"Ulster Eval {tag}",
            country="United Kingdom",
            city="Belfast",
            website="https://www.ulster.ac.uk",
            scrape_url="https://www.ulster.ac.uk/courses",
        )
        worcester = University(
            name=f"Worcester Eval {tag}",
            country="United Kingdom",
            city="Worcester",
            website="https://www.worcester.ac.uk",
            scrape_url="https://www.worcester.ac.uk/courses",
        )
        beds = University(
            name=f"Bedfordshire Eval {tag}",
            country="United Kingdom",
            city="Luton",
            website="https://www.beds.ac.uk",
            scrape_url="https://www.beds.ac.uk/howtoapply/courses",
        )
        winch = University(
            name=f"Winchester Eval {tag}",
            country="United Kingdom",
            city="Winchester",
            website="https://www.winchester.ac.uk",
            scrape_url="https://www.winchester.ac.uk/study",
        )
        cov = University(
            name=f"Coventry Eval {tag}",
            country="United Kingdom",
            city="Coventry",
            website="https://www.coventry.ac.uk",
            scrape_url="https://www.coventry.ac.uk/course-structure",
        )
        db.add_all([ulster, worcester, beds, winch, cov])
        await db.flush()

        # Live published Ulster courses (9727 equivalent + 2 other part-time-as-FT rows)
        c_main = Course(
            university_id=ulster.id,
            name="Access to Justice LLM (40504)",
            degree_level="Master",
            study_mode="On Campus",
            study_load="Full Time",
            duration=2.0,
            duration_term="Year",
            course_location="Belfast",
            course_website="https://www.ulster.ac.uk/courses/202627/access-to-justice-40504",
            description="Access to Justice through legal education. Part-time Postgraduate Study in Belfast 2026/27 entry.",
            status="active",
            approval_status="approved",
            international_eligible=True,
            eligibility_status="review",
        )
        c_sib = Course(
            university_id=ulster.id,
            name="Animation MA (40509)",
            degree_level="Master",
            study_mode="On Campus",
            study_load="Full Time",
            duration=2.0,
            duration_term="Year",
            course_location="Belfast",
            course_website="https://www.ulster.ac.uk/courses/202627/animation-40509",
            description="Storytelling and skills building. Part-time Postgraduate Study in Belfast.",
            status="active",
            approval_status="approved",
            international_eligible=True,
        )
        db.add_all([c_main, c_sib])
        await db.flush()
        db.add(Fee(course_id=c_main.id, international_fee=10000.0, fee_term="Annual", currency="GBP"))

        j_ulster = ScrapeRuntimeJob(
            runtime_job_id=ulster_job_id,
            university_id=ulster.id,
            university_name=ulster.name,
            job_type="scrape",
            status="completed",
            total_found=291,
            current=291,
            imported=291,
            skipped=0,
            errors=0,
            started_at=now,
        )
        j_worc = ScrapeRuntimeJob(
            runtime_job_id=worcester_job_id,
            university_id=worcester.id,
            university_name=worcester.name,
            job_type="scrape",
            status="completed",
            total_found=231,
            current=231,
            imported=0,
            skipped=0,
            errors=0,
            started_at=now,
        )
        j_beds = ScrapeRuntimeJob(
            runtime_job_id=beds_job_id,
            university_id=beds.id,
            university_name=beds.name,
            job_type="scrape",
            status="failed_degraded",
            total_found=130,
            current=130,
            imported=0,
            skipped=0,
            errors=130,
            started_at=now,
        )
        j_winch = ScrapeRuntimeJob(
            runtime_job_id=winch_job_id,
            university_id=winch.id,
            university_name=winch.name,
            job_type="scrape",
            status="failed_degraded",
            total_found=131,
            current=131,
            imported=0,
            skipped=0,
            errors=0,
            gate_skip_counts={"fee_unconfirmed": 131},
            started_at=now,
        )
        j_cov = ScrapeRuntimeJob(
            runtime_job_id=cov_job_id,
            university_id=cov.id,
            university_name=cov.name,
            job_type="scrape",
            status="running",
            total_found=478,
            current=136,
            imported=0,
            skipped=0,
            errors=0,
            started_at=now,
        )
        db.add_all([j_ulster, j_worc, j_beds, j_winch, j_cov])
        await db.flush()
        db.add_all([
            ScrapeRuntimeLog(
                runtime_job_id=beds_job_id,
                sequence=1,
                event="error",
                payload={"message": "Extraction failed for https://www.beds.ac.uk/howtoapply/courses/undergraduate/business-studies: TimeoutError"},
            ),
            ScrapeRuntimeLog(
                runtime_job_id=winch_job_id,
                sequence=1,
                event="warning",
                payload={"message": "Held https://www.winchester.ac.uk/study/undergraduate/courses/ba-hons-business-management: fee_unconfirmed"},
            ),
            ScrapeRuntimeLog(
                runtime_job_id=cov_job_id,
                sequence=1,
                event="warning",
                payload={"message": "Coventry London MBA Global Business: international_fee=None, ielts_overall=None (https://www.coventry.ac.uk/london/course-structure/mba-global-business)"},
            ),
        ])

        sc_worc = ScrapedCourse(
            university_id=worcester.id,
            scrape_job_id=worcester_job_id,
            course_name="Fine Art BA (Hons)",
            course_website="https://www.worcester.ac.uk/courses/fine-art-ba-hons",
            status="needs_confirmation",
            study_mode="On Campus",
            study_load="Full Time",
            course_location="Worcester",
            international_fee=17700.0,
            currency="GBP",
            fee_term="Annual",
            ielts_overall=6.0,
            eligibility_status="held",
            eligibility_reason="eligibility_unconfirmed",
        )
        db.add(sc_worc)
        await db.commit()

        ctx_info = {
            "ulster_id": ulster.id,
            "worcester_id": worcester.id,
            "beds_id": beds.id,
            "winch_id": winch.id,
            "cov_id": cov.id,
            "ulster_job_id": ulster_job_id,
            "worcester_job_id": worcester_job_id,
            "beds_job_id": beds_job_id,
            "winch_job_id": winch_job_id,
            "cov_job_id": cov_job_id,
            "course_id": c_main.id,
        }

    try:
        yield ctx_info
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        all_unis = [ctx_info["ulster_id"], ctx_info["worcester_id"], ctx_info["beds_id"], ctx_info["winch_id"], ctx_info["cov_id"]]
        all_jobs = [ulster_job_id, worcester_job_id, beds_job_id, winch_job_id, cov_job_id]
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AssistantCodeRepair).where(AssistantCodeRepair.university_id.in_(all_unis)))
            await db.execute(delete(ScrapeAssistantThread).where(ScrapeAssistantThread.job_id.in_(all_jobs)))
            await db.execute(delete(ScrapeRuntimeLog).where(ScrapeRuntimeLog.runtime_job_id.in_(all_jobs)))
            await db.execute(delete(ScrapedCourse).where(ScrapedCourse.university_id.in_(all_unis)))
            await db.execute(delete(Fee).where(Fee.course_id == ctx_info["course_id"]))
            await db.execute(delete(Course).where(Course.university_id.in_(all_unis)))
            await db.execute(delete(ScrapeRuntimeJob).where(ScrapeRuntimeJob.runtime_job_id.in_(all_jobs)))
            await db.execute(delete(University).where(University.id.in_(all_unis)))
            await db.commit()


async def _send_and_wait(client: AsyncClient, job_id: str, prompt: str, timeout_s: float = 15.0) -> dict:
    r = await client.post(f"/api/scrape/jobs/{job_id}/assistant", json={"prompt": prompt})
    assert r.status_code == 202, f"POST failed: {r.status_code} {r.text}"
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        g = await client.get(f"/api/scrape/jobs/{job_id}/assistant")
        assert g.status_code == 200
        data = g.json()
        if data.get("status") in {"ready", "error"}:
            return data
        await asyncio.sleep(0.1)
    raise AssertionError(f"Assistant timed out waiting for ready state on {job_id}")


@pytest.mark.asyncio
async def test_live_http_ulster_exact_prompt_routes_to_published_remediation_and_code_repair(prod_like_snapshot):
    """Test 2 (exact Ulster prompt): must NOT dead-end in repair_catalogue 'Not started'.

    Must propose moving the published course to excluded/held (staff confirm) AND open
    a sandboxed code_repair proposal, plus report same-pattern Ulster course count.
    """
    job_id = prod_like_snapshot["ulster_job_id"]
    course_id = prod_like_snapshot["course_id"]
    prompt = EXACT_ULSTER_PROMPT.format(course_id=course_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, prompt)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert last["role"] == "assistant"
        content = last["content"]
        assert "Not started:" not in content
        assert "not catalogue discovery" not in content.lower()
        assert last.get("codeRepair") is not None, f"Missing codeRepair in reply: {last}"
        assert last["codeRepair"]["rung"] in {"code_repair", "config_repair"}

        actions = last.get("actions") or []
        pub_actions = [a for a in actions if a.get("kind") == "update_published_eligibility"]
        assert len(pub_actions) == 1, f"Expected update_published_eligibility proposal, got: {actions}"
        act = pub_actions[0]
        assert act["state"] == "proposed"
        assert act["targetBucket"] == "excluded"
        assert "part_time_only" in act["reasonCodes"]

        # Confirming the proposed action moves the live course to excluded/inactive
        c_resp = await client.post(
            f"/api/scrape/jobs/{job_id}/assistant/actions/{act['id']}",
            json={"confirm": True},
        )
        assert c_resp.status_code == 200, c_resp.text

    async with AsyncSessionLocal() as db:
        updated = await db.get(Course, course_id)
        assert updated is not None
        assert updated.eligibility_status == "excluded"
        assert updated.international_eligible is False
        assert updated.status == "inactive"


@pytest.mark.asyncio
async def test_live_http_worcester_exact_prompt_routes_to_code_repair_not_live_diagnostics(prod_like_snapshot):
    """Test 1 (exact Worcester prompt): must NOT hijack to generic live_scrape_diagnostics."""
    job_id = prod_like_snapshot["worcester_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, EXACT_WORCESTER_PROMPT)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert last["role"] == "assistant"
        assert "liveDiagnostics" not in last, f"Hijacked by live_scrape_diagnostics: {last['content'][:200]}"
        assert "Live job:" not in last["content"]
        assert "Not started:" not in last["content"]
        assert last.get("codeRepair") is not None, f"Missing codeRepair in reply: {last}"
        assert last["codeRepair"]["rung"] == "code_repair"
        assert last["codeRepair"]["field"] == "eligibility"


@pytest.mark.asyncio
async def test_live_http_genuinely_stalled_job_still_routes_to_live_diagnostics(prod_like_snapshot):
    """Control case: a real stalled/runtime-tuning question still routes to live_scrape_diagnostics."""
    job_id = prod_like_snapshot["worcester_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(
            client,
            job_id,
            "This running scrape job looks stalled with timeouts — check worker progress and set concurrency to 2.",
        )
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "liveDiagnostics" in last
        assert "Live job:" in last["content"]


@pytest.mark.asyncio
async def test_live_http_published_course_held_proposal_and_stale_lock_409(prod_like_snapshot):
    """Published course with unconfirmed eligibility proposes moving to held and rejects stale confirm with 409."""
    job_id = prod_like_snapshot["ulster_job_id"]
    course_id = prod_like_snapshot["course_id"]
    prompt = (
        f"Published course id {course_id} has wrong eligibility — the official page does not confirm "
        "international intake or fees, so move it to held and diagnose the root cause."
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, prompt)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        pub_actions = [a for a in (last.get("actions") or []) if a.get("kind") == "update_published_eligibility"]
        assert len(pub_actions) == 1
        assert pub_actions[0]["targetBucket"] == "held"

        # Mutate the course concurrently before staff confirms -> must fail closed with 409
        async with AsyncSessionLocal() as db:
            c = await db.get(Course, course_id)
            c.study_load = "Part Time"
            await db.commit()

        c_resp = await client.post(
            f"/api/scrape/jobs/{job_id}/assistant/actions/{pub_actions[0]['id']}",
            json={"confirm": True},
        )
        assert c_resp.status_code == 409


@pytest.mark.asyncio
async def test_live_http_fee_mismatch_vs_official_page_routes_to_code_repair(prod_like_snapshot):
    """Plain-English fee mismatch vs official page must route to code_repair (international_fee), never dead-end."""
    job_id = prod_like_snapshot["worcester_job_id"]
    prompt = (
        "The official page says international tuition is £18,500 per year, not £9,250 — "
        "the scraper is mis-reading the home fee as international. Find the root cause and fix it."
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, prompt)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        assert last.get("codeRepair") is not None
        assert last["codeRepair"]["rung"] == "code_repair"
        assert last["codeRepair"]["field"] == "international_fee"


@pytest.mark.asyncio
async def test_live_http_yaml_config_bug_routes_to_config_repair(prod_like_snapshot):
    """Per-university YAML/Cloudflare recipe report routes to Rung 2 config_repair."""
    job_id = prod_like_snapshot["ulster_job_id"]
    prompt = (
        "Bug in Ulster scrape: Cloudflare 403 is blocking discovery — update the YAML recipe "
        "to enable scrape_do_render and fix the seed url."
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, prompt)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        assert last.get("codeRepair") is not None
        assert last["codeRepair"]["rung"] == "config_repair"


@pytest.mark.asyncio
async def test_live_http_duration_mismatch_routes_to_code_repair(prod_like_snapshot):
    """Plain-English duration mis-read routes to code_repair (duration)."""
    job_id = prod_like_snapshot["worcester_job_id"]
    prompt = (
        'Law LLB got duration 15 from "15 months after graduating" — the scraper is mis-reading '
        "graduate outcomes text as course duration. Diagnose the root cause and fix it."
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, prompt)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        assert last.get("codeRepair") is not None
        assert last["codeRepair"]["rung"] == "code_repair"
        assert last["codeRepair"]["field"] == "duration"


@pytest.mark.asyncio
async def test_live_http_bedfordshire_failed_degraded_130_errors_routes_to_whole_run_repair(prod_like_snapshot):
    """Case (c): Exact verbatim Bedfordshire failed_degraded (130 errors) prompt -> log diagnosis + repair, never 403 dead-end."""
    job_id = prod_like_snapshot["beds_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, EXACT_BEDFORDSHIRE_PROMPT)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        assert "access not verified" not in last["content"].lower()
        assert "liveDiagnostics" not in last
        assert last.get("codeRepair") is not None, f"Expected codeRepair on failed_degraded run, got: {last}"
        assert last["codeRepair"]["rung"] in {"code_repair", "config_repair"}
        assert "130" in last["content"] or "failed_degraded" in last["content"].lower()
        assert "TimeoutError" in last["content"] or "log" in last["content"].lower()


@pytest.mark.asyncio
async def test_live_http_winchester_failed_degraded_fee_unconfirmed_routes_to_repair(prod_like_snapshot):
    """Case (d): Exact verbatim Winchester failed_degraded (131 fee_unconfirmed) prompt -> never intake hijack, routes to repair."""
    job_id = prod_like_snapshot["winch_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, EXACT_WINCHESTER_PROMPT)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "Not started:" not in last["content"]
        assert "No permitted official intake source" not in last["content"]
        assert "liveDiagnostics" not in last
        assert last.get("codeRepair") is not None, f"Expected codeRepair on fee_unconfirmed run, got: {last}"
        assert last["codeRepair"]["rung"] in {"code_repair", "config_repair"}
        assert "131" in last["content"] or "fee_unconfirmed" in last["content"].lower()


@pytest.mark.asyncio
async def test_live_http_coventry_running_job_watch_and_fix_never_refuses_zero_pending(prod_like_snapshot):
    """Running job (0 pending rows yet): diagnose from live logs, open repair now, and queue post-run recheck."""
    job_id = prod_like_snapshot["cov_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, EXACT_COVENTRY_RUNNING_PROMPT_1)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "No unambiguous pending-course selection" not in last["content"]
        assert "Not started:" not in last["content"]
        assert "136" in last["content"] or "running" in last["content"].lower()
        assert "international_fee=None" in last["content"] or "MBA" in last["content"]
        assert last.get("codeRepair") is not None, f"Expected codeRepair on running job, got: {last}"
        queued = [a for a in (last.get("actions") or []) if a.get("kind") == "post_run_recheck"]
        assert len(queued) == 1 and queued[0]["state"] == "queued_after_run"


@pytest.mark.asyncio
async def test_live_http_coventry_running_job_own_suggested_phrasing_never_refuses(prod_like_snapshot):
    """Using the assistant's own 'Check all pending ... courses and exclude online-only...' on a running job must never dead-end."""
    job_id = prod_like_snapshot["cov_job_id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        data = await _send_and_wait(client, job_id, EXACT_COVENTRY_RUNNING_PROMPT_2)
        assert data["status"] == "ready"
        last = data["messages"][-1]
        assert "No unambiguous pending-course selection" not in last["content"]
        assert "Not started:" not in last["content"]
        queued = [a for a in (last.get("actions") or []) if a.get("kind") == "post_run_recheck"]
        assert len(queued) == 1 and queued[0]["state"] == "queued_after_run"

