"""Exact ARU requested English-field repair without unrelated course enrichment."""
import asyncio
import html as html_lib
import json
import re
from urllib.parse import urlencode, urlsplit

import httpx
from bs4 import BeautifulSoup

from . import aru_linked_english as aru
from .aru_course_english import _GUID

FIELDS = frozenset(test + "_" + skill for test in ("pte", "toefl")
                   for skill in ("overall", "listening", "reading", "writing", "speaking", "accepted"))
ENGLISH_FIELDS = FIELDS | frozenset(aru.FIELDS)
OTHER_ENGLISH_TESTS = frozenset({"cambridge_accepted", "cambridge_overall",
                                 "duolingo_accepted", "duolingo_overall"})


async def recover_course_alternatives_only(url, name, fields, *, fetch=None):
    requested = set(fields or ())
    if requested & set(aru.FIELDS) and requested - ENGLISH_FIELDS <= OTHER_ENGLISH_TESTS:
        # "English requirements" also names tests ARU's reader cannot prove.
        # Recover IELTS/PTE/TOEFL here and leave the other tests unchanged.
        requested &= ENGLISH_FIELDS
    if not requested or not requested <= ENGLISH_FIELDS or not aru.is_course_url(url):
        return None
    if fetch is None:
        from app.services.scrape_assistant_tools import public_request

        async def fetch(source):
            return (await public_request(source, timeout_seconds=35)).decode("utf-8", errors="replace")

    cache = {}

    async def checked_fetch(source):
        parsed = urlsplit(source)
        if (parsed.scheme != "https" or parsed.hostname not in {"www.aru.ac.uk", "aru.ac.uk"}
                or parsed.username or parsed.password or parsed.port not in (None, 443)
                or not (source == url or source == aru.POLICY_URL
                        or parsed.path in {"/api/coursewidget/multipleentryrequirements",
                                           "/api/utopiancourse/entryrequirements"})):
            raise ValueError("Unrelated English source refused.")
        if source not in cache:
            cache[source] = await asyncio.wait_for(fetch(source), timeout=40)
        return cache[source]

    try:
        html = await checked_fetch(url)
        if not html or not html.strip() or _ERROR_PAGE.search(html):
            # An empty or university error page proves nothing; keep stored
            # values and record why English could not be verified.
            return _with_gap({"url": url, "payload": {}, "evidence": []},
                             english_gap("page_unavailable", url))
        result = await _recover_profile(html, url, name, set(requested), checked_fetch)
        if result is not None and result.get("error") and result.get(
                "reason_code") != "correction_requires_review":
            return _with_gap(result, _classify_gap(html, url, name, cache))
        diagnostic = result
        if (requested & _SCORE_ALTERNATIVES
                and not (requested & _SCORE_ALTERNATIVES
                         <= (result or {}).get("payload", {}).keys())
                and not (
                    diagnostic and set(aru.FIELDS) <= diagnostic.get("payload", {}).keys())):
            # Alternative-only requests still need an independently read
            # course profile before claiming an unsupported higher rule.
            from .aru_course_english import recover
            profile = await recover(html, url, name, checked_fetch, allow_partial=True)
            if profile and not profile.get("partial"):
                diagnostic = profile
        # Diagnose nonpublication independently of the requested write scope:
        # one-score repairs need exactly the same preservation as all-test ones.
        absent = await _unpublished_fields(
            html, url, name, requested | _SCORE_ALTERNATIVES, result, checked_fetch,
        )
        clear = absent & requested
        # A complete, course-specific higher IELTS profile does not imply an
        # equivalent PTE/TOEFL score. Retain historical alternatives for staff
        # review instead of silently deleting or converting them.
        if (diagnostic and not diagnostic.get("error") and not diagnostic.get("overall_only")
                and set(aru.FIELDS) <= diagnostic.get("payload", {}).keys()
                and (diagnostic["payload"].get("ielts_overall", 0) >= 7
                     or any(diagnostic["payload"].get(field, 0) > 5.5
                            for field in aru.FIELDS if field != "ielts_overall"))
                and requested & _SCORE_ALTERNATIVES
                and _SCORE_ALTERNATIVES <= absent):
            gap = english_gap("alternatives_not_published", url)
            if result is None or result.get("error"):
                return _with_gap({"url": url, "payload": {}, "evidence": []}, gap)
            return {**result, "english_gap": gap}
        if not clear:
            if result is not None and result.get("error"):
                return _with_gap(result, _classify_gap(html, url, name, cache))
            if result is None:
                gap = _classify_gap(html, url, name, cache)
                if gap["category"] in {"non_course_page", "page_unavailable"}:
                    # A hub or unreadable page is not this course's source; a
                    # general extraction of it must not stand in for one.
                    return _with_gap({"url": url, "payload": {}, "evidence": []}, gap)
            return _with_partial_gap(result, url)
        if result is None or result.get("error"):
            # Nothing else could be proven; only the proven-unpublished stale
            # values are cleared and every other value stays unchanged. The
            # course still has no verified English profile, so keep the reason.
            cleared = {"url": url, "payload": {"extraction_method": {}}, "evidence": [],
                       "clear": sorted(clear)}
            if result is not None or requested & set(aru.FIELDS):
                cleared["english_gap"] = _classify_gap(html, url, name, cache)
            return cleared
        return _with_partial_gap({**result, "clear": sorted(clear)}, url)
    except (ValueError, TimeoutError, httpx.HTTPError) as exc:
        from app.services.source_timeout import is_timeout_exception
        # A robots/access refusal must not fall through to a less restrictive
        # general scraper. Preserve the old values and expose the failed read.
        # A timeout leaves the source unchecked; it is not a failed repair.
        return {"url": url, "error": "official_english_source_unavailable",
                "payload": {}, "evidence": [],
                **({"reason_code": "source_timeout"} if is_timeout_exception(exc) else {}),
                "english_gap": english_gap("page_unavailable", url)}


