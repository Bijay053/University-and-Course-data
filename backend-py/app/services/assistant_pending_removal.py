"""Explicit staff removal or hold from a pending review is not a source-verification task."""
import json
import re
import uuid
from copy import deepcopy
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select


_PENDING_ONLY_STATUSES = {None, "pending", "review", "review_ready"}

_HOLD_CMD_RE = re.compile(
    r"\b(?:do\s+hold|(?:put|place|set|keep)\b[^.!?\n]{0,120}\bon\s+hold"
    r"|move\b[^.!?\n]{0,80}\bto\s+held"
    r"|mark\b[^.!?\n]{0,80}\bas\s+held"
    r"|(?:^|[.!?\n,]\s*)(?:please\s+)?hold\s+(?:the\s+|these\s+|those\s+|all\s+)?(?:\d+\s+)?"
    r"(?:(?:pending|named|[a-z]+\s+){0,4})(?:rows?|courses?|entries|records?)\b"
    r"|(?:^|[.!?\n,]\s*)(?:please\s+)?hold\s+(?:#\d{4,}|it\b|this\b|that\b|them\b|"
    r"(?:b\.?sc|m\.?sc|b\.?a|m\.?a|b\.?eng|m\.?eng|ll\.?b|ll\.?m|mba|pgdip|pgcert|fdsc|fda|bachelor|master|diploma|certificate|doctor)))",
    re.I,
)

_EXCLUDE_CMD_RE = re.compile(
    r"(?:^|[.!?\n]\s*)\s*(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
    r"(?:only\s+)?(?:remove|delete|exclude|reject)\b"
    r"|\b(?:this|that|it)\s+is\s+not\b[^.!?\n]{0,70}"
    r"\b(?:remove|delete|exclude|reject)\s+(?:it|this|that)\b",
    re.I,
)

_NO_INTL_FEE_RE = re.compile(
    r"\b(?:no|without|missing|blank|null)\s+(?:published\s+)?international\s+fee\b"
    r"|\binternational\s+fee\s+(?:is\s+)?(?:null|blank|missing|none)\b"
    r"|\bno\s+fee\s+shown\b",
    re.I,
)

_STOP_WORDS = {
    "the", "and", "for", "only", "with", "from", "this", "that", "these", "those",
    "row", "rows", "course", "courses", "entry", "entries", "record", "records",
    "pending", "review", "list", "exclude", "remove", "reject", "delete", "hold",
    "please", "named", "all", "are", "not", "part", "time", "full", "page", "shows",
    "reason", "evidence", "west", "london", "university", "uwl", "international",
    "student", "students", "fee", "fees", "eligible", "ineligible", "plus", "also",
}


def _positive(prompt):
    from app.services.assistant_eligibility import split_preservation
    positive, protected = split_preservation(prompt)
    negatives = re.compile(
        r"\b(?:do\s+not|don't|dont|never)\s+(?:remove|delete|exclude|reject|hold)\b"
        r".*?(?=[.;]\s|\n|$)", re.I,
    )
    return negatives.sub(" ", positive), protected + " " + " ".join(
        m.group() for m in negatives.finditer(positive))


def _has_explicit_ids_or_urls(text):
    return bool(
        re.search(r"\b(?:row|record)\s*#?\s*\d+\b", text, re.I)
        or re.search(r"(?<!\w)#\d{4,}\b", text)
        or re.search(r"https://[^\s<>\"']+", text)
    )


def _has_hold_intent(text):
    return bool(_HOLD_CMD_RE.search(text or ""))


def _has_exclude_intent(text):
    # "do HOLD not exclude" negates exclude in that clause; strip "not exclude" first.
    cleaned = re.sub(r"\bnot\s+(?:exclude|remove|reject|delete)\b", " ", text or "", flags=re.I)
    return bool(_EXCLUDE_CMD_RE.search(cleaned))


