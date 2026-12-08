"""Repeated review cleanups become replay-validated, fenced per-university rules."""
from types import SimpleNamespace
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.services import assistant_cleanup_rules as rules
from app.services.scraper.recipe_rules import apply_recipe_rules, strip_location_value

LEADING = dict(rules.CANDIDATES)["leading start date"]


def _rows():
    return [
        {"id": 1, "name": "Law", "url": "https://u.example/law", "location": "Sep 2027 - Worcester"},
        {"id": 2, "name": "Nursing", "url": "https://u.example/nursing", "location": "September 2026: Hereford"},
        {"id": 3, "name": "Art", "url": "https://u.example/art", "location": "Jan 2027 - Worcester"},
        {"id": 4, "name": "Biology", "url": "https://u.example/biology", "location": "Worcester"},
        {"id": 5, "name": "Circus", "url": "https://u.example/circus", "location": "West Midlands Circus Centre"},
        {"id": 6, "name": "iPGCE", "url": "https://u.example/ipgce", "location": "Sep 2027 -"},
        {"id": 7, "name": "Blank", "url": "https://u.example/blank", "location": None},
    ]


def test_strip_leaves_unmatched_values_byte_identical():
    assert strip_location_value(" Worcester, ", [LEADING]) == " Worcester, "
    assert strip_location_value("Sep 2027 - Worcester", [LEADING]) == "Worcester"
    assert strip_location_value("Worcester", ["(invalid"]) == "Worcester"


def test_final_rule_applies_to_any_extraction_path_before_staging():
    payload = apply_recipe_rules({"course_location": "Sep 2027 - Worcester"},
                                 {"location_final_strip_patterns": [LEADING]})
    assert payload["course_location"] == "Worcester"
    payload = apply_recipe_rules({"course_location": "Sep 2027 -"},
                                 {"location_final_strip_patterns": [LEADING]})
    assert payload["course_location"] is None
    payload = apply_recipe_rules({"course_location": "Worcester"},
                                 {"location_final_strip_patterns": [LEADING]})
    assert payload["course_location"] == "Worcester"


def test_schema_accepts_final_strip_patterns():
    from app.services.scraper.config.schema import LocationCleaningConfig
    assert LocationCleaningConfig(final_strip_patterns=[LEADING]).final_strip_patterns == [LEADING]
    assert LocationCleaningConfig().final_strip_patterns == []


def test_stored_replay_requires_exact_cleanups_and_unchanged_clean_rows():
    result = rules.stored_replay(_rows(), LEADING)
    assert [i["id"] for i in result["fixed"]] == [1, 2, 3]
    assert [i["cleaned"] for i in result["fixed"]] == ["Worcester", "Hereford", "Worcester"]
    assert [i["id"] for i in result["cleared"]] == [6]
    assert result["unchanged"] == 2 and not result["failures"]
    chosen = rules.choose_rule(_rows())
    assert chosen["label"] == "leading start date" and chosen["pattern"] == LEADING


def test_rule_is_not_proposed_below_threshold_or_when_already_saved():
    assert rules.choose_rule(_rows()[:2] + _rows()[3:]) is None
    assert rules.choose_rule(_rows(), existing=[LEADING]) is None


def test_rule_rejected_when_it_changes_a_clean_row():
    result = rules.stored_replay(_rows(), r"Worcester")
    assert any("(clean)" in f for f in result["failures"])


def _page(role, stored, extracted, cleaned=None, name="x"):
    return {"role": role, "name": name, "stored": stored, "extracted": extracted,
            "cleaned": cleaned if cleaned is not None else stored}


def test_retained_replay_fixes_reproduced_rows_and_keeps_clean_pages():
    pages = [
        _page("flagged", "Sep 2027 - Worcester", "Sep 2027 - Worcester", "Worcester"),
        _page("flagged", "Jan 2027 - Worcester", "Worcester"),  # page no longer shows it
        _page("clean", "Worcester", "Worcester"),
        {"role": "clean", "name": "err", "error": "boom"},
    ]
    report = rules.evaluate_pages(pages, LEADING)
    assert report == {"checked": 3, "checkedFlagged": 2, "reproducedFixed": 1, "unchangedClean": 1,
                      "notReproduced": 1, "unchecked": ["err: boom"], "failures": []}
    bad = rules.evaluate_pages([_page("clean", "Worcester", "Worcester")], r"Worcester")
    assert bad["failures"]


