"""Deterministic existing-review commands; never infer discovery or literal values."""
import math
import re

EXTRA_FIELDS = frozenset({
    "english_requirements", "academic_level", "academic_score", "other_requirement",
    "description", "course_name", "degree_level", "category", "course_website",
})
ALL_FIELDS = EXTRA_FIELDS | {
    "international_fee", "duration", "course_location", "study_mode", "intake_months",
}
_SUBJECTS = (
    (r"(?:course\s+)?location\s+and\s+study\s+mode", {"course_location", "study_mode"}),
    (r"(?:course\s+)?(?:locations?|campus(?:es)?)(?:\s+details)?", {"course_location"}),
    (r"(?:study|delivery)\s+mode", {"study_mode"}),
    (r"(?:(?:international|tuition|course)\s+)*fees?", {"international_fee"}),
    (r"(?:course\s+)?duration", {"duration"}),
    (r"(?:available\s+)?intakes?", {"intake_months"}),
    (r"(?:academic|entry)\s+requirements?", {"academic_level", "academic_score", "other_requirement"}),
    (r"english\s+requirements?", {"english_requirements"}),
    (r"(?:course\s+)?description", {"description"}),
    (r"(?:course\s+)?name", {"course_name"}),
    (r"(?:course\s+)?level\s+and\s+classification", {"degree_level", "category"}),
    (r"(?:official\s+)?course\s+url", {"course_website"}),
    (r"(?:all\s+)?(?:details|course\s+information|outdated\s+information)", ALL_FIELDS),
)
_REVIEW = re.compile(r"(?:all\s+(?:existing\s+)?courses(?:\s+in\s+this\s+review)?|this\s+review)", re.I)
_ABSENT = r"(?:missing|blank|empty|absent|unfilled)"
_LOCATION = r"(?:(?:the|course)\s+)*(?:locations?|campus(?:es)?)"
_MISSING_LOCATION = (
    rf"(?:{_ABSENT}\s+{_LOCATION}|{_LOCATION}\s+"
    rf"(?:(?:is|are|that|which)\s+)*{_ABSENT}|without\s+(?:a\s+)?{_LOCATION})"
)


def missing_location_requested(prompt):
    """Missing is a positive field condition, never a URL/history keyword."""
    text = re.sub(r"https?://\S+", " ", prompt, flags=re.I)
    positive = " ".join(
        re.split(r"\b(?:do not|don't|dont|never)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in re.split(r"[.;!?\n]|\b(?:but|then|however)\b", text, flags=re.I)
    )
    return bool(re.search(rf"\b{_MISSING_LOCATION}\b", positive, re.I))


def location_missing(row):
    """Unknown sample keys and populated placeholders are not blank campuses."""
    if "location" not in row:
        return False
    value = row["location"]
    return value is None or value == [] or isinstance(value, str) and not value.strip()


def parse(prompt):
    """Recognize complete short commands only; longer qualified requests keep their routes."""
    text = prompt.strip().rstrip(".!").strip()
    if re.search(r"https?://|[.\n;!?]|\b(?:preview|read.only|do not|don't|never)\b", text, re.I):
        return None
    text = re.sub(r"^please\s+", "", text, flags=re.I)
    special = {
        "find and update missing course information": (ALL_FIELDS, True),
        "identify and correct incorrect course information in this review": (ALL_FIELDS, False),
        "verify all existing courses against their official course pages": (ALL_FIELDS, False),
        "update international fees to the latest published fee year": ({"international_fee"}, False),
        "correct annual and total course fees": ({"international_fee"}, False),
        "correct tuition fee currencies": ({"international_fee"}, False),
        "verify international fees against official course pages": ({"international_fee"}, False),
    }
    if text.casefold() in special:
        fields, missing = special[text.casefold()]
        return dict(fields=set(fields), names=None, scope="review", missing_only=missing, fee_filter=None)
    zero = re.fullmatch(
        r"(?:fix|correct|repair|update)\s+all\s+courses\s+with\s+zero\s+"
        r"(?:international\s+)?(?:tuition\s+)?fees?(?:\s+in\s+this\s+review)?", text, re.I)
    if zero:
        return dict(fields={"international_fee"}, names=None, scope="review",
                    missing_only=True, fee_filter="zero")
    match = re.fullmatch(
        r"(fix|correct|repair|update|verify)\s+(?:the\s+)?(.+?)"
        r"(?:\s+for\s+(.+?)|\s+in\s+this\s+review)?", text, re.I)
    if not match:
        return None
    subject, names = match[2], match[3]
    if names and re.search(r"\b(?:row|record)\s*#?\s*\d", names, re.I):
        return None
    fee_filter = None
    missing = False
    fee = re.fullmatch(
        r"(?:all\s+)?(missing(?:\s+or\s+zero)?|zero)\s+"
        r"(?:(?:international|tuition|course)\s+)*fees?", subject, re.I)
    location = re.fullmatch(
        rf"(?:(?:all|the)\s+)*(?:courses?\s+with\s+)?{_MISSING_LOCATION}", subject, re.I)
    if location:
        fields, missing = {"course_location"}, True
    elif fee:
        missing = True
        fee_filter = {"missing": "missing", "zero": "zero", "missing or zero": "missing_or_zero"}[fee[1].casefold()]
        fields = {"international_fee"}
    else:
        fields = next((set(fields) for pattern, fields in _SUBJECTS
                       if re.fullmatch(pattern, subject, re.I)), None)
    if fields is None:
        return None
    if names and _REVIEW.fullmatch(names):
        names = None
    scope = "named" if names else "unspecified" if fields == {"course_name"} else "review"
    return dict(fields=fields, names=names, scope=scope, missing_only=missing, fee_filter=fee_filter)


def resolve(request, samples):
    if request["scope"] == "review":
        result = {"state": "resolved", "rows": list(samples)}
    elif request["scope"] == "unspecified":
        result = {"state": "resolved" if len(samples) == 1 else "choice" if samples else "unresolved",
                  "rows": list(samples)}
    else:
        from app.services.assistant_named_delivery_scope import resolve as named
        # Reuse the award-aware all-or-nothing name resolver, not fuzzy substrings.
        result = named("Fix location for " + request["names"], samples)
        if result is None:
            result = {"state": "unresolved", "rows": []}
    if result["state"] == "resolved" and request["fee_filter"]:
        result = {**result, "rows": [
            row for row in result["rows"] if fee_matches(row, request["fee_filter"])
        ]}
    if result["state"] == "resolved" and request["missing_only"] and request["fields"] == {"course_location"}:
        result = {**result, "rows": [row for row in result["rows"] if location_missing(row)]}
    return result


def fee_matches(row, selector):
    if "fee" not in row:
        return False
    value = row["fee"]
    absent = value is None or value == ""
    zero = False
    if not absent and not isinstance(value, bool):
        try:
            zero = math.isfinite(float(value)) and float(value) == 0
        except (TypeError, ValueError, OverflowError):
            pass
    return absent if selector == "missing" else zero if selector == "zero" else absent or zero


async def route(service, thread_id, turn_id, run_id, job_id, requested, messages):
    """Run complete short commands before legacy cleanup/intake inference."""
    if (requested.get("_documentToken") or requested.get("_documentTokens")
            or parse(requested["content"]) is None):
        return False
    from app.services.assistant_field_edits import handle_field_edit
    ctx = await service.context(job_id)
    return await handle_field_edit(service, thread_id, turn_id, run_id, ctx,
                                   requested["content"], messages)
