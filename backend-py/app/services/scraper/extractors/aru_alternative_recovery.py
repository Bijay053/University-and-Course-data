"""Exact ARU requested English-field repair without unrelated course enrichment."""
import asyncio
from urllib.parse import urlsplit

import httpx

from . import aru_linked_english as aru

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
        if not html:
            return None
        payload, evidence = {"course_name": name}, []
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
                    # Only the overall is published for this course; correct it
                    # and leave the unpublished components and equivalents alone.
                    requested = {"ielts_overall"}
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
            recovered = await recover(html, url, name, checked_fetch)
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
                "evidence": selected}
    except (ValueError, TimeoutError, httpx.HTTPError):
        # A robots/access refusal must not fall through to a less restrictive
        # general scraper. Preserve the old values and expose the failed read.
        return {"url": url, "error": "official_english_source_unavailable",
                "payload": {}, "evidence": []}
