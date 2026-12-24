"""Transactional fleet policy previews, versions and reversible review decisions."""
from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager
from copy import deepcopy
import hashlib
import hmac
import json

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.eligibility_policy import EligibilityPolicySettings
from app.models.scraped_course import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.services.eligibility_policy_rules import PolicyEdit, policy_context, policy_outcome
from app.services.scraper.application_policy import (
    REVIEW, HOLD, EXCLUDED, assess, apply_policy, sign_proof, values_of,
)

POLICY_LOCK = 950398
EDITABLE_STATUSES = REVIEW | {HOLD, EXCLUDED}


async def active_policy(db):
    current = (await db.execute(select(EligibilityPolicySettings).where(
        EligibilityPolicySettings.is_active.is_(True)
    ))).scalar_one_or_none()
    if current is None:
        raise ValueError("Eligibility policy is not initialized. Apply migration 398 before using it.")
    # Validate stored metadata too; corrupt settings must never silently pass.
    PolicyEdit(baseVersion=current.version, rules=current.rules)
    return current


@asynccontextmanager
async def use_active_policy(db):
    """Bind the active DB eligibility policy into policy_context for this async scope.

    Reuses an outer bound policy_context if already set, and leaves non-AsyncSession
    test doubles untouched so mock execute() side_effects are never consumed.
    """
    if policy_context.get() is not None or not isinstance(db, AsyncSession):
        yield
        return
    current = await active_policy(db)
    token = policy_context.set((current.version, current.rules))
    try:
        yield
    finally:
        policy_context.reset(token)


async def read_settings(db):
    current = await active_policy(db)
    history = (await db.execute(select(EligibilityPolicySettings).order_by(
        EligibilityPolicySettings.version.desc()
    ))).scalars().all()
    return {
        "version": current.version, "rules": current.rules, "summary": current.summary,
        "history": [{
            "version": v.version, "rules": v.rules, "summary": v.summary,
            "createdAt": v.created_at.isoformat() if v.created_at else None,
            "actorId": v.actor_id, "restoredFromVersion": v.restored_from_version,
            "impact": v.revalidation_summary,
        } for v in history],
    }


def row_snapshot(row):
    return {key: deepcopy(getattr(row, key, None)) for key in (
        "status", "extraction_method", "auto_publish_status", "pub_decision",
        "eligibility_status", "eligibility_reason", "pub_decision_reason",
        "rejection_reason", "decision_score",
    )}


def bucket_for_status(status):
    return "excluded" if status == EXCLUDED else "held" if status == HOLD else "staged"


def simulate(row):
    """Pure assessment, including the same staff-confirmation fence as ORM writes."""
    decision = assess(row)
    methods = row.extraction_method or {}
    if decision["bucket"] == "staged" and methods.get("application_pending_reason_codes"):
        decision = {**decision, "bucket": "held", "reason_codes": list(dict.fromkeys([
            "staff_confirmation_required", *methods["application_pending_reason_codes"],
        ]))}
    return decision


def assessable(decision):
    """Only a current, intact verification can be re-judged by a rule change.

    Rows without one (never verified, expired or changed since) would all fall
    to "held" for reasons unrelated to policy, so they are left as they are.
    """
    return bool(decision.get("checked_at"))


