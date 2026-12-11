"""Parse literal staff instructions, never model/tool/page text, into atomic edits."""
import re
from dataclasses import dataclass, field as dataclass_field

MONTHS = ("January February March April May June July August September October November December").split()
EDIT = re.compile(r"\b(?:add|set|change|update|edit)\b", re.I)
FOLLOW = re.compile(
    r"\s*(?:please\s+)?(?:add|apply|set|repeat)\s+(?:this|that|it|the latest edit)"
    r"\s+(?:in|to|on|for)\s+all\s+courses[.!]?\s*", re.I)


def record_kind(prompt):
    """Bare chat row numbers are pending-review IDs, not published course IDs."""
    if re.search(r"\b(?:row|record)\s*#?\s*\d+\b", prompt, re.I):
        return "published" if re.search(r"\bpublished\s+(?:row|record)\s*#?\s*\d+\b", prompt, re.I) else "pending"
    return None


def staff_scope(prompt, samples, *, all_courses=False):
    """Write targeting is not research scope: 'others' never expands a write."""
    exclusion = re.search(
        r";|\b(?:except|excluding|exclude|but not|leave|keep|without changing|do not|don't)\b",
        prompt, re.I,
    )
    target_text = prompt[:exclusion.start()] if exclusion else prompt
    if all_courses:
        # A provider repeat is supported; complex inclusion/exclusion sets need
        # an explicit row list instead of guessing what 'all except...' means.
        return [] if exclusion else samples
    ids = {int(n) for n in re.findall(r"\b(?:row|record)\s*#?\s*(\d+)\b", target_text, re.I)}
    if ids:
        return [row for row in samples if row["id"] in ids]
    urls = {u.rstrip("/.,);") for u in re.findall(r"https://[^\s]+", target_text)
            if not re.search(r"\.pdf(?:[?#]|$)", u.rstrip("/.,);"), re.I)}
    if urls:
        return [row for row in samples if (row.get("url") or "").rstrip("/") in urls]
    normal = lambda text: " ".join(re.findall(r"\w+", (text or "").casefold()))
    target = normal(target_text)
    return [row for row in samples if normal(row.get("name")) and normal(row["name"]) in target]


@dataclass
class StaffRequest:
    values: dict
    all_courses: bool
    instruction: str
    error: str = ""
    missing_only: set = dataclass_field(default_factory=set)
    append_fields: set = dataclass_field(default_factory=set)
    review_only: bool = False
    remove_parts: tuple = ()
    match_old_values: dict = dataclass_field(default_factory=dict)


_BULK_REPLACE_FIELDS = {
    "location": "course_location",
    "locations": "course_location",
    "course location": "course_location",
    "course locations": "course_location",
    "campus": "course_location",
    "degree level": "degree_level",
    "category": "category",
    "fee term": "fee_term",
    "currency": "currency",
    "study mode": "study_mode",
    "study load": "study_load",
    "course name": "course_name",
    "name": "course_name",
    "ielts": "ielts_overall",
    "ielts overall": "ielts_overall",
    "ielts listening": "ielts_listening",
    "ielts reading": "ielts_reading",
    "ielts writing": "ielts_writing",
    "ielts speaking": "ielts_speaking",
    "ielts band": "ielts_bands",
    "ielts bands": "ielts_bands",
    "ielts each band": "ielts_bands",
    "ielts all bands": "ielts_bands",
    "ielts components": "ielts_bands",
}
_IELTS_BULK_COLS = ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
_EMPTY_TOKENS = frozenset({"empty", "blank", "missing", "null", "none"})


def _build_bulk_replace_request(field: str, old_val: str, new_val: str, prompt: str):
    if not field or not new_val or not old_val:
        return None
    if field == "ielts_bands" or field.startswith("ielts_"):
        if not re.fullmatch(r"\d(?:\.\d)?", new_val):
            return None
        num = float(new_val)
        if not (0 < num <= 9 and num * 2 == int(num * 2)):
            return None
        cols = _IELTS_BULK_COLS if field == "ielts_bands" else (field,)
        vals = {c: num for c in cols}
        if old_val.strip().lower() in _EMPTY_TOKENS:
            return StaffRequest(vals, True, prompt, review_only=True, missing_only=set(cols))
        if not re.fullmatch(r"\d(?:\.\d)?", old_val):
            return None
        old_num = float(old_val)
        if old_num == num:
            return None
        return StaffRequest(vals, True, prompt, review_only=True, match_old_values={c: old_num for c in cols})
    if new_val == old_val:
        return None
    if old_val.strip().lower() in _EMPTY_TOKENS:
        return StaffRequest({field: new_val}, True, prompt, review_only=True, missing_only={field})
    return StaffRequest({field: new_val}, True, prompt, review_only=True, match_old_values={field: old_val})
