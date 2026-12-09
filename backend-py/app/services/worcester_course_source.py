"""Expose the selected Worcester option's official English accordion, not siblings."""
import json
import re
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

SCHEMA = 2


def is_course(url):
    parsed = urlsplit(url)
    return (parsed.hostname in {"www.worcester.ac.uk", "worcester.ac.uk"}
            and parsed.path.startswith("/courses/"))


def materialize_english(html, url):
    requested = urlsplit(url)
    if requested.hostname not in {"www.worcester.ac.uk", "worcester.ac.uk"}:
        return html
    if not requested.path.startswith("/courses/"):
        return html
    if 'data-worcester-english="selected-option"' in html:
        return html
    soup = BeautifulSoup(html, "html.parser")
    scripts = [s.get_text() for s in soup.find_all("script")
               if "window.REDUX_DATA =" in s.get_text()]
    if len(scripts) != 1 or len(scripts[0]) > 2_000_000:
        return html
    text = scripts[0].split("window.REDUX_DATA =", 1)[1].strip()
    # Redux serializes absent properties as JS undefined. Replace only bare
    # tokens, never words or HTML inside strings; never evaluate JavaScript.
    text = re.sub(r'"(?:\\.|[^"\\])*"|\bundefined\b',
                  lambda m: "null" if m[0] == "undefined" else m[0], text)
    try:
        state, end = json.JSONDecoder().raw_decode(text)
        if text[end:].strip() not in {"", ";"}:
            return html
        route, course = state["routing"], state["course"]
        entry = route["mappedEntry"]
        selected = course["selectedOptionId"]
        option = parse_qs(requested.query).get("option", [])
        if (len(option) > 1 or (option and option[0] != selected)
                or selected != entry["optionId"]
                or route["currentNode"]["path"].rstrip("/") != requested.path.rstrip("/")
                or route["canonicalPath"].rstrip("/") != requested.path.rstrip("/")):
            return html
        options = [o for o in course["options"] if o.get("optionId") == selected]
        if len(options) != 1 or options[0]["entryRequirements"] != entry["entryRequirements"]:
            return html
        heads = soup.select("main h1")
        norm = lambda s: " ".join(s.casefold().split())
        if (len(heads) != 1
                or norm(heads[0].get_text(" ", strip=True)) != norm(entry["hero"]["title"])):
            return html
        items = [item for block in entry["entryRequirements"]["additionalRequirements"]
                 if isinstance(block, dict) and isinstance(block.get("value"), dict)
                 for item in (block.get("value") or {}).get("accordionItem", [])
                 if isinstance(item, dict) and norm(item.get("title") or "") == "international students"]
        if len(items) != 1 or not isinstance(items[0].get("content"), str):
            return html
        fragment = BeautifulSoup(items[0]["content"], "html.parser")
        if (len(str(fragment)) > 30_000 or fragment.select("script,iframe,form,style")
                or not re.search(r"\bIELTS\b", fragment.get_text(" ", strip=True), re.I)):
            return html
        section = soup.new_tag("section", attrs={"data-worcester-english": "selected-option"})
        heading = soup.new_tag("h3")
        heading.string = "International students"
        section.append(heading)
        for child in list(fragment.contents):
            section.append(child.extract())
        heads[0].find_parent("main").append(section)
        return str(soup)
    except (KeyError, TypeError, ValueError, AttributeError):
        return html


def english_facts(html, url):
    """Return one option-owned requirement; never borrow related-course prose."""
    if not is_course(url):
        return None
    soup = BeautifulSoup(materialize_english(html, url), "html.parser")
    sections = soup.select('section[data-worcester-english="selected-option"]')
    if len(sections) != 1:
        return None
    text = sections[0].get_text(" ", strip=True)
    matches = list(re.finditer(
        r"\bminimum level of ([4-9](?:\.0|\.5)?) IELTS\s*"
        r"\(and minimum of ([4-9](?:\.0|\.5)?) in each element\)"
        r"|\bIELTS(?:\s+score)?\s+(?:for\s+international\s+applicants\s+is|of)\s+"
        r"([4-9](?:\.0|\.5)?)\s*\(\s*(?:with\s+)?no\s+(?:less|lower)\s+than\s+"
        r"([4-9](?:\.0|\.5)?)\s+in\s+(?:each|any|every)\s+(?:component|element|band)\s*\)",
        text, re.I))
    if len(matches) != 1:
        return None
    groups = [g for g in matches[0].groups() if g is not None]
    if len(groups) != 2:
        return None
    overall, floor = map(float, groups)
    if floor > overall:
        return None
    return {"ielts_overall": overall, **{
        "ielts_" + skill: floor for skill in ("listening", "reading", "writing", "speaking")
    }}, text
