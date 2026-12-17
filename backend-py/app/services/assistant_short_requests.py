"""Deterministic existing-review commands; never infer discovery or literal values."""
import math
import re

ALTERNATIVE_ENGLISH_FIELDS = frozenset({
    *(test + "_" + skill for test in ("pte", "toefl")
      for skill in ("overall", "listening", "reading", "writing", "speaking", "accepted")),
})
EXTRA_FIELDS = frozenset({
    "english_requirements", "academic_level", "academic_score", "other_requirement",
    "description", "course_name", "degree_level", "category", "course_website",
    "study_load", "fee_year",
}) | ALTERNATIVE_ENGLISH_FIELDS
ALL_FIELDS = (EXTRA_FIELDS - ALTERNATIVE_ENGLISH_FIELDS) | {
    "international_fee", "duration", "course_location", "study_mode", "intake_months",
}
_SUBJECTS = (
    (r"(?:course\s+)?location\s+and\s+study\s+mode", {"course_location", "study_mode"}),
    (r"(?:course\s+)?(?:locations?|campus(?:es)?)(?:\s+details)?", {"course_location"}),
    (r"(?:study|delivery)\s+mode", {"study_mode"}),
    (r"study\s+load", {"study_load"}),
    (r"fee\s+year", {"fee_year"}),
    (r"(?:(?:international|tuition|course)\s+)*fees?", {"international_fee", "fee_year"}),
    (r"(?:course\s+)?duration", {"duration"}),
    (r"(?:available\s+)?intakes?", {"intake_months"}),
    (r"(?:academic|entry)\s+requirements?", {"academic_level", "academic_score", "other_requirement"}),
    (r"(?:english(?:\s+language)?\s+requir(?:ement|ment)s?(?:\s+scores?)?|ielts\s+(?:requirements?|scores?))", {"english_requirements"}),
    (r"(?:pte(?:\s*(?:and|/|&)\s*|\s+)toefl|toefl(?:\s*(?:and|/|&)\s*|\s+)pte)"
     r"(?:\s+(?:requirements?|scores?))?", ALTERNATIVE_ENGLISH_FIELDS),
    (r"pte(?:\s+(?:requirements?|scores?))?",
     {field for field in ALTERNATIVE_ENGLISH_FIELDS if field.startswith("pte_")}),
    (r"toefl(?:\s+(?:requirements?|scores?))?",
     {field for field in ALTERNATIVE_ENGLISH_FIELDS if field.startswith("toefl_")}),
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
    from app.services.assistant_unverified_english import request
    unverified = request(prompt)
    if unverified:
        return unverified
    text = prompt.strip().rstrip(".!").strip()
    # The IELTS numbers explain a suspected equivalency error. They are neither
    # course names nor replacement scores, and do not authorize changing IELTS.
    comparison = re.fullmatch(
        r"(?:please\s+)?(?:how\s+(?:can|are|is)|why\s+(?:are|is))\s+(?:the\s+)?"
        r"(?:pte(?:\s*(?:and|/|&)\s*|\s+)toefl|toefl(?:\s*(?:and|/|&)\s*|\s+)pte)"
        r"(?:\s+(?:scores?|requirements?))?\s+(?:for|at)\s+ielts\s+"
        r"([0-9](?:\.[05])?)\s+(?:and|&|versus|vs)\s+(?:ielts\s+)?"
        r"([0-9](?:\.[05])?)\s+(?:the\s+)?same\s*[?,.!]?\s*"
        r"(?:please\s+)?(?:fix|correct|repair)(?:\s+(?:this|it|them))?",
        text, re.I,
    )
    if (comparison and all(0 <= float(v) <= 9 for v in comparison.groups())
            and float(comparison[1]) != float(comparison[2])):
        text = "Update PTE and TOEFL requirements for all courses in this review"
    # Recognize the whole informal instruction, not the word "English" as
    # an award selector. Full matching keeps names, URLs and exclusions out.
    if re.fullmatch(
        r"(?:please\s+)?there\s+(?:is|are)\s+(?:an?\s+)?(?:errors?|issues?)\s+"
        r"(?:(?:in|with)\s+)?(?:the\s+)?english(?:\s+language)?\s+"
        r"requir(?:ement|ment)s?(?:\s+scores?)?\s*[,;]?\s*"
        r"(?:please\s+)?(?:review|check|verify)\s+all(?:\s+courses)?\s+"
        r"and\s+(?:fix|correct|repair)(?:\s+(?:it|them))?",
        text, re.I,
    ):
        text = "Update English requirements for all courses in this review"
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
    if names and re.search(r"\b(?:row|record)\s*#?\s*[+-]?\s*\d", names, re.I):
        # An explicit continuation must not fall back to award-name matching
        # or silently expand to the entire review.
        selector = r"(?:row|record)\s*#?\s*[1-9]\d*"
        if not re.fullmatch(rf"{selector}(?:\s*(?:,|and|&)\s*{selector})*", names, re.I):
            return None
        row_ids = {int(n) for n in re.findall(r"\d+", names)}
        if len(row_ids) > 500:
            return None
    else:
        row_ids = None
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
    scope = "rows" if row_ids else "named" if names else "unspecified" if fields == {"course_name"} else "review"
    result = dict(fields=fields, names=names, scope=scope, missing_only=missing, fee_filter=fee_filter)
    if row_ids:
        result["row_ids"] = row_ids
    return result


def resolve(request, samples):
    if request["scope"] == "rows":
        rows = [row for row in samples if row["id"] in request["row_ids"]]
        # A missing, foreign, removed or no-longer-pending row invalidates
        # the whole selection; never execute only a coincidental subset.
        result = ({"state": "resolved", "rows": rows}
                  if {row["id"] for row in rows} == request["row_ids"]
                  else {"state": "unresolved", "rows": []})
    elif request["scope"] == "review":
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
    if result["state"] == "resolved" and request.get("unverified_english_only"):
        result = {**result, "rows": [row for row in result["rows"]
                                    if row.get("englishVerification") not in ("verified", "overall_only")]}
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


def contextual_prompt(prompt, messages):
    """An explicit all-course answer retains only the immediate user's field request."""
    if not re.fullmatch(
        r"\s*(?:please\s+)?(?:all|every)\s+(?:existing\s+|pending\s+)?courses"
        r"(?:\s+in\s+this\s+review)?[.!]?\s*", prompt, re.I,
    ):
        return prompt
    users = [m.get("content", "") for m in messages if m.get("role") == "user"]
    if users and users[-1] == prompt:
        users.pop()
    previous = parse(users[-1]) if users else None
    # Do not scan past another topic, inherit assistant claims, or broaden
    # a qualified/read-only request that the strict parser did not recognize.
    if previous and previous["fields"] == {"english_requirements"}:
        return "Update English requirements for all courses in this review."
    if previous and previous["fields"] and previous["fields"] <= ALTERNATIVE_ENGLISH_FIELDS:
        tests = [test.upper() for test in ("pte", "toefl")
                 if any(field.startswith(test + "_") for field in previous["fields"])]
        return "Update " + " and ".join(tests) + " requirements for all courses in this review."
    return prompt


async def route(service, thread_id, turn_id, run_id, job_id, requested, messages):
    """Run complete short commands before legacy cleanup/intake inference."""
    prompt = contextual_prompt(requested["content"], messages)
    if (requested.get("_documentToken") or requested.get("_documentTokens")
            or parse(prompt) is None):
        return False
    from app.services.assistant_field_edits import handle_field_edit
    ctx = await service.context(job_id)
    return await handle_field_edit(service, thread_id, turn_id, run_id, ctx,
                                   prompt, messages)
