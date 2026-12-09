"""A missing course field never authorizes importing new courses."""
import re
from urllib.parse import urldefrag

IMPORTS = {"scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue"}
REASON = "Not started: this request concerns existing course fields, not catalogue discovery or importing courses."
FIELDS = r"\b(?:fees?|tuition|ielts|pte|toefl|bands?|english|durations?|locations?|campus(?:es)?|intakes?|study\s+mode|delivery|entry\s+requirements?|course\s+(?:description|name|level|classification|url)|description|classification)\b"


def discovery_negated(prompt):
    prompt = prompt.replace("’", "'")
    # A shared "do not" also governs coordinated verbs: "do not edit fees,
    # approve courses, or run discovery". Do not mistake that last verb for a
    # separate positive catalogue goal. "But/however/instead/then" start a
    # new clause and must not inherit this negation.
    coordinated = re.search(
        r"\b(?:do\s+not|don't|dont|never)\b"
        r"(?:(?!\b(?:but|however|instead|then)\b)[^.!?;]){0,240}?"
        r"\b(?:or|and)\s+(?:(?:run|start|launch|perform|execute|any|new|fresh|course|catalogue|a|the|full)\s+){0,6}"
        r"(?:discover(?:y)?|scan(?:ning)?|catalog(?:ue)?|scrap(?:e|ing)|import(?:s)?|(?:add|create)\s+(?:new\s+)?courses?)\b",
        prompt, re.I,
    )
    if coordinated:
        return True
    return bool(re.search(
        r"\b(?:do\s+not|don't|dont|never|no)\s+"
        r"(?:(?:run|start|launch|perform|execute|any|new|fresh|course|catalogue|a|the|full)\s+){0,6}"
        r"(?:discover(?:y)?|scan(?:ning)?|catalog(?:ue)?|scrap(?:e|ing)|import(?:s)?|(?:add|create)\s+(?:new\s+)?courses?)\b",
        prompt, re.I))


def catalogue_forbidden(prompt):
    if not discovery_negated(prompt) and re.match(
        r"^\s*(?:please\s+)?(?:add|import|discover|find)\s+only\s+"
        r"(?:full[ -]*time\s+on[ -]*campus\s+international|"
        r"international\s+full[ -]*time\s+on[ -]*campus)\s+courses\b", prompt, re.I
    ):
        return False
    # Source URLs supply evidence, not commands or field-selection keywords.
    from app.services.assistant_short_requests import parse
    if parse(prompt) is not None:
        return True
    prompt = re.sub(r"https?://\S+", "", prompt).replace("_", " ")
    if discovery_negated(prompt):
        return True
    # "Missing course locations" names a field, not missing courses.
    coverage_text = re.sub(
        r"\bmissing\s+courses?\s+(?=(?:locations?|campus(?:es)?)\b)", "missing ", prompt, flags=re.I)
    # Positive coverage requests can mention fields as a second goal.
    positive_coverage = re.search(
        r"\b(?:discover|crawl|scrape|find|import|add|fetch)\s+"
        r"(?:(?:the|all|new|missing|eligible|international|these|this)\s+){0,5}(?:courses?|catalog(?:ue)?)\b"
        r"|\b(?:run|start|launch)\s+(?:(?:fresh|new|course|catalogue)\s+){0,3}discovery\b"
        r"|\bmissing\s+(?:(?:eligible|international)\s+)?(?:courses?|programmes?|programs?|degrees?)\b"
        r"|\bcourses?\s+(?:are\s+)?not\s+(?:listed|shown|showing|found)\b"
        r"|\b(?:add|import|fetch)\s+(?:this\s+|new\s+|these\s+)?courses?\b",
        coverage_text, re.I)
    named_award = re.search(
        r"\b(?:add|import|fetch)\s+(?:the\s+)?"
        r"(?:bachelor|master|bsc|msc|ba|ma|llm|llb|certificate|diploma)\b",
        prompt, re.I)
    return bool(re.search(FIELDS, prompt, re.I) and not (positive_coverage or named_award))


def _bounded_requested_review(prompt, action):
    text = re.sub(r"https?://\S+", "", prompt)
    if not action or re.search(
        r"\b(?:pending|existing|selected|stored|unapproved|all|every|each|remaining)\b"
        r"|\b(?:this|current|open)\s+review\b", text, re.I
    ):
        return False
    requested = {urldefrag(u.rstrip(".,);]"))[0].rstrip("/")
                 for u in re.findall(r"https?://[^\s<>\"'`]+", prompt)}
    selected = action.get("_requestedUrls") or []
    return bool(requested and selected and len(selected) <= 3
                and all(isinstance(u, str) and urldefrag(u)[0].rstrip("/") in requested for u in selected))


def action_forbidden(prompt, kind, action=None):
    if kind not in IMPORTS:
        return False
    if discovery_negated(prompt):
        return True
    if kind == "review_courses" and _bounded_requested_review(prompt, action):
        return False
    if (kind == "repair_catalogue" and not discovery_negated(prompt)
            and re.search(r"\b(?:repair|fix|diagnose)\b.{0,60}\b(?:scraper|extractor)\b", prompt, re.I)):
        return False
    return catalogue_forbidden(prompt)


def action_request(messages, action_id):
    for index in range(len(messages)-1, -1, -1):
        if any(a.get("id") == action_id for a in messages[index].get("actions", [])):
            return next((m["content"] for m in reversed(messages[:index+1]) if m["role"] == "user"), "")
    return ""


def fence_reply(reply, prompt):
    blocked = []
    instruction = re.sub(r"https?://\S+", "", prompt)
    alternatives_only = bool(re.match(
        r"^\s*(?:please\s+)?(?:fix|correct|repair|update|verify)\s+"
        r"(?:the\s+)?(?:PTE\s*(?:and|/|&)\s*TOEFL|TOEFL\s*(?:and|/|&)\s*PTE)\b",
        instruction, re.I,
    )) and not re.search(
        r"\b(?:fix|correct|repair|update|verify|check)\s+(?:the\s+)?IELTS\b", instruction, re.I)
    allowed_alternatives = {test + "_" + skill for test in ("pte", "toefl")
                            for skill in ("overall", "listening", "reading", "writing", "speaking", "accepted")}
    for action in reply.get("actions", []):
        if action.get("state") != "proposed":
            continue
        wrong_fields = (alternatives_only and action.get("kind") == "fix_fields"
                        and (not action.get("fields")
                             or not set(action["fields"]) <= allowed_alternatives))
        reason = (
            "Not started: PTE/TOEFL were requested, but the proposed action targets other fields."
            if wrong_fields else REASON if action_forbidden(prompt, action.get("kind"), action) else None
        )
        if reason:
            action.update(state="error", error=reason)
            blocked.append(reason)
    if blocked:
        explanation = " ".join(dict.fromkeys(blocked))
        if len(blocked) == len(reply.get("actions", [])):
            reply["content"] = explanation + " No course was fetched or created."
        else:
            reply["content"] += "\n\n" + explanation