def impact_for_rows(rows, edit, protected_count=0):
    transitions = Counter()
    fingerprints, decisions = [], []
    token = policy_context.set((edit.baseVersion, [r.model_dump() for r in edit.rules]))
    try:
        for row in rows:
            if row.status not in EDITABLE_STATUSES:
                continue
            decision = simulate(row)
            before = bucket_for_status(row.status)
            if assessable(decision):
                transitions[f"{before} → {decision['bucket']}"] += 1
                decisions.append((row, decision))
            else:
                transitions[f"{before} → {before}"] += 1
            fingerprints.append({
                "id": row.id, "university_id": row.university_id,
                "values": values_of(row), "source_url": row.course_website,
                "state": row_snapshot(row), "decision": decision,
            })
    finally:
        policy_context.reset(token)
    digest = hashlib.sha256(json.dumps({
        "baseVersion": edit.baseVersion, "rules": [r.model_dump() for r in edit.rules],
        "rows": fingerprints,
    }, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()
    changed = sum(count for key, count in transitions.items() if len(set(key.split(" → "))) > 1)
    return ({
        "baseVersion": edit.baseVersion, "digest": digest, "total": len(fingerprints),
        "changed": changed, "transitions": dict(transitions),
        "protectedCount": protected_count,
    }, decisions)


async def _cohort(db, *, lock=False):
    query = select(ScrapedCourse).where(ScrapedCourse.status.in_(EDITABLE_STATUSES)).order_by(ScrapedCourse.id)
    if lock:
        query = query.with_for_update()
    rows = (await db.execute(query)).scalars().all()
    protected = (await db.execute(select(func.count()).select_from(ScrapedCourse).where(
        ScrapedCourse.status.in_(["approved", "published"])
    ))).scalar_one()
    return rows, protected


async def preview(db, edit: PolicyEdit):
    current = await active_policy(db)
    if current.version != edit.baseVersion:
        raise ValueError("Policy version changed. Reload and preview again.")
    rows, protected = await _cohort(db)
    impact, _ = impact_for_rows(rows, edit, protected)
    return impact


async def apply(db, edit: PolicyEdit, actor_id: int, *, restored_from=None):
    if not edit.previewDigest:
        raise ValueError("Preview the fleet impact before applying.")
    # Every staged ORM write takes the shared counterpart; this serializes
    # inserts, approvals and source changes with cohort capture and application.
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": POLICY_LOCK})
    current = await active_policy(db)
    if current.version != edit.baseVersion:
        raise ValueError("Policy version changed. Reload and preview again.")
    rows, protected = await _cohort(db, lock=True)
    impact, decisions = impact_for_rows(rows, edit, protected)
    if not hmac.compare_digest(impact["digest"], edit.previewDigest):
        raise ValueError("Review records changed. Preview the fleet impact again.")
    next_version = current.version + 1
    await db.execute(update(EligibilityPolicySettings).where(
        EligibilityPolicySettings.id == current.id
    ).values(is_active=False))
    new_version = EligibilityPolicySettings(
        version=next_version, is_active=True, rules=[r.model_dump() for r in edit.rules],
        summary=edit.summary or ("Restore policy" if restored_from else "Apply and revalidate policy"),
        actor_id=actor_id, restored_from_version=restored_from,
        revalidation_summary=impact,
    )
    db.add(new_version)
    await db.flush()
    token = policy_context.set((next_version, new_version.rules))
    try:
        for row, _ in decisions:
            if row.status not in EDITABLE_STATUSES:
                raise ValueError("A review record changed. Preview again.")
            before = row_snapshot(row)
            decision = simulate(row)
            methods = deepcopy(row.extraction_method or {})
            proof = methods.get("application_verification")
            # assess() has already enforced HMAC, age, source and value fences.
            # Only re-sign a proof whose source is still verified, never promote
            # missing or invalid receipts and never renew its checked_at date.
            if isinstance(proof, dict) and decision.get("checked_at"):
                updated = deepcopy(proof)
                # Keep the verifier's pre-policy decision only while nothing has
                # amended the proof since the policy last judged it.
                if proof.get("policy_result") != policy_outcome(proof) or "policy_base" not in proof:
                    updated["policy_base"] = policy_outcome(proof)
                updated.update({k: deepcopy(decision[k]) for k in (
                    "bucket", "reason_codes", "tbc_fields", "policy_version", "matched_policy_rules",
                ) if k in decision})
                updated["policy_result"] = policy_outcome(updated)
                methods["application_verification"] = sign_proof(updated)
            row.extraction_method = methods
            # Rechecks are explicit and must not take a historical fetch-failure
            # shortcut; source proof validity determines the new bucket.
            methods.pop("recheck_deferred", None)
            apply_policy(row)
            after = row_snapshot(row)
            db.add(CourseAuditLog(
                scraped_course_id=row.id, action="eligibility_policy_revalidation",
                field_key="application_eligibility",
                old_value=json.dumps(before, default=str, sort_keys=True),
                new_value=json.dumps(after, default=str, sort_keys=True),
                reason=json.dumps({"policyVersion": next_version, "restoredFromVersion": restored_from,
                                   "summary": edit.summary}),
                actor=str(actor_id),
            ))
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    finally:
        policy_context.reset(token)
    return {**await read_settings(db), "impact": impact}


async def rollback(db, *, base_version, target_version, preview_digest, summary, actor_id):
    target = (await db.execute(select(EligibilityPolicySettings).where(
        EligibilityPolicySettings.version == target_version
    ))).scalar_one_or_none()
    if target is None:
        raise LookupError("Policy version not found.")
    return await apply(db, PolicyEdit(
        baseVersion=base_version, rules=target.rules, summary=summary,
        previewDigest=preview_digest,
    ), actor_id, restored_from=target_version)
