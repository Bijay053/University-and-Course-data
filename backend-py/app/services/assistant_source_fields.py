"""Last-write safety for newly supported source-backed scalar and URL edits."""
import math
import re
from app.services.assistant_short_requests import EXTRA_FIELDS

ENGLISH_FIELDS = frozenset({
    *(test + "_" + skill for test in ("ielts", "pte", "toefl")
      for skill in ("overall", "listening", "reading", "writing", "speaking")),
    "cambridge_overall", "duolingo_overall", "duolingo_accepted",
    "cambridge_accepted", "pte_accepted", "toefl_accepted",
})
SCALARS = (EXTRA_FIELDS | {"sub_category"} | ENGLISH_FIELDS) - {"english_requirements"}
_ENGLISH_COMPONENT_PARENT = {
    f"{test}_{skill}": f"{test}_overall"
    for test in ("ielts", "pte", "toefl")
    for skill in ("listening", "reading", "writing", "speaking")
}


def missing_payload(payload, row, fields, expand):
    """Fill gaps only; preserve populated siblings and coherent fee bundles."""
    allowed = set()
    for field in fields:
        group = expand([field]) or set()
        main = getattr(row, field, None)
        absent = main is None or main == "" or main == []
        if field == "course_location":
            from app.services.assistant_short_requests import location_missing
            absent = location_missing({"location": main})
            if not absent:
                continue
        if field == "international_fee":
            from app.services.assistant_short_requests import fee_matches
            absent = fee_matches({"fee": main}, "missing_or_zero")
            if absent:
                try:
                    value = payload.get(field)
                    if isinstance(value, bool) or not math.isfinite(float(value)) or float(value) <= 0:
                        continue
                except (TypeError, ValueError, OverflowError):
                    continue
        atomic = {"international_fee", "duration", "course_location", "intake_months", "category"}
        if absent and field in atomic:
            allowed.update(group)
        else:
            if field in atomic and any(
                getattr(row, key, None) not in (None, "", [])
                and payload.get(key) not in (None, "", [])
                and payload[key] != getattr(row, key, None)
                for key in group
            ):
                continue
            allowed.update(key for key in group
                           if getattr(row, key, None) is None
                           or getattr(row, key, None) == ""
                           or getattr(row, key, None) == [])
    return {key: value for key, value in payload.items()
            if key in allowed and value is not None and value != "" and value != []}


def supported_payload(payload, targets, evidence, source_url):
    """Absent, conflicting or ungrounded new fields cannot erase staff values."""
    from app.services.scrape_assistant_tools import official_url

    result = dict(payload)
    if not set(targets or ()) & (EXTRA_FIELDS | ENGLISH_FIELDS):
        return result
    for field, value in list(result.items()):
        if value is None or value == "" or value == []:
            result.pop(field)
            continue
        if field not in SCALARS:
            continue
        proof = evidence.get(field) or {}
        parent_component_proved = False
        if not proof and field in _ENGLISH_COMPONENT_PARENT:
            parent = evidence.get(_ENGLISH_COMPONENT_PARENT[field]) or {}
            parent_norm = parent.get("normalized")
            if isinstance(parent_norm, dict) and field in parent_norm:
                proof = parent
            elif field.startswith("ielts_") and parent.get("decision_status") == "selected":
                from app.services.scraper.requirement_status import _component_evidence_matches
                if _component_evidence_matches(field, value, str(parent.get("snippet") or "")):
                    proof = parent
                    parent_component_proved = True
        method = str(proof.get("method") or "").casefold()
        normalized = proof.get("normalized")
        expected = (
            value
            if parent_component_proved
            else normalized.get(field)
            if isinstance(normalized, dict) and field in normalized
            else proof.get("value")
        )
        try:
            official_url(proof.get("source_url") or source_url, source_url)
            confidence = float(proof.get("confidence") or 0)
            valid = (proof.get("decision_status") == "selected" and expected == value
                     and math.isfinite(confidence) and .7 <= confidence <= 1 and bool(method)
                     and not any(word in method for word in ("unknown", "default", "guess", "fallback", "url_slug")))
            if field in ENGLISH_FIELDS:
                snippet = str(proof.get("snippet") or "").strip()
                # A generated "method: field=value" assertion is not a quotation
                # from the official page, even when its source URL is official.
                valid = valid and bool(proof.get("source_url")) and bool(snippet) and not re.match(
                    rf"^{re.escape(method)}\s*:\s*{re.escape(field)}\s*=",
                    snippet, re.I,
                )
            if field == "course_website":
                valid = valid and method == "official_course_url" and (
                    official_url(str(value), source_url) == official_url(proof["source_url"], source_url))
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            result.pop(field)
    return result


async def verified_course_url(url, name, inspect):
    """Only an already permitted, identity-checked official redirect may replace a URL."""
    from app.services.assistant_named_delivery_scope import resolve
    from app.services.scrape_assistant_tools import official_url

    source = await inspect(url, url)
    if not source.get("verified") or not source.get("courseTitle"):
        return None
    try:
        final = official_url(source.get("finalUrl") or source["url"], url)
    except (ValueError, KeyError, TypeError):
        return None
    match = resolve("Fix location for " + name, [
        {"id": 1, "name": source["courseTitle"], "url": final},
    ])
    if not match or match["state"] != "resolved":
        return None
    return {
        "field_key": "course_website", "value": final,
        "normalized": {"course_website": final}, "source_url": final,
        "snippet": source["courseTitle"], "confidence": 1.0,
        "method": "official_course_url", "decision_status": "selected",
    }
