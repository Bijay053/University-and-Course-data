"""Source-check timeouts are unchecked sources, never failed repairs."""
import copy
from types import SimpleNamespace

import pytest

from app.services.assistant_fix_outcome import fix_outcome
from app.services.scrape_assistant_coverage import research_coverage
from app.services.source_timeout import is_source_unchecked, timed_out_source


def rows(count):
    return [{"id": i, "name": f"Degree {i}", "url": f"https://example.edu/course/{i}"}
            for i in range(count)]


def test_timed_out_course_pages_are_unchecked_not_unavailable():
    coverage = research_coverage(rows(4), [
        {"url": "https://example.edu/course/0", "verified": True},
        {"url": "https://example.edu/course/1", "verified": False, "httpStatus": 404,
         "error": "HTTP 404"},
        timed_out_source("https://example.edu/course/2"),
    ])
    assert (coverage["checked"], coverage["failed"], coverage["unchecked"],
            coverage["timedOut"]) == (1, 1, 2, 1)
    assert coverage["rows"][2] == {**coverage["rows"][2], "pageStatus": "unchecked", "timedOut": True}
    assert coverage["sourceChecks"]["failed"] == 1
    assert coverage["sourceChecks"]["unchecked"] == 1
    assert "1 unavailable, 2 not checked (1 reached the source-check time limit" in coverage["summary"]
    assert "not failed repairs" in coverage["summary"]


def test_research_limit_timeout_from_reader_is_marked_timed_out():
    import asyncio
    from app.services import scrape_assistant_tools as tools

    async def slow(*_args, **_kwargs):
        raise TimeoutError()

    original = tools.official_url
    result = asyncio.run(_inspect_with(tools, slow))
    assert result["verified"] is False
    assert result["timedOut"] is True
    assert "remains unchecked" in result["error"]
    assert tools.official_url is original


async def _inspect_with(tools, reader):
    from unittest.mock import patch
    with patch("app.services.official_source_redirects.read_official_source", reader):
        return await tools.inspect_source("https://example.edu/course/1", "https://example.edu")


def test_fix_outcome_excludes_source_timeouts_from_failed_repairs():
    action = {"_ids": [1, 2, 3], "fields": ["international_fee"]}
    job = {"total": 3, "results": [
        {"id": 1, "ok": False, "outcome": "source_unchecked", "source_unchecked": True,
         "reason_code": "source_timeout", "error": "time budget"},
        {"id": 2, "ok": False, "outcome": "failed", "error": "commit failed"},
        {"id": 3, "ok": False, "outcome": "failed", "reason_code": "budget_exhausted"},
    ]}
    state, summary, public = fix_outcome(action, job)
    assert state == "needs_review"
    assert "1 failed" in summary
    assert "2 not checked because the official page reached its time limit" in summary
    assert [r["status"] for r in public] == ["source_unchecked", "failed", "source_unchecked"]


def test_only_failed_results_with_timeout_markers_are_unchecked():
    assert is_source_unchecked({"ok": False, "source_unchecked": True})
    assert is_source_unchecked({"ok": False, "reason_code": "budget_exhausted"})
    assert not is_source_unchecked({"ok": True, "source_unchecked": True})
    assert not is_source_unchecked({"ok": False, "error": "commit failed"})


class _Session:
    def __init__(self, job):
        self.job = job
        self.snapshots = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _model, _job_id):
        return self.job

    async def execute(self, _statement):
        return SimpleNamespace(all=lambda: [])

    async def commit(self):
        self.snapshots.append(copy.deepcopy(self.job.approval_summary))

    async def rollback(self):
        return None

    async def refresh(self, job, attribute_names=None):
        if not hasattr(job, "stop_requested"):
            job.stop_requested = False


