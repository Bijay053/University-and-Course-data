"""Match research alternatives to complete, current course-owned IELTS facts."""
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup


def course_requirements(html, url, name):
    if "type-course-postgraduate-research" not in (html or ""):
        return None
    from .aru_linked_english import FIELDS, _name_key, _page, text
    from .english_test import _ielts

    page = _page(html, url)
    if not page or not re.match(r"^/study/(?:postgraduate|postgraduate-research)/",
                                urlparse(url).path):
        return None
    soup, title, heading = page
    if (_name_key(heading) != _name_key(name)
            or not re.search(r"\bMPhil\b", title, re.I)
            or not re.search(r"\bPhD\b", title, re.I)
            or len(soup.find_all("h1")) != 1
            or not soup.body
            or "type-course-postgraduate-research" not in soup.body.get("class", [])):
        return None
    claims = []
    for section in soup.select(".accordion--course-details > .accordion__section"):
        label = section.find(["h2", "h3", "h4", "h5", "button"])
        if not label or text(label.get_text(" ", strip=True)).casefold() != "entry requirements":
            continue
        content = section.select_one(".accordion__content")
        if not content:
            continue
        # Separate notes are still course-owned requirements. Do not ignore a
        # conflicting PTE/TOEFL rule just because it is in the next paragraph.
        if re.search(r"\b(?:PTE|TOEFL|Pearson\s+(?:Test\s+of\s+English|Academic))\b",
                     content.get_text(" ", strip=True), re.I):
            return None
        for paragraph in content.find_all(["p", "li"]):
            quote = text(paragraph.get_text(" ", strip=True))
            if not re.match(r"If English is not your first language\b", quote, re.I):
                if re.search(r"\bIELTS\b|\bEnglish\b.{0,100}\b[4-9](?:\.[05])?\b", quote, re.I):
                    return None
                continue
            if (not re.search(r"\bor equivalent tests?\b", quote, re.I)
                    or len(re.findall(r"\bIELTS\b", quote, re.I)) != 1
                    or re.search(r"\b(?:PTE|Pearson|TOEFL|except|unless|however|instead|only)\b",
                                 quote, re.I)):
                return None
            values = _ielts(quote)
            if not values or any(values.get(field.removeprefix("ielts_")) is None for field in FIELDS):
                return None
            scores = {field: values[field.removeprefix("ielts_")] for field in FIELDS}
            numbers = {float(n) for n in re.findall(r"(?<![\d.])[4-9](?:\.[05])?(?![\d.])", quote)}
            if numbers != set(scores.values()):
                return None
            claims.append(scores)
    if not claims or any(claim != claims[0] for claim in claims):
        return None
    # Current research-template membership and all five explicit, matching
    # course scores establish applicability; an academic "equivalent" link
    # is neither required nor sufficient to establish an English rule.
    return claims[0]


async def recover(html, url, payload, evidence, fetch):
    """Change PTE/TOEFL only; never replace a research course's own IELTS rule."""
    from .aru_linked_english import POLICY_URL, _policy, alternative_values, policy_values

    course = course_requirements(html, url, str(payload.get("course_name") or ""))
    if not course:
        return False
    raw = await _policy(fetch)
    soup = BeautifulSoup(raw, "html.parser")
    for node in soup.select("nav, header, footer, aside, script, style"):
        node.decompose()
    policy = soup.get_text(" ", strip=True)
    matched = policy_values(policy, "postgraduate")
    if not matched or matched[0] != course:
        return False
    alternatives = alternative_values(policy, "postgraduate")
    if len(alternatives) != 12:
        return False
    methods = dict(payload.get("extraction_method") or {})
    for field, (value, quote) in alternatives.items():
        payload[field] = value
        evidence[:] = [item for item in evidence if item.get("field_key") != field]
        evidence.append({
            "field_key": field, "value": value, "confidence": .95,
            "method": "english.aru_linked_central:table",
            "source_url": POLICY_URL, "snippet": quote,
        })
        methods[field] = "english.aru_linked_central:table"
    payload["extraction_method"] = methods
    return True