# Why an ARU course still has no verified English profile after a repair.
# Reviewers must be able to tell a source that publishes nothing apart from a
# check that failed, and see exactly which official page was read.
ENGLISH_GAP_WARNING = "english_source_gap"
ENGLISH_GAP_MESSAGES = {
    "alternatives_not_published": (
        "PTE/TOEFL not published for this requirement. The checked course page "
        "and its admissions widgets give a higher course-specific IELTS "
        "requirement but no PTE/TOEFL scores. This does not verify any stored "
        "alternative scores; review or clear them without inferring equivalents from IELTS."),
    "no_published_profile": (
        "ARU's course page and admissions widgets publish no complete IELTS "
        "profile for this course."),
    "non_course_page": (
        "The saved ARU page is not an individual course page (for example a "
        "subject hub), so it cannot establish this course's English requirements."),
    "page_unavailable": (
        "ARU's official page could not be read; stored English values were left unchanged."),
    "statement_not_confirmed": (
        "ARU publishes an English statement for this course that could not be "
        "confirmed automatically; check it on the official page."),
}


def english_gap(category, checked_url):
    return {"category": category, "checked_url": checked_url,
            "message": ENGLISH_GAP_MESSAGES[category]}


def english_gap_warning(gap):
    """Stable scrape-warning code: ``english_source_gap:<category>|<url>``."""
    return f"{ENGLISH_GAP_WARNING}:{gap['category']}|{gap['checked_url']}"


def parse_english_gap_warning(warning):
    if not isinstance(warning, str) or not warning.startswith(ENGLISH_GAP_WARNING + ":"):
        return None
    category, _, checked_url = warning[len(ENGLISH_GAP_WARNING) + 1:].partition("|")
    if category not in ENGLISH_GAP_MESSAGES:
        return None
    return english_gap(category, checked_url)


def _with_gap(result, gap):
    return {**result, "error": gap["message"], "english_gap": gap}


def _with_partial_gap(result, url):
    # An official overall-only statement is verified, but the course still
    # publishes no complete IELTS profile; reviewers must see that reason.
    if result is not None and result.get("overall_only"):
        return {**result, "english_gap": english_gap("no_published_profile", url)}
    return result


