"""Explicit assistant restoration of an operator-approved, immutable snapshot.

Snapshots live outside the checkout, are root-owned and readable but not writable
by the service. A prompt cannot supply scores, IDs or a filesystem path.
Restoration never represents the previous scores as independently verified.
"""
import json
import math
from pathlib import Path
import re
import uuid

from sqlalchemy import select
from app.models import ScrapedCourse, ScrapedFieldEvidence, CourseAuditLog

ROOT = Path("/var/lib/university-portal/repair-restorations")
JOB_PATTERN = r"fix-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
METHOD = "restored_unverified_prior_value"


def requested(prompt):
    match = re.fullmatch(
        rf"\s*Restore unsupported English scores from repair ({JOB_PATTERN})\.?\s*",
        prompt, re.I,
    )
    return match.group(1).lower() if match else None


def validate_manifest(manifest, repair_id):
    targets = manifest.get("targets", [])
    if (manifest.get("schema") != 1 or manifest.get("sourceRepairJobId") != repair_id
            or not isinstance(targets, list) or not 1 <= len(targets) <= 500
            or len({t.get("id") for t in targets}) != len(targets)
            or not manifest.get("reviewJobId")
            or type(manifest.get("actorId")) is not int
            or type(manifest.get("universityId")) is not int):
        raise ValueError("The approved English restoration snapshot is invalid.")
    for target in targets:
        if (type(target.get("id")) is not int or target["id"] <= 0
                or target.get("field") != "ielts_overall"
                or target.get("before") == target.get("after")
                or not target.get("version") or not target.get("evidenceVersion")
                or not target.get("url")):
            raise ValueError("The approved restoration contains an invalid target.")
        for key in ("before", "after"):
            value = target.get(key)
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value)
                or not 0 < value <= 9 or not float(value * 2).is_integer()
            ):
                raise ValueError("The approved restoration contains an invalid score.")
    return manifest


def load_manifest(repair_id):
    if not re.fullmatch(JOB_PATTERN, repair_id):
        raise ValueError("Invalid repair identity.")
    path = ROOT / (repair_id + ".json")
    try:
        stat = path.stat()
        if path.is_symlink() or stat.st_uid != 0 or stat.st_mode & 0o022 or stat.st_size > 250000:
            raise ValueError("The approved restoration snapshot is not protected.")
        manifest = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError("A protected, approved restoration snapshot is required.") from exc
    return validate_manifest(manifest, repair_id)


def evidence_version(service, proofs):
    return service.fingerprint([
        [p.id, p.normalized_value, p.source_url, p.extraction_method,
         p.snippet, p.validation_status,
         None if p.confidence is None else float(p.confidence)]
        for p in sorted(proofs, key=lambda proof: proof.id)
    ])


async def checked_rows(service, db, manifest, university_id, actor_id, *, lock=False):
    if manifest["universityId"] != university_id or manifest["actorId"] != int(actor_id):
        raise ValueError("This restoration belongs to a different university or account.")
    targets = sorted(manifest["targets"], key=lambda t: t["id"])
    query = select(ScrapedCourse).where(
        ScrapedCourse.id.in_([t["id"] for t in targets]),
    ).order_by(ScrapedCourse.id).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update()
    rows = (await db.execute(query)).scalars().all()
    if [row.id for row in rows] != [t["id"] for t in targets]:
        raise ValueError("A restoration target is no longer available.")
    result = []
    for row, target in zip(rows, targets):
        if (row.status != "pending" or row.university_id != university_id
                or row.course_website != target["url"]
                or service.row_version(row) != target["version"]
                or getattr(row, target["field"]) != target["after"]):
            raise ValueError("A restoration target changed; no scores were restored.")
        query = select(ScrapedFieldEvidence).where(
            ScrapedFieldEvidence.scraped_course_id == row.id,
            ScrapedFieldEvidence.field_key == target["field"],
            ScrapedFieldEvidence.selected.is_(True),
        ).order_by(ScrapedFieldEvidence.id)
        if lock:
            query = query.with_for_update()
        proofs = (await db.execute(query)).scalars().all()
        if evidence_version(service, proofs) != target["evidenceVersion"]:
            raise ValueError("A target's evidence changed; no scores were restored.")
        # Even an approved snapshot must not supersede newly verified evidence.
        from app.services.assistant_source_fields import supported_payload
        for proof in proofs:
            try:
                value = json.loads(proof.normalized_value)
            except (ValueError, TypeError):
                value = proof.normalized_value
            candidate = {
                "value": value, "method": proof.extraction_method,
                "normalized": value if isinstance(value, dict) else None,
                "confidence": proof.confidence, "snippet": proof.snippet,
                "source_url": proof.source_url, "decision_status": "selected",
            }
            if supported_payload({target["field"]: target["after"]}, ["english_requirements"],
                                 {target["field"]: candidate}, target["url"]):
                raise ValueError("Verified evidence now supports a score; restoration refused.")
        result.append((row, target, proofs))
    return result