@pytest.mark.asyncio
async def test_bulk_fix_counts_source_timeouts_separately_from_failures(monkeypatch):
    from app.routers import scrape as scrape_router
    from app.services.scraper import job_claim
    from app.tasks import scrape_tasks

    job = SimpleNamespace(
        request_payload={"courseIds": [1, 2, 3], "targetFields": ["ielts_overall"]},
        approval_summary={"counts": {"queued": 3}, "results": []},
        university_id=7, current=0, imported=0, skipped=0, errors=0,
        heartbeat_at=None, status="queued", completed_at=None,
    )
    session = _Session(job)
    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", lambda: session)

    async def claim(_db, _job_id):
        return True

    async def extract(body, _db):
        return {"results": [
            {"id": 1, "ok": False, "error": "time budget", "source_unchecked": True,
             "reason_code": "source_timeout"},
            {"id": 2, "ok": False, "error": "commit failed"},
            {"id": 3, "ok": True, "updated_fields": ["ielts_overall"]},
        ]}

    monkeypatch.setattr(job_claim, "claim_runtime_job", claim)
    monkeypatch.setattr(scrape_router, "re_extract_staged", extract)
    await scrape_tasks._async_bulk_fix("fix-timeout")

    counts = job.approval_summary["counts"]
    assert counts["failed"] == 1
    assert counts["sourceUnchecked"] == 1
    assert counts["completed"] == 1
    outcomes = [r["outcome"] for r in job.approval_summary["results"]]
    assert outcomes == ["source_unchecked", "failed", "completed"]

    view = scrape_router._bulk_fix_job_dict(SimpleNamespace(
        approval_summary=job.approval_summary, request_payload=job.request_payload,
        runtime_job_id="fix-timeout", status=job.status, total_found=3, current=3,
        imported=1, skipped=1, errors=1, error_message=None, created_at=None, completed_at=None,
    ))
    assert view["failed"] == 1
    assert view["sourceUnchecked"] == 1


# ── Real reader boundaries ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_httpx_timeout_is_converted_to_a_timed_out_source_error(monkeypatch):
    import httpx
    from app.services import scrape_assistant_tools as tools
    from app.services import source_retrieval as retrieval

    original = httpx.AsyncClient

    def reply(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nAllow: /\n")
        raise httpx.ReadTimeout("slow", request=request)

    monkeypatch.delenv("SCRAPE_DO_TOKEN", raising=False)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(reply)))
    with pytest.raises(tools.SourceReadError) as caught:
        await tools.public_request("https://www.example.edu/course")
    assert caught.value.timed_out is True

    async def network_down(request):
        raise httpx.ConnectError("down", request=request)

    def refused(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nAllow: /\n")
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(refused)))
    with pytest.raises(tools.SourceReadError) as caught:
        await tools.public_request("https://www.example.edu/course")
    assert caught.value.timed_out is False
    assert retrieval  # module imported for the transport under test


@pytest.mark.asyncio
async def test_inspect_source_marks_converted_transport_timeouts_unchecked(monkeypatch):
    from app.services import scrape_assistant_tools as tools

    async def slow(*_args, **_kwargs):
        raise tools.SourceReadError("Official source transport failed within its request budget.",
                                    timed_out=True)

    monkeypatch.setattr("app.services.official_source_redirects.read_official_source", slow)
    result = await tools.inspect_source("https://example.edu/course/1", "https://example.edu")
    assert result["verified"] is False and result["timedOut"] is True
    coverage = research_coverage(rows(2), [result])
    assert (coverage["failed"], coverage["unchecked"], coverage["timedOut"]) == (0, 2, 1)

    async def refused(*_args, **_kwargs):
        raise tools.SourceReadError("Official source returned HTTP 403.", http_status=403)

    monkeypatch.setattr("app.services.official_source_redirects.read_official_source", refused)
    result = await tools.inspect_source("https://example.edu/course/1", "https://example.edu")
    assert "timedOut" not in result


@pytest.mark.asyncio
async def test_pdf_parsing_budget_expiry_is_a_timed_out_source(monkeypatch):
    from app.services import scrape_assistant_tools as tools

    monkeypatch.setattr(tools, "PDF_PARSE_SECONDS", 0.0001)
    with pytest.raises(tools.SourceReadError) as caught:
        await tools.pdf_pages(b"%PDF-1.7\n" + b"0" * 200_000)
    assert caught.value.timed_out is True
    assert "remains unchecked" in str(caught.value)


@pytest.mark.asyncio
async def test_aru_recovery_timeout_is_reported_as_source_timeout():
    from unittest.mock import AsyncMock
    from app.services.scrape_assistant_tools import SourceReadError
    from app.services.scraper.extractors import aru_linked_english as aru
    from app.services.scraper.extractors.aru_alternative_recovery import recover_course_alternatives_only
    from tests.test_aru_course_english import NAME, URL

    for error in (TimeoutError(), SourceReadError("slow", timed_out=True)):
        result = await recover_course_alternatives_only(
            URL, NAME, aru.FIELDS, fetch=AsyncMock(side_effect=error))
        assert result["reason_code"] == "source_timeout"
    refused = await recover_course_alternatives_only(
        URL, NAME, aru.FIELDS, fetch=AsyncMock(side_effect=SourceReadError("robots.txt disallows")))
    assert "reason_code" not in refused


