"""Current official, single-offering verification. Never uses model assertions."""
from __future__ import annotations

import hashlib
import re
from contextvars import ContextVar
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from .application_policy import VERSION, archived_url, dated_source, offering_metadata, sign_proof, values_of

LABELS = {
    "student_market": {"student type", "student market", "available to"},
    "study_load": {"study load", "study pattern", "attendance", "mode of attendance"},
    "study_mode": {"delivery", "delivery mode", "study mode", "mode of study"},
    "course_location": {"campus", "campuses", "location", "locations"},
    "intake_months": {"intakes", "intake", "start dates", "starts", "start date"},
    "international_fee": {"international tuition fee", "international tuition fees", "international fee"},
    "duration": {"duration", "course length"},
    "ielts_overall": {"ielts", "english requirement", "english requirements"},
}
verification_gate = ContextVar("application_verification_gate", default=None)


def _key(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().strip(":").casefold()


def _facts(root, url):
    facts = {}
    pairs = []
    for term in root.select("dt"):
        value = term.find_next_sibling("dd")
        if value:
            pairs.append((term.get_text(" ", strip=True), value.get_text(" ", strip=True)))
    for tr in root.select("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) == 2:
            pairs.append(tuple(c.get_text(" ", strip=True) for c in cells))
    for label, value in pairs:
        for field, aliases in LABELS.items():
            if _key(label) in aliases:
                facts.setdefault(field, []).append({
                    "value": value, "snippet": f"{label}: {value}", "source_url": url,
                })
    return facts


def _evaluate(root, name, url, values):
    evidence = _facts(root, url)
    evidence["course_name"] = [{"value": name, "snippet": name, "source_url": url}]
    reasons, excluded = [], []
    for field, entries in evidence.items():
        if len({_key(e["value"]) for e in entries if e["value"]}) > 1:
            reasons.append("conflicting_sources")
    text = lambda key: " ".join(e["value"] for e in evidence.get(key, []))
    market, load, mode = (text(f) for f in ("student_market", "study_load", "study_mode"))
    if re.search(r"\b(?:home|domestic)\b.*\bonly\b|not (?:available|open|eligible) (?:to|for) international"
                 r"|international.*\b(?:not eligible|not accepted|not available|not open|ineligible)\b", market, re.I):
        excluded.append("domestic_only")
    elif not re.fullmatch(
        r"(?:international(?: students| applicants)?|(?:home|domestic)(?: students)? and international(?: students)?)",
        market.strip(), re.I
    ):
        reasons.append("eligibility_unconfirmed")
    if re.search(r"\bpart[ -]*time\b", load, re.I) and not re.search(r"\bfull[ -]*time\b", load, re.I):
        excluded.append("part_time_only")
    elif not re.fullmatch(r"full[ -]*time(?: only)?", load.strip(), re.I):
        reasons.append("no_full_time_on_campus_option")
    if re.search(r"\b(?:online|distance)\b", mode, re.I) and not re.search(r"on[ -]*campus", mode, re.I):
        excluded.append("online_only")
    elif not re.fullmatch(r"(?:on[ -]*campus|in person)(?: only)?", mode.strip(), re.I):
        reasons.append("no_full_time_on_campus_option")
    if _key(name) != _key(values.get("course_name")):
        reasons.append("course_name_unconfirmed")
    if (values.get("study_mode") != "On Campus" or values.get("study_load") != "Full Time"
            or values.get("international_eligible") is False
            or values.get("on_campus_available") is False):
        reasons.append("offering_values_unconfirmed")
    for field, code in (("course_location", "campus_unconfirmed"), ("intake_months", "intake_unconfirmed")):
        expected = values.get(field)
        expected = expected if isinstance(expected, list) else [expected]
        if not expected or any(not v or not re.search(r"(?<!\w)" + re.escape(str(v)) + r"(?!\w)",
                                                      text(field), re.I) for v in expected):
            reasons.append(code)
    if _key(values.get("course_location")) != _key(text("course_location")):
        reasons.append("campus_unconfirmed")
    month_names = ("January February March April May June July August September October November December").split()
    source_months = {m.casefold() for m in month_names if re.search(r"\b" + m + r"\b", text("intake_months"), re.I)}
    if source_months != {_key(m) for m in (values.get("intake_months") or [])}:
        reasons.append("intake_unconfirmed")
    fee = text("international_fee")
    amount = values.get("international_fee")
    numbers = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", fee)]
    amounts = {float(x.replace(",", "")) for x in re.findall(
        r"(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€)\s*(\d[\d,]*(?:\.\d+)?)", fee, re.I)}
    currency = str(values.get("currency") or "")
    currency_proven = currency in fee or (currency == "GBP" and "£" in fee) or (currency == "EUR" and "€" in fee)
    period_pattern = {
        "Annual": r"\b(?:annual|per year|per annum)\b",
        "Full Course": r"\b(?:full (?:course|programme|program)|total (?:course|programme|program)(?: tuition)? fee)\b",
        "Per Semester": r"\bper semester\b",
    }.get(values.get("fee_term"), r"(?!)")
    if (not amount or float(amount) not in numbers
            or not re.search(period_pattern, fee, re.I)
            or re.search(r"\bpart[ -]*time\b|\bper\s+(?:\d+[- ]credits?\s+)?(?:module|credit|unit)\b", fee, re.I)
            or not currency_proven or amounts != {float(amount or 0)}):
        reasons.append("fee_unconfirmed")
    fee_years = set(re.findall(r"\b20\d{2}\b", fee))
    if values.get("fee_year") is not None and str(int(values["fee_year"])) not in fee_years:
        reasons.append("fee_unconfirmed")
    duration = text("duration")
    if not values.get("duration") or not re.search(
        r"(?<!\d)" + re.escape(f"{float(values['duration']):g}") + r"(?!\d)", duration
    ) or not _key(values.get("duration_term")) or not re.search(
        r"\b" + re.escape(_key(values.get("duration_term")).rstrip("s")) + r"s?\b", duration, re.I):
        reasons.append("duration_unconfirmed")
    english = text("ielts_overall")
    if not values.get("ielts_overall") or not re.search(
        r"(?<![\d.])" + re.escape(f"{float(values['ielts_overall']):g}") + r"(?![\d.])", english
    ):
        reasons.append("english_unconfirmed")
    published_scores = {float(s) for s in re.findall(r"(?<![\d.])([0-9](?:\.[05])?)(?![\d.])", english)}
    bands = [values.get("ielts_" + part) for part in ("listening", "reading", "writing", "speaking")]
    if published_scores - {float(values.get("ielts_overall") or 0)}:
        # No broad "first number" or overall-only interpretation of a profile
        # which also publishes component floors.
        if (any(b is None for b in bands)
                or not re.search(r"\b(?:no (?:element|band|component).*?(?:below|less than)"
                                 r"|minimum (?:element|band|component))\s*"
                                 + re.escape(f"{float(bands[0] or 0):g}") + r"(?![\d.])", english, re.I)
                or len(set(bands)) != 1
                or published_scores != {float(values.get("ielts_overall") or 0), float(bands[0] or 0)}):
            reasons.append("english_unconfirmed")
    elif any(b is not None for b in bands):
        reasons.append("english_unconfirmed")
    if any(values.get(key) is not None for key in (
        "pte_overall", "toefl_overall", "cambridge_overall", "duolingo_overall",
    )):
        reasons.append("english_unconfirmed")
    # Preserve every source candidate, not just a winning excerpt.
    flat = {k: {"source_url": url, "snippet": "\n".join(x["snippet"] for x in v),
                "candidates": v} for k, v in evidence.items()}
    codes = list(dict.fromkeys(excluded or reasons))
    return {"bucket": "excluded" if excluded else "held" if reasons else "staged",
            "reason_codes": codes, "evidence": flat}


def verify_html(html, url, home, payload, *, university_id):
    from app.services.scrape_assistant_tools import official_url
    values = values_of(payload)
    base = {"version": VERSION, "university_id": university_id, "source_url": url,
            "checked_at": datetime.now(timezone.utc).isoformat(), "values": values,
            "offering_metadata": offering_metadata(payload),
            "source_sha256": hashlib.sha256(html.encode()).hexdigest()}
    official_url(url, home)
    if archived_url(url):
        return sign_proof({**base, "bucket": "excluded", "reason_codes": ["archived_page"], "evidence": {}})
    if dated_source(url):
        return sign_proof({**base, "bucket": "held", "reason_codes": [
            "current_source_unconfirmed", "year_suffixed_source"], "evidence": {}})
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script,style,nav,footer,header,aside,[hidden],[aria-hidden=true],[class*=related]"):
        node.decompose()
    mains = soup.find_all("main")
    root = mains[0] if len(mains) == 1 else soup
    names = list(dict.fromkeys(x.get_text(" ", strip=True) for x in root.select("h1")))
    name = names[0] if len(names) == 1 else ""
    options = root.select("[data-course-option], [data-offering]") or [root]
    results = [_evaluate(option, name, url, values) for option in options]
    eligible = [r for r in results if r["bucket"] == "staged"]
    if len(eligible) == 1:
        result = eligible[0]
    elif len(results) == 1:
        result = results[0]
    elif all(r["bucket"] == "excluded" for r in results):
        result = {"bucket": "excluded", "reason_codes": ["no_full_time_on_campus_option"],
                  "evidence": {"options": results}}
    else:
        result = {"bucket": "held", "reason_codes": ["conflicting_sources"], "evidence": {"options": results}}
    if result["bucket"] == "staged" and base["offering_metadata"]:
        result.update(bucket="held", reason_codes=["offering_scope_unconfirmed"])
    return sign_proof({**base, **result, "option_id": hashlib.sha256(
        repr(result["evidence"]).encode()).hexdigest()[:24]})


async def verify_current_source(row, home):
    """Read again over the access-checked live transport, without source caches."""
    from app.services.scrape_assistant_tools import public_request
    from app.services.official_source_redirects import read_official_source
    async def read():
        return await read_official_source(row.course_website, home, public_request)
    gate = verification_gate.get()
    if gate is not None and not gate.owns_current_task():
        # Verification is source work, not permission for a second network pool.
        async with gate:
            raw, url, _ = await read()
    else:
        raw, url, _ = await read()
    return verify_html(raw.decode("utf-8", errors="replace"), url, home, {
        **values_of(row), "extraction_method": row.extraction_method,
    },
                       university_id=row.university_id)
