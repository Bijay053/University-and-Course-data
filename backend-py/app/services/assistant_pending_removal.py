"""Explicit staff removal from a pending review is not a source-verification task."""
import json
import re
import uuid
from copy import deepcopy
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select


def _positive(prompt):
    from app.services.assistant_eligibility import split_preservation
    positive, protected = split_preservation(prompt)
    negatives = re.compile(
        r"\b(?:do\s+not|don't|dont|never)\s+(?:remove|delete|exclude|reject)\b"
        r".*?(?=[.;]\s|\n|$)", re.I,
    )
    return negatives.sub(" ", positive), protected + " " + " ".join(
        m.group() for m in negatives.finditer(positive))


def requested(prompt):
    positive, _ = _positive(prompt)
    from app.services.assistant_name_cleanup import requested as name_cleanup_requested
    # Removing text from a course name edits that field; it never removes the
    # course, even when the instruction mentions all pending courses.
    if name_cleanup_requested(positive):
        return False
    from app.services.assistant_non_course import requested as non_course_requested
    text = re.sub(r"https://[^\s<>]+", " ", positive)
    # A category such as "online only courses" belongs to the online-exclusion
    # handler, which finds the matching rows itself; it is not a named entry.
    from app.services.assistant_online_exclusion import intent as online_intent
    from app.services.assistant_stored_category import category
    if online_intent(prompt, []) or category(prompt):
        return False
    command = bool(re.search(
        r"(?:^|[.!?\n]\s*)\s*(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
        r"(?:remove|delete|exclude|reject)\b"
        r"|\b(?:this|that|it)\s+is\s+not\b[^.!?\n]{0,70}"
        r"\b(?:remove|delete|exclude|reject)\s+(?:it|this|that)\b", text, re.I))
    return command and not re.search(
        r"\bread[- ]only\b|\b(?:only|just)\s+(?:explain|check|show|report|compare)\b"
        r"|\b(?:preview|should)\b|\b(?:do not|don't|never)\s+(?:run|change|apply|execute)\b"
        r"|^\s*(?:why|what|how|when|does|did)\b",
        positive, re.I,
    ) and bool(
        re.search(r"\bpending\b.{0,35}\b(?:list|review|courses?|entries|records?)\b"
                  r"|\bfrom\s+(?:this|the)\s+review\b", positive, re.I)
        or re.fullmatch(r"\s*(?:please\s+)?(?:remove|delete|exclude|reject)\s+"
                       r"(?:it|this|that|them|these)(?:\s+(?:course|entry|record)s?)?\s*[.!]?\s*",
                       positive, re.I)
        or non_course_requested(positive)
    )


def _normal(value):
    return " ".join(re.findall(r"\w+", (value or "").casefold()))


def _url(value):
    parsed = urlsplit(value.rstrip(".,;!)"))
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold().removeprefix("www."),
                      parsed.path.rstrip("/"), parsed.query, ""))


def _references(text, samples):
    ids = {int(v) for v in re.findall(r"\b(?:row|record)\s*#?\s*(\d+)\b", text, re.I)}
    urls = {_url(v) for v in re.findall(r"https://[^\s<>\"']+", text)}
    if ids or urls:
        rows = [r for r in samples if r["id"] in ids or r.get("url") and _url(r["url"]) in urls]
        complete = ids <= {r["id"] for r in rows} and urls <= {_url(r["url"]) for r in rows if r.get("url")}
        if len(ids) == len(urls) == 1:
            complete = complete and len(rows) == 1
        return rows if complete else [], True
    plain = " " + _normal(text) + " "
    rows = [r for r in samples if len(_normal(r["name"])) >= 4
            and " " + _normal(r["name"]) + " " in plain]
    return rows if len(rows) == 1 else [], bool(rows)


def resolve(prompt, samples, messages):
    positive, protected = _positive(prompt)
    blocked, _ = _references(protected, samples)
    protected_ids = {r["id"] for r in blocked}
    rows, explicit = _references(positive, samples)
    if not explicit:
        target = re.sub(r"^\s*(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
                        r"(?:remove|delete|exclude|reject)\s+", "", positive, flags=re.I)
        target = re.split(r"\s+from\b", target, maxsplit=1, flags=re.I)[0].strip(" .!")
        if not re.fullmatch(r"(?:it|this|that|them|these)(?:\s+(?:course|entry|record)s?)?", target, re.I):
            return []
        # Resolve only within the immediately preceding exchange in this owned
        # thread. Never borrow an older topic or another review's references.
        prior = list(messages)
        if prior and prior[-1].get("role") == "user" and prior[-1].get("content") == prompt:
            prior.pop()
        for message in reversed(prior[-2:]):
            rows, explicit = _references(message.get("content", ""), samples)
            if explicit:
                break
        if re.fullmatch(r"(?:it|this|that)(?:\s+(?:course|entry|record))?", target, re.I) and len(rows) != 1:
            return []
    rows = [r for r in rows if r["id"] not in protected_ids]
    # A pronoun is not permission to turn a large review into a bulk deletion.
    return rows if 0 < len(rows) <= 10 else []


