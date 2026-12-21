"""Route explicit existing-course field edits before any discovery inference."""
import json
import logging
import re
import uuid
from sqlalchemy import select
from app.models import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.models.scrape_assistant import ScrapeAssistantThread
from app.services.scraper.excelsia_source import facts, intake_months, owned


def evidence_edit_fields(prompt):
    """Resolve positive existing-field instructions without dropping companions."""
    from app.services.scrape_assistant_autorun import preview_requested
    from app.services.assistant_action_scope import catalogue_forbidden
    if preview_requested(prompt) or re.search(
        r"\bread[- ]only\b|\b(?:only|just)\s+(?:explain|compare|investigate|report)\b",
        prompt, re.I,
    ):
        return set()
    from app.services.assistant_short_requests import parse
    short = parse(prompt)
    if short is not None:
        return short["fields"]
    text = re.sub(r"https?://\S+", " ", prompt).replace("’", "'")
    # Strip quoted page excerpts so words inside quotes (e.g. "enrolling on...",
    # "starting in...") do not inject unrelated target fields.
    text = re.sub(r'"[^"\n]{8,}"', " ", text)
    # Strip retrospective parentheticals like "(overwritten during intake repair)"
    text = re.sub(r"\([^)\n]{0,120}(?:overwritten|regression|earlier|before|morning)[^)\n]*\)", " ", text, flags=re.I)
    positive = " ".join(
        re.split(r"\b(?:do not|don't|dont|never)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in re.split(r"[.;!?\n]|\b(?:but|then|however)\b", text, flags=re.I)
    )
    if (not re.search(r"\b(?:fix|correct|repair|update|add|set|edit|fill|re-?extract)\b", positive, re.I)
            or re.search(r"\b(?:scraper|extractor)\b", positive, re.I)
            or not catalogue_forbidden(positive)):
        return set()
    patterns = {
        "international_fee": r"\b(?:fees?|tuition)\b",
        "fee_year": r"\bfee\s+years?\b",
        "ielts_overall": r"\bielts\b",
        "intake_months": r"\b(?:intakes?|start\s+dates?)\b",
        "duration": r"\bdurations?\b",
        "course_location": r"\b(?:locations?|campus)\b",
        "study_mode": r"\b(?:study\s+mode|delivery)\b",
        "study_load": r"\b(?:study\s+load|full[- ]?time)\b",
    }
    matched = {field for field, pattern in patterns.items() if re.search(pattern, positive, re.I)}
    if "international_fee" in matched:
        matched.add("fee_year")
    return matched


def is_pending_field_repair_request(prompt: str) -> bool:
    """True when staff explicitly ask to repair/fill fields on pending rows.

    Used to prevent held-row recheck or code-repair short-circuits from hijacking
    a pending-rows field repair request (e.g. when the prompt also asks to report
    excluded/held courses or mentions IELTS bands).
    """
    text = (prompt or "").strip()
    if not text:
        return False
    targets_pending = bool(re.search(
        r"\bpending\b(?:\s+[\w&'’-]+){0,6}\s+\b(?:rows?|courses?|records?|items?|programmes?|programs?|degrees?)\b"
        r"|\bfield\s+repair\b[^\n.!?]{0,80}\bpending\b",
        text,
        re.I,
    ))
    return targets_pending and bool(evidence_edit_fields(text))


def _current_review_request(prompt):
    """Recognise a generic field directive, never an unmatched named course."""
    directive = re.split(r"[.;!?\n]", prompt, maxsplit=1)[0]
    match = re.fullmatch(
        r"\s*(?:please\s+)?(?:fix|correct|repair|update|fill)\s+(.+?)\s+"
        r"(?:in|for|across|throughout)\s+(?:this|(?:the\s+)?current|open)\s+review\s*",
        directive, re.I,
    )
    if not match:
        return False
    # A course name, URL, row selector or literal value must not silently turn
    # into a review-wide operation just because no matching row was found.
    words = set(re.findall(r"\w+", match.group(1).casefold()))
    allowed = set(
        "the all remaining incorrect wrong missing existing pending current "
        "international tuition fee fees ielts overall individual each four component "
        "components band bands score scores listening reading writing speaking "
        "and duration durations intake intakes start dates course location locations "
        "campus campuses study mode delivery".split()
    )
    return bool(words) and words <= allowed


def missing_value_request(prompt):
    """Blank-value recovery is a different operation from malformed-value repair."""
    return bool(re.search(r"\b(?:missing|blank|empty|no)\s+(?:\w+\s+){0,2}"
                          r"(?:intakes?|locations?|campus(?:es)?|fees?|tuition|ielts|study\s+modes?)\b"
                          r"|\b(?:fill|backfill)\b", prompt, re.I))


_UNVERIFIED_TOKEN = (
    r"(?:unverified|unveriified|unverify|un-verified|unversified|"
    r"universified|univerified|unverfied|unverifed|not\s+(?:yet\s+)?verified)"
)


def _positive_clauses(prompt: str) -> str:
    text = re.sub(r"https?://\S+", " ", prompt or "", flags=re.I)
    return " ".join(
        re.split(r"\b(?:do not|don't|dont|never)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in re.split(r"[.;!?\n]|\b(?:but|then|however)\b", text, flags=re.I)
    )


def unverified_english_requested(prompt: str) -> bool:
    """True when staff ask to repair only courses whose IELTS/English is not verified."""
    pos = _positive_clauses(prompt)
    if not re.search(rf"\b{_UNVERIFIED_TOKEN}\b|\bneeds?\s+(?:ielts\s+|english\s+)?verification\b", pos, re.I):
        return False
    return bool(re.search(r"\b(?:ielts|english(?:\s+language)?|bands?|scores?)\b", pos, re.I))


def missing_english_requested(prompt: str) -> bool:
    """True when staff ask to repair only courses missing IELTS overall or bands."""
    pos = _positive_clauses(prompt)
    return bool(re.search(
        r"\b(?:missing|blank|empty|without|no)\s+(?:\w+\s+){0,2}(?:ielts|english\s+scores?|ielts\s+bands?)\b"
        r"|\bielts(?:\s+(?:overall|scores?|bands?))?\s+(?:is|are)\s+(?:missing|blank|empty)\b",
        pos, re.I,
    ))


def row_needs_ielts_verification(row: dict, *, bands_requested: bool = False) -> bool:
    """Select only courses that actually need IELTS verification or band backfill."""
    ev = row.get("englishVerification")
    if bands_requested:
        if ev != "verified":
            return True
        if row.get("ielts") is None:
            return True
        bands = row.get("ieltsBands")
        if isinstance(bands, dict) and any(v is None for v in bands.values()):
            return True
        return False
    if ev not in ("verified", "overall_only"):
        return True
    return row.get("ielts") is None


def row_missing_ielts(row: dict, *, bands_requested: bool = False) -> bool:
    if row.get("ielts") is None:
        return True
    if bands_requested:
        bands = row.get("ieltsBands")
        if isinstance(bands, dict) and any(v is None for v in bands.values()):
            return True
    return False


def field_recheck_options(action):
    """Only server-generated, selected-field rechecks may revisit populated values."""
    from app.services.assistant_short_requests import EXTRA_FIELDS
    fields = sorted(set(action.get("_officialFieldRecheck", []))
                    & set(action.get("fields", []))
                    & (EXTRA_FIELDS | {"international_fee", "intake_months", "duration", "course_location", "study_mode"})
                    - set(action.get("_missingOnlyFields", [])))
    if not fields:
        return {}
    return {
        "forceFields": fields,
        "forceReasons": {field: "Staff requested correction of this existing field. "
                         "Recheck its own applicable official evidence; preserve unsupported or conflicting values."
                         for field in fields},
    }


def existing_ielts_recheck(action):
    """Explicit, source-gated rechecks use the existing targeted refresh mode.

    Missing-only recovery remains issue-aware. A correction request must not
    skip existing scores merely because all five numbers are populated.
    """
    return (
        action.get("kind") == "fix_fields"
        and action.get("_officialIeltsRecheck") is True
        and "ielts_overall" in set(action.get("fields", []))
        and "ielts_overall" in set(action.get("_officialFieldRecheck", []))
        and bool(action.get("_evidenceUrls"))
    )


def explicit_course_import(prompt, university_name=""):
    """Course imports are not unsupported field edits on matching review rows."""
    text = re.sub(r"https?://\S+", " ", prompt)
    # Provider names are selectors, not field names or replacement values.
    names = {university_name.strip(),
             re.sub(r"\buniversity\b", "", university_name, flags=re.I).strip()}
    for name in sorted(filter(None, names), key=len, reverse=True):
        text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", " ", text, flags=re.I)
    return bool(re.search(
        r"\b(?:add|fetch|import|recover)\s+"
        r"(?:(?:this|that|these|those|the|a|an|missing|new|requested|following|"
        r"selected|specific|all|one|two|three|\d+)\s+)*"
        r"(?:courses?|programmes?|programs?)\b",
        text, re.I,
    ))


def edit_field(prompt):
    if re.search(r"\b(?:don't|do not|never)\s+(?:add|set|change|update|edit)\b", prompt, re.I):
        return None
    if re.search(r"\badd\s+(?:this\s+)?course\b", prompt, re.I):
        return None
    match = re.search(r"\b(?:add|set|change|update|edit)\s+(?:the\s+)?"
                      r"(intakes?|fees?|tuition|ielts|duration|location|campus|course name)\b", prompt, re.I)
    return match.group(1).lower() if match else None


def evidence_edit_field(prompt, messages=()):
    """Resolve a field-only follow-up, never reuse an assistant's numeric claim."""
    requested = evidence_edit_fields(prompt)
    if len(requested) == 1:
        return {"international_fee": "fee", "ielts_overall": "ielts",
                "intake_months": "intakes", "course_location": "location",
                "study_mode": "study_mode", "duration": "duration"}.get(next(iter(requested)), next(iter(requested)))
    direct = edit_field(prompt)
    if direct:
        return direct
    if re.search(r"\b(?:retry|rerun)\b", prompt, re.I):
        from app.services.scrape_assistant_autorun import execution_requested
        if not execution_requested(prompt):
            return None
        from app.services.assistant_action_scope import catalogue_forbidden, discovery_negated
        positive = re.split(r"\b(?:do not|don't|never)\b", prompt, flags=re.I)[0]
        fields = set(re.findall(r"\b(?:fees?|tuition|ielts|duration|location|campus)\b", positive, re.I))
        fields = {"fee" if f.lower() in {"fee","fees","tuition"} else f.lower() for f in fields}
        if len(fields) == 1 and (catalogue_forbidden(prompt) or discovery_negated(prompt)):
            return next(iter(fields))
    if not re.search(r"\b(?:add|set|change|update|edit|fix|correct)\b", prompt, re.I):
        return None
    if re.search(r"\b(?:don't|do not|never|only explain|read.only)\b", prompt, re.I):
        return None
    if not re.search(r"\b(?:each|all|individual|missing)\s+(?:ielts\s+)?bands?\b", prompt, re.I):
        return None
    if re.search(r"\bielts\b", prompt, re.I):
        return "ielts"
    # Continue through repeated band-only follow-ups, but never cross another
    # user topic. Page/assistant text cannot supply an instruction or a value.
    previous = [m.get("content", "") for m in messages if m.get("role") == "user"]
    if previous and previous[-1] == prompt:
        previous.pop()
    for prior in reversed(previous):
        if re.search(r"\bielts\b", prior, re.I):
            return "ielts"
        if not re.search(r"\b(?:each|all|individual|missing)\s+bands?\b", prior, re.I):
            break
    return None


async def handle_field_edit(service, thread_id, turn_id, run_id, ctx, prompt, messages=()):
    # A document is evidence to investigate, not a literal replacement value.
    # In particular "update each band IELTS" used to fall into unsupported
    # manual editing before the source reader ever saw the supplied PDF.
    from app.services.scrape_assistant_autorun import preview_requested
    if document_research_requested(prompt) or preview_requested(prompt):
        return False
    from app.services.assistant_short_requests import parse, resolve as short_scope
    short = parse(prompt)
    from app.services.assistant_named_delivery_scope import resolve as named_scope, clarification
    named = short_scope(short, ctx["samples"]) if short is not None else named_scope(prompt, ctx["samples"])
    if named is not None and named["state"] != "resolved":
        await service.save_research_reply(thread_id, turn_id, run_id, {
            "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
            "content": clarification(named), "actions": [], "sources": [],
        }, detail="Course names need clarification; no correction started.")
        return True
    from app.services.assistant_saved_location_sources import requested_rows, prepare_review, resolve_request
    location_prompt = resolve_request(prompt, messages)
    placeholder_rows = (None if short is not None else
                        requested_rows(location_prompt, ctx["samples"], ctx.get("name", "")))
    if placeholder_rows:
        if await prepare_review(service, thread_id, turn_id, run_id, ctx, placeholder_rows):
            return True
    from app.services.assistant_eligibility import scope
    from app.services.assistant_university_scope import existing_course_scope
    rows = existing_course_scope(prompt, ctx["samples"],
                                 university_name=ctx.get("name", ""), home=ctx.get("home", ""))
    from app.services.worcester_course_source import is_course as worcester_course
    from urllib.parse import urldefrag, urlsplit
    supplied = re.findall(r"https://[^\s<>\"'`]+", prompt, re.I)
    if (len(supplied) == 1 and worcester_course(supplied[0])
            and urlsplit(supplied[0]).query and not html_guidance_research_requested(prompt)):
        # A same-named sibling intake/option is not the selected course. Keep
        # the source's option query in identity rather than matching by name.
        exact = urldefrag(supplied[0].rstrip(".,);"))[0]
        rows = [r for r in rows if urldefrag(r.get("url") or "")[0] == exact]
    requested_fields = evidence_edit_fields(prompt)
    from app.services.assistant_short_requests import missing_location_requested, location_missing
    missing_locations_only = (
        requested_fields == {"course_location"} and missing_location_requested(prompt)
    )
    if placeholder_rows is not None:
        rows = placeholder_rows
        requested_fields = {"course_location"}
    if short is None and placeholder_rows is None and not rows and requested_fields and _current_review_request(prompt):
        rows = scope("Fix all courses. " + prompt, ctx["samples"])
    # Independent evidence reading runs when explicitly requested or when a
    # sanity-flagged field is targeted on a live DB-backed assistant service.
    # Existing anomaly-cleanup and bulk fix_fields contracts stay intact.
    from app.services import assistant_independent_reader as independent
    from app.services.scrape_assistant_autorun import execution_requested as independent_execution
    _independent_explicit = bool(re.search(
        r"\b(?:independent(?:ly)?|re-?read|central\s+page|sanity|with\s+evidence)\b",
        prompt or "", re.I,
    ))
    _has_db_service = hasattr(service, "AsyncSessionLocal") and bool(ctx.get("university_id"))
    _is_bulk_reextract = bool(re.search(r"\bre-?extract\b", prompt or "", re.I)) and not _independent_explicit
    import importlib.util as _importlib_util
    _has_independent_repair = _importlib_util.find_spec("app.services.assistant_independent_repair") is not None
    if (_has_db_service and _has_independent_repair and not _is_bulk_reextract
            and requested_fields and requested_fields <= independent.FIELDS
            and independent_execution(prompt) and (len(rows) <= 10 or _independent_explicit)):
        independent_rows = rows if _independent_explicit else [
            r for r in rows if (independent.flagged_fields(r) & requested_fields)
        ]
        if not independent_rows and short is None and placeholder_rows is None and _independent_explicit:
            from app.services.assistant_field_anomalies import bug_report_requested, find
            malformed = {i["id"] for i in find(ctx["samples"], requested_fields)}
            if named is None and bug_report_requested(prompt):
                independent_rows = [r for r in ctx["samples"] if r["id"] in malformed]
        if independent_rows:
            from app.services.assistant_independent_repair import prepare
            if await prepare(service, thread_id, turn_id, run_id, ctx, independent_rows,
                             requested_fields, missing_only=bool(
                                 (short and short["missing_only"]) or missing_value_request(prompt))):
                return True
    anomaly_note = ""
    code_ref = None
    if (short is None and placeholder_rows is None and not rows and requested_fields
            and not missing_value_request(prompt)):
        from app.services.assistant_field_anomalies import SAMPLE_KEYS, bug_report_requested, handle as repair_anomalies
        from app.services.scrape_assistant_autorun import execution_requested
        if (requested_fields & set(SAMPLE_KEYS) and execution_requested(prompt)
                and (bug_report_requested(prompt) or _current_review_request(prompt))):
            # A symptom report ("why is there a date in the location") names a
            # field, not a course. Select malformed rows across this review.
            from app.services.assistant_field_anomalies import actor_automatic
            outcome = await repair_anomalies(service, thread_id, turn_id, run_id, ctx,
                                             requested_fields & set(SAMPLE_KEYS),
                                             await actor_automatic(service, thread_id))
            if outcome is None:
                return True
            if outcome["found"]:
                # Data cleanup fixes these rows; a sandbox-validated extractor
                # repair stops the same bug recurring on future scrapes.
                from app.services.code_repair import workflow as code_repair
                try:
                    code_ref = await code_repair.start(service, thread_id, ctx, outcome["found"], report=prompt)
                except Exception:
                    logging.getLogger(__name__).exception("could not queue assistant code repair")
                    code_ref = None
            if not outcome["rows"]:
                from app.services.code_repair.workflow import chat_note
                await service.save_research_reply(thread_id, turn_id, run_id, {
                    "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
                    "content": outcome["summary"] + chat_note(code_ref), "sources": [],
                    **({"codeRepair": code_ref} if code_ref else {}),
                    "actions": ([{"id": uuid.uuid4().hex, "kind": "fix_fields", "state": "completed",
                                  "label": "Cleaned malformed values",
                                  "fields": sorted({i["field"] for i in outcome["applied"]}),
                                  "courseCount": len({i["id"] for i in outcome["applied"]}),
                                  "jobId": ctx["job"]["id"],
                                  "resultSummary": f"{len(outcome['applied'])} value(s) cleaned"}]
                                if outcome["applied"] else []),
                }, detail="Review-wide field check completed.")
                return True
            rows = outcome["rows"]
            requested_fields = outcome["fields"]
            ctx = {**ctx, "versions": outcome["versions"]}
            from app.services.code_repair.workflow import chat_note
            anomaly_note = outcome["summary"] + chat_note(code_ref) + "\n\n"
    field = "location" if placeholder_rows is not None else evidence_edit_field(prompt, messages)
    if anomaly_note:
        field = "multiple"
    if len(requested_fields) > 1:
        field = "multiple"
    if short is not None:
        # These are source-backed refreshes, not literal/single-row intake edits.
        field = "multiple"
    if missing_locations_only:
        field = "multiple"
    if not field:
        # On an existing course, an unrecognised field must not become an
        # implicit add-course operation. Explicit add-course requests retain
        # their separate discovery path.
        explicit_course = explicit_course_import(prompt, ctx.get("name", ""))
        from app.services.scrape_assistant_autorun import execution_requested
        if (rows and not explicit_course and execution_requested(prompt)
                and re.search(r"\b(?:add|set|change|update|edit)\s+\w+", prompt, re.I)):
            field = "unsupported"
        else:
            return False
    from app.services.assistant_missing_fees import requested as missing_fees_requested, missing as fee_missing
    missing_fees_only = (
        requested_fields == {"international_fee"}
        and (bool(short and short["fee_filter"]) or missing_fees_requested(prompt))
    )
    if missing_fees_only and short is None:
        # Explicit row/name/URL/preservation scope is already resolved above.
        # "All courses missing fee" must not force a recheck of every filled fee.
        rows = [row for row in rows if fee_missing(row)]
    if missing_locations_only:
        # Select before probing sources or building the displayed/queued scope.
        # An example URL plus "all missing locations" is not an all-row recheck.
        rows = [row for row in rows if location_missing(row)]
    ielts_bands_requested = bool(
        "ielts_overall" in requested_fields
        and re.search(
            r"\b(?:ielts\s+bands?|overall\s+(?:and|&|\+)\s+bands?|component\s+(?:bands?|scores?)|sub[- ]?bands?|"
            r"(?:each|every|individual|all\s+(?:four|4)|missing)\s+(?:ielts\s+)?(?:bands?|components?)|"
            r"listening[,/\s]+reading|reading[,/\s]+writing|writing[,/\s]+speaking)\b",
            prompt, re.I,
        )
    )
    unverified_english_only = bool(
        ("ielts_overall" in requested_fields or "english_requirements" in requested_fields)
        and (bool(short and short.get("unverified_english_only")) or unverified_english_requested(prompt))
    )
    missing_english_only = bool(
        "ielts_overall" in requested_fields
        and not unverified_english_only
        and missing_english_requested(prompt)
    )
    if unverified_english_only and rows:
        rows = [
            row for row in rows
            if row_needs_ielts_verification(row, bands_requested=ielts_bands_requested)
        ]
    elif missing_english_only and rows:
        rows = [
            row for row in rows
            if row_missing_ielts(row, bands_requested=ielts_bands_requested)
        ]
    if (
        "intake_months" in requested_fields
        and rows
        and re.search(r"\b(?:missing|blank|empty|without|no)\s+(?:\w+\s+){0,2}(?:intakes?|start\s+dates?)\b", _positive_clauses(prompt), re.I)
    ):
        rows = [row for row in rows if not row.get("intakes")]
    if (
        "study_mode" in requested_fields
        and rows
        and re.search(r"\b(?:missing|blank|empty|without|no)\s+(?:\w+\s+){0,2}(?:study\s+modes?|delivery)\b", _positive_clauses(prompt), re.I)
    ):
        rows = [row for row in rows if not (row.get("studyMode") or "").strip()]
    _explicit_all_scope = bool(re.search(
        r"\b(?:all|every)\s+(?:(?:the|existing|remaining|pending|current)\s+)*"
        r"(?:courses?|records?|rows?|programmes?|programs?|degrees?)\b"
        r"|\b(?:entire|whole)\s+(?:university|review|catalogue|catalog)\b",
        prompt, re.I,
    ))
    if ielts_bands_requested:
        requested_fields = requested_fields | {
            "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking",
        }
        # Only widen to university pending null-band rows when no rows were scoped
        # (and never override an unverified/missing filter or pull in held rows).
        if not rows and not unverified_english_only and not missing_english_only:
            async with service.AsyncSessionLocal() as db:
                uni_band_rows = (await db.execute(select(ScrapedCourse).where(
                    ScrapedCourse.university_id == ctx["university_id"],
                    ScrapedCourse.status == "pending",
                    (
                        ScrapedCourse.ielts_listening.is_(None)
                        | ScrapedCourse.ielts_reading.is_(None)
                        | ScrapedCourse.ielts_writing.is_(None)
                        | ScrapedCourse.ielts_speaking.is_(None)
                    ),
                ).order_by(ScrapedCourse.id))).scalars().all()
                if uni_band_rows:
                    rows = [
                        {"id": r.id, "name": r.course_name, "url": r.course_website, "jobId": r.scrape_job_id}
                        for r in uni_band_rows
                    ]
                    ctx = {**ctx, "versions": {**ctx["versions"], **{
                        str(r.id): service.row_version(r) for r in uni_band_rows
                    }}}
    if not rows and field in {"intake", "intakes"}:
        # A recovery may have moved the course to another pending review.
        # Resolve it without creating yet another row; ambiguous matches stop.
        async with service.AsyncSessionLocal() as db:
            candidates = (await db.execute(select(ScrapedCourse).where(
                ScrapedCourse.university_id == ctx["university_id"],
                ScrapedCourse.status.in_(service.REVIEW_STATUSES),
            ))).scalars().all()
            mapped = [{"id": r.id, "name": r.course_name, "url": r.course_website,
                       "jobId": r.scrape_job_id} for r in candidates]
            rows = scope(prompt, mapped)
            selected = {r["id"] for r in rows}
            ctx = {**ctx, "versions": {**ctx["versions"], **{
                str(r.id): service.row_version(r) for r in candidates if r.id in selected
            }}}
    from app.services.scrape_assistant_autorun import execution_requested
    if not execution_requested(prompt):
        content = "This is an edit to an existing course field, not a request to add a course. Read-only request: no row changed or course fetched."
    elif not rows:
        # An edit never silently turns into discovery, even when the row moved.
        content = (
            "No pending courses in the requested scope have a missing international fee. "
            "Existing fee values were left unchanged; no repair was queued."
            if missing_fees_only else
            "No pending courses in the requested scope have a missing course location. "
            "Existing locations were left unchanged; no repair was queued."
            if missing_locations_only else
            "No pending courses in this review have unverified IELTS requirements. "
            "No repair was queued and existing scores were left unchanged."
            if unverified_english_only else
            "No pending courses in the requested scope have missing IELTS scores. "
            "Existing scores were left unchanged; no repair was queued."
            if missing_english_only else
            "No matching pending location placeholders were found in this review. "
            "No course was fetched, created or changed."
            if placeholder_rows is not None else
            "No existing pending course matched this field edit. Give the current row number or exact course name; no course was fetched or created."
        )
    elif field not in {"intake", "intakes"} or len(requested_fields) > 1 or not intake_months(prompt):
        field_map = {"fee": "international_fee", "fees": "international_fee", "tuition": "international_fee",
                     "ielts": "ielts_overall", "duration": "duration", "intake": "intake_months",
                     "intakes": "intake_months", "location": "course_location", "campus": "course_location"}
        if field in field_map or requested_fields:
            selected_fields = sorted(requested_fields) if requested_fields else [field_map[field]]
            action = service.action_proposal({"kind": "fix_fields", "fields": selected_fields}, [r["id"] for r in rows])
            from app.services.assistant_source_gate import require_reachable_sources, prompt_probe_preferences, SOURCE_CACHE_SECONDS
            from app.services.assistant_source_cache import cached_source
            verified_urls = set()
            async def inspect(url,home):
                source = await cached_source(service,thread_id,turn_id,run_id,url,home,
                                             service.inspect_source,SOURCE_CACHE_SECONDS)
                if source.get("verified"):
                    verified_urls.add(url)
                return source
            try:
                await require_reachable_sources(
                    [r.get("url") for r in rows],ctx["home"],inspect,
                    preferred_urls=prompt_probe_preferences(prompt))
            except ValueError as exc:
                await service.save_research_reply(thread_id,turn_id,run_id,{
                    "role":"assistant","createdAt":service.now().isoformat(),
                    "content":anomaly_note+str(exc),"actions":[],"sources":[],
                    **({"codeRepair": code_ref} if code_ref else {}),
                },detail="Source access failed; no bulk fix queued.")
                return True
            action.update(_versions=ctx["versions"], _configVersion=ctx["config_version"],
                          _evidenceUrls=sorted(verified_urls),
                          requiresConfirmation=placeholder_rows is not None or len(rows) > 10,
                          _officialFieldRecheck=[] if missing_fees_only or missing_locations_only or (short and short["missing_only"]) else sorted(requested_fields),
                          _missingOnlyFields=sorted(requested_fields) if missing_fees_only or missing_locations_only or (short and short["missing_only"]) else [],
                          _officialIeltsRecheck=(
                              "ielts_overall" in selected_fields
                              and not (short and short["missing_only"])
                              and not re.search(
                                  r"\b(?:missing|blank|empty)\s+ielts\s+"
                                  r"(?:bands?|scores?|components?)\b", prompt, re.I)),
                          courseScope=[{"id": r["id"], "name": r["name"],
                                        "url": r.get("url")} for r in rows])
            await service.save_research_reply(thread_id, turn_id, run_id, {
                "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
                "content": anomaly_note + (
                    "Prepared IELTS recovery for existing pending rows. Each course will be checked "
                    "against its own applicable official requirements, including Listening, Reading, "
                    "Writing and Speaking; the example course's scores will not be copied to other "
                    "courses. Unavailable or conflicting requirements remain unresolved."
                    if field == "ielts" else
                    "Checking and correcting the requested field on existing pending rows from official evidence. No new course will be created."
                ),
                "actions": [action], "sources": [],
                **({"codeRepair": code_ref} if code_ref else {}),
            }, detail="Existing-row field correction prepared.")
            return True
        content = "This field requires the existing course's edit form. No new course was fetched or created."
    elif len(rows) != 1:
        content = "This intake edit matched more than one pending row. Specify one row number; no values were changed."
    else:
        row = rows[0]
        requested = intake_months(prompt)
        from app.services.assistant_source_cache import cached_source
        from app.services.scrape_assistant_tools import inspect_source
        source = await cached_source(service, thread_id, turn_id, run_id, row["url"], ctx["home"], inspect_source, 12)
        proof = source.get("_excelsiaIntake", {})
        if (not requested or not source.get("verified") or not owned(row["url"]) or
            (proof.get("name") or "").casefold() != row["name"].casefold() or proof.get("months") != requested):
            content = "The requested intake values could not be confirmed for this course from its official Intake line. No row was changed or created."
        else:
            async with service.AsyncSessionLocal() as db:
                thread = (await db.execute(select(ScrapeAssistantThread).where(
                    ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
                    ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
                ).with_for_update())).scalar_one_or_none()
                if not thread:
                    return True
                from app.models.user import User
                from app.permissions import user_has_permission
                from app.routers.auth import _payload_for, _perm_keys
                actor = await db.get(User, thread.actor_id)
                if not actor or not actor.is_active or not user_has_permission(_payload_for(actor, _perm_keys(actor)), "scraping.trigger"):
                    raise PermissionError("Permission to edit pending records was revoked")
                record = (await db.execute(select(ScrapedCourse).where(
                    ScrapedCourse.id == row["id"],
                    ScrapedCourse.scrape_job_id == row.get("jobId", thread.job_id),
                    ScrapedCourse.university_id == ctx["university_id"],
                ).with_for_update())).scalar_one_or_none()
                if not record or record.status not in service.REVIEW_STATUSES or service.row_version(record) != ctx["versions"][str(row["id"])]:
                    raise ValueError("The pending record changed during verification; no edit applied")
                before = list(record.intake_months or [])
                record.intake_months = requested
                db.add(CourseAuditLog(scraped_course_id=record.id, field_key="intake_months",
                    action="assistant_edit", old_value=json.dumps(before), new_value=json.dumps(requested),
                    reason=proof["quote"] + " Source: " + row["url"], actor=str(thread.actor_id)))
                await db.flush()
                reply = {"role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
                         "content": f"Updated {row['name']} (row {row['id']}): intake = {', '.join(requested)}. No new course created.",
                         "sources": [{"url": row["url"], "title": row["name"], "excerpt": proof["quote"]}],
                         "actions": [{"id": uuid.uuid4().hex, "kind": "fix_fields", "state": "completed",
                                      "label": "Updated intake", "fields": ["intake_months"], "courseCount": 1,
                                      "jobId": record.scrape_job_id,
                                      "resultSummary": f"{before or 'Empty'} → {', '.join(requested)}"}]}
                service.finish_running(thread.activity or [])
                thread.messages = list(thread.messages) + [reply]
                thread.status, thread.phase, thread.updated_at = "ready", "Intake saved and audited", service.now()
                await db.commit()
            return True
    await service.save_research_reply(thread_id, turn_id, run_id, {
        "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
        "content": content, "actions": [], "sources": [],
    }, detail="Field edit resolved without discovery.")
    return True


def document_research_requested(prompt):
    """Keep source-based updates on the research path, without changing URLs.

    Explicit staff values are handled by the staff-edit router before this
    handler. This gate must not fetch, parse scores from filenames, or create
    courses merely because a document URL appears in the request.
    """
    return bool(
        html_guidance_research_requested(prompt)
        or
        re.search(r"https://[^\s<>`]+\.pdf(?:[?#][^\s<>`]*)?(?=[\s`)>.,]|$)", prompt, re.I)
        or re.search(r"\b(?:this|the|attached|uploaded|official)\s+(?:\w+\s+){0,3}PDF\b", prompt, re.I)
        or re.search(r"\b(?:from|using|read|check|extract)\b.{0,80}\bPDF\b", prompt, re.I)
    )


def html_guidance_research_requested(prompt):
    """A supplied English-guidance page is evidence, not a literal field edit."""
    if not re.search(r"https://[^\s<>\"'`]+", prompt, re.I):
        return False
    # An exact course-option correction is not an institution-wide guidance
    # document. Keep it in the existing-row recovery path and its own scope.
    from app.services.worcester_course_source import is_course
    urls = re.findall(r"https://[^\s<>\"'`]+", prompt, re.I)
    if (len(urls) == 1 and is_course(urls[0])
            and re.search(r"\b(?:this course|only|incorrect|wrong)\b", prompt, re.I)
            and not re.search(r"\b(?:all|every|each)\s+(?:the\s+)?courses?\b", prompt, re.I)
            and not re.search(r"\.pdf(?:[?#]|$)", urls[0], re.I)):
        return False
    instruction = re.sub(r"https://[^\s<>\"'`]+", " ", prompt, flags=re.I)
    positive = " ".join(
        re.split(r"\b(?:do not|don't|never)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in re.split(r"[.;!?\n]|\b(?:but|then|however)\b", instruction, flags=re.I)
    )
    return bool(
        re.search(r"\b(?:ielts|english(?:[- ]language)?|bands?)\b", instruction, re.I)
        and re.search(r"\b(?:add|update|set|apply|fill|fix|check|match|extract|preview|read)\b", positive, re.I)
    )
