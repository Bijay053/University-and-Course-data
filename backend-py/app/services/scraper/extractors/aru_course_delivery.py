"""Read delivery from the current ARU course's labelled Location fact."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

_HOSTS = {"aru.ac.uk", "www.aru.ac.uk"}


def _modern_location_node(html: str, url: str) -> tuple[bool, Tag | None]:
    """Locate the same course-owned fact for both mode and campus extraction."""
    parsed = urlsplit(url)
    if parsed.hostname not in _HOSTS or not re.fullmatch(
        r"/study/(?:undergraduate|postgraduate)/[^/]+/?", parsed.path
    ):
        return False, None
    soup = BeautifulSoup(html or "", "html.parser")
    roots = soup.find_all(id="utopian-course-container-id")
    if not roots:
        return False, None
    if len(roots) != 1:
        return True, None
    root = roots[0]
    headings = root.select("#utopian-course-overview h1")
    if len(headings) != 1 or not headings[0].get_text(" ", strip=True):
        return True, None
    canonicals = soup.select('link[rel="canonical"][href]')
    if canonicals and (
        len(canonicals) != 1
        or urlsplit(urljoin(url, canonicals[0]["href"])).hostname not in _HOSTS
        or urlsplit(urljoin(url, canonicals[0]["href"])).path.rstrip("/")
        != parsed.path.rstrip("/")
    ):
        return True, None
    panels = root.find_all(id="core-option-aria")
    if panels:
        if len(panels) != 1 or "utopian-tabs-container__tab-panel--open" not in panels[0].get("class", []):
            return True, None
        lists = panels[0].select(".utopian-course-options > dl.utopian-course-options__list")
    else:
        # The current template has no tabs. Related-course cards and hidden
        # option panels are not direct children of this course-content block.
        lists = root.select(
            ":scope > .course-content > .utopian-course-options > dl.utopian-course-options__list"
        )
    if len(lists) != 1:
        return True, None
    labels = [node for node in lists[0].find_all("dt", recursive=False)
              if node.get_text(" ", strip=True).rstrip(":").strip().casefold() == "location"]
    if len(labels) != 1:
        return True, None
    value = labels[0].find_next_sibling()
    if value is None or value.name != "dd":
        return True, None
    return True, value


def course_location_fact(html: str, url: str) -> tuple[bool, str | None]:
    """Read only the current course's validated location fact."""
    known, value, _, _ = course_location_evidence(html, url)
    return known, value


def course_location_evidence(html: str, url: str) -> tuple[bool, str | None, str, str]:
    """Use the same identity checks for modern, research and legacy layouts."""
    handled, value = _modern_location_node(html, url)
    if not handled:
        from .aru_research_delivery import course_location_fact as research_location
        known, campus, quote = research_location(html, url)
        if known:
            return True, campus, "location.aru_research_summary", quote
        from .aru_research_delivery import course_delivery as research_delivery
        if research_delivery(html, url)[0]:
            return False, None, "", ""
        from .aru_legacy_options import course_facts
        known, facts = course_facts(html, url)
        if known and facts.get("study_mode"):
            return True, facts.get("course_location"), "location.aru_course_options", facts.get("_location_snippet", "")
        return False, None, "", ""
    if value is None:
        return False, None, "", ""
    items = value.select(".utopian-course-options__item") or [value]
    texts = [" ".join(item.get_text(" ", strip=True).split()) for item in items]
    if len(items) > 10 or any(len(text) > 160 for text in texts):
        return False, None, "", ""
    return True, ", ".join(text for text in texts if text) or None, "location.aru_course_header", value.get_text(" ", strip=True)


def course_delivery(html: str, url: str) -> tuple[bool, str | None, str]:
    handled, value = _modern_location_node(html, url)
    if not handled:
        from .aru_research_delivery import course_delivery as research_delivery
        research = research_delivery(html, url)
        if research[0]:
            return research
        from .aru_legacy_options import course_facts
        known, facts = course_facts(html, url)
        return known, facts.get("study_mode"), facts.get("_delivery_snippet", "")
    if value is None:
        return True, None, ""
    items = value.select(".utopian-course-options__item") or [value]
    if len(items) > 10:
        return True, None, ""
    modes, unknown, texts = set(), False, []
    for item in items:
        text = " ".join(item.get_text(" ", strip=True).split())
        if not text or len(text) > 160:
            return True, None, ""
        texts.append(text)
        if re.fullmatch(r"(?:blended|hybrid)(?: learning)?", text, re.I):
            modes.add("Blended")
        elif re.fullmatch(r"(?:online|distance)(?: learning)?", text, re.I):
            modes.add("Online")
        elif re.fullmatch(r"on[- ]campus", text, re.I):
            modes.add("On Campus")
        else:
            link = urlsplit(urljoin(url, item.get("href", "")))
            if item.name == "a" and link.hostname in _HOSTS and re.fullmatch(
                r"/student-life/life-on-campus/[^/]+-campus/?", link.path
            ):
                modes.add("On Campus")
            else:
                unknown = True
    snippet = "Course Location: " + ", ".join(texts)
    if "Blended" in modes or modes == {"Online", "On Campus"}:
        return True, "Blended", snippet
    if len(modes) == 1 and not unknown:
        return True, modes.pop(), snippet
    return True, None, snippet