_FIELD_ALT = "|".join(sorted((re.escape(k) for k in _BULK_REPLACE_FIELDS), key=len, reverse=True))
_QUOTED_OR_PLAIN = r'(?:"([^"]+)"|\'([^\']+)\'|([^\n;!?]+?))'
_SET_WHERE_RE = re.compile(
    rf"\b(?:set|change|update|edit)\s+(?:the\s+)?({_FIELD_ALT})\s*(?:=|to|as)\s*"
    rf"{_QUOTED_OR_PLAIN}\s+"
    r"(?:for|on|in|across)\s+(?:all\s+)?(?:the\s+)?(?:pending\s+)?(?:rows?|records?|courses?)\s+"
    r"(?:that|which|where(?:\s+(?:it|(?:the\s+)?[\w ]+?))?)\s+"
    r"(?:say|says|have|has|are|is|match|matches|equal|equals|=)\s*"
    rf"{_QUOTED_OR_PLAIN}\s*[.!]?\s*$",
    re.I,
)
_SET_FROM_TO_RE = re.compile(
    rf"\b(?:set|change|update|edit)\s+(?:the\s+)?({_FIELD_ALT})\s+from\s+"
    rf"{_QUOTED_OR_PLAIN}\s+to\s+{_QUOTED_OR_PLAIN}"
    r"(?:\s+(?:for|on|in|across)\s+(?:all\s+)?(?:the\s+)?(?:pending\s+)?(?:rows?|records?|courses?)(?:\s+in\s+needs[- _]confirmation)?)?\s*[.!]?\s*$",
    re.I,
)
_REPLACE_WITH_RE = re.compile(
    rf"\b(?:replace|change|update)\s+{_QUOTED_OR_PLAIN}\s+(?:with|to)\s+{_QUOTED_OR_PLAIN}\s+"
    rf"(?:in|for|on)\s+(?:the\s+)?({_FIELD_ALT})"
    r"(?:\s+(?:for|on|in|across)\s+(?:all\s+)?(?:the\s+)?(?:pending\s+)?(?:rows?|records?|courses?)(?:\s+in\s+needs[- _]confirmation)?)?\s*[.!]?\s*$",
    re.I,
)
_IN_FIELD_REPLACE_RE = re.compile(
    rf"\b(?:in|for|on)\s+(?:the\s+)?({_FIELD_ALT})\s*[,:]?\s+"
    rf"(?:replace|change|update)\s+{_QUOTED_OR_PLAIN}\s+(?:with|to)\s+{_QUOTED_OR_PLAIN}"
    r"(?:\s+(?:for|on|in|across)\s+(?:all\s+)?(?:the\s+)?(?:pending\s+)?(?:rows?|records?|courses?)(?:\s+in\s+needs[- _]confirmation)?)?\s*[.!]?\s*$",
    re.I,
)