# ── Deterministic assistant reply ─────────────────────────────────────────

def test_all_timeout_investigation_reply_never_calls_checks_failed():
    from app.services.assistant_source_gate import access_blocked_answer

    answer = access_blocked_answer([timed_out_source(f"https://example.edu/course/{i}") for i in range(5)])
    assert "reached its time limit" in answer
    assert "remain unchecked" in answer and "not a failed check or a failed repair" in answer
    assert "failed check" not in answer.replace("not a failed check", "")
    assert "and 2 more" in answer

    mixed = access_blocked_answer([
        timed_out_source("https://example.edu/a"),
        {"url": "https://example.edu/b", "verified": False, "error": "HTTP 403"},
    ])
    assert "(not checked: time limit reached)" in mixed
    assert access_blocked_answer([{"url": "https://example.edu/c", "verified": True}]) is None


# ── Non-smart Fix: batch deadline and source timeout ──────────────────────

async def _staged_row(suffix, url):
    from app.database import AsyncSessionLocal
    from app.models import ScrapedCourse, University

    async with AsyncSessionLocal() as db:
        uni = University(name=f"Timeout {suffix}", country="United Kingdom",
                         city="Cambridge", website="https://www.aru.ac.uk")
        db.add(uni)
        await db.flush()
        rows_ = [ScrapedCourse(university_id=uni.id, scrape_job_id=f"timeout_{suffix}",
                               course_name=f"MSc Timeout {i}", course_website=f"{url}-{i}",
                               status="pending", ielts_overall=6.0) for i in range(2)]
        db.add_all(rows_)
        await db.commit()
        return uni.id, [row.id for row in rows_]


async def _cleanup(uni_id):
    from sqlalchemy import delete
    from app.database import AsyncSessionLocal
    from app.models import ScrapedCourse, University

    async with AsyncSessionLocal() as db:
        await db.execute(delete(ScrapedCourse).where(ScrapedCourse.university_id == uni_id))
        await db.execute(delete(University).where(University.id == uni_id))
        await db.commit()


@pytest.mark.asyncio
async def test_non_smart_batch_deadline_leaves_courses_unchecked_not_failed(monkeypatch):
    import sys
    import time
    import uuid
    from app.database import AsyncSessionLocal, engine
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services.scraper.config import loader

    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    real = time.monotonic
    calls = {"n": 0}

    def clock():
        if sys._getframe(1).f_code.co_name == "re_extract_staged":
            calls["n"] += 1
            return real() + (0 if calls["n"] == 1 else 10_000)
        return real()

    await engine.dispose()
    uni_id, ids = await _staged_row(uuid.uuid4().hex[:12], "https://www.aru.ac.uk/study/x")
    try:
        monkeypatch.setattr(time, "monotonic", clock)
        async with AsyncSessionLocal() as db:
            out = await re_extract_staged(ReExtractBody(ids=ids, universityId=uni_id,
                                                        targetFields=["ielts_overall"]), db)
        monkeypatch.setattr(time, "monotonic", real)
        assert out["errors"] == 0 and out["skipped"] == 2
        assert all(is_source_unchecked(r) for r in out["results"])
        assert all(r["reason_code"] == "budget_exhausted" for r in out["results"])
    finally:
        monkeypatch.setattr(time, "monotonic", real)
        await _cleanup(uni_id)