def test_replay_config_matches_production_host_recipe_without_a_slug(tmp_path, monkeypatch):
    """Real loader: no ``slug`` attribute; the host-derived YAML recipe must load,
    and its existing final-strip patterns must be kept in the saved list."""
    import yaml
    from app.services.scraper.config import loader
    from app.services.scraper.config import get_config_for_host
    unis = tmp_path / "unis"
    unis.mkdir()
    (unis / "ruleuni.yaml").write_text(yaml.safe_dump({"extraction": {"text_cleaning": {"location": {
        "strip_patterns": [r"\s*\(online\)"], "final_strip_patterns": [r"\s*\(main\)"]}}}}))
    monkeypatch.setattr(loader, "_UNIS_DIR", unis)
    monkeypatch.setattr(loader, "_RUNTIME_UNIS_DIR", tmp_path / "runtime_unis")
    uni = SimpleNamespace(id=999001, name="Rule Uni", scrape_url="https://www.ruleuni.ac.uk/courses")
    assert not hasattr(uni, "slug")
    cfg = rules._load_config(uni, {"admin_config": {}})
    prod = get_config_for_host(hostname="www.ruleuni.ac.uk", name="Rule Uni",
                               scrape_url=uni.scrape_url, university_id=uni.id,
                               db_scrape_config={"admin_config": {}}, create_missing_stub=False)
    assert cfg.model_dump() == prod.model_dump()
    loc = cfg.extraction.text_cleaning.location
    assert loc.strip_patterns == [r"\s*\(online\)"]
    assert loc.final_strip_patterns == [r"\s*\(main\)"]


def test_retained_extractor_replay_runs_on_html():
    html = "<html><body><dl><dt>Location</dt><dd>Worcester</dd></dl></body></html>"
    assert rules._extract_location_sync(html, "https://u.example/law", None) == "Worcester"


class _Session:
    def __init__(self, uni):
        self.uni = uni

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, _model, _id):
        return self.uni


def _setup(monkeypatch, *, pages, actor=True, save=None):
    uni = SimpleNamespace(id=113, name="Worcester", slug="worcester", scrape_url="https://u.example",
                          scrape_config={"admin_config": {}})
    cfg = SimpleNamespace(extraction=SimpleNamespace(text_cleaning=SimpleNamespace(
        location=SimpleNamespace(final_strip_patterns=[]))))
    monkeypatch.setattr(rules, "_load_config", lambda *_: cfg)
    monkeypatch.setattr(rules, "retained_pages", AsyncMock(return_value=pages))
    monkeypatch.setattr(rules, "_actor_may_save",
                        AsyncMock(return_value=SimpleNamespace(actor_id=9) if actor else None))
    save = save or AsyncMock(return_value="assistant-rule-1")
    monkeypatch.setattr(rules, "save_rule", save)
    service = SimpleNamespace(AsyncSessionLocal=lambda: _Session(uni))
    ctx = {"samples": _rows(), "university_id": 113, "job": {"id": "job"}}
    from app.services.assistant_field_anomalies import find
    return service, ctx, find(_rows(), {"course_location"}), save


@pytest.mark.asyncio
async def test_learn_saves_only_after_both_replays_pass(monkeypatch):
    pages = [_page("flagged", "Sep 2027 - Worcester", "Sep 2027 - Worcester", "Worcester"),
             _page("clean", "Worcester", "Worcester")]
    service, ctx, found, save = _setup(monkeypatch, pages=pages)
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "saved" and out["auditId"] == "assistant-rule-1"
    kwargs = save.await_args.kwargs
    assert kwargs["patterns_after"] == [LEADING]
    assert kwargs["snapshot"] == {"admin_config": {}}
    evidence = kwargs["evidence"]
    assert evidence["configPath"] == rules.CONFIG_PATH and evidence["actorId"] == 9
    assert evidence["storedReplay"]["fixedCount"] == 3
    assert evidence["retainedReplay"]["reproducedFixed"] == 1


