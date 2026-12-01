"""Course-owned ARU legacy configOptions: no navigation or related-course facts."""
from __future__ import annotations

import json
import math
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

HOSTS = {"aru.ac.uk", "www.aru.ac.uk"}
PHYSICAL = {"cambridge", "chelmsford", "peterborough", "aru peterborough",
            "writtle", "london", "aru london"}
VIRTUAL = {"distance learning", "online", "online learning"}


def _normal(value):
    return " ".join(re.findall(r"\w+", str(value).casefold()))


def course_facts(html, url):
    parsed = urlsplit(url)
    if parsed.hostname not in HOSTS or not re.fullmatch(
        r"/study/(?:undergraduate|postgraduate)/[^/]+/?", parsed.path
    ):
        return False, {}
    soup = BeautifulSoup(html or "", "html.parser")
    # Modern pages can contain a nested course-wrapper too. Their visible
    # fee panels belong to the existing modern parser, not configOptions.
    if soup.find(id="utopian-course-container-id") is not None:
        return False, {}
    roots = soup.find_all(id="course-wrapper")
    if not roots:
        return False, {}
    # Recognized legacy scaffold suppresses weak global keyword fallbacks.
    empty = (True, {})
    if len(roots) != 1:
        return empty
    headings = roots[0].find_all("h1")
    canonicals = soup.select('link[rel="canonical"][href]')
    if len(headings) != 1 or len(canonicals) != 1:
        return empty
    canonical = urlsplit(urljoin(url, canonicals[0]["href"]))
    if canonical.hostname not in HOSTS or canonical.path.rstrip("/") != parsed.path.rstrip("/"):
        return empty
    scripts = [s.get_text() for s in soup.find_all("script")
               if re.search(r"\bvar\s+configOptions\s*=", s.get_text())]
    if len(scripts) != 1 or len(scripts[0]) > 2_000_000:
        return empty
    matches = list(re.finditer(r"\bvar\s+configOptions\s*=\s*", scripts[0]))
    if len(matches) != 1:
        return empty
    try:
        config_raw = scripts[0][matches[0].end():]
        data, config_end = json.JSONDecoder().raw_decode(config_raw)
        config_raw = config_raw[:config_end]
    except (ValueError, RecursionError):
        return empty
    if not isinstance(data, dict):
        return empty
    title = _normal(data.get("CoursePageTitle") or "")
    heading = _normal(headings[0].get_text(" ", strip=True))
    if not title or not heading.endswith(title):
        return empty
    prefix = heading[:-len(title)].strip()
    if prefix not in {"", "ma", "msc", "ba", "bsc", "beng", "meng", "mba", "llm",
                      "llb", "mphil", "phd", "mres", "pg cert", "pg dip", "fda", "fdsc"}:
        return empty
    options = data.get("CourseOptions")
    if not isinstance(options, list) or not options or len(options) > 80 or not all(
        isinstance(o, dict) for o in options
    ):
        return empty
    query = parse_qs(parsed.query)
    selectors = [v for key in ("option", "courseOption", "courseoption")
                 for v in query.get(key, [])]
    if selectors:
        if len(selectors) != 1:
            return empty
        options = [o for o in options if o.get("Id") == selectors[0]]
        if len(options) != 1:
            return empty
    else:
        full_time = [o for o in options if isinstance(o.get("ModeOfStudy"), dict)
                     and o["ModeOfStudy"].get("KisCode") == "FullTime"]
        if full_time:
            options = full_time

    modes, labels = set(), []
    for option in options:
        locations = option.get("Location")
        if not isinstance(locations, list) or not locations or option.get("LocationOverride"):
            return empty
        for loc in locations:
            if not isinstance(loc, dict):
                return empty
            label = loc.get("ShortName")
            key = _normal(label)
            if key in PHYSICAL:
                modes.add("On Campus")
            elif key in VIRTUAL:
                modes.add("Online")
            elif key in {"blended learning", "hybrid learning"}:
                modes.add("Blended")
            else:
                return empty
            labels.append(label)
    result = {
        "study_mode": "Blended" if "Blended" in modes or len(modes) > 1 else next(iter(modes)),
        "_delivery_snippet": "CourseOptions.Location: " + ", ".join(dict.fromkeys(labels)),
    }
    physical = list(dict.fromkeys(label for label in labels if _normal(label) in PHYSICAL))
    # Keep a literal source span, not reserialized JSON or joined quotations.
    # Values still come exclusively from the already identity-checked options.
    spans = []
    locations_to_quote = []
    for option in options:
        if option["Location"] not in locations_to_quote:
            locations_to_quote.append(option["Location"])
    for match in re.finditer(r'"Location"\s*:\s*', config_raw):
        try:
            value, end = json.JSONDecoder().raw_decode(config_raw[match.end():])
        except (ValueError, RecursionError):
            continue
        if value in locations_to_quote:
            spans.append((match.start(), match.end() + end))
            locations_to_quote.remove(value)
            if not locations_to_quote:
                break
    if physical and spans and not locations_to_quote:
        result["course_location"] = ", ".join(physical)
        result["_location_snippet"] = config_raw[min(s[0] for s in spans):max(s[1] for s in spans)]
    candidates = []
    for option in options:
        # Campus international prices must not be borrowed by a distance option.
        if any(_normal(loc.get("ShortName")) in VIRTUAL for loc in option["Location"]):
            continue
        fees = option.get("TuitionFees")
        if not isinstance(fees, list):
            continue
        for item in fees:
            if not isinstance(item, dict) or not isinstance(item.get("FeeBand"), dict):
                continue
            band = item["FeeBand"]
            description = band.get("Description")
            heading_text = item.get("HeadingTitle")
            if not isinstance(description, str) or not isinstance(heading_text, str):
                continue
            text = description + " " + heading_text
            if not re.search(r"\binternational students\b", description, re.I):
                continue
            if re.search(r"\b(?:UK|home|domestic|distance learning|deposit|scholarship)\b", text, re.I):
                continue
            years = {int(y) for y in re.findall(r"\b(20\d{2})\s*[/\-]\s*(?:20)?\d{2}\b", text)}
            if len(years) != 1:
                continue
            annual = bool(re.search(r"\bper year\b|\bannual\b", description, re.I))
            total = bool(re.search(r"\btotal cost\b|\bfull course\b", description, re.I))
            if annual == total:
                continue
            amount = band.get("Value")
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                continue
            if not math.isfinite(amount) or amount <= 0:
                continue
            position = scripts[0].find(description)
            if position < 0:
                continue
            candidates.append({
                "international_fee": amount, "currency": "GBP",
                "fee_year": next(iter(years)), "fee_term": "Annual" if annual else "Full Course",
                "_fee_snippet": scripts[0][max(0, position-40):position+500],
            })
    if candidates:
        latest = max(c["fee_year"] for c in candidates)
        selected = [c for c in candidates if c["fee_year"] == latest]
        identities = {(c["international_fee"], c["fee_term"], c["currency"]) for c in selected}
        if len(identities) == 1:
            result.update(selected[0])
    return True, result
