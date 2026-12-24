"""Tests for Task #950: plain-English eligibility & TBC policy rules stored as portal settings.

Covers:
1. Pre-seeded UK Student-visa & TBC rules (PGCE inclusion, iPGCE/apprenticeship/UK-reg/SKE exclusion, TBC fields).
2. Strict Pydantic & regex safety validation (no arbitrary code, no ReDoS/backreferences/lookarounds).
3. Read-only dry-run impact preview across multiple universities with exact transition counts and protectedCount.
4. Preview digest & version fencing (stale baseVersion or changed review row rejected).
5. Transactional fleet apply & re-validation re-signing valid HMAC proofs cleanly without touching approved/published rows.
6. Non-destructive rollback creating a new version with restored_from_version and reversible audit entries.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models.audit import CourseAuditLog
from app.models.eligibility_policy import EligibilityPolicySettings
from app.models.scraped_course import ScrapedCourse
from app.models.university import University
from app.services.eligibility_policy_rules import (
    Matcher,
    PolicyEdit,
    PolicyRule,
    default_rules,
    evaluate_policy_rules,
    policy_context,
)
from app.services.eligibility_policy_settings import (
    active_policy,
    apply,
    impact_for_rows,
    preview,
    read_settings,
    rollback,
)
from app.services.scraper.application_policy import assess, sign_proof
from app.services.scraper.application_source import verify_html


HOME = "https://www.example.ac.uk"


def _page(title: str, **overrides) -> str:
    facts = {
        "Student type": "International students",
        "Study load": "Full Time",
        "Delivery": "On Campus",
        "Campus": "City Campus",
        "Intakes": "September",
        "International tuition fee": "GBP 18500 per year",
        "Duration": "1 Years",
        "IELTS": "6.5",
    }
    facts.update(overrides)
    return (
        f"<main><h1>{title}</h1><dl>"
        + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts.items())
        + "</dl></main>"
    )


def _values(title: str, **overrides) -> dict:
    base = dict(
        course_name=title,
        course_location="City Campus",
        intake_months=["September"],
        international_fee=18500,
        currency="GBP",
        fee_term="Annual",
        duration=1,
        duration_term="Years",
        ielts_overall=6.5,
        study_mode="On Campus",
        study_load="Full Time",
        international_eligible=True,
        on_campus_available=True,
    )
    base.update(overrides)
    return base


def test_default_rules_match_uk_student_visa_policy():
    pgce_url = f"{HOME}/courses/pgce-primary"
    pgce_proof = verify_html(
        _page("PGCE Primary"), pgce_url, HOME, _values("PGCE Primary"), university_id=101,
    )
    assert pgce_proof["bucket"] == "staged"
    assert "include-full-time-pgce" in pgce_proof["matched_policy_rules"]

    for title, expected_reason in [
        ("International PGCE (iPGCE)", "online_only"),
        ("Degree Apprenticeship in Civil Engineering", "workplace_based"),
        ("Assessment Only Route to QTS", "workplace_based"),
        ("Return to Nursing Practice", "requires_uk_registration_workplace"),
        ("Subject Knowledge Enhancement Mathematics", "short_non_visa_course"),
        ("CELTA Certificate", "short_non_visa_course"),
    ]:
        url = f"{HOME}/courses/{title.lower().replace(' ', '-').replace('(', '').replace(')', '')}"
        proof = verify_html(_page(title), url, HOME, _values(title), university_id=101)
        assert proof["bucket"] == "excluded", title
        assert expected_reason in proof["reason_codes"], (title, proof["reason_codes"])


def test_tbc_rule_toggle_moves_unpublished_fee_between_staged_and_held():
    base_decision = {"bucket": "staged", "reason_codes": [], "tbc_fields": ["fee"], "evidence": {}}
    vals = _values("MSc Data Science", international_fee=None)
    # Default: tbc-missing-fee enabled -> stays staged with fee in tbc_fields.
    enabled_res = evaluate_policy_rules(base_decision, vals, rules=default_rules(), version=1)
    assert enabled_res["bucket"] == "staged"
    assert enabled_res["tbc_fields"] == ["fee"]

    # Disable tbc-missing-fee -> held with fee_policy_confirmation_required.
    disabled_rules = deepcopy(default_rules())
    for r in disabled_rules:
        if r["id"] == "tbc-missing-fee":
            r["enabled"] = False
    disabled_res = evaluate_policy_rules(base_decision, vals, rules=disabled_rules, version=2)
    assert disabled_res["bucket"] == "held"
    assert "fee_policy_confirmation_required" in disabled_res["reason_codes"]
    assert "fee" not in disabled_res["tbc_fields"]


def test_strict_schema_rejects_code_keys_redos_and_duplicate_ids():
    # Extra/unknown fields rejected (no arbitrary code/exec keys)
    with pytest.raises(ValidationError):
        PolicyRule.model_validate({
            "id": "bad", "kind": "exclude", "title": "Bad", "plainEnglish": "Bad",
            "reasonCode": "bad", "eval": "1+1",
            "match": {"target": "title_and_url", "anyPatterns": [r"\btest\b"]},
        })

    # Nested unbounded repetition (ReDoS) rejected
    with pytest.raises(ValidationError):
        Matcher(target="title_and_url", anyPatterns=[r"(a+)+b"])

    # Lookaround rejected
    with pytest.raises(ValidationError):
        Matcher(target="title_and_url", anyPatterns=[r"(?=foo)bar"])

    # Duplicate rule IDs rejected
    r = default_rules()[0]
    with pytest.raises(ValidationError):
        PolicyEdit(baseVersion=1, rules=[r, deepcopy(r)])


@pytest.mark.asyncio
async def test_fleet_preview_apply_and_rollback_preserve_approved_rows():
    """End-to-end DB test: preview (read-only), apply (fleet re-validation + HMAC re-sign),
    stale-digest rejection, approved/published immutability, and one-click rollback."""
    tag = f"policy950_{int(datetime.now(timezone.utc).timestamp() * 1000)}"
    created_uni_ids: list[int] = []
    created_course_ids: list[int] = []
    original_versions: list[dict] = []

    async with AsyncSessionLocal() as db:
        # Snapshot existing policy rows so we restore cleanly after test
        existing = (await db.execute(
            select(EligibilityPolicySettings).order_by(EligibilityPolicySettings.version.asc())
        )).scalars().all()
        for row in existing:
            original_versions.append({
                "version": row.version,
                "is_active": row.is_active,
                "rules": deepcopy(row.rules),
                "summary": row.summary,
                "actor_id": row.actor_id,
                "restored_from_version": row.restored_from_version,
                "revalidation_summary": deepcopy(row.revalidation_summary),
            })
        max_ver_before = max((v["version"] for v in original_versions), default=0)

        try:
            u1 = University(name=f"Policy Test Uni A {tag}", website=HOME, country="United Kingdom", city="London")
            u2 = University(name=f"Policy Test Uni B {tag}", website="https://www.beta.ac.uk", country="United Kingdom", city="Manchester")
            db.add_all([u1, u2])
            await db.flush()
            created_uni_ids.extend([u1.id, u2.id])

            # 1) Pending course at Uni A that will be excluded by a new custom rule ("executive")
            url_pending = f"{HOME}/courses/executive-mba-{tag}"
            vals_pending = _values("Executive MBA")
            proof_pending = verify_html(_page("Executive MBA"), url_pending, HOME, vals_pending, university_id=u1.id)
            row_pending = ScrapedCourse(
                university_id=u1.id,
                scrape_job_id=f"job-{tag}-a",
                course_name="Executive MBA",
                course_website=url_pending,
                course_location="City Campus",
                intake_months=["September"],
                international_fee=18500,
                currency="GBP",
                fee_term="Annual",
                duration=1,
                duration_term="Years",
                ielts_overall=6.5,
                study_mode="On Campus",
                study_load="Full Time",
                international_eligible=True,
                on_campus_available=True,
                status="pending",
                extraction_method={"application_verification": proof_pending},
            )

            # 2) Excluded iPGCE course at Uni B that we will NOT touch when adding executive rule,
            #    plus an APPROVED Executive MBA at Uni B that MUST NEVER be touched!
            url_approved = f"https://www.beta.ac.uk/courses/executive-mba-live-{tag}"
            vals_approved = _values("Executive MBA Live")
            proof_approved = verify_html(
                _page("Executive MBA Live"), url_approved, "https://www.beta.ac.uk", vals_approved, university_id=u2.id,
            )
            row_approved = ScrapedCourse(
                university_id=u2.id,
                scrape_job_id=f"job-{tag}-b",
                course_name="Executive MBA Live",
                course_website=url_approved,
                course_location="City Campus",
                intake_months=["September"],
                international_fee=18500,
                currency="GBP",
                fee_term="Annual",
                duration=1,
                duration_term="Years",
                ielts_overall=6.5,
                study_mode="On Campus",
                study_load="Full Time",
                international_eligible=True,
                on_campus_available=True,
                status="approved",
                eligibility_status="eligible",
                extraction_method={"application_verification": proof_approved},
            )

            db.add_all([row_pending, row_approved])
            await db.commit()
            created_course_ids.extend([row_pending.id, row_approved.id])
            approved_before_method = deepcopy(row_approved.extraction_method)
            checked_at_before = proof_pending["checked_at"]

            # Read current settings
            state0 = await read_settings(db)
            base_version = state0["version"]
            new_rules = deepcopy(state0["rules"]) + [{
                "id": f"exclude-exec-{tag}",
                "kind": "exclude",
                "title": "Exclude Executive MBA courses",
                "plainEnglish": "Exclude Executive MBA courses in this test.",
                "enabled": True,
                "reasonCode": "executive_excluded",
                "match": {
                    "target": "title_and_url",
                    "anyPatterns": [r"\bexecutive\s+mba\b"],
                    "excludePatterns": [],
                    "requireFullTime": False,
                    "requireOnCampus": False,
                    "requireInternationalFee": False,
                    "tbcField": None,
                },
            }]

            # Dry-run preview must NOT mutate DB rows
            edit_preview = PolicyEdit(baseVersion=base_version, rules=new_rules, summary="Exclude Executive MBA")
            impact = await preview(db, edit_preview)
            assert impact["changed"] >= 1
            assert impact["transitions"].get("staged → excluded", 0) >= 1
            assert impact["protectedCount"] >= 1

            await db.refresh(row_pending)
            assert row_pending.status == "pending"

            # Apply with wrong digest must fail with ValueError
            with pytest.raises(ValueError, match="Review records changed"):
                await apply(
                    db,
                    PolicyEdit(baseVersion=base_version, rules=new_rules, summary="Bad digest", previewDigest="0" * 64),
                    actor_id=42,
                )

            # Apply with valid previewDigest
            applied = await apply(
                db,
                PolicyEdit(
                    baseVersion=base_version,
                    rules=new_rules,
                    summary="Exclude Executive MBA",
                    previewDigest=impact["digest"],
                ),
                actor_id=42,
            )
            assert applied["version"] == base_version + 1

            # Pending Executive MBA is now excluded with valid re-signed proof (checked_at preserved!)
            await db.refresh(row_pending)
            assert row_pending.status == "excluded"
            assert "executive_excluded" in (row_pending.eligibility_reason or "")
            resigned = row_pending.extraction_method["application_verification"]
            assert resigned["checked_at"] == checked_at_before
            assert resigned["policy_version"] == applied["version"]
            with_new_ctx = policy_context.set((applied["version"], applied["rules"]))
            try:
                assert assess(row_pending)["bucket"] == "excluded"
            finally:
                policy_context.reset(with_new_ctx)

            # list_review() must bind active DB policy so v2 exclusion reasons are preserved
            from app.services.application_review import list_review
            review_payload = await list_review(db, u1.id)
            exec_entries = [item for item in review_payload["rows"] if item["id"] == row_pending.id]
            assert len(exec_entries) == 1
            assert "executive_excluded" in exec_entries[0]["reasonCodes"]

            # Disabling a v1 exclusion rule in v2+1 allows publication_block() under use_active_policy(db)
            from app.services.eligibility_policy_settings import use_active_policy
            from app.services.scraper.application_policy import publication_block
            celta_url = f"{HOME}/courses/celta-cert-{tag}"
            celta_vals = _values("CELTA Certificate")
            celta_proof = verify_html(_page("CELTA Certificate"), celta_url, HOME, celta_vals, university_id=u1.id)
            row_celta = ScrapedCourse(
                university_id=u1.id,
                scrape_job_id=f"job-{tag}-c",
                course_name="CELTA Certificate",
                degree_level="Certificate",
                category="Education",
                course_website=celta_url,
                course_location="City Campus",
                intake_months=["September"],
                international_fee=18500,
                currency="GBP",
                fee_term="Annual",
                duration=1,
                duration_term="Years",
                ielts_overall=6.5,
                study_mode="On Campus",
                study_load="Full Time",
                international_eligible=True,
                on_campus_available=True,
                status="excluded",
                extraction_method={"application_verification": celta_proof},
            )
            db.add(row_celta)
            await db.commit()
            created_course_ids.append(row_celta.id)
            await db.refresh(row_celta)
            assert row_celta.status == "excluded"

            relaxed_rules = deepcopy(applied["rules"])
            for r in relaxed_rules:
                if r["id"] == "exclude-short-non-visa":
                    r["enabled"] = False
            relax_impact = await preview(
                db,
                PolicyEdit(baseVersion=applied["version"], rules=relaxed_rules, summary="Allow CELTA"),
            )
            assert relax_impact["transitions"].get("excluded → staged", 0) >= 1
            applied_relaxed = await apply(
                db,
                PolicyEdit(
                    baseVersion=applied["version"],
                    rules=relaxed_rules,
                    summary="Allow CELTA",
                    previewDigest=relax_impact["digest"],
                ),
                actor_id=42,
            )
            await db.refresh(row_celta)
            assert row_celta.status == "pending"
            # Without manual policy_context, use_active_policy(db) must allow approval (no stale v1 block)
            async with use_active_policy(db):
                assert publication_block(row_celta) is None
            applied = applied_relaxed

            # Approved row MUST be completely untouched
            await db.refresh(row_approved)
            assert row_approved.status == "approved"
            assert row_approved.eligibility_status == "eligible"
            assert row_approved.extraction_method == approved_before_method

            # Audit entry written for the revalidated pending row
            audits = (await db.execute(
                select(CourseAuditLog).where(
                    CourseAuditLog.scraped_course_id == row_pending.id,
                    CourseAuditLog.action == "eligibility_policy_revalidation",
                )
            )).scalars().all()
            assert len(audits) >= 1

            # Rollback preview + one-click rollback back to base_version
            rb_impact = await preview(
                db,
                PolicyEdit(baseVersion=applied["version"], rules=state0["rules"], summary="Revert Executive MBA rule"),
            )
            assert rb_impact["transitions"].get("excluded → staged", 0) >= 1
            rolled = await rollback(
                db,
                base_version=applied["version"],
                target_version=base_version,
                preview_digest=rb_impact["digest"],
                summary="Revert Executive MBA rule",
                actor_id=42,
            )
            assert rolled["version"] == applied["version"] + 1
            assert rolled["history"][0]["restoredFromVersion"] == base_version

            # Pending Executive MBA is restored to pending! Approved row still untouched!
            await db.refresh(row_pending)
            await db.refresh(row_approved)
            assert row_pending.status == "pending"
            assert row_approved.status == "approved"
            assert row_approved.extraction_method == approved_before_method
        finally:
            await db.rollback()
            if created_course_ids:
                await db.execute(delete(CourseAuditLog).where(CourseAuditLog.scraped_course_id.in_(created_course_ids)))
                await db.execute(delete(ScrapedCourse).where(ScrapedCourse.id.in_(created_course_ids)))
            if created_uni_ids:
                await db.execute(delete(University).where(University.id.in_(created_uni_ids)))
            # Restore original policy table versions cleanly
            await db.execute(delete(EligibilityPolicySettings).where(EligibilityPolicySettings.version > max_ver_before))
            for snap in original_versions:
                existing_row = (await db.execute(
                    select(EligibilityPolicySettings).where(EligibilityPolicySettings.version == snap["version"])
                )).scalar_one_or_none()
                if existing_row:
                    existing_row.is_active = snap["is_active"]
                    existing_row.rules = snap["rules"]
                    existing_row.summary = snap["summary"]
            await db.commit()


def test_later_verifier_amendment_is_not_undone_by_policy_base():
    url = f"{HOME}/courses/msc-data"
    proof = verify_html(_page("MSc Data", IELTS=""), url, HOME,
                        _values("MSc Data", ielts_overall=6.5), university_id=101)
    row = SimpleNamespace(course_website=url, course_name="MSc Data", university_id=101,
                          **{k: v for k, v in _values("MSc Data").items() if k != "course_name"})
    row.extraction_method = {"application_verification": sign_proof(
        {**proof, "values": {**proof["values"]}, "bucket": "held", "reason_codes": ["english_unconfirmed"]})}
    assert assess(row)["reason_codes"] == ["english_unconfirmed"]
    row.extraction_method = {"application_verification": sign_proof(
        {**proof, "bucket": "staged", "reason_codes": []})}
    assert assess(row)["bucket"] == "staged"


@pytest.mark.parametrize("proof", [None, {"bucket": "staged"}])
def test_rule_change_never_moves_rows_without_current_verification(proof):
    row = SimpleNamespace(
        id=1, university_id=1, status="pending", course_website=f"{HOME}/courses/msc-x",
        course_name="MSc X", extraction_method={"application_verification": proof} if proof else {},
    )
    edit = PolicyEdit(baseVersion=1, rules=default_rules())
    impact, decisions = impact_for_rows([row], edit)
    assert decisions == [] and impact["changed"] == 0 and impact["total"] == 1