def requested(prompt):
    positive, _ = _positive(prompt)
    from app.services.assistant_name_cleanup import requested as name_cleanup_requested
    # Removing text from a course name edits that field; it never removes the
    # course, even when the instruction mentions all pending courses.
    if name_cleanup_requested(positive):
        return False
    from app.services.assistant_non_course import requested as non_course_requested
    text = re.sub(r"https://[^\s<>]+", " ", positive)
    has_ids = _has_explicit_ids_or_urls(positive)
    has_hold = _has_hold_intent(text)
    has_exclude = _has_exclude_intent(text)
    # A pure category such as "online only courses" or "part-time only courses"
    # belongs to those category handlers UNLESS the prompt explicitly names rows
    # by ID/URL or combines hold + exclude instructions.
    from app.services.assistant_online_exclusion import intent as online_intent
    from app.services.assistant_stored_category import category
    if not has_ids and not has_hold:
        if online_intent(prompt, []) or category(prompt):
            return False
    if not (has_exclude or has_hold):
        return False
    if re.search(
        r"\bread[- ]only\b|\b(?:only|just)\s+(?:explain|check|show|report|compare)\b"
        r"|\b(?:preview|should)\b|\b(?:do not|don't|never)\s+(?:run|change|apply|execute)\b"
        r"|^\s*(?:why|what|how|when|does|did)\b",
        positive, re.I,
    ):
        return False
    if has_hold:
        return True
    if has_ids:
        return True
    return bool(
        re.search(r"\bpending\b.{0,35}\b(?:list|review|courses?|entries|records?|rows?)\b"
                  r"|\bfrom\s+(?:this|the)\s+review\b"
                  r"|\bnamed\s+(?:pending\s+)?(?:rows?|courses?|entries|records?)\b",
                  positive, re.I)
        or re.fullmatch(r"\s*(?:please\s+)?(?:remove|delete|exclude|reject)\s+"
                        r"(?:it|this|that|them|these)(?:\s+(?:course|entry|record|row)s?)?\s*[.!]?\s*",
                        positive, re.I)
        or non_course_requested(positive)
    )


def _normal(value):
    return " ".join(re.findall(r"\w+", (value or "").casefold()))


def _url(value):
    parsed = urlsplit(value.rstrip(".,;!)"))
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold().removeprefix("www."),
                      parsed.path.rstrip("/"), parsed.query, ""))


def _extract_ids(text):
    ids = {int(v) for v in re.findall(r"\b(?:row|record)\s*#?\s*(\d+)\b", text, re.I)}
    ids |= {int(v) for v in re.findall(r"(?<!\w)#(\d{4,})\b", text)}
    return ids


def _match_partial_phrases(text, samples):
    """Match short descriptive course references like 'work-based day-release FdSc'
    or 'Executive MSc Aviation Data Analytics' against pending course names."""
    # Strip parenthetical notes like "(part-time only)"
    cleaned = re.sub(r"\([^)]*\)", " ", text)
    # Remove leading command words
    cleaned = re.sub(
        r"^\s*(?:please\s+)?(?:only\s+)?(?:remove|delete|exclude|reject|hold)\s+",
        "", cleaned, flags=re.I,
    )
    parts = re.split(r"\s*(?:;|\band\b|\bplus\b|\n)\s*", cleaned, flags=re.I)
    matched_by_id = {}
    for part in parts:
        part = re.sub(r"^\s*(?:the\s+)?\d+\s+", "", part.strip(), flags=re.I)
        tokens = [t for t in re.findall(r"[a-z0-9]+", part.casefold())
                  if len(t) >= 3 and t not in _STOP_WORDS]
        if len(tokens) < 2:
            continue
        hits = []
        for r in samples:
            r_norm = " " + _normal(r["name"]) + " "
            if all(f" {tok} " in r_norm for tok in tokens):
                hits.append(r)
        for r in hits:
            matched_by_id[r["id"]] = r
    return list(matched_by_id.values())


def _references(text, samples, *, allow_partial=False):
    ids = _extract_ids(text)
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
    if len(rows) > 1:
        # If one matched course name is a strict substring of another matched
        # course name (e.g. "Foundation Years" inside "Foundation Years Information")
        # within a single unseparated phrase, treat as ambiguous (matches existing
        # safety test). Multiple distinct course names are allowed.
        norms = [_normal(r["name"]) for r in rows]
        has_subsumed = any(
            i != j and f" {norms[i]} " in f" {norms[j]} "
            for i in range(len(norms)) for j in range(len(norms))
        )
        if has_subsumed:
            return [], True
        return rows, True
    if len(rows) == 1:
        return rows, True
    if allow_partial:
        partial = _match_partial_phrases(text, samples)
        if partial:
            return partial, True
    return [], False


def _extract_reason(prompt, kind):
    if kind == "hold":
        m = re.search(
            r"\bhold\s+reason\s*:?\s*([^.\n]+)", prompt, re.I,
        )
        if m:
            return m.group(1).strip(" .;")[:500]
        m2 = re.search(r"\breason\s*:?\s*([^.\n]+)", prompt, re.I)
        if m2:
            return m2.group(1).strip(" .;")[:500]
        return "international_eligibility_unconfirmed / international_fee_unverified"
    m = re.search(r"\breason\s*:?\s*([^\n]{5,500})", prompt, re.I)
    if m:
        return m.group(1).strip(" .;")[:500]
    return prompt[:1200]


