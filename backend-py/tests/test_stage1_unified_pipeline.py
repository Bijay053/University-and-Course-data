"""Stage 1 unit tests: unified in-run normalization, dedupe, auto-verification, and worker auto-resume."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.scraper.application_inventory import retire_superseded_placeholders
from app.services.scraper.application_policy import (
    VERSION,
    apply_policy,
    assess,
    offering_metadata,
    sign_proof,
    values_of,
)
from app.services.scraper.review_normalizer import (
    normalize_university_name_location,
    normalize_university_review,
)
from app.tasks.celery_app import _FINALIZE_STAGED_SQL, _REQUEUE_INCOMPLETE_SQL


def _make_verified_row(**overrides):
    base = dict(
        id=1,
        university_id=113,
        status="needs_confirmation",
        auto_publish_status="hold",
        pub_decision="hold",
        decision_score=None,
        eligibility_status="needs_confirmation",
        eligibility_reason="staff_confirmation_required",
        pub_decision_reason="staff_confirmation_required",
        rejection_reason="staff_confirmation_required",
        course_name="Game Art BA (Hons)",
        course_website="https://www.worcester.ac.uk/courses/game-art-ba-hons",
        international_fee=17700.0,
        fee_term="Annual",
        currency="GBP",
        fee_year=2027,
        degree_level="Bachelor's",
        category="Other",
        duration=3.0,
        duration_term="Year",
        course_location="University of Worcester",
        study_mode="On Campus",
        intake_months=["September"],
        ielts_overall=6.0,
        ielts_listening=5.5,
        ielts_reading=5.5,
        ielts_writing=5.5,
        ielts_speaking=5.5,
        extraction_method={},
    )
    base.update(overrides)
    row = SimpleNamespace(**base)
    proof = sign_proof({
        "version": VERSION,
        "university_id": row.university_id,
        "source_url": row.course_website,
        "bucket": "staged",
        "reason_codes": [],
        "evidence": {},
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "values": values_of(row),
        "offering_metadata": offering_metadata(row),
    })
    row.extraction_method = {"application_verification": proof, **dict(row.extraction_method or {})}
    return row


class _FakeDB:
    def __init__(self, rows, uni):
        self._rows = rows
        self._uni = uni
        self.added = []

    async def get(self, _model, _pk):
        return self._uni

    async def execute(self, _stmt):
        active = [r for r in self._rows if r.status != "rejected"]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: active))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass


def test_normalize_university_name_location():
    assert normalize_university_name_location(
        "University of Worcester", uni_name="University of Worcester", uni_city="Worcester"
    ) == "Worcester"
    assert normalize_university_name_location(
        "The University of Sunderland", uni_name="The University of Sunderland", uni_city="Sunderland"
    ) == "Sunderland"
    assert normalize_university_name_location(
        "London Campus", uni_name="University of West London", uni_city="London"
    ) == "London Campus"


def test_in_run_normalize_fixes_fields_resigns_proof_and_auto_promotes():
    uni = SimpleNamespace(id=113, name="University of Worcester", city="Worcester")
    r_clean = _make_verified_row(id=10, status="needs_confirmation")
    r_dup_older = _make_verified_row(
        id=9, status="needs_confirmation", course_name="Game Art",
        course_location="Worcester",
    )
    r_judgement = _make_verified_row(
        id=11,
        status="needs_confirmation",
        course_name="Nursing (Adult) BSc (Hons)",
        course_website="https://www.worcester.ac.uk/courses/nursing-adult-bsc-hons",
        course_location="Worcester",
        category="Medicine & Health",
        extraction_method={"application_pending_reason_codes": ["ambiguous_campus_fee_mapping"]},
    )
    db = _FakeDB([r_dup_older, r_clean, r_judgement], uni)
    counts = asyncio.run(normalize_university_review(db, 113, actor="system:in_run_pipeline"))

    # Location normalized + Category "Other" -> Media & Communications + Proof re-signed + Auto-promoted to pending
    assert r_clean.course_location == "Worcester"
    assert r_clean.category == "Media & Communications"
    assert r_clean.status == "pending"
    assert assess(r_clean)["bucket"] == "staged"
    assert counts["location_normalised"] == 1
    assert counts["category_fixed"] == 2
    assert counts["pending_restored"] == 2

    # Post-normalization dedupe converged r_dup_older + r_clean onto (game-art-ba-hons, worcester)
    assert r_dup_older.status == "rejected"
    assert counts["superseded_retired"] >= 1

    # Row with explicit judgement-call code stays held on staff_confirmation_required
    assert r_judgement.status == "needs_confirmation"
    assert "staff_confirmation_required" in (r_judgement.eligibility_reason or "")


def test_dedupe_never_downgrades_pending_in_favor_of_held():
    r_pending = _make_verified_row(id=1, status="pending", course_location="Worcester", fee_year=2026)
    r_held_newer = _make_verified_row(id=2, status="needs_confirmation", course_location="Worcester", fee_year=2027)
    db = _FakeDB([r_pending, r_held_newer], SimpleNamespace(id=113, name="University of Worcester", city="Worcester"))
    retired = asyncio.run(retire_superseded_placeholders(db, 113))
    assert retired == 1
    assert r_pending.status == "pending"
    assert r_held_newer.status == "rejected"


def test_worker_startup_sql_requeues_incomplete_and_finalizes_complete_only():
    assert "SET status = 'queued'" in _REQUEUE_INCOMPLETE_SQL
    assert "< total_found" in _REQUEUE_INCOMPLETE_SQL
    assert ">= j.total_found" in _FINALIZE_STAGED_SQL
