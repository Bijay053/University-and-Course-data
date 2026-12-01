"""Read ARU research delivery only from this course's summary location links."""
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

HOSTS = {"aru.ac.uk", "www.aru.ac.uk"}
CAMPUSES = {
    "/student-life/life-on-campus/cambridge-campus": "cambridge",
    "/student-life/life-on-campus/chelmsford-campus": "chelmsford",
    "/student-life/life-on-campus/writtle-campus": "writtle",
    "/student-life/life-on-campus/peterborough-campus": "peterborough",
    "/peterborough": "peterborough",
}


def course_delivery(html, url):
    parsed = urlsplit(url)
    if parsed.hostname not in HOSTS or not parsed.path.startswith("/study/postgraduate/"):
        return False, None, ""
    soup = BeautifulSoup(html or "", "html.parser")
    body = soup.body
    if body is None or "type-course-postgraduate-research" not in body.get("class", []):
        return False, None, ""
    unknown = (True, None, "")
    canonical = soup.select('link[rel="canonical"][href]')
    if len(canonical) != 1:
        return unknown
    target = urlsplit(urljoin(url, canonical[0]["href"]))
    if target.hostname not in HOSTS or target.path.rstrip("/") != parsed.path.rstrip("/"):
        return unknown
    roots = body.select(":scope > section.course-summary")
    if len(roots) != 1:
        return unknown
    headings = roots[0].select(".course-summary__text > h1.course-summary__heading")
    locations = roots[0].select(".course-summary__text > .course-summary__locations")
    if len(headings) != 1 or not headings[0].get_text(" ", strip=True) or len(locations) != 1:
        return unknown
    links = locations[0].find_all("a", recursive=False)
    if not links or len(links) > 6:
        return unknown
    # Unknown extra labels cannot silently become campus or online evidence.
    for child in locations[0].contents:
        if getattr(child, "name", None) == "a":
            continue
        if getattr(child, "name", None) is not None or not re.fullmatch(
            r"[\s,;/|&]*(?:and[\s,;/|&]*)?", str(child), re.I
        ):
            return unknown
    modes, labels = set(), []
    for link in links:
        href = urlsplit(urljoin(url, link.get("href") or ""))
        text = " ".join(link.get_text(" ", strip=True).split()).casefold()
        if href.hostname not in HOSTS:
            return unknown
        path = href.path.rstrip("/")
        if path in CAMPUSES and text in {CAMPUSES[path], "aru " + CAMPUSES[path]}:
            modes.add("On Campus")
        elif path == "/student-life/life-on-campus/distance-learning" and text == "distance learning":
            modes.add("Online")
        else:
            return unknown
        labels.append(link.get_text(" ", strip=True))
    return True, "Blended" if len(modes) > 1 else next(iter(modes)), (
        "Course summary locations: " + ", ".join(labels))


def course_location_fact(html, url):
    """Use exactly the summary links authorized by the delivery reader."""
    handled, mode, _ = course_delivery(html, url)
    if not handled or mode is None:
        return False, None, ""
    if any(key.casefold() in {"option", "mode", "courseoption", "study_mode"}
           for key in parse_qs(urlsplit(url).query)):
        return False, None, ""
    soup = BeautifulSoup(html or "", "html.parser")
    node = soup.select_one("body > section.course-summary .course-summary__text > .course-summary__locations")
    labels = [link.get_text(" ", strip=True) for link in node.find_all("a", recursive=False)
              if urlsplit(urljoin(url, link.get("href") or "")).path.rstrip("/") in CAMPUSES]
    return True, ", ".join(dict.fromkeys(labels)) or None, node.get_text(" ", strip=True)


def course_fee(html, url):
    handled, mode, _ = course_delivery(html, url)
    if not handled:
        return False, {}
    # No campus research price may be borrowed by an unknown or online route.
    if mode not in {"On Campus", "Blended"}:
        return True, {}
    if any(key.casefold() in {"option", "mode", "courseoption", "study_mode"}
           for key in parse_qs(urlsplit(url).query)):
        return True, {}
    soup = BeautifulSoup(html or "", "html.parser")
    sections = soup.select("#feesfunding")
    if len(sections) != 1:
        return True, {}
    candidates = []
    for heading in sections[0].select("h5.entry-requirements__summary-heading"):
        label = heading.get_text(" ", strip=True)
        match = re.fullmatch(
            r"International students,\s*(20\d{2})/(\d{2})\s*"
            r"\((?:full-time,\s*)?per year\)", label, re.I,
        )
        if not match or int(match[2]) != (int(match[1]) + 1) % 100:
            continue
        value = heading.find_next_sibling()
        if value is None or value.name != "p" or "entry-requirements__summary" not in value.get("class", []):
            continue
        text = value.get_text(" ", strip=True)
        price = re.fullmatch(r"£\s*(\d{1,3}(?:,\d{3})+|\d{4,})(?:\.00)?", text)
        if not price:
            continue
        candidates.append((int(match[1]), int(price[1].replace(",", "")), label + "\n" + text))
    if not candidates:
        return True, {}
    latest = max(row[0] for row in candidates)
    selected = [row for row in candidates if row[0] == latest]
    if len({row[1] for row in selected}) != 1:
        return True, {}
    year, price, snippet = selected[0]
    return True, {"international_fee": price, "currency": "GBP",
                  "fee_year": year, "fee_term": "Annual", "_fee_snippet": snippet}