def _first_group(*vals):
    for v in vals:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def bulk_value_replace(prompt):
    """Parse explicit bulk pending-row value replacement (field + old_value -> new_value)."""
    p = prompt.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'").strip()
    m = _SET_WHERE_RE.search(p)
    if m:
        field = _BULK_REPLACE_FIELDS.get(m.group(1).strip().lower())
        new_val = _first_group(m.group(2), m.group(3), m.group(4))
        old_val = _first_group(m.group(5), m.group(6), m.group(7))
        req = _build_bulk_replace_request(field, old_val, new_val, prompt)
        if req:
            return req
    m_ft = _SET_FROM_TO_RE.search(p)
    if m_ft:
        field = _BULK_REPLACE_FIELDS.get(m_ft.group(1).strip().lower())
        old_val = _first_group(m_ft.group(2), m_ft.group(3), m_ft.group(4))
        new_val = _first_group(m_ft.group(5), m_ft.group(6), m_ft.group(7))
        req = _build_bulk_replace_request(field, old_val, new_val, prompt)
        if req:
            return req
    m2 = _REPLACE_WITH_RE.search(p)
    if m2:
        old_val = _first_group(m2.group(1), m2.group(2), m2.group(3))
        new_val = _first_group(m2.group(4), m2.group(5), m2.group(6))
        field = _BULK_REPLACE_FIELDS.get(m2.group(7).strip().lower())
        req = _build_bulk_replace_request(field, old_val, new_val, prompt)
        if req:
            return req
    m3 = _IN_FIELD_REPLACE_RE.search(p)
    if m3:
        field = _BULK_REPLACE_FIELDS.get(m3.group(1).strip().lower())
        old_val = _first_group(m3.group(2), m3.group(3), m3.group(4))
        new_val = _first_group(m3.group(5), m3.group(6), m3.group(7))
        req = _build_bulk_replace_request(field, old_val, new_val, prompt)
        if req:
            return req
    return None


_REMOVE_LOCATION = re.compile(
    r"\s*(?:please\s+)?(?:remove|delete|strip|drop|take\s+out)\s+(.+?)\s+from\s+(?:the\s+|all\s+)?"
    r"(?:course\s+)?locations?(?:\s+(?:field|column|values?))?"
    r"(?:\s+(?:in|for|on|across)\s+(?:all\s+(?:pending\s+)?courses|(?:this|the\s+current|the)\s+review))?"
    r"\s*[.!]?\s*", re.I)


def location_removal(prompt):
    """Literal labels to strip from every pending course location, or None."""
    match = _REMOVE_LOCATION.fullmatch(prompt.replace("’", "'"))
    if not match:
        return None
    parts = [p.strip(" \"'") for p in re.split(r"\s*(?:,|/|&|;|\band\b)\s*", match[1], flags=re.I)]
    parts = [p for p in parts if p]
    if not parts or not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9 '\-]{0,60}", p) for p in parts):
        return None
    return tuple(dict.fromkeys(parts))


def location_without(existing, parts):
    """Remove whole comma-separated labels only; never edit inside a campus name."""
    drop = {p.casefold() for p in parts}
    kept = [p.strip() for p in str(existing or "").split(",")
            if p.strip() and p.strip().casefold() not in drop]
    return ", ".join(kept) or None


def location_union(existing, incoming):
    parts = [p.strip() for p in str(existing or "").split(",") if p.strip()]
    for part in str(incoming).split(","):
        part = part.strip()
        if part and part.casefold() not in {p.casefold() for p in parts}:
            parts.append(part)
    return ", ".join(parts)