def _classify_gap(html, url, name, cache):
    """Classify an unresolved profile from the bodies actually read."""
    from .aru_course_english import course_page, inline_standard_claims, same_course

    if not html or any(_ERROR_PAGE.search(body or "") for body in cache.values()):
        return english_gap("page_unavailable", url)
    page = course_page(html, url)
    if not page or not same_course(name, page):
        return english_gap("non_course_page", url)
    widgets = [body for source, body in cache.items()
               if urlsplit(source).path.startswith("/api/")]
    statements = [*inline_standard_claims(html, url), *(w or "" for w in widgets)]
    # The dedicated "English language requirements" accordion is read by the
    # course reader too; an ambiguous statement there is published evidence.
    section = page[0].select_one("#utopian-course-container-id #entry_requirements")
    for block in section.select(".utopian-accordion-section") if section is not None else ():
        label = block.select_one(".utopian-accordion--button-title")
        if label and aru.text(label.get_text()).casefold() == "english language requirements":
            statements.extend(aru.text(p.get_text(" ", strip=True)) for p in block.find_all(["p", "li"]))
    owned = " ".join(statements)
    if re.search(r"\bIELTS\b", html_lib.unescape(owned), re.I):
        return english_gap("statement_not_confirmed", url)
    return english_gap("no_published_profile", url)


async def _recover_profile(html, url, name, requested, checked_fetch):
    payload, evidence, overall_only = {"course_name": name}, [], False
    # Only IELTS-bearing requests need the five-score course profile.
    # Alternative-only repairs keep their established linked-policy route.
    modern = bool(requested & set(aru.FIELDS)) and "utopian-course-container-id" in html
    if modern:
        from .aru_course_english import recover
        recovered = await recover(html, url, name, checked_fetch, allow_partial=True)
        if recovered and recovered.get("partial"):
            if "ielts_overall" not in requested:
                recovered = None
            else:
                # Only the overall is published for this course; correct it.
                # Its unpublished components are cleared by the absence proof.
                requested = {"ielts_overall"}
                overall_only = True
        if not recovered:
            return {"url": url,
                    "error": "Official sources did not establish a complete course-specific English profile.",
                    "reason_code": "correction_requires_review", "payload": {}, "evidence": []}
        payload.update(recovered["payload"])
        evidence.extend(recovered["evidence"])
    else:
        await aru.recover(html, url, payload, evidence, checked_fetch)
    proven = {e.get("field_key") for e in evidence
              if e.get("field_key") in payload and e.get("value") == payload[e["field_key"]]}
    if not modern and requested & set(aru.FIELDS) and not requested <= proven:
        from .aru_course_english import recover
        recovered = await recover(html, url, name, checked_fetch, allow_partial=True)
        if recovered and recovered.get("partial"):
            # Legacy course widget publishes only an overall (for example
            # "at least IELTS 7.0 ... or equivalent"): correct that alone.
            if "ielts_overall" not in requested:
                recovered = None
            else:
                requested = {"ielts_overall"}
                overall_only = True
                payload = {"course_name": name}
                evidence[:] = []
        if recovered:
            methods = {**payload.get("extraction_method", {}),
                       **recovered["payload"].get("extraction_method", {})}
            payload.update(recovered["payload"])
            payload["extraction_method"] = methods
            evidence[:] = [e for e in evidence if e.get("field_key") not in aru.FIELDS]
            evidence.extend(recovered["evidence"])
    if (requested & set(aru.FIELDS) and requested & FIELDS
            and requested & set(aru.FIELDS) <= payload.keys()
            and not requested <= payload.keys()):
        # A verified course-specific IELTS profile must not be discarded
        # because its PTE/TOEFL equivalents are unpublished or exceptional;
        # those alternative values are left unchanged.
        requested = {f for f in requested if f in payload}
    if not requested <= payload.keys():
        if modern:
            return {"url": url, "error": "Some requested English scores have no verified official profile.",
                    "reason_code": "correction_requires_review", "payload": {}, "evidence": []}
        return None
    selected = [dict(e, decision_status="selected") for e in evidence
                if e.get("field_key") in requested
                and e.get("value") == payload[e["field_key"]]]
    if {e["field_key"] for e in selected} != requested:
        return None
    return {"url": url,
            "payload": {**{f: payload[f] for f in requested},
                        "extraction_method": {
                            f: payload["extraction_method"][f] for f in requested}},
            "evidence": selected, **({"overall_only": True} if overall_only else {})}


