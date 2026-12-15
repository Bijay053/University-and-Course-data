"""Review endpoint exposes discovered_config.coverage_report when present."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_current_user, get_db
from app.routers import scrape as scrape_router


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return SimpleNamespace(all=lambda: self._rows)


def _make_job(discovered_config):
    return SimpleNamespace(
        runtime_job_id="job_cov_123",
        university_id=42,
        started_at=datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 15, 10, 5, tzinfo=timezone.utc),
        total_found=120,
        imported=95,
        skipped=10,
        errors=2,
        discovered_config=discovered_config,
    )


@pytest.fixture
def review_client(monkeypatch):
    def _build(job):
        app = FastAPI()
        app.include_router(scrape_router.router, prefix="/api/scrape")
        db = SimpleNamespace(
            get=AsyncMock(return_value=job),
            execute=AsyncMock(return_value=_FakeResult([])),
        )
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: {
            "email": "reviewer@example.test",
            "permissions": ["staged.view"],
        }
        monkeypatch.setattr(
            "app.services.scraper.replay_extraction.continuation_review_scope",
            AsyncMock(return_value=(["job_cov_123"], 42, [], None)),
        )
        monkeypatch.setattr(
            scrape_router, "_attach_evidence_counts_bulk", AsyncMock(),
        )
        monkeypatch.setattr(
            scrape_router, "_attach_evidence_bulk", AsyncMock(),
        )
        monkeypatch.setattr(
            scrape_router, "_attach_recovery_counts_bulk", AsyncMock(),
        )
        return TestClient(app)

    return _build


def test_review_endpoint_includes_coverage_report_when_present(review_client):
    coverage_report = {
        "university_id": 42,
        "found": 120,
        "eligible": 100,
        "pending": 92,
        "held": 8,
        "excluded": 20,
        "pending_pct": 92.0,
        "meets_90_pct_target": True,
        "hold_reasons": {
            "fee_unconfirmed": 5,
            "english_unconfirmed": 3,
        },
    }
    with review_client(_make_job({"coverage_report": coverage_report})) as client:
        resp = client.get("/api/scrape/staged/job_cov_123?view=summary")

    assert resp.status_code == 200
    body = resp.json()
    assert body["coverageReport"] == coverage_report
    assert body["lastScrape"]["coverageReport"] == coverage_report
    assert body["lastScrape"]["jobId"] == "job_cov_123"


@pytest.mark.parametrize(
    "discovered_config",
    [None, {}, {"coverage_report": None}, {"other_key": True}],
)
def test_review_endpoint_omits_coverage_report_when_absent(
    review_client, discovered_config,
):
    with review_client(_make_job(discovered_config)) as client:
        resp = client.get("/api/scrape/staged/job_cov_123?view=summary")

    assert resp.status_code == 200
    body = resp.json()
    assert "coverageReport" not in body
    assert "coverageReport" not in body["lastScrape"]


def test_university_scope_returns_all_pending_rows_with_per_run_breakdown_and_coverage(
    monkeypatch,
):
    from app.models import ScrapedCourse

    current_job = _make_job({
        "coverage_report": {
            "university_id": 113,
            "catalogue_total": 210,
            "found": 195,
            "catalogue_gap_pct": 7.1,
            "catalogue_gap_warning": True,
            "eligible": 190,
            "pending": 187,
            "held": 3,
            "excluded": 5,
            "pending_pct": 98.4,
            "meets_90_pct_target": True,
            "hold_reasons": {"fee_unconfirmed": 2, "campus_unconfirmed": 1},
        }
    })
    current_job.university_id = 113
    recovery_job = SimpleNamespace(
        runtime_job_id="job_air_rec1",
        status="completed",
        started_at=datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 14, 9, 10, tzinfo=timezone.utc),
        request_payload={"retrySourceJobId": "job_cov_123"},
    )
    older_job = SimpleNamespace(
        runtime_job_id="job_old_001",
        status="completed",
        started_at=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 10, 8, 30, tzinfo=timezone.utc),
        request_payload={},
    )
    pending_rows = [
        ScrapedCourse(
            id=1, scrape_job_id="job_cov_123", university_id=113,
            course_name="Course A", status="pending",
            created_at=datetime(2026, 12, 15, 10, 1, tzinfo=timezone.utc),
        ),
        ScrapedCourse(
            id=2, scrape_job_id="job_cov_123", university_id=113,
            course_name="Course B", status="pending",
            created_at=datetime(2026, 12, 15, 10, 2, tzinfo=timezone.utc),
        ),
        ScrapedCourse(
            id=3, scrape_job_id="job_air_rec1", university_id=113,
            course_name="Course C", status="pending",
            created_at=datetime(2026, 12, 14, 9, 5, tzinfo=timezone.utc),
        ),
        ScrapedCourse(
            id=4, scrape_job_id=None, university_id=113,
            course_name="Course D (Excel)", status="pending",
            created_at=datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc),
        ),
        ScrapedCourse(
            id=5, scrape_job_id="job_old_001", university_id=113,
            course_name="Course E (Older)", status="pending",
            created_at=datetime(2026, 12, 10, 8, 15, tzinfo=timezone.utc),
        ),
    ]

    app = FastAPI()
    app.include_router(scrape_router.router, prefix="/api/scrape")
    execute_mock = AsyncMock(side_effect=[
        _FakeResult(pending_rows),
        _FakeResult([current_job, recovery_job, older_job]),
    ])
    db = SimpleNamespace(
        get=AsyncMock(return_value=current_job),
        execute=execute_mock,
    )
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: {
        "email": "reviewer@example.test",
        "permissions": ["staged.view"],
    }
    monkeypatch.setattr(scrape_router, "_attach_evidence_counts_bulk", AsyncMock())
    monkeypatch.setattr(scrape_router, "_attach_recovery_counts_bulk", AsyncMock())

    with TestClient(app) as client:
        resp = client.get("/api/scrape/staged/job_cov_123?view=summary&scope=university")

    assert resp.status_code == 200
    body = resp.json()
    assert body["scope"] == "university"
    assert body["universityPendingTotal"] == 5
    assert len(body["courses"]) == 5
    assert body["coverageReport"]["catalogue_total"] == 210
    assert body["coverageReport"]["found"] == 195
    assert body["coverageReport"]["pending_pct"] == 98.4

    breakdown = body["runBreakdown"]
    assert len(breakdown) == 4
    assert breakdown[0]["jobId"] == "job_cov_123"
    assert breakdown[0]["label"] == "Current scrape"
    assert breakdown[0]["count"] == 2
    assert breakdown[0]["isCurrentJob"] is True
    labels_by_id = {item["jobId"]: (item["label"], item["count"]) for item in breakdown}
    assert labels_by_id["job_air_rec1"] == ("Recovery / retry", 1)
    assert labels_by_id[None] == ("Excel / manual import", 1)
    assert labels_by_id["job_old_001"] == ("Older scrape", 1)
