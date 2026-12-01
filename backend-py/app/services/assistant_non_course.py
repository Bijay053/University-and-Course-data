"""Explicit, evidence-backed exclusion of information pages from a pending review."""
import re
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

SCHEMA = 1


def _normal(value):
    return " ".join(re.findall(r"\w+", value.casefold()))


def _instructions(prompt):
    from app.services.assistant_eligibility import split_preservation
    positive, protected = split_preservation(prompt)
    negative = re.compile(
        r"\b(?:do\s+not|don't|never)\s+(?:remove|exclude|reject|delete)\b"
        r".*?(?=[.;]\s|\n|$)", re.I,
    )
    protected += " " + " ".join(m.group() for m in negative.finditer(positive))
    return negative.sub(" ", positive), protected


def requested(prompt):
    positive, _ = _instructions(prompt)
    return bool(
        re.search(r"\b(?:remove|exclude|reject|delete)\b", positive, re.I)
        and re.search(
            r"\b(?:not\s+(?:a\s+)?(?:stand[- ]alone\s+)?course(?:\s+page)?"
            r"|non[- ]course|(?:information|landing|category|hub)\s+page)\b", positive, re.I)
    ) and not re.search(
        r"\bread[- ]only\b|\b(?:only|just)\s+(?:explain|check|show|report|compare)\b"
        r"|\bpreview\b|\b(?:do not|don't|never)\s+(?:change|run|apply|execute)\b", positive, re.I)


def _url_key(url):
    parsed = urlsplit(url.rstrip(".,;!)"))
    return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold().removeprefix("www."),
                      parsed.path.rstrip("/"), parsed.query, ""))


def selection(prompt, samples):
    """A non-course assertion never expands an exact URL into a catalogue cleanup."""
    positive, protected = _instructions(prompt)
    urls = {_url_key(url) for url in re.findall(r"https://[^\s<>\"']+", positive)}
    protected_urls = {_url_key(url) for url in re.findall(r"https://[^\s<>\"']+", protected)}
    return [
        row for row in samples
        if row.get("url") and _url_key(row["url"]) in urls - protected_urls
        and not (_normal(row["name"]) and _normal(row["name"]) in _normal(protected))
    ]


def evidence(html, url):
    """Require an owned generic heading plus an explicit non-standalone statement."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select(
        "script,style,noscript,template,nav,header,footer,aside,form,"
        "[hidden],[aria-hidden='true'],[inert],[role='navigation'],"
        "[class*='related'],[class*='recommend'],[id*='related']"
    ):
        node.decompose()
    for node in list(soup.select("[style]")):
        if node.attrs is not None and re.search(
            r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", node.get("style", ""), re.I
        ):
            node.decompose()
    headings = soup.select("h1")
    if len(headings) != 1 or _normal(headings[0].get_text(" ", strip=True)) not in {
        "foundation years", "foundation year information", "about foundation years",
    }:
        return None
    root = soup.find("main") or soup.find("article")
    parsed = urlsplit(url)
    if root is None and (
        (parsed.hostname or "").casefold().removeprefix("www.") == "aru.ac.uk"
        and parsed.path.rstrip("/") == "/study/undergraduate/foundation-years"
        and soup.select_one("body.type-standard-page")
    ):
        # ARU's verified standard-information template has no main/article.
        # Its named content container owns both the H1 and the source FAQ.
        containers = soup.select(".std-content-container")
        root = containers[0] if len(containers) == 1 else None
    if root is None or headings[0] not in root.select("h1"):
        return None
    for node in root.select("p,li"):
        quote = node.get_text(" ", strip=True)
        if len(quote) <= 1000 and re.search(
            r"\bwe\s+(?:do\s+not|don['’]t)\s+offer\s+(?:a\s+)?"
            r"stand[- ]alone\s+foundation\s+year\s+course\b", quote, re.I,
        ):
            return {"name": headings[0].get_text(" ", strip=True), "quote": quote,
                    "reason": "non_standalone_foundation_information"}
    return None


async def check(service, row, home):
    from app.services.scrape_assistant_tools import official_url, quote_in_source
    source = await service.inspect_source(official_url(row["url"], home), home)
    proof = source.get("_nonCourseExclusion") or {}
    if not source.get("verified"):
        raise ValueError("Official source could not be verified")
    if (source.get("_nonCourseExclusionSchema") == SCHEMA
            and _normal(proof.get("name", "")) == _normal(row["name"])
            and proof.get("quote") and quote_in_source(proof["quote"], source)):
        official_url(source.get("finalUrl") or source["url"], home)
        return proof["quote"]
    return None