@pytest.mark.asyncio
async def test_learn_rejects_when_retained_replay_changes_clean_page(monkeypatch):
    pages = [_page("clean", "Hereford", "Hereford")]
    service, ctx, found, save = _setup(monkeypatch, pages=pages)
    monkeypatch.setattr(rules, "evaluate_pages",
                        lambda *_a, **_k: {"checked": 2, "reproducedFixed": 0, "unchangedClean": 1,
                                           "notReproduced": 0, "failures": ["Hereford changes"]})
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "rejected" and "Hereford changes" in out["note"]
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_affected_replays_block_saving_even_with_a_clean_page(monkeypatch):
    pages = [{"role": "flagged", "name": n, "stored": "Sep 2027 - Worcester", "cleaned": "Worcester",
              "error": "TimeoutError: "} for n in ("Law", "Nursing", "Art")]
    pages.append(_page("clean", "Worcester", "Worcester"))
    service, ctx, found, save = _setup(monkeypatch, pages=pages)
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "rejected" and "unchecked" in out["note"]
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_clean_pages_alone_do_not_validate_a_rule(monkeypatch):
    service, ctx, found, save = _setup(monkeypatch, pages=[_page("clean", "Worcester", "Worcester")])
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "rejected" and "affected course" in out["note"]
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_learn_needs_a_retained_page(monkeypatch):
    service, ctx, found, save = _setup(monkeypatch, pages=[])
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "rejected" and "retained" in out["note"]
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_automatic_accounts_only_get_a_proposal(monkeypatch):
    pages = [_page("flagged", "Sep 2027 - Worcester", "Worcester")]
    service, ctx, found, save = _setup(monkeypatch, pages=pages)
    out = await rules.learn(service, "t", "turn", "run", ctx, found, False)
    assert out["status"] == "proposed" and out["pattern"] == LEADING
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_save_is_reported_not_claimed(monkeypatch):
    pages = [_page("flagged", "Sep 2027 - Worcester", "Worcester")]
    save = AsyncMock(side_effect=RuntimeError("Scraper config changed during URL-filter apply"))
    service, ctx, found, _ = _setup(monkeypatch, pages=pages, save=save)
    out = await rules.learn(service, "t", "turn", "run", ctx, found, True)
    assert out["status"] == "proposed" and "not saved" in out["note"]