_SCORE_ALTERNATIVES = frozenset(test + "_" + skill for test in ("pte", "toefl")
                                for skill in ("overall", "listening", "reading", "writing", "speaking"))
_UTOPIAN = "https://www.aru.ac.uk/api/utopiancourse/entryrequirements?optionId="
_LEGACY = "https://www.aru.ac.uk/api/coursewidget/multipleentryrequirements?"
_ERROR_PAGE = re.compile(r"experiencing a problem bringing you that page", re.I)


def _widget_endpoints(html):
    """Every admissions widget on the page: all awards, campuses, modes and years."""
    soup = BeautifulSoup(html, "html.parser")
    endpoints = []
    for item in soup.select(".entry-requirements_astra-data > input"):
        value = item.get("value", "")
        if not _GUID.fullmatch(value):
            return None
        endpoints.append(_UTOPIAN + value)
    scripts = [m for m in re.finditer(r"\bvar\s+configOptions\s*=\s*", html)]
    if len(scripts) > 1:
        return None
    if scripts:
        try:
            data, _ = json.JSONDecoder().raw_decode(html[scripts[0].end():])
        except (ValueError, RecursionError):
            return None
        options = data.get("CourseOptions") if isinstance(data, dict) else None
        if not isinstance(options, list):
            return None
        for option in options:
            if not isinstance(option, dict):
                return None
            code = option.get("AstraCode")
            mode = (option.get("ModeOfStudy") or {}).get("ModeOfStudyCode")
            ucas = option.get("UcasCode") or ""
            years = option.get("EntryRequirementYears")
            if (not isinstance(code, str)
                    or not re.fullmatch(r"[A-Za-z0-9-]{1,30}(?:,[A-Za-z0-9-]{1,30}){0,5}", code)
                    or not isinstance(mode, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,10}", mode)
                    or not isinstance(ucas, str) or not re.fullmatch(r"[A-Za-z0-9-]{0,15}|N/A", ucas)
                    or not isinstance(years, list) or not years):
                return None
            for year in years:
                name = str((year or {}).get("Name", "")) if isinstance(year, dict) else ""
                if not re.fullmatch(r"20\d{2}", name):
                    return None
                endpoints.append(_LEGACY + urlencode({
                    "astraCode": code, "academicYears": name, "moaCode": mode, "ucasCode": ucas}))
    endpoints = list(dict.fromkeys(endpoints))
    return endpoints if len(endpoints) <= 16 else None


async def _unpublished_fields(html, url, name, requested, result, fetch):
    """Stale values the course's own page and every admissions widget prove unpublished.

    Only a complete read of the identity-matched course page and all of its
    widgets can prove absence; any refusal, error page or ambiguity proves
    nothing and returns no fields to clear.
    """
    from .aru_course_english import course_page, same_course

    page = course_page(html, url)
    if not page or not same_course(name, page):
        return set()
    proven = set(((result or {}).get("payload") or {}).keys())
    candidates = (requested & _SCORE_ALTERNATIVES) - proven
    ielts = (requested & set(aru.FIELDS)) - proven
    if not candidates and not ielts:
        return set()
    endpoints = _widget_endpoints(html)
    if endpoints is None:
        return set()
    bodies = [html]
    for endpoint in endpoints:
        body = await fetch(endpoint)
        if _ERROR_PAGE.search(body or ""):
            return set()
        bodies.append(body or "")
    text = html_lib.unescape(" ".join(bodies))
    clear = set()
    if (result or {}).get("overall_only"):
        # The course's own statement gives an overall alone (no band floor);
        # the stored component bands have no source for this course.
        clear |= ielts - {"ielts_overall"}
    # Staff biographies can name a "Pearson"; only the test names count.
    if not re.search(r"\b(?:PTE|TOEFL)\b|\bPearson\s+(?:Test|English|PTE|Versant)\b", text, re.I):
        clear |= candidates
    if not re.search(r"\bIELTS\b|English is not your first language|"
                     r"English language requirements|first language is not English",
                     text, re.I):
        # The course publishes no English requirement of its own and does not
        # refer to ARU's general policy: a stored IELTS profile has no source.
        clear |= ielts
    return clear
