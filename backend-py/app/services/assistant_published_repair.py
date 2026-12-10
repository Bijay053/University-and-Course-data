"""Published (live/approved) course eligibility diagnosis and staff-confirmed remediation.

Never mutates or publishes courses automatically. Proposes a fenced, optimistic-locked
action (``update_published_eligibility``) that moves confirmed-ineligible or unconfirmed
live courses to ``excluded`` (inactive) or ``held`` only after explicit staff confirmation.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from copy import deepcopy
from datetime import datetime, timezone

from sqlalchemy import func, select, text

from app.models.course import Course
from app.models.scrape_assistant import ScrapeAssistantThread

_PUBLISHED_REF_RE = re.compile(
    r"\b(?:published|live)\s+(?:[a-z]+\s+){0,3}(?:course|data|record|row|catalogue)\b"
    r"|\bcourse\s+id\s+\d+\b"
    r"|\bis\s+live\s+as\b",
    re.I,
)
_EXCLUDED_RE = re.compile(
    r"\b(?:part[- ]?time[- ]?only|part_time_only|online[- ]?only|online_only|"
    r"domestic[- ]?only|domestic_only|home[- ]?only|"
    r"not\s+open\s+to\s+international|not\s+(?:available|eligible)\s+(?:to|for)\s+international|"
    r"should\s+be\s+excluded|move\s+(?:it\s+)?to\s+excluded)\b",
    re.I,
)
_HELD_RE = re.compile(
    r"\b(?:should\s+be\s+held|move\s+(?:it\s+)?to\s+held|needs\s+confirmation|"
    r"unconfirmed\s+eligibility|wrong\s+eligibility)\b",
    re.I,
)


def course_version(course: Course) -> str:
    payload = {
        "id": course.id,
        "status": course.status,
        "approval_status": course.approval_status,
        "eligibility_status": course.eligibility_status,
        "eligibility_reason": course.eligibility_reason,
        "international_eligible": course.international_eligible,
        "study_load": course.study_load,
        "study_mode": course.study_mode,
        "updated_at": course.updated_at.isoformat() if course.updated_at else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def extract_reason_codes(prompt: str) -> tuple[str, list[str]]:
    """Infer target bucket ('excluded' or 'held') and canonical reason codes from the report."""
    codes: list[str] = []
    if re.search(r"\b(?:part[- ]?time[- ]?only|part_time_only|attendance\s*:\s*part[- ]?time|study\s+mode\s*:\s*part[- ]?time)\b", prompt, re.I):
        codes.append("part_time_only")
    if re.search(
        r"\b(?:not\s+open\s+to\s+international|not\s+(?:available|eligible)\s+(?:to|for)\s+international|"
        r"domestic[- ]?only|domestic_only|home[- ]?only)\b",
        prompt,
        re.I,
    ):
        codes.append("domestic_only")
    if re.search(r"\b(?:online[- ]?only|online_only|distance[- ]?only)\b", prompt, re.I):
        codes.append("online_only")
    if codes or _EXCLUDED_RE.search(prompt):
        return "excluded", codes or ["ineligible_offering"]
    return "held", ["eligibility_unconfirmed"]


def detect_published_eligibility_report(prompt: str) -> dict | None:
    """Return structured target hints if prompt reports wrong eligibility on a live course."""
    text_str = prompt or ""
    if not (_EXCLUDED_RE.search(text_str) or _HELD_RE.search(text_str)):
        return None
    course_ids = [int(m) for m in re.findall(r"\bcourse\s+id\s+(\d+)\b", text_str, re.I)]
    urls = [u.rstrip(".,);]") for u in re.findall(r"https?://[^\s<>\"'`]+", text_str)]
    if not (_PUBLISHED_REF_RE.search(text_str) or course_ids):
        return None
    bucket, reason_codes = extract_reason_codes(text_str)
    return {
        "targetBucket": bucket,
        "reasonCodes": reason_codes,
        "courseIds": course_ids,
        "urls": urls,
    }


async def inspect_and_propose(db, university_id: int, prompt: str) -> dict | None:
    """Find matching published Course rows for this university and build a confirm-only proposal."""
    detected = detect_published_eligibility_report(prompt)
    if not detected:
        return None

    matched: list[Course] = []
    seen_ids: set[int] = set()

    if detected["courseIds"]:
        rows = (
            await db.execute(
                select(Course).where(
                    Course.university_id == university_id,
                    Course.id.in_(detected["courseIds"]),
                )
            )
        ).scalars().all()
        for row in rows:
            if row.id not in seen_ids:
                seen_ids.add(row.id)
                matched.append(row)

    if not matched and detected["urls"]:
        norm_urls = [u.rstrip("/") for u in detected["urls"]]
        rows = (
            await db.execute(
                select(Course).where(
                    Course.university_id == university_id,
                    func.rtrim(Course.course_website, "/").in_(norm_urls),
                )
            )
        ).scalars().all()
        for row in rows:
            if row.id not in seen_ids:
                seen_ids.add(row.id)
                matched.append(row)

    if not matched:
        return None

    # Read-only university-wide audit for the same part-time-stored-as-Full-Time pattern
    pattern_count = 0
    if "part_time_only" in detected["reasonCodes"]:
        pattern_count = int(
            (
                await db.execute(
                    text(
                        """
                        SELECT COUNT(DISTINCT id) FROM courses
                        WHERE university_id = :uid AND status = 'active'
                          AND LOWER(COALESCE(study_load, '')) NOT LIKE '%part%'
                          AND (
                            (name ~* '\\mpart[- ]?time\\M' AND name !~* '\\mfull[- ]?time\\M')
                            OR (description ~* '\\mpart[- ]?time\\M' AND description !~* '\\mfull[- ]?time\\M')
                            OR (course_website ~* 'part[-_]?time' AND course_website !~* 'full[-_]?time')
                          )
                        """
                    ),
                    {"uid": university_id},
                )
            ).scalar()
            or 0
        )

    bucket = detected["targetBucket"]
    reason_codes = detected["reasonCodes"]
    action = {
        "id": uuid.uuid4().hex,
        "kind": "update_published_eligibility",
        "label": (
            f"Move {len(matched)} published course"
            f"{'s' if len(matched) != 1 else ''} to {bucket} (staff confirm)"
        ),
        "courseCount": len(matched),
        "targetBucket": bucket,
        "reasonCodes": reason_codes,
        "courses": [
            {
                "id": c.id,
                "name": c.name,
                "url": c.course_website,
                "studyLoad": c.study_load,
                "studyMode": c.study_mode,
                "status": c.status,
            }
            for c in matched
        ],
        "evidenceUrls": detected["urls"][:3],
        "fields": [],
        "state": "proposed",
        "_confirmationOnly": True,
        "_courseIds": [c.id for c in matched],
        "_versions": {str(c.id): course_version(c) for c in matched},
    }
    return {
        "matched": matched,
        "patternCount": pattern_count,
        "action": action,
    }


async def apply(db, thread: ScrapeAssistantThread, action: dict, university_id: int, actor: dict) -> dict:
    """Apply a staff-confirmed published-course eligibility quarantine (excluded or held)."""
    if action.get("kind") != "update_published_eligibility":
        raise ValueError("Unsupported published-course action.")
    course_ids = [int(cid) for cid in (action.get("_courseIds") or [])]
    expected_versions = action.get("_versions") or {}
    if not course_ids:
        raise ValueError("No target published courses in this proposal.")

    target_bucket = action.get("targetBucket")
    if target_bucket not in {"excluded", "held"}:
        raise ValueError("Invalid target eligibility bucket.")

    reason_codes = [str(c) for c in (action.get("reasonCodes") or []) if c]
    evidence_urls = [str(u) for u in (action.get("evidenceUrls") or []) if u]
    actor_label = str(actor.get("email") or actor.get("id") or "staff")
    now = datetime.now(timezone.utc)

    rows = (
        await db.execute(
            select(Course)
            .where(Course.university_id == university_id, Course.id.in_(course_ids))
            .with_for_update()
        )
    ).scalars().all()
    if len(rows) != len(course_ids):
        raise ValueError("One or more target published courses no longer exist in this university.")

    for course in rows:
        expected = expected_versions.get(str(course.id))
        if expected and course_version(course) != expected:
            raise ValueError(
                f"Course {course.id} ({course.name}) changed since this proposal was prepared; re-run diagnosis."
            )

    reason_text = ", ".join(reason_codes) if reason_codes else target_bucket
    if evidence_urls:
        reason_text = f"{reason_text} | evidence: {', '.join(evidence_urls[:2])}"

    updated_names: list[str] = []
    for course in rows:
        course.eligibility_status = target_bucket
        course.eligibility_reason = reason_text[:500]
        if target_bucket == "excluded":
            course.international_eligible = False
            course.status = "inactive"
        course.last_edited_by = actor_label
        course.last_edited_at = now
        course.updated_at = now
        updated_names.append(f"{course.name} (id {course.id})")

    messages = deepcopy(thread.messages)
    for msg in messages:
        for item in msg.get("actions", []):
            if item.get("id") == action["id"]:
                item["state"] = "completed"
                item["resultSummary"] = (
                    f"Moved {len(rows)} published course(s) to {target_bucket}: "
                    + ", ".join(updated_names)
                )
    thread.messages = messages
    thread.updated_at = now
    await db.commit()
    return {"updatedCount": len(rows), "targetBucket": target_bucket, "courses": updated_names}