def _fresh_sessions():
    """A per-test engine: the shared pool is bound to another test's event loop."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    from app.config import settings
    from app.database import postgres_tls_connect_args
    return async_sessionmaker(create_async_engine(
        settings.database_url, poolclass=NullPool, connect_args=postgres_tls_connect_args()))


def _active_cfg():
    return SimpleNamespace(extraction=SimpleNamespace(text_cleaning=SimpleNamespace(
        location=SimpleNamespace(final_strip_patterns=[LEADING]))))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("audit table missing"), asyncio.CancelledError()])
async def test_save_rule_commits_nothing_when_audit_fails_or_is_cancelled(monkeypatch, failure):
    from app.services.scraper import ai_repair_agent
    before = {"admin_config": {"x": 1}}
    apply = AsyncMock(return_value=before)
    monkeypatch.setattr(ai_repair_agent, "_apply_to_db", apply)
    monkeypatch.setattr(rules, "_load_config", lambda *_: _active_cfg())
    db = SimpleNamespace(execute=AsyncMock(side_effect=failure), commit=AsyncMock(), rollback=AsyncMock())
    with pytest.raises(type(failure)):
        await rules.save_rule(db, university=SimpleNamespace(id=113), snapshot=before,
                              patterns_after=[LEADING], pattern=LEADING, evidence={"jobId": "job"})
    assert apply.await_args.kwargs == {"expected_config": before, "commit": False}
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_save_rule_writes_audit_in_the_same_transaction(monkeypatch):
    from app.services.scraper import ai_repair_agent
    monkeypatch.setattr(ai_repair_agent, "_apply_to_db", AsyncMock(return_value={}))
    monkeypatch.setattr(rules, "_load_config", lambda *_: _active_cfg())
    db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    sid = await rules.save_rule(db, university=SimpleNamespace(id=1), snapshot={},
                                patterns_after=[LEADING], pattern=LEADING, evidence={"jobId": "job"})
    assert sid.startswith("assistant-rule-")
    assert "INSERT INTO ai_repair_audits" in str(db.execute.await_args.args[0])
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_audit_leaves_no_active_unaudited_rule_in_database(monkeypatch):
    """Real fenced writer: cancellation after the config update leaves the config untouched."""
    from sqlalchemy import text
    AsyncSessionLocal = _fresh_sessions()
    from app.models import University
    try:
        async with AsyncSessionLocal() as db:
            uid = (await db.execute(text(
                "SELECT j.university_id FROM scrape_runtime_jobs j JOIN universities u "
                "ON u.id = j.university_id WHERE u.scrape_url IS NOT NULL LIMIT 1"))).scalar()
    except Exception as exc:  # pragma: no cover - environment without a database
        pytest.skip(f"database unavailable: {exc}")
    if not uid:
        pytest.skip("no university to test against")
    monkeypatch.setattr(rules, "_load_config", lambda *_: _active_cfg())
    async with AsyncSessionLocal() as db:
        uni = await db.get(University, uid)
        snapshot = dict(uni.scrape_config or {})
        real_execute = db.execute

        async def execute(statement, *args, **kwargs):
            if "INSERT INTO ai_repair_audits" in str(statement):
                raise asyncio.CancelledError()
            return await real_execute(statement, *args, **kwargs)
        db.execute = execute
        with pytest.raises(asyncio.CancelledError):
            await rules.save_rule(db, university=uni, snapshot=snapshot, patterns_after=[LEADING],
                                  pattern=LEADING, evidence={"jobId": "job"})
    async with AsyncSessionLocal() as db:
        current = (await db.execute(text("SELECT scrape_config FROM universities WHERE id = :i"),
                                    {"i": uid})).scalar()
    assert (current or {}) == snapshot


@pytest.mark.asyncio
async def test_cleanup_audit_is_not_returned_as_a_repair_run():
    """A saved rule's audit must not break repair status/history for the same job."""
    from sqlalchemy import text
    AsyncSessionLocal = _fresh_sessions()
    from app.services.scraper.ai_repair_agent import (
        NON_RUN_AUDIT_PREFIX, load_repair_audit, load_repair_audits)
    try:
        async with AsyncSessionLocal() as db:
            job = (await db.execute(text(
                "SELECT runtime_job_id, university_id FROM scrape_runtime_jobs "
                "WHERE university_id IS NOT NULL LIMIT 1"))).first()
    except Exception as exc:  # pragma: no cover - environment without a database
        pytest.skip(f"database unavailable: {exc}")
    if not job:
        pytest.skip("no scrape job to attach audits to")
    async with AsyncSessionLocal() as db:
        try:
            run_sid = "test-run-" + "a" * 8
            rule_sid = NON_RUN_AUDIT_PREFIX + "test"
            run = {"session_id": run_sid, "job_id": job[0], "status": "completed", "attempts": []}
            for sid, status, evidence, ts in (
                    (run_sid, "completed", run, datetime(2000, 1, 1, tzinfo=timezone.utc)),
                    (rule_sid, "applied", {"kind": "assistant_cleanup_rule", "jobId": job[0]},
                     datetime(2999, 1, 1, tzinfo=timezone.utc))):
                await db.execute(text(
                    "INSERT INTO ai_repair_audits (session_id, scrape_job_id, university_id, status, evidence, "
                    "created_at, updated_at) VALUES (:s, :j, :u, :st, CAST(:e AS JSONB), "
                    "  :ts, :ts)"),
                    {"s": sid, "j": job[0], "u": job[1], "st": status, "e": __import__("json").dumps(evidence),
                     "ts": ts})
            runs = await load_repair_audits(job[0], db)
            assert rule_sid not in {r.get("session_id") for r in runs}
            assert run_sid in {r.get("session_id") for r in runs}
            assert all(r.get("session_id") and r.get("job_id") for r in runs)
            latest = await load_repair_audit(job[0], db)
            assert latest.get("session_id") != rule_sid and latest.get("kind") != "assistant_cleanup_rule"
            assert (await db.execute(text("SELECT COUNT(*) FROM ai_repair_audits WHERE session_id = :s"),
                                     {"s": rule_sid})).scalar() == 1  # audit retained
        finally:
            await db.rollback()
