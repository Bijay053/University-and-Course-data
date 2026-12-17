"""Unit tests for automatic failed-page retry, read-only status summary, and parent reconciliation."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import selective_retry


def _make_job(
    job_id: str,
    *,
    uni_id: int = 81,
    status: str = "completed_with_warnings",
    errors: int = 2,
    request_payload: dict | None = None,
    discovered_config: dict | None = None,
):
    return SimpleNamespace(
        runtime_job_id=job_id,
        university_id=uni_id,
        university_name="Test University",
        url="https://example.edu/courses",
        status=status,
        errors=errors,
        completed_at=datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc),
        request_payload=request_payload or {},
        discovered_config=discovered_config or {},
        fast_mode=False,
    )


@pytest.mark.asyncio
async def test_failed_urls_summary_read_only_skips_locks_and_writes():
    source = _make_job("job_parent_1")
    child = _make_job(
        "job_child_1",
        request_payload={"retrySourceJobId": "job_parent_1", "selectiveRetry": {"rootJobId": "job_parent_1", "budgets": {"https://example.edu/a": 1}}},
    )

    executed_sql: list[str] = []

    class FakeDB:
        async def get(self, model, pk):
            return source if pk == "job_parent_1" else None

        async def execute(self, stmt, params=None):
            executed_sql.append(str(stmt))
            res = MagicMock()
            if "scrape_runtime_jobs" in str(stmt):
                res.scalars.return_value.all.return_value = [child]
            elif "scrape_runtime_logs" in str(stmt):
                res.all.return_value = [
                    ({"kind": "sweep_unresolved", "url": "https://example.edu/a", "reason": "per_course_timeout", "message": "timeout"}, source.completed_at),
                ]
            else:
                res.scalars.return_value.all.return_value = []
            return res

    db = FakeDB()
    with patch.object(selective_retry, "released_capacity", new=AsyncMock()) as mock_rel:
        items = await selective_retry.failed_urls_summary(db, "job_parent_1", read_only=True)

    assert len(items) == 1
    assert items[0]["url"] == "https://example.edu/a"
    assert mock_rel.await_count == 0
    assert not any("pg_advisory_xact_lock" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_queue_auto_retry_validate_guard_and_reconcile():
    parent = _make_job("job_parent_2", errors=1)
    uni = SimpleNamespace(id=81, name="Test University", scrape_config={})
    added_jobs = []

    class FakeDB:
        async def get(self, model, pk):
            if pk == "job_parent_2":
                return parent
            if pk == 81:
                return uni
            return None

        async def execute(self, stmt, params=None):
            res = MagicMock()
            res.first.return_value = None
            res.scalar_one_or_none.return_value = parent
            return res

        def add(self, obj):
            added_jobs.append(obj)

        async def commit(self):
            return None

    db = FakeDB()
    fake_delay = MagicMock()
    fake_lock = MagicMock()

    with (
        patch.object(selective_retry, "failed_urls_summary", new=AsyncMock(return_value=[{"url": "https://example.edu/c1", "reason": "per_course_timeout", "detail": "90s"}])),
        patch.object(selective_retry, "effective_config", new=AsyncMock(return_value="cfg_hash_123")),
        patch("app.services.assistant_import_pause.is_paused", return_value=False),
        patch("app.tasks.scrape_tasks.scrape_university", SimpleNamespace(delay=fake_delay)),
        patch("app.tasks.scrape_tasks.set_initial_dispatch_lock", fake_lock),
    ):
        child = await selective_retry.queue_auto_retry_if_needed(db, parent)

    assert child is not None
    policy = child.request_payload["selectiveRetry"]
    assert policy["source"] == "auto-retry-failed-pages"
    assert policy["sourceOwner"] == selective_retry.owner_proof(parent)
    assert policy["configHash"] == "cfg_hash_123"
    assert policy["capacityAccounting"] == 1
    assert fake_delay.call_count == 1
    assert fake_lock.call_count == 1

    # validate_before_run + guard_source must accept system-queued auto-retry without KeyError
    with (
        patch.object(selective_retry, "inventory", new=AsyncMock(return_value=(parent, {"https://example.edu/c1": {"url": "https://example.edu/c1"}}, {}, []))),
        patch.object(selective_retry, "effective_config", new=AsyncMock(return_value="cfg_hash_123")),
        patch("app.services.assistant_import_pause.is_paused", return_value=False),
    ):
        await selective_retry.validate_before_run(db, child)
        await selective_retry.guard_source(db, child)

    # reconcile_parent_after_retry promotes parent to 'completed' when 0 failures remain
    with patch.object(selective_retry, "failed_urls_summary", new=AsyncMock(return_value=[])):
        out = await selective_retry.reconcile_parent_after_retry(db, child)

    assert out == {"parentJobId": "job_parent_2", "remainingCount": 0, "parentStatus": "completed"}
    assert parent.status == "completed"
    assert parent.errors == 0