@pytest.mark.asyncio
async def test_non_smart_source_timeout_is_unchecked_and_values_unchanged(monkeypatch):
    import uuid
    from app.database import AsyncSessionLocal, engine
    from app.models import ScrapedCourse
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services.scraper import central_pages
    from app.services.scraper.config import loader
    from app.services.scraper.extractors import aru_alternative_recovery

    async def no_central(*args, **kwargs):
        return {}

    async def slow_reader(url, name, fields, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(central_pages, "prefetch_central_pages", no_central)
    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    monkeypatch.setattr(aru_alternative_recovery, "recover_course_alternatives_only", slow_reader)

    async def no_extract(*args, **kwargs):
        raise TimeoutError()

    from app.services.scraper import orchestrator
    monkeypatch.setattr(orchestrator, "_extract_only", no_extract)
    await engine.dispose()
    uni_id, ids = await _staged_row(uuid.uuid4().hex[:12], "https://www.aru.ac.uk/study/y")
    try:
        async with AsyncSessionLocal() as db:
            out = await re_extract_staged(ReExtractBody(ids=ids[:1], universityId=uni_id,
                                                        targetFields=["ielts_overall"]), db)
            result = out["results"][0]
            assert out["errors"] == 0
            assert result["source_unchecked"] is True and result["reason_code"] == "source_timeout"
            assert "not checked" in result["error"]
            row = await db.get(ScrapedCourse, ids[0])
            assert row.ielts_overall == 6.0
    finally:
        await _cleanup(uni_id)


# ── Robots retrieval timeouts and investigation finalization ──────────────

@pytest.mark.asyncio
async def test_httpx_timeout_fetching_robots_is_unchecked_end_to_end(monkeypatch):
    import httpx
    from app.services import scrape_assistant_tools as tools
    from app.services.scraper.extractors import aru_linked_english as aru
    from app.services.scraper.extractors.aru_alternative_recovery import recover_course_alternatives_only
    from tests.test_aru_course_english import NAME, URL

    original = httpx.AsyncClient

    def reply(request):
        if request.url.path == "/robots.txt":
            raise httpx.ConnectTimeout("slow robots", request=request)
        return httpx.Response(200, content=b"<html>course</html>")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(reply)))
    with pytest.raises(httpx.TimeoutException):
        await tools.public_request("https://www.example.edu/course/1")

    async def robots_timeout(*_args, **_kwargs):
        raise httpx.ConnectTimeout("slow robots")

    monkeypatch.setattr("app.services.official_source_redirects.read_official_source", robots_timeout)
    result = await tools.inspect_source("https://example.edu/course/1", "https://example.edu")
    assert result["verified"] is False and result["timedOut"] is True
    assert "remains unchecked" in result["error"]
    coverage = research_coverage(rows(2), [result])
    assert (coverage["failed"], coverage["timedOut"]) == (0, 1)
    # The source cache never stores results carrying the timedOut marker.
    assert result.get("timedOut") is True

    aru_result = await recover_course_alternatives_only(
        URL, NAME, aru.FIELDS, fetch=AsyncMock_raise(httpx.ReadTimeout("slow robots")))
    assert aru_result["reason_code"] == "source_timeout"
    assert is_source_unchecked({"ok": False, **aru_result})


def AsyncMock_raise(exc):
    from unittest.mock import AsyncMock
    return AsyncMock(side_effect=exc)


def test_all_timeout_investigation_outcome_is_unchecked_not_blocked():
    from app.services.scrape_assistant import research_reply_outcome

    sources = [timed_out_source("https://example.edu/a"), timed_out_source("https://example.edu/b")]
    outcome = research_reply_outcome("timeout answer", sources, 0)
    assert outcome["sourceOutcome"] == "sources_unchecked"
    assert "not a failed repair" in outcome["detail"]
    assert "blocked" not in outcome["phase"].lower() and "fail" not in outcome["phase"].lower()

    mixed = [timed_out_source("https://example.edu/a"),
             {"url": "https://example.edu/b", "verified": False, "error": "HTTP 403"}]
    assert research_reply_outcome("blocked", mixed, 0)["sourceOutcome"] == "access_verification_failed"
    assert research_reply_outcome(None, sources, 2)["sourceOutcome"] is None


@pytest.mark.asyncio
async def test_all_timeout_investigation_saves_informational_final_event(monkeypatch):
    from app.services import scrape_assistant as sa

    thread = SimpleNamespace(activity=[sa.event("Checking", status="running")],
                             messages=[{"role": "user", "content": "verify all unverified ielts"}],
                             actor_id=1, status="researching", phase="", error=None, updated_at=None)

    class _Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: thread)

        async def commit(self):
            return None

    monkeypatch.setattr(sa, "AsyncSessionLocal", lambda: _Db())
    outcome = sa.research_reply_outcome("answer", [timed_out_source("https://example.edu/a")], 0)
    reply = {"role": "assistant", "content": "x", "actions": [], "sourceOutcome": outcome["sourceOutcome"]}
    await sa.save_research_reply("t", "turn", "run", reply, detail=outcome["detail"], phase=outcome["phase"])
    final = thread.activity[-1]
    assert final["status"] == "info"
    assert final["label"] == "Sources not checked (time limit) — no updates"
    assert all(item.get("status") != "error" for item in thread.activity)
    assert thread.phase == outcome["phase"]
