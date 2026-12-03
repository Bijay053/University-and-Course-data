"""Read only identity-matched, current ARU course-option admissions HTML."""
import json
import re
import asyncio
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup


def _key(value):
    return " ".join(re.findall(r"\w+", str(value or "").casefold()))


def course_options(soup, url):
    roots = soup.find_all(id="course-wrapper")
    if len(roots) != 1 or len(roots[0].find_all("h1")) != 1:
        return []
    scripts = [s.get_text() for s in soup.find_all("script")
               if re.search(r"\bvar\s+configOptions\s*=", s.get_text())]
    if len(scripts) != 1 or len(scripts[0]) > 2_000_000:
        return []
    matches = list(re.finditer(r"\bvar\s+configOptions\s*=\s*", scripts[0]))
    if len(matches) != 1:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(scripts[0][matches[0].end():])
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict):
        return []
    title = _key(data.get("CoursePageTitle"))
    heading = _key(roots[0].h1.get_text(" ", strip=True))
    if not title or not heading.endswith(title):
        return []
    prefix = heading[:-len(title)].strip()
    if prefix not in {
        "", "ma", "msc", "ba", "bsc", "beng", "meng", "mba", "llm", "llb",
        "mphil", "phd", "mres", "pg cert", "pg dip", "fda", "fdsc",
    }:
        from .aru_linked_english import _AWARD
        # Multiple own awards and "(Hons)" are credential prefixes, not a
        # different course. Subject/marketing words must still fail closed.
        remainder = re.sub(r"\bhons\b", "", _AWARD.sub("", prefix), flags=re.I)
        if remainder.strip():
            return []
    options = data.get("CourseOptions")
    if not isinstance(options, list) or not 0 < len(options) <= 80 or not all(
        isinstance(o, dict) for o in options
    ):
        return []
    query = parse_qs(urlsplit(url).query)
    selectors = [v for k in ("option", "courseOption", "courseoption") for v in query.get(k, [])]
    if selectors:
        options = [o for o in options if len(selectors) == 1 and o.get("Id") == selectors[0]]
        if len(options) != 1:
            return []
    else:
        options = [o for o in options if o.get("FoundationOption") is False]
        full_time = [o for o in options if isinstance(o.get("ModeOfStudy"), dict)
                     and o["ModeOfStudy"].get("KisCode") == "FullTime"]
        if full_time:
            options = full_time
    if not options:
        return []
    def year(option):
        years = option.get("EntryRequirementYears")
        if not isinstance(years, list):
            return None
        values = [int(y["Name"]) for y in years if isinstance(y, dict)
                  and re.fullmatch(r"20\d{2}", str(y.get("Name", "")))]
        return max(values) if values and len(values) == len(years) else None
    if any(year(o) is None for o in options):
        return []
    latest = max(year(o) for o in options)
    return [o for o in options if year(o) == latest]


_LEVEL_REFERRAL = re.compile(
    r"English language requirements for (undergraduate|postgraduate) courses", re.I)


def fragments(soup, url):
    options = course_options(soup, url)
    namespace = re.match(r"/study/(undergraduate|postgraduate)/", urlsplit(url).path)
    variants, stray = [], set()
    for option in options:
        sections = option.get("EntryRequirementsInformation")
        if not isinstance(sections, list):
            return []
        found = []
        for section in sections:
            if not isinstance(section, dict) or _key(section.get("HeadingTitle")) not in {
                "standard entry requirements", "additional information for eu and international students",
            }:
                continue
            content = section.get("RichTextContent")
            if not isinstance(content, list):
                return []
            for item in content:
                html = item.get("RichTextContent") if isinstance(item, dict) else None
                if not isinstance(html, str) or len(html) > 50000:
                    return []
                parsed = BeautifulSoup(html, "html.parser")
                for node in parsed.select("nav, header, footer, aside, script, style, form"):
                    node.decompose()
                # Never lift a foundation/English-support alternative into the degree.
                if re.search(r"\b(?:foundation|pre-sessional|preparatory)\b",
                             parsed.get_text(" ", strip=True), re.I):
                    continue
                english_heading = any(
                    _key(h.get_text(" ", strip=True)) == "english language requirements"
                    for h in parsed.find_all(["h2", "h3", "h4", "h5", "h6"]))
                explicit = [p for p in parsed.find_all(["p", "li"]) if re.match(
                    r"(?:IELTS\b|If English is not your first language\b)",
                    p.get_text(" ", strip=True), re.I)]
                levels = {m.lower() for m in _LEVEL_REFERRAL.findall(parsed.get_text(" ", strip=True))}
                if namespace and levels and namespace[1] not in levels:
                    # A referral to the other study level's policy on a course in
                    # this level's catalogue is an option content error, not a
                    # requirement for this course. It cannot set or veto one.
                    stray.add(len(variants))
                    continue
                if english_heading:
                    found.append(str(parsed))
                else:
                    found.extend(str(p) for p in explicit)
        variants.append(tuple(dict.fromkeys(found)))
    # An option emptied only by dropping a wrong-level referral is silent.
    variants = [v for i, v in enumerate(variants) if v or i not in stray]
    # A generic page cannot choose between conflicting current options.
    return list(variants[0]) if variants and all(v == variants[0] for v in variants) else []