def parse(prompt, messages=()):
    clear_alternatives = re.fullmatch(
        r"\s*(?:please\s+)?clear\s+(pte(?:\s+and\s+toefl)?|toefl)"
        r"(?:\s+(?:scores?|values?))?\s+for\s+(?:pending\s+)?row\s*#?\s*\d+[.!]?\s*",
        prompt, re.I,
    )
    if clear_alternatives:
        tests = re.findall(r"pte|toefl", clear_alternatives[1].lower())
        return StaffRequest(
            {f"{test}_{part}": None for test in tests
             for part in ("overall", "listening", "reading", "writing", "speaking")},
            False, prompt, review_only=True,
        )
    if prompt.strip() == "?" and any(
        m.get("role") == "user" and EDIT.search(m.get("content", ""))
        for m in messages
    ):
        previous = next((m.get("content", "") for m in reversed(messages)
                         if m.get("role") == "assistant"), "")
        return StaffRequest({}, False, prompt,
            previous or "Your last request was a field edit, not a course search. No additional changes have been made.")
    if re.fullmatch(r"\s*no need to match it just add (?:this|what I) requested[.!]?\s*", prompt, re.I):
        for index in range(len(messages) - 1, -1, -1):
            text = messages[index].get("content", "")
            if messages[index].get("role") == "user" and text != prompt and EDIT.search(text):
                return parse(text, messages[:index])
        return StaffRequest({}, False, prompt, "There is no earlier explicit field edit to apply.")
    replace_req = bulk_value_replace(prompt)
    if replace_req:
        return replace_req
    clauses = [c.strip(" ,.") for c in re.split(r"\n+|\balso\b", prompt, flags=re.I) if c.strip(" ,.")]
    if len(clauses) > 1 and all(EDIT.search(c) for c in clauses):
        parts = [parse(c, ()) for c in clauses]
        if any(not p or p.error or not p.all_courses for p in parts):
            return StaffRequest({}, False, prompt, "Please give each edit an explicit value and the same all-courses scope. Nothing changed.")
        values, missing = {}, set()
        for p in parts:
            if set(values) & set(p.values):
                return StaffRequest({}, True, prompt, "The request edits the same field twice; specify one value.")
            values.update(p.values)
            missing.update(p.missing_only)
        return StaffRequest(values, True, prompt, missing_only=missing,
            append_fields=set().union(*(p.append_fields for p in parts)),
            review_only=any(p.review_only for p in parts))
    natural = re.fullmatch(
        r"\s*(?:in|for)\s+(?:all|every)\s+courses?\s+with\s+(?:missing|empty|blank)\s+"
        r"intake(?:\s+information)?\s*,?\s*(?:add|set)\s+(.+?)[.!]?\s*", prompt, re.I)
    if natural:
        request = parse("set intake " + natural[1].rstrip(".!") + " on all courses")
        if request:
            request.instruction = prompt
            request.review_only = True
            request.missing_only = {"intake_months"}
        return request
    removal = location_removal(prompt)
    if removal:
        return StaffRequest({"course_location": None}, True, prompt, remove_parts=removal)
    append = re.fullmatch(
        r"\s*add\s+([A-Za-z][A-Za-z '\-]{0,60}?)\s+to\s+(?:all|every)\s+course\s+locations?[.!]?\s*", prompt, re.I)
    if append:
        value = append[1].strip()
        return StaffRequest({"course_location": value.title() if value.islower() else value}, True, prompt,
                            append_fields={"course_location"}, review_only=True)
    from app.services.scrape_assistant_autorun import execution_requested
    if (not execution_requested(prompt) or
        re.match(r"\s*(?:explain|how|why|what|show|compare)\b", prompt, re.I) or
        re.search(r"\b(?:don't|do not|never)\s+(?:set|edit)\b", prompt, re.I)):
        return None
    if FOLLOW.fullmatch(prompt):
        history = list(messages)
        if history and history[-1].get("role") == "user" and history[-1].get("content") == prompt:
            history.pop()
        for index in range(len(history) - 1, -1, -1):
            message = history[index]
            if message.get("role") != "user":
                continue
            text = message.get("content", "")
            # An intervening edit is a hard boundary, even if unsupported or invalid.
            if EDIT.search(text) or FOLLOW.fullmatch(text):
                prior = parse(text, history[:index])
                if prior:
                    return StaffRequest(prior.values, True, prior.instruction, prior.error, prior.missing_only,
                                        prior.append_fields, prior.review_only)
                return StaffRequest({}, True, text, "The latest edit has no reusable explicit values.")
        return StaffRequest({}, True, prompt, "There is no prior explicit staff edit to repeat.")
    match = re.search(
        r"\b(?:add|set|change|update|edit)\s+(?:the\s+)?(?:course\s+)?"
        r"(intakes?|fees?|tuition|ielts(?:\s+(?:overall|listening|reading|writing|speaking|each band|all bands))?|duration|name|pte|toefl|cricos(?: code)?)"
        r"\b\s*(?:=|to\b|as\b|:)?\s*(.*)", prompt, re.I)
    if not match:
        # Keep legacy location grammar without allowing its history scan.
        from app.services.assistant_staff_locations import location_request
        location = location_request(prompt, [])
        return StaffRequest({"course_location": location[0]}, location[1], prompt) if location else None
    field, text = match[1].lower(), match[2].strip()
    all_courses = bool(re.search(r"\ball\s+(?:\w+\s+)?courses?\b", prompt, re.I))
    value = re.split(r"\s+(?:(?:on|in|to)\s+(?:all\b|row\b|record\b|course\b)|for\s+(?!20\d{2}\b))",
                     text, maxsplit=1, flags=re.I)[0].strip().rstrip(".!")
    # An attached/reference URL is not itself a literal field value.
    value = re.sub(r"\s+(?:(?:source|reference|see)\s*:?\s*)?https://\S+.*$", "", value, flags=re.I).strip()
    request = StaffRequest({}, all_courses, prompt)
    # Bare source-recovery requests still belong to the evidence-backed path.
    if not value or re.match(r"^(?:from|using|based on|according to|missing\b)", value, re.I):
        return None
    if field.startswith("ielts "):
        part = field.split(" ", 1)[1]
        if re.fullmatch(r"\d(?:\.\d)?", value) and 0 < float(value) <= 9 and float(value)*2 == int(float(value)*2):
            parts = ("listening", "reading", "writing", "speaking") if part in {"each band", "all bands"} else (part,)
            request.values = {"ielts_" + p: float(value) for p in parts}
    elif field.startswith("intake"):
        parts = re.split(r"\s*(?:,|/|&|\band\b)\s*", value, flags=re.I)
        lookup = {m.lower(): m for m in MONTHS}
        lookup.update({m[:3].lower(): m for m in MONTHS})
        if all(p.lower() in lookup for p in parts):
            request.values = {"intake_months": list(dict.fromkeys(lookup[p.lower()] for p in parts))}
    elif field in {"fee", "fees", "tuition"}:
        fee = re.fullmatch(
            r"([A-Z]{3})\s+(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s+"
            r"(annual|per year|full course|per semester|per trimester|per month)"
            r"\s+(?:for\s+)?(20\d{2})", value, re.I)
        if fee:
            terms = {"annual":"Annual", "per year":"Annual", "full course":"Full Course",
                     "per semester":"Per Semester", "per trimester":"Per Trimester", "per month":"Per Month"}
            currency = fee[1].upper()
            # The portal accepts ISO-shaped codes; never infer a currency from "$".
            if re.fullmatch(r"[A-Z]{3}", currency):
                request.values = dict(international_fee=float(fee[2].replace(",", "")),
                                      currency=currency, fee_term=terms[fee[3].lower()], fee_year=int(fee[4]))
    elif field == "duration":
        duration = re.fullmatch(r"(\d+(?:\.\d+)?)\s+(years?|months?|weeks?)", value, re.I)
        if duration and float(duration[1]) > 0:
            request.values = {"duration": float(duration[1]), "duration_term": duration[2].rstrip("sS").title()}
    elif field in {"ielts", "pte", "toefl"}:
        component = re.fullmatch(r"(listening|reading|writing|speaking)\s*(?:to\s+|=\s*)?(\d+(?:\.\d+)?)", value, re.I)
        if field == "ielts" and component:
            number = float(component[2])
            if 0 < number <= 9 and number * 2 == int(number * 2):
                request.values = {"ielts_" + component[1].lower(): number}
        score = re.fullmatch(r"(?:overall\s+)?(\d+(?:\.\d+)?)"
                            r"(?:\s+(?:with\s+)?(?:no band below|each band|all bands)\s+(\d+(?:\.\d+)?))?", value, re.I)
        limit = {"ielts": 9, "pte": 90, "toefl": 120}[field]
        if score and 0 < float(score[1]) <= limit and (field == "ielts" or not score[2]):
            values = {field+"_overall": float(score[1])}
            if score[2]:
                values.update({f"ielts_{part}": float(score[2]) for part in ("listening", "reading", "writing", "speaking")})
            if field != "ielts" or all(0 < v <= 9 and v * 2 == int(v * 2) for v in values.values()):
                request.values = values
    elif field == "name" and value.startswith('"') and value.endswith('"') and len(value) > 2:
        request.values = {"course_name": value[1:-1]}
    elif field.startswith("cricos") and re.fullmatch(r"\d{6}[A-Z]", value, re.I):
        request.values = {"cricos_code": value.upper()}
    if not request.values:
        request.error = ("Supply an explicit value with its units. Tuition needs amount, ISO currency, "
                         "fee period and year (for example AUD 24000 annual 2026); "
                         "duration needs a number and unit; intake needs month names; IELTS needs a valid score.")
    if re.search(r"\bmissing\b|\bempty\b|\bblank\b", prompt, re.I):
        request.missing_only = set(request.values)
    return request
