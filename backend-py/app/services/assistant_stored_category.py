"""Remove a named category of pending courses using values already stored in the review.

"remove part time only courses from pending courses list" is a category request,
not a named entry and not a reason to re-fetch course pages. Rows are selected
from their stored study mode/load, rejected (never deleted), and an undo is
recorded. Nothing is approved or published.
"""
import json
import re
import uuid
from copy import deepcopy

from sqlalchemy import select

_PART_TIME_REQUEST = re.compile(
    r"\s*(?:please\s+)?(?:remove|exclude|reject|delete)\s+(?:all\s+)?(?:the\s+)?"
    r"(?:part[\s_-]*time[\s_-]*only|only\s+part[\s_-]*time)\s+"
    r"(?:courses|records|rows|programmes|programs)"
    r"(?:\s+from\s+(?:(?:the|this)\s+)?"
    r"(?:pending(?:\s+(?:courses?|records?|rows?))?(?:\s+(?:list|review))?|review))?"
    r"\s*[.!]?\s*", re.I,
)


def category(prompt):
    """Return the stored-data category named by a plain removal command, if any."""
    from app.services.scrape_assistant_autorun import execution_requested
    text = (prompt or "").replace("’", "'")
    if not execution_requested(text):
        return None
    # A full match is intentional: unknown restrictions, named subsets, extra
    # commands and questions must never become university-wide removals.
    if _PART_TIME_REQUEST.fullmatch(text):
        return "part_time"
    return None


def matches(kind, row):
    from app.services.scraper.approve_course import is_part_time_only_course
    if kind == "part_time":
        return is_part_time_only_course(row)
    return False


_LABEL = {"part_time": "part-time only"}


async def handle(service, thread_id, turn_id, run_id, ctx, prompt):
    kind = category(prompt)
    if not kind:
        return False
    from app.models import ScrapedCourse, ScrapeFeedback
    from app.models.audit import CourseAuditLog
    from app.models.scrape_assistant import ScrapeAssistantThread
    from app.models.user import User
    from app.permissions import user_has_permission
    from app.routers.auth import _payload_for, _perm_keys
    label = _LABEL[kind]
    async with service.AsyncSessionLocal() as db:
        thread = (await db.execute(select(ScrapeAssistantThread).where(
            ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
            ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
        ).with_for_update())).scalar_one_or_none()
        if thread is None:
            return True
        request = next((m for m in reversed(thread.messages or [])
                        if m.get("role") == "user"), {})
        if (request.get("turnId") != turn_id or request.get("content") != prompt
                or request.get("autoRun") is not True
                or category(request.get("content")) != kind):
            return False
        user = await db.get(User, thread.actor_id)
        allowed = bool(user and user.is_active and user_has_permission(
            _payload_for(user, _perm_keys(user)), "scraping.trigger"))
        undo = []
        if allowed:
            records = (await db.execute(select(ScrapedCourse).where(
                ScrapedCourse.university_id == ctx["university_id"],
                ScrapedCourse.status.in_(service.REVIEW_STATUSES),
            ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()
            reason = f"{kind}_only: stored study mode/load is {label} (staff request: {prompt[:300]})"
            for row in records:
                if not matches(kind, row):
                    continue
                original = {"id": row.id, "status": row.status, "reason": row.rejection_reason,
                            "reviewedAt": row.reviewed_at.isoformat() if row.reviewed_at else None}
                row.status, row.rejection_reason, row.reviewed_at = "rejected", reason, service.now()
                original.update(excludedVersion=service.row_version(row),
                                excludedReason=reason, excludedAt=row.reviewed_at.isoformat())
                undo.append(original)
                db.add(CourseAuditLog(
                    scraped_course_id=row.id, field_key="status", action="assistant_exclude",
                    old_value=json.dumps(original), new_value='{"status":"rejected"}',
                    reason=reason, actor=str(thread.actor_id)))
                db.add(ScrapeFeedback(
                    university_id=row.university_id, scraped_course_id=row.id, course_name=row.course_name,
                    field_key="eligibility", issue_type="manual_reject", reason=reason, status="active"))
            await db.flush()
            if undo:
                saved = (await db.execute(select(ScrapedCourse.id).where(
                    ScrapedCourse.id.in_([r["id"] for r in undo]), ScrapedCourse.status == "rejected",
                ))).scalars().all()
                if set(saved) != {r["id"] for r in undo}:
                    raise RuntimeError("Category removal could not be verified")
        if not allowed:
            summary = "Not removed: editing permission is unavailable."
        elif undo:
            summary = f"Removed {len(undo)} {label} courses from the pending list. Undo is available."
        else:
            summary = f"No pending course is {label}. Nothing changed."
        actions = [{"id": uuid.uuid4().hex, "kind": "undo_exclusion", "label": "Undo removal",
                    "state": "proposed", "requiresConfirmation": True, "courseCount": len(undo),
                    "fields": [], "_undo": undo, "_universityId": ctx["university_id"]}] if undo else []
        messages = deepcopy(thread.messages)
        messages.append({"role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
                         "content": summary, "sources": [], "actions": actions})
        items = deepcopy(thread.activity or [])
        service.finish_running(items)
        items.append(service.event("Pending courses removed" if undo else "Nothing removed",
                                   status="completed", detail=summary))
        thread.messages, thread.activity = messages, items
        thread.status, thread.run_id, thread.phase, thread.error = "ready", None, summary, None
        thread.updated_at = service.now()
        await db.commit()
    return True
