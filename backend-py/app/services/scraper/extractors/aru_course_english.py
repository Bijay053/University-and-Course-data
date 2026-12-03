"""English requirements from the current course's labelled ARU admissions panel."""
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from . import aru_linked_english as aru

SCHEMA = 1
_SKILL = r"(?:listening|reading|writing|speaking)"
_GUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_AWARD = re.compile(
    aru._AWARD.pattern +
    r"|\b(?:BEd|MOptom|MPH|MCh|MNurs|MVetPhys|FdSc|FdA|DipHE|"
    r"Master\s+of\s+Surgery|Graduate\s+Diploma|Graduate\s+Certificate|University\s+Certificate)\b",
    re.I)


def _subject(value):
    value = re.sub(r"\s*[-|]\s*ARU\s*$", "", value or "", flags=re.I)
    value = re.sub(r"\b(?:hons|honours|degree|course)\b", "", _AWARD.sub("", value), flags=re.I)
    return tuple(sorted(re.findall(r"\w+", value.casefold())))


def course_page(html, url):
    page = aru._page(html, url)
    if page:
        return page
    if not aru.is_course_url(url):
        return None
    soup = BeautifulSoup(html or "", "html.parser")
    roots = soup.select("#utopian-course-container-id")
    if len(roots) != 1:
        return None
    headings = roots[0].select("#utopian-course-overview h1")
    if len(headings) != 1 or not soup.title:
        return None
    canonical = soup.select('link[rel="canonical"][href]')
    if canonical and (len(canonical) != 1 or
                      urljoin(url, canonical[0]["href"]).rstrip("/") != url.rstrip("/")):
        return None
    heading = aru.text(headings[0].get_text(" ", strip=True))
    title = aru.text(soup.title.get_text(" ", strip=True))
    courses = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except (ValueError, RecursionError):
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") == "Course":
                courses.append(node)
    if (len(courses) != 1 or not _subject(heading)
            or _subject(courses[0].get("name")) != _subject(heading)
            or not _AWARD.search(str(courses[0].get("educationalCredentialAwarded") or ""))):
        return None
    return soup, title, heading


def entry_source(html, url):
    """The main award's own widget, never a placement or related-course widget."""
    if not course_page(html, url) or urlsplit(url).query:
        return None
    soup = BeautifulSoup(html, "html.parser")
    roots = soup.select("#utopian-course-container-id")
    if len(roots) != 1:
        return None
    sections = roots[0].select("#entry_requirements")
    if len(sections) != 1:
        return None
    section = sections[0]
    heading = section.find("h2", recursive=False)
    if not heading or aru.text(heading.get_text()).casefold() != "entry requirements":
        return None
    tabs = section.select('[role="tab"].utopian-tabs-container__tab--btn-main-award')
    if tabs:
        if len(tabs) != 1 or tabs[0].get("aria-selected") != "true":
            return None
        panels = section.find_all(id=tabs[0].get("aria-controls"))
        if len(panels) != 1 or panels[0].get("role") != "tabpanel":
            return None
        owner = panels[0]
    else:
        if section.select('[role="tabpanel"]'):
            return None
        owner = section
    inputs = owner.select(".entry-requirements_astra-data > input")
    if len(inputs) != 1 or not _GUID.fullmatch(inputs[0].get("value", "")):
        return None
    block = inputs[0].find_parent(class_="utopian-accordion-section")
    label = block.select_one(".utopian-accordion--button-title") if block else None
    if not label or aru.text(label.get_text()).casefold() != "standard entry requirements":
        return None
    return "https://www.aru.ac.uk/api/utopiancourse/entryrequirements?optionId=" + inputs[0]["value"]


def scores(quote):
    """Parse explicit IELTS skills, including NMC's unequal named skill groups."""
    from .english_test import _ielts

    text = re.sub(r"(?<=\d)\.\s+([05])\b", r".\1", aru.text(quote))
    if not re.search(r"\bIELTS\b", text, re.I):
        return {}
    text = re.split(r"\bIELTS\b", text, maxsplit=1, flags=re.I)[1]
    if re.search(r"\bIELTS\b.{0,100}\d", text, re.I):
        return None
    if re.search(r"\b(?:except|unless|either|combination|combine|remaining|two sittings)\b", text, re.I):
        return None
    found = _ielts("IELTS " + text) or {}
    grouped = re.compile(
        rf"(?<![\d.])([4-9](?:\.[05])?)(?![\d.])\s+in\s+(?:the\s+)?"
        rf"({_SKILL}(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*){_SKILL})*)"
        rf"\s+(?:sections?|components?|skills?|bands?)\b", re.I)
    for match in grouped.finditer(text):
        for skill in re.findall(_SKILL, match[2], re.I):
            skill = skill.casefold()
            value = float(match[1])
            if found.get(skill) is not None and found[skill] != value:
                return None
            found[skill] = value
    return {f"ielts_{field}": value for field, value in found.items() if value is not None}