def _pending_samples(samples):
    return [r for r in samples if r.get("status") in _PENDING_ONLY_STATUSES]


def plan_actions(prompt, samples, messages):
    """Resolve exclude and/or hold targets from a single staff prompt."""
    positive, protected = _positive(prompt)
    blocked, _ = _references(protected, samples)
    protected_ids = {r["id"] for r in blocked}
    pending = _pending_samples(samples)

    has_hold = _has_hold_intent(positive)
    has_exclude = _has_exclude_intent(positive)

    exclude_rows = []
    hold_rows = []

    if has_hold and has_exclude:
        # Split into sentences/clauses so hold clauses and exclude clauses don't cross-match.
        clauses = [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n+", positive) if c.strip()]
        hold_clauses = []
        exclude_clauses = []
        for cl in clauses:
            cl_has_hold = _has_hold_intent(cl) or bool(_NO_INTL_FEE_RE.search(cl))
            cl_has_excl = _has_exclude_intent(cl)
            if cl_has_excl and not cl_has_hold:
                exclude_clauses.append(cl)
            elif cl_has_hold and not cl_has_excl:
                hold_clauses.append(cl)
            elif cl_has_excl and cl_has_hold:
                # e.g. "only exclude X" after a hold phrase in same sentence
                parts = re.split(r"(?=\b(?:only\s+)?(?:exclude|remove|reject|delete)\b)", cl, maxsplit=1, flags=re.I)
                if len(parts) == 2:
                    hold_clauses.append(parts[0])
                    exclude_clauses.append(parts[1])
                else:
                    hold_clauses.append(cl)
        excl_text = " . ".join(exclude_clauses)
        hold_text = " . ".join(hold_clauses)

        if excl_text:
            e_rows, _ = _references(excl_text, pending, allow_partial=True)
            exclude_rows = [r for r in e_rows if r["id"] not in protected_ids]
        exclude_ids = {r["id"] for r in exclude_rows}

        if hold_text:
            h_rows, h_explicit = _references(hold_text, pending, allow_partial=False)
            if h_explicit:
                hold_rows = [r for r in h_rows if r["id"] not in protected_ids and r["id"] not in exclude_ids]
            elif _NO_INTL_FEE_RE.search(hold_text):
                hold_rows = [
                    r for r in pending
                    if r.get("fee") is None and r["id"] not in protected_ids and r["id"] not in exclude_ids
                ]
        return {
            "exclude": exclude_rows,
            "hold": hold_rows,
            "exclude_reason": _extract_reason(excl_text or positive, "exclude"),
            "hold_reason": _extract_reason(positive, "hold"),
        }

    if has_hold:
        h_rows, h_explicit = _references(positive, pending, allow_partial=True)
        if h_explicit:
            hold_rows = [r for r in h_rows if r["id"] not in protected_ids]
        elif _NO_INTL_FEE_RE.search(positive):
            hold_rows = [
                r for r in pending
                if r.get("fee") is None and r["id"] not in protected_ids
            ]
        elif messages:
            prior = next((m for m in reversed(messages[:-1]) if m.get("role") == "assistant"), {})
            prior_urls = {_url(item["url"]) for item in (prior.get("resolvedCourses") or []) if item.get("url")}
            if prior_urls:
                hold_rows = [
                    r for r in pending
                    if r.get("url") and _url(r["url"]) in prior_urls and r["id"] not in protected_ids
                ]
            if not hold_rows and prior.get("content"):
                p_rows, p_exp = _references(prior["content"], pending, allow_partial=False)
                if p_exp and len(p_rows) == 1 and p_rows[0]["id"] not in protected_ids:
                    hold_rows = p_rows
        return {
            "exclude": [],
            "hold": hold_rows,
            "exclude_reason": "",
            "hold_reason": _extract_reason(positive, "hold"),
        }

    # Pure exclude / remove path
    exclude_rows = resolve(prompt, samples, messages)
    return {
        "exclude": exclude_rows,
        "hold": [],
        "exclude_reason": _extract_reason(positive, "exclude"),
        "hold_reason": "",
    }


def resolve(prompt, samples, messages):
    positive, protected = _positive(prompt)
    blocked, _ = _references(protected, samples)
    protected_ids = {r["id"] for r in blocked}
    rows, explicit = _references(positive, samples, allow_partial=False)
    if not explicit:
        target = re.sub(r"^\s*(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
                        r"(?:only\s+)?(?:remove|delete|exclude|reject)\s+", "", positive, flags=re.I)
        target = re.split(r"\s+from\b", target, maxsplit=1, flags=re.I)[0].strip(" .!")
        if re.fullmatch(r"(?:it|this|that|them|these)(?:\s+(?:course|entry|record|row)s?)?", target, re.I):
            # Resolve only within the immediately preceding exchange in this owned
            # thread. Never borrow an older topic or another review's references.
            prior = list(messages)
            if prior and prior[-1].get("role") == "user" and prior[-1].get("content") == prompt:
                prior.pop()
            for message in reversed(prior[-2:]):
                rows, explicit = _references(message.get("content", ""), samples)
                if explicit:
                    break
            if re.fullmatch(r"(?:it|this|that)(?:\s+(?:course|entry|record|row))?", target, re.I) and len(rows) != 1:
                return []
            rows = [r for r in rows if r["id"] not in protected_ids]
            # A pronoun is not permission to turn a large review into a bulk deletion.
            return rows if 0 < len(rows) <= 10 else []
        # Try partial/descriptive course name match when explicitly named (not a pronoun)
        rows = _match_partial_phrases(positive, _pending_samples(samples))
        rows = [r for r in rows if r["id"] not in protected_ids]
        return rows
    rows = [r for r in rows if r["id"] not in protected_ids]
    return rows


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
        plan = plan_actions(prompt, ctx["samples"], thread.messages)
        excl_targets = plan["exclude"]
        hold_targets = plan["hold"]
        all_targets = excl_targets + hold_targets
        excl_ids = {r["id"] for r in excl_targets}
        hold_ids = {r["id"] for r in hold_targets}

        user = await db.get(User, thread.actor_id)
        allowed = bool(user and user.is_active and user_has_permission(
            _payload_for(user, _perm_keys(user)), "scraping.trigger"))

        # Scope to the university's pending review when provider-wide context is
        # active (review rows can span a university's resume chain across jobs);
        # otherwise fence strictly to thread.job_id.
        records = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id.in_([r["id"] for r in all_targets]),
            ScrapedCourse.university_id == ctx["university_id"],
            ScrapedCourse.status == "pending",
        ).order_by(ScrapedCourse.id).with_for_update())).scalars().all() if all_targets else []

        unchanged = bool(all_targets) and len(records) == len(all_targets) and all(
            r.status in service.REVIEW_STATUSES and
            service.row_version(r) == ctx["versions"].get(str(r.id)) for r in records)

        undo, details = [], []
        excluded_records, held_records = [], []
        if allowed and unchanged:
            excl_reason = "staff_requested_pending_removal: " + (plan["exclude_reason"] or prompt[:1200])
            hold_reason = "staff_requested_hold: " + (plan["hold_reason"] or "international_eligibility_unconfirmed / international_fee_unverified")
            for row in records:
                is_hold = row.id in hold_ids
                original = {
                    "id": row.id,
                    "status": row.status,
                    "reason": row.rejection_reason,
                    "reviewedAt": row.reviewed_at.isoformat() if row.reviewed_at else None,
                    "eligibilityStatus": row.eligibility_status,
                    "eligibilityReason": row.eligibility_reason,
                    "pubDecision": row.pub_decision,
                    "pubDecisionReason": row.pub_decision_reason,
                }
                if is_hold:
                    _em_next = dict(row.extraction_method or {}) if isinstance(row.extraction_method, dict) else {}
                    original["previousStaffHold"] = _em_next.get("staff_hold")
                    _em_next["staff_hold"] = {
                        "active": True,
                        "reason": hold_reason,
                        "actor": str(thread.actor_id),
                        "at": service.now().isoformat(),
                    }
                    row.extraction_method = _em_next
                    row.status = "needs_confirmation"
                    row.rejection_reason = hold_reason
                    row.eligibility_status = "needs_confirmation"
                    row.eligibility_reason = hold_reason
                    row.pub_decision = "hold"
                    row.pub_decision_reason = hold_reason
                    row.reviewed_at = service.now()
                    original.update(
                        excludedStatus="needs_confirmation",
                        excludedVersion=service.row_version(row),
                        excludedReason=hold_reason,
                        excludedAt=row.reviewed_at.isoformat(),
                    )
                    undo.append(original)
                    held_records.append(row)
                    db.add(CourseAuditLog(
                        scraped_course_id=row.id, field_key="status", action="assistant_hold",
                        old_value=json.dumps(original),
                        new_value='{"status":"needs_confirmation"}', reason=hold_reason, actor=str(thread.actor_id)))
                    db.add(ScrapeFeedback(
                        university_id=row.university_id, scraped_course_id=row.id, course_name=row.course_name,
                        field_key="review_status", issue_type="manual_hold", reason=hold_reason, status="active"))
                    details.append({"id": row.id, "url": row.course_website, "status": "held",
                                    "message": f"{row.course_name} (#{row.id}) — placed on hold ({plan['hold_reason']})."})
                else:
                    row.status, row.rejection_reason, row.reviewed_at = "rejected", excl_reason, service.now()
                    original.update(
                        excludedStatus="rejected",
                        excludedVersion=service.row_version(row),
                        excludedReason=excl_reason,
                        excludedAt=row.reviewed_at.isoformat(),
                    )
                    undo.append(original)
                    excluded_records.append(row)
                    db.add(CourseAuditLog(
                        scraped_course_id=row.id, field_key="status", action="assistant_exclude",
                        old_value=json.dumps(original),
                        new_value='{"status":"rejected"}', reason=excl_reason, actor=str(thread.actor_id)))
                    db.add(ScrapeFeedback(
                        university_id=row.university_id, scraped_course_id=row.id, course_name=row.course_name,
                        field_key="review_status", issue_type="manual_reject", reason=excl_reason, status="active"))
                    details.append({"id": row.id, "url": row.course_website, "status": "excluded",
                                    "message": f"{row.course_name} (#{row.id}) — removed at your request."})
            await db.flush()
            if excluded_records:
                saved_excl = (await db.execute(select(ScrapedCourse.id).where(
                    ScrapedCourse.id.in_([r.id for r in excluded_records]), ScrapedCourse.status == "rejected",
                ))).scalars().all()
                if set(saved_excl) != {r.id for r in excluded_records}:
                    raise RuntimeError("Pending removal could not be verified")
            if held_records:
                saved_held = (await db.execute(select(ScrapedCourse.id).where(
                    ScrapedCourse.id.in_([r.id for r in held_records]), ScrapedCourse.status == "needs_confirmation",
                ))).scalars().all()
                if set(saved_held) != {r.id for r in held_records}:
                    raise RuntimeError("Pending hold could not be verified")

        if undo:
            parts = []
            if excluded_records:
                excl_names = ", ".join(r.course_name for r in excluded_records[:10])
                if len(excluded_records) > 10:
                    excl_names += f" (+{len(excluded_records) - 10} more)"
                parts.append(
                    f"Removed {len(excluded_records)} pending {'entry' if len(excluded_records) == 1 else 'entries'}: {excl_names}."
                )
            if held_records:
                held_names = ", ".join(r.course_name for r in held_records[:10])
                if len(held_records) > 10:
                    held_names += f" (+{len(held_records) - 10} more)"
                parts.append(
                    f"Placed {len(held_records)} pending {'entry' if len(held_records) == 1 else 'entries'} on hold "
                    f"(reason: {plan['hold_reason']}): {held_names}."
                )
            summary = (
                " ".join(parts)
                + " No website check or additional confirmation was needed for your explicit request. "
                "Undo is available. Nothing was approved, published or permanently deleted."
            )
        elif not all_targets:
            summary = ("No entry was removed because the referenced pending course was not unambiguous "
                       "in this review. Specify its course name, row number or URL.")
        else:
            summary = ("No entry was removed: permission or the pending record changed. "
                       "Approved and published courses were left unchanged.")

        action_kind = "hold_pending" if (held_records and not excluded_records) else "remove_pending"
        action_label = (
            "Place on hold" if (held_records and not excluded_records)
            else "Remove / hold pending rows" if (held_records and excluded_records)
            else "Remove from pending list"
        )
        actions = [] if not undo else [
            {"id": uuid.uuid4().hex, "kind": action_kind, "label": action_label,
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
        event_title = (
            "Pending entries updated" if (held_records and excluded_records)
            else "Pending entries placed on hold" if held_records
            else "Pending entry removed" if excluded_records
            else "Pending removal not applied"
        )
        items.append(service.event(event_title,
                                   status="completed" if undo else "error", detail=summary))
        thread.messages, thread.activity = messages, items
        thread.status, thread.run_id, thread.phase, thread.error = "ready", None, summary, None
        thread.updated_at = service.now()
        await db.commit()
    return True
