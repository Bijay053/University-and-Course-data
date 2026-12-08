"""Review-wide repair of malformed field values reported as a "bug".

Staff describe symptoms ("fix the intakes bug, why is there a date in the
location") rather than naming rows. This module finds the pending rows whose
stored value for a mentioned field is malformed, then:

* applies the current field cleaner directly when it only removes foreign text
  from the stored value (e.g. ``Sep 2027 - Worcester`` -> ``Worcester``), with
  an audit entry and row-version fence; and
* returns every other malformed row for a forced official-source recheck.

Nothing is invented: a cleanup may only delete text from the stored value, and
it never touches published rows or rows that changed since the review loaded.
"""
from __future__ import annotations

import json
import re

_BUG_WORDS = re.compile(
    r"\b(?:bugs?|buggy|wrong|incorrect|errors?|issues?|problems?|broken|why|weird|garbage|"
    r"junk|mess(?:ed)?|contains?|containing|mentions?|mentioned|showing|shows|includes?|"
    r"mixed|polluted|contaminated|corrupt(?:ed)?|malformed|invalid)\b",
    re.I,
)
_ALL_WORDS = re.compile(r"\b(?:all|every|each|any|these|review|everywhere)\b", re.I)

_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_LOCATION_NOISE = [
    ("a start date", re.compile(r"\b" + _MONTH + r"\.?\s*(?:19|20)\d\d\b|\b(?:19|20)\d\d\s*[-/–]\s*\d{2,4}\b|\b20\d\d\b", re.I)),
    ("a fee", re.compile(r"[£$€₹¥]\s?\d|\b\d{1,3}(?:,\d{3})+\b|\b(?:AUD|GBP|USD|NZD|CAD|EUR|MYR)\s?\d", re.I)),
    ("intake or course wording", re.compile(
        r"\b(?:intakes?|start(?:s|ing)?\s+dates?|commenc\w*|apply(?:\s+now)?|enrol\w*|fees?|tuition|"
        r"duration|ielts|entry requirements|semester|trimester|full[- ]time|part[- ]time|years?|months?)\b", re.I)),
    ("dangling punctuation", re.compile(r"^\s*[-–:,;/|]|[-–:,;/|]\s*$")),
]
_MODES = {"full-time", "part-time", "full time", "part time", "online", "on campus", "on-campus",
          "blended", "distance", "mixed", "full-time, part-time", "full-time and part-time"}
_CALENDAR = {"January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"}

SAMPLE_KEYS = {
    "course_location": "location",
    "intake_months": "intakes",
    "international_fee": "fee",
    "ielts_overall": "ielts",
    "study_mode": "studyMode",
}
LABELS = {
    "course_location": "location",
    "intake_months": "intake",
    "international_fee": "international fee",
    "ielts_overall": "IELTS overall",
    "study_mode": "study mode",
}


def bug_report_requested(prompt: str) -> bool:
    """A symptom description or review-wide wording, not a named-course edit."""
    text = re.sub(r"https?://\S+", " ", prompt or "")
    return bool(_BUG_WORDS.search(text) or _ALL_WORDS.search(text))


def location_problem(value):
    if not isinstance(value, str) or not value.strip():
        return None
    if len(value) > 120:
        return "page text instead of a campus"
    for label, pattern in _LOCATION_NOISE:
        if pattern.search(value):
            return label
    return None


def problem(field, value):
    """Return a short human reason when a stored value is malformed."""
    if field == "course_location":
        return location_problem(value)
    if field == "intake_months":
        if not value:
            return None
        values = value if isinstance(value, list) else [value]
        bad = [v for v in values if not isinstance(v, str) or v.strip().title() not in _CALENDAR]
        if bad:
            return "non-month text " + ", ".join(repr(str(v))[:40] for v in bad[:3])
        if len({v.strip().title() for v in values}) != len(values):
            return "repeated months"
        return None
    if field == "international_fee":
        if value is None or value == "":
            return None
        try:
            amount = float(value)
        except (TypeError, ValueError):
            return "a non-numeric fee"
        if amount <= 0:
            return "a zero or negative fee"
        if amount < 500:
            return "an implausibly small fee"
        if amount > 300000:
            return "an implausibly large fee"
        return None
    if field == "ielts_overall":
        if value is None or value == "":
            return None
        try:
            score = float(value)
        except (TypeError, ValueError):
            return "a non-numeric IELTS score"
        if not 4 <= score <= 9 or (score * 2) != int(score * 2):
            return "an impossible IELTS score"
        return None
    if field == "study_mode":
        if not isinstance(value, str) or not value.strip():
            return None
        parts = {p.strip().lower() for p in re.split(r"[,/;]|\band\b|\bor\b", value) if p.strip()}
        if not parts <= _MODES | {m.replace("-", " ") for m in _MODES}:
            return "text that is not a study mode"
        return None
    return None