async def handle(service, thread_id, turn_id, run_id, thread, prompt):
    repair_id = requested(prompt)
    if not repair_id:
        return False
    action = None
    try:
        manifest = load_manifest(repair_id)
        if manifest["reviewJobId"] != thread.job_id:
            raise ValueError("This restoration belongs to a different review.")
        async with service.AsyncSessionLocal() as db:
            rows = await checked_rows(service, db, manifest, manifest["universityId"], thread.actor_id)
            action = {
                "id": uuid.uuid4().hex, "kind": "staff_edit", "state": "proposed",
                "label": "Restore unsupported English-score changes",
                "requiresConfirmation": True, "courseCount": len(rows), "fields": ["ielts_overall"],
                "courseScope": [{"id": row.id, "name": row.course_name, "url": row.course_website}
                                for row, _, _ in rows],
                "repairPreview": [
                    {"id": row.id, "name": row.course_name, "status": "supported",
                     "changes": [{"field": t["field"], "oldValue": t["after"], "newValue": t["before"]}],
                     "reason": "Restore the approved pre-repair value; not independently verified."}
                    for row, t, _ in rows
                ],
                "_turnId": turn_id,
                "_englishRestoration": {"repairId": repair_id, "digest": service.fingerprint(manifest)},
            }
        content = (f"Prepared restoration of {len(rows)} unsupported IELTS changes only. "
                   "Previous values remain unverified. Other corrections, fields and courses stay unchanged; "
                   "all targets must still be pending when confirmed. Nothing is published.")
    except ValueError as exc:
        content = str(exc) + " No changes were made."
    await service.save_research_reply(thread_id, turn_id, run_id, {
        "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
        "content": content, "actions": [action] if action else [], "sources": [],
    }, detail="Approved English restoration assessed; no university fetch or model call.")
    return True


async def apply(service, db, action, review_id, university_id, actor_id):
    marker = action["_englishRestoration"]
    manifest = load_manifest(marker["repairId"])
    if (manifest["reviewJobId"] != review_id
            or service.fingerprint(manifest) != marker["digest"]
            or action.get("courseCount") != len(manifest["targets"])
            or {r["id"] for r in action.get("courseScope", [])} != {t["id"] for t in manifest["targets"]}):
        raise ValueError("The approved restoration snapshot or scope changed.")
    locked = await checked_rows(service, db, manifest, university_id, actor_id, lock=True)
    # Validate the entire batch above before writing any target.
    for row, target, proofs in locked:
        setattr(row, target["field"], target["before"])
        row.extraction_method = {**(row.extraction_method or {}), target["field"]: METHOD}
        for proof in proofs:
            proof.selected, proof.validation_status = False, "superseded"
        db.add(ScrapedFieldEvidence(
            scraped_course_id=row.id, field_key=target["field"],
            normalized_value=json.dumps(target["before"]), extraction_method=METHOD,
            source_url=None, selected=True, validation_status="unverified", confidence=0,
            snippet="Restored the approved pre-repair value. Not independently verified.",
        ))
        db.add(CourseAuditLog(
            scraped_course_id=row.id, field_key=target["field"], action="assistant_english_score_restore",
            old_value=json.dumps(target["after"]), new_value=json.dumps(target["before"]),
            actor=str(actor_id), reason="Approved unverified restoration from "
            + marker["repairId"] + "; snapshot " + marker["digest"],
        ))
    await db.flush()
    for row, target, _ in locked:
        await db.refresh(row, attribute_names=[target["field"], "status"])
        if getattr(row, target["field"]) != target["before"] or row.status != "pending":
            raise ValueError("Restoration read-back did not match; transaction must roll back.")
    action.update(
        state="completed", valuesChanged=len(locked),
        resultSummary=f"Restored {len(locked)} unsupported IELTS changes to their pre-repair values. "
        "Restored values are unverified; all courses remain pending. "
        "No other fields, source-backed corrections or published records were changed.",
    )