def _referral(html, url):
    page = course_page(html, url)
    if not page:
        return None
    section = page[0].select_one("#utopian-course-container-id #entry_requirements")
    if section is None:
        scope = aru.referral(html, url)
        return scope["level"] if scope else None
    matches = []
    for block in section.select(".utopian-accordion-section"):
        label = block.select_one(".utopian-accordion--button-title")
        if not label or aru.text(label.get_text()).casefold() != "english language requirements":
            continue
        for anchor in block.select("a[href]"):
            level = aru._REFERRAL.fullmatch(aru.text(anchor.get_text()))
            if (level and urljoin(url, anchor["href"]) == aru.POLICY_URL
                    and f"/study/{level[1].lower()}/" in urlsplit(url).path):
                matches.append(level[1].lower())
    return matches[0] if len(matches) == 1 else None


async def recover(html, url, name, fetch):
    """Return only fully supported IELTS fields and their original quotations."""
    page = course_page(html, url)
    awards = lambda value: {re.sub(r"\s+", "", m.group()).casefold()
                            .replace("postgraduatediploma", "pgdip")
                            .replace("postgraduatecertificate", "pgcert")
                            for m in _AWARD.finditer(value or "")}
    if (not page or _subject(name) not in {_subject(page[2]), _subject(page[1])}
            or not awards(name) <= awards(page[1] + " " + page[2])):
        return None
    source = entry_source(html, url)
    claims = []
    section = page[0].select_one("#utopian-course-container-id #entry_requirements")
    if section is not None and section.select(".entry-requirements_astra-data") and not source:
        return None
    if section is not None:
        for block in section.select(".utopian-accordion-section"):
            label = block.select_one(".utopian-accordion--button-title")
            if label and aru.text(label.get_text()).casefold() == "english language requirements":
                claims.extend((aru.text(p.get_text(" ", strip=True)), url)
                              for p in block.find_all(["p", "li"]))
    if source:
        fragment = await fetch(source)
        if not fragment or not fragment.strip():
            return None
        soup = BeautifulSoup(fragment or "", "html.parser")
        for node in soup.select("nav, header, footer, aside, script, style, form"):
            node.decompose()
        for para in soup.find_all(["p", "li"]):
            quote = aru.text(para.get_text(" ", strip=True))
            if re.search(r"\bIELTS\b", quote, re.I):
                claims.append((quote, source))
    elif "utopian-course-container-id" not in html:
        claims.extend((quote, url) for quote in aru.owned_sections(html, url))
    values, proof = {}, {}
    for quote, origin in claims:
        parsed = scores(quote)
        if parsed is None:
            return None
        for field, value in parsed.items():
            if field in values and values[field] != value:
                return None
            values[field] = value
            proof[field] = {"field_key": field, "value": value, "confidence": .95,
                            "method": "english.aru_course_entry_panel",
                            "source_url": origin, "snippet": quote}
    if re.search(r"\bvar\s+configOptions\s*=", html):
        from .aru_english_admissions import current_profile
        current = await current_profile(html, url, fetch)
        if not current:
            return None
        for item in current["evidence"]:
            parsed = scores(item["snippet"])
            if parsed is None:
                return None
            for field, value in parsed.items():
                if field in values and values[field] != value:
                    return None
                values[field] = value
                proof[field] = dict(item, field_key=field, value=value)
        if any(values.get("ielts_" + field) != value for field, value in current["values"].items()):
            return None
    # Stored level/scores are not applicability proof. Bind the standard to an
    # own English-panel referral, or a live own overall on a non-exception
    # course in ARU's own undergraduate/postgraduate namespace.
    explicit_referral = _referral(html, url)
    level = explicit_referral
    if (not level and values.get("ielts_overall") is not None
            and not aru._EXCEPTION.search(page[1] + " " + name)):
        match = re.match(r"/study/(undergraduate|postgraduate)/", urlsplit(url).path)
        if match:
            level = match[1]
    alternatives = {}
    if level and (explicit_referral or values.get("ielts_overall") is not None):
        policy = await aru._policy(fetch)
        soup = BeautifulSoup(policy, "html.parser")
        for node in soup.select("nav, header, footer, aside, script, style"):
            node.decompose()
        match = aru.policy_values(soup.get_text(" ", strip=True), level)
        if match and all(match[0].get(field) == value for field, value in values.items()):
            alternatives = aru.alternative_values(soup.get_text(" ", strip=True), level)
            for field, value in match[0].items():
                if field not in values:
                    values[field] = value
                    proof[field] = {"field_key": field, "value": value, "confidence": .95,
                                    "method": "english.aru_linked_central:table",
                                    "source_url": aru.POLICY_URL, "snippet": match[1]}
    if not set(aru.FIELDS) <= values.keys():
        return None
    if not any(re.search(r"\b(?:PTE|Pearson|TOEFL)\b.{0,100}\d", quote, re.I)
               for quote, _ in claims):
        for field, (value, quote) in alternatives.items():
            values[field] = value
            proof[field] = {"field_key": field, "value": value, "confidence": .95,
                            "method": "english.aru_linked_central:table",
                            "source_url": aru.POLICY_URL, "snippet": quote}
    return {"payload": {**values, "extraction_method": {
                field: item["method"] for field, item in proof.items()}},
            "evidence": list(proof.values())}