def cleaned(field, value):
    """Run the current production cleaner; accept it only when it deletes text."""
    if field == "course_location":
        from app.services.scraper.extractors.location import _normalise
        new = _normalise(value)
        if not new or new == value or location_problem(new):
            return None
        # Every kept word must already be in the stored value: never invent.
        if not set(re.findall(r"\w+", new.casefold())) <= set(re.findall(r"\w+", value.casefold())):
            return None
        return new
    if field == "intake_months":
        from app.services.scraper.field_normalizers import normalize_intake_months
        new = normalize_intake_months(value)
        if not new or new == value or problem(field, new):
            return None
        if not {m.casefold() for m in new} <= {str(v).strip().casefold() for v in value}:
            return None
        return new
    return None


def find(samples, fields):
    """Malformed rows per field, with the reason and any safe cleanup."""
    found = []
    for row in samples:
        for field in sorted(fields):
            key = SAMPLE_KEYS.get(field)
            if not key:
                continue
            value = row.get(key)
            reason = problem(field, value)
            if reason:
                found.append({"id": row["id"], "name": row["name"], "url": row.get("url"),
                              "field": field, "value": value, "reason": reason,
                              "cleaned": cleaned(field, value)})
    return found


def _render(value):
    if isinstance(value, list):
        return ", ".join(map(str, value)) or "blank"
    return "blank" if value in (None, "") else str(value)


def summary(checked, fields, found, applied, rechecks):
    names = " and ".join(LABELS.get(f, f) for f in sorted(fields))
    if not found:
        return (f"Checked {checked} pending courses in this review: no malformed {names} values found. "
                "Nothing was changed. If a specific course is wrong, give its name or row number.")
    reasons = {}
    for item in found:
        key = (item["field"], item["reason"])
        reasons[key] = reasons.get(key, 0) + 1
    lines = [f"Checked {checked} pending courses in this review and found {len(found)} malformed "
             f"{names} value(s):"]
    for (field, reason), count in sorted(reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"- {count} × {LABELS.get(field, field)} contains {reason}")
    if applied:
        lines.append(f"\nCleaned {len(applied)} value(s) directly (foreign text removed, nothing added), "
                     "with an audit entry. Examples:")
        for item in applied[:5]:
            lines.append(f"- {item['name']}: {_render(item['value'])} → {_render(item['cleaned'])}")
    if rechecks:
        lines.append(f"\nRechecking {len(rechecks)} other course(s) against their official pages, because the "
                     "correct value cannot be derived from the stored text alone.")
    lines.append("\nAll courses stay pending; nothing was approved or published.")
    return "\n".join(lines)


async def actor_automatic(service, thread_id):
    """Whether the requesting account opted into automatic pending-row work."""
    from app.config import settings
    from app.models.scrape_assistant import ScrapeAssistantThread
    from app.services.assistant_pending_automation import enabled
    async with service.AsyncSessionLocal() as db:
        thread = await db.get(ScrapeAssistantThread, thread_id)
        return bool(thread) and enabled(settings, thread.actor_id)