async def handle(service, thread_id, turn_id, run_id, ctx, prompt):
    if not requested(prompt):
        return False
    from app.models import ScrapedCourse, ScrapeFeedback
    from app.models.audit import CourseAuditLog
    from app.models.scrape_assistant import ScrapeAssistantThread
    from app.models.user import User
    from app.permissions import user_has_permission
    from app.routers.auth import _payload_for, _perm_keys
    async with service.AsyncSessionLocal() as db:
        thread = (await db.execute(select(ScrapeAssistantThread).where(
            ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
            ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
        ).with_for_update())).scalar_one_or_none()
        if thread is None:
            return True
        request = next((m for m in reversed(thread.messages) if m["role"] == "user"), {})
        if request.get("content") != prompt or not requested(request.get("content", "")):
            return True
        rows = resolve(prompt, ctx["samples"], thread.messages)
        user = await db.get(User, thread.actor_id)
        allowed = bool(user and user.is_active and user_has_permission(
            _payload_for(user, _perm_keys(user)), "scraping.trigger"))
        records = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id.in_([r["id"] for r in rows]),
            ScrapedCourse.scrape_job_id == thread.job_id,
            ScrapedCourse.university_id == ctx["university_id"],
        ).order_by(ScrapedCourse.id).with_for_update())).scalars().all() if rows else []
        unchanged = bool(rows) and len(records) == len(rows) and all(
            r.status in service.REVIEW_STATUSES and
            service.row_version(r) == ctx["versions"].get(str(r.id)) for r in records)
        undo, details = [], []
        if allowed and unchanged:
            reason = "staff_requested_pending_removal: " + prompt[:1200]
            for row in records:
                original = {"id": row.id, "status": row.status, "reason": row.rejection_reason,
                            "reviewedAt": row.reviewed_at.isoformat() if row.reviewed_at else None}
                row.status, row.rejection_reason, row.reviewed_at = "rejected", reason, service.now()
                original.update(excludedVersion=service.row_version(row),
                                excludedReason=reason, excludedAt=row.reviewed_at.isoformat())
                undo.append(original)
                db.add(CourseAuditLog(
                    scraped_course_id=row.id, field_key="status", action="assistant_exclude",
                    old_value=json.dumps(original),
                    new_value='{"status":"rejected"}', reason=reason, actor=str(thread.actor_id)))
                db.add(ScrapeFeedback(
                    university_id=row.university_id, scraped_course_id=row.id, course_name=row.course_name,
                    field_key="review_status", issue_type="manual_reject", reason=reason, status="active"))
                details.append({"id": row.id, "url": row.course_website, "status": "excluded",
                                "message": row.course_name + " — removed at your request."})
            await db.flush()
            saved = (await db.execute(select(ScrapedCourse.id).where(
                ScrapedCourse.id.in_([r["id"] for r in undo]), ScrapedCourse.status == "rejected",
            ))).scalars().all()
            if set(saved) != {r["id"] for r in undo}:
                raise RuntimeError("Pending removal could not be verified")
        if undo:
            summary = (f"Removed {len(undo)} pending {'entry' if len(undo) == 1 else 'entries'}: "
                       + ", ".join(r.course_name for r in records) + ". "
                       "No website check or additional confirmation was needed for your explicit removal request. "
                       "Undo is available. Nothing was approved, published or permanently deleted.")
        elif not rows:
            summary = ("No entry was removed because the referenced pending course was not unambiguous "
                       "in this review. Specify its course name, row number or URL.")
        else:
            summary = ("No entry was removed: permission or the pending record changed. "
                       "Approved and published courses were left unchanged.")
        actions = [] if not undo else [
            {"id": uuid.uuid4().hex, "kind": "remove_pending", "label": "Remove from pending list",
             "state": "completed", "requiresConfirmation": False, "courseCount": len(undo), "fields": [],
             "courseResults": details, "resultSummary": summary, "_removalBasis": "staff_request",
             "_turnId": turn_id, "_undo": undo},
            {"id": uuid.uuid4().hex, "kind": "undo_exclusion", "label": "Undo removal",
             "state": "proposed", "requiresConfirmation": True, "courseCount": len(undo),
             "fields": [], "_undo": undo, "_universityId": ctx["university_id"]},
        ]
        messages = deepcopy(thread.messages)
        messages.append({"role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
                         "content": summary, "sources": [], "actions": actions})
        items = deepcopy(thread.activity or [])
        service.finish_running(items)
        items.append(service.event("Pending entry removed" if undo else "Pending removal not applied",
                                   status="completed" if undo else "error", detail=summary))
        thread.messages, thread.activity = messages, items
        thread.status, thread.run_id, thread.phase, thread.error = "ready", None, summary, None
        thread.updated_at = service.now()
        await db.commit()
    return True
