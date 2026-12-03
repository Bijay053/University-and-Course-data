"""Exact ARU alternative-test repair without unrelated course enrichment."""
import asyncio
from urllib.parse import urlsplit

import httpx

from . import aru_linked_english as aru

FIELDS = frozenset(test + "_" + skill for test in ("pte", "toefl")
                   for skill in ("overall", "listening", "reading", "writing", "speaking", "accepted"))


async def recover_course_alternatives_only(url, name, fields, *, fetch=None):
    requested = set(fields or ())
    if not requested or not requested <= FIELDS or not aru.is_course_url(url):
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
                        or parsed.path == "/api/coursewidget/multipleentryrequirements")):
            raise ValueError("Unrelated English source refused.")
        if source not in cache:
            cache[source] = await asyncio.wait_for(fetch(source), timeout=40)
        return cache[source]

    try:
        html = await checked_fetch(url)
        if not html:
            return None
        payload, evidence = {"course_name": name}, []
        if not await aru.recover(html, url, payload, evidence, checked_fetch):
            return None
        if not requested <= payload.keys():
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