async def current_profile(html, url, fetch):
    """Use the same course/year/mode endpoint as ARU's own entry widget.

    A generic referral cannot bypass this course-specific override source.
    Missing, conditional, mismatched or conflicting responses fail closed.
    """
    from .english_test import _ielts

    options = course_options(BeautifulSoup(html or "", "html.parser"), url)
    requests = {}
    for option in options:
        code = option.get("AstraCode")
        mode = (option.get("ModeOfStudy") or {}).get("ModeOfStudyCode")
        ucas = option.get("UcasCode") or ""
        # Joint-award options list several Astra codes; "N/A" is ARU's own
        # placeholder for options without a UCAS code.
        if (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,30}(?:,[A-Za-z0-9-]{1,30}){0,5}", code)
                or not isinstance(mode, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,10}", mode)
                or not isinstance(ucas, str) or not re.fullmatch(r"[A-Za-z0-9-]{0,15}|N/A", ucas)):
            return None
        year = max(int(y["Name"]) for y in option["EntryRequirementYears"])
        params = {"astraCode": code, "academicYears": str(year), "moaCode": mode, "ucasCode": ucas}
        endpoint = "https://www.aru.ac.uk/api/coursewidget/multipleentryrequirements?" + urlencode(params)
        requests[endpoint] = year
    if not 0 < len(requests) <= 8:
        return None
    constraints, proof, empty = {}, {}, 0
    for endpoint, year in requests.items():
        try:
            raw = await asyncio.wait_for(fetch(endpoint), 15)
            data = json.loads(raw)
        except (ValueError, TypeError, TimeoutError):
            return None
        if data == []:
            # ARU's widget has no override for this option; the page then shows
            # the option's own CMS entry text, which the caller reads instead.
            empty += 1
            continue
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            return None
        next_year = str(year + 1)
        if str(data[0].get("AcademicYear")) not in {
            f"{year}/{next_year}", f"{year}/{next_year[-2:]}", f"{year}/{next_year[-1:]}",
        }:
            return None
        groups = data[0].get("GroupItems")
        if not isinstance(groups, list) or not groups or len(groups) > 10:
            return None
        current = {}
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("Text"), list):
                return None
            for quote in group["Text"]:
                if not isinstance(quote, str):
                    return None
                if not re.search(r"\b(?:IELTS|English language|English is not)\b", quote, re.I):
                    continue
                if (group.get("GroupName") != "Main"
                        or re.search(r"\b(?:except|unless|however|instead|foundation)\b", quote, re.I)
                        or len(re.findall(r"\bIELTS\b", quote, re.I)) != 1):
                    return None
                values = _ielts(quote)
                if values.get("overall") is None:
                    return None
                for field, value in values.items():
                    if value is not None:
                        if field in current and current[field] != value:
                            return None
                        current[field] = value
                        proof[field] = {"field_key": "ielts_" + field, "value": value,
                                        "confidence": .95, "method": "english.aru_course_entry_panel:json",
                                        "source_url": endpoint, "snippet": quote}
        if not current:
            return None
        for field, value in current.items():
            if field in constraints and constraints[field] != value:
                return None
            constraints[field] = value
    if empty:
        # Never mix overridden and CMS-text options: either every selected
        # option has an override, or none has one.
        if empty != len(requests):
            return None
        return {"values": {}, "evidence": [], "empty": True}
    return {"values": constraints, "evidence": list(proof.values())}


async def current_constraints(html, url, fetch):
    profile = await current_profile(html, url, fetch)
    return profile["values"] if profile else None