async def apply_cleanups(service, thread_id, turn_id, run_id, ctx, items):
    """Write deterministic cleanups under thread, permission and row-version fences.

    Returns ``(applied, versions)`` or ``None`` when the conversation turn was
    superseded.
    """
    from sqlalchemy import select
    from app.models import ScrapedCourse
    from app.models.audit import CourseAuditLog
    from app.models.scrape_assistant import ScrapeAssistantThread
    from app.models.user import User
    from app.permissions import user_has_permission
    from app.routers.auth import _payload_for, _perm_keys

    versions = dict(ctx["versions"])
    applied = []
    if not items:
        return applied, versions
    async with service.AsyncSessionLocal() as db:
        thread = (await db.execute(select(ScrapeAssistantThread).where(
            ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
            ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
        ).with_for_update())).scalar_one_or_none()
        if not thread:
            return None
        actor = await db.get(User, thread.actor_id)
        if not actor or not actor.is_active or not user_has_permission(
                _payload_for(actor, _perm_keys(actor)), "scraping.trigger"):
            raise PermissionError("Permission to edit pending records was revoked")
        by_id = {}
        for item in items:
            by_id.setdefault(item["id"], []).append(item)
        records = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id.in_(list(by_id)),
            ScrapedCourse.university_id == ctx["university_id"],
        ).with_for_update())).scalars().all()
        for record in records:
            if (record.status not in service.REVIEW_STATUSES
                    or service.row_version(record) != ctx["versions"].get(str(record.id))):
                continue  # changed since the review loaded: leave it for the recheck
            for item in by_id[record.id]:
                field = item["field"]
                if getattr(record, field) != item["value"]:
                    continue
                setattr(record, field, item["cleaned"])
                db.add(CourseAuditLog(
                    scraped_course_id=record.id, field_key=field, action="assistant_cleanup",
                    old_value=json.dumps(item["value"]), new_value=json.dumps(item["cleaned"]),
                    reason=(f"Staff reported a {LABELS.get(field, field)} bug; the stored value contained "
                            f"{item['reason']}. The current field cleaner removed that text; nothing was added."),
                    actor=str(thread.actor_id)))
                applied.append(item)
            try:
                from app.services.scraper.completeness import compute_completeness
                from app.services.scraper.requirement_status import build_requirement_status
                record.requirement_status = build_requirement_status(record, previous=record.requirement_status)
                record.completeness = compute_completeness(record).score
            except Exception:  # pragma: no cover - display metadata only
                pass
            await db.flush()
            versions[str(record.id)] = service.row_version(record)
        await db.commit()
    return applied, versions


async def handle(service, thread_id, turn_id, run_id, ctx, fields, actor_auto):
    """Find malformed rows; clean what is derivable; return the recheck cohort.

    Returns a dict with ``summary``, ``rows`` (for forced recheck), ``fields``
    and ``versions``; or ``None`` when the turn was superseded.
    """
    found = find(ctx["samples"], fields)
    direct = [item for item in found if item["cleaned"] is not None] if actor_auto else []
    result = await apply_cleanups(service, thread_id, turn_id, run_id, ctx, direct)
    if result is None:
        return None
    applied, versions = result
    done = {(item["id"], item["field"]) for item in applied}
    remaining = [item for item in found if (item["id"], item["field"]) not in done]
    rows, seen = [], set()
    for item in remaining:
        if item["id"] not in seen:
            seen.add(item["id"])
            rows.append({"id": item["id"], "name": item["name"], "url": item.get("url")})
    # A cleanup repeated across the review becomes a replay-validated,
    # per-university rule so the next scrape does not bring it back.
    from app.services import assistant_cleanup_rules
    try:
        rule = await assistant_cleanup_rules.learn(
            service, thread_id, turn_id, run_id, ctx, found, actor_auto)
    except Exception as exc:  # noqa: BLE001 - data cleanup already happened; report honestly
        import logging
        logging.getLogger(__name__).exception("cleanup rule learning failed")
        rule = {"status": "error", "note": f"No per-university rule was saved: {str(exc)[:160]}"}
    text = summary(len(ctx["samples"]), fields, found, applied, rows)
    if rule:
        text = text.replace("\nAll courses stay pending",
                            "\n" + rule["note"] + "\n\nAll courses stay pending", 1)
    return {
        "rule": rule,
        "summary": text,
        "rows": rows,
        "fields": {item["field"] for item in remaining},
        "versions": versions,
        "found": found,
        "applied": applied,
    }
