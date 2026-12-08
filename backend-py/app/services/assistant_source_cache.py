"""Private conversation-scoped source reuse with generation-fenced writes."""
import asyncio
from copy import deepcopy
from time import time as wall_time
from sqlalchemy import select
from app.models.scrape_assistant import ScrapeAssistantThread

ACCESS_ISSUES = frozenset({"robots_unavailable", "robots_disallowed", "source_access_denied"})
FAILURE_REUSE_SECONDS = 120
IELTS_FACTS_VERSION = 3


async def refresh_ielts_facts(source, url):
    """Reparse retained verified text after parser changes, without another fetch.

    This refreshes derived facts, not the age or authority of the source.
    Historic messages and their evidence remain unchanged.
    """
    if (not source.get("verified") or source.get("sourceType") == "pdf"
            or source.get("_ieltsFactsVersion") == IELTS_FACTS_VERSION):
        return source
    from html import escape
    from app.services.scraper.extractors.english_test import extract
    blocks = [source.get("text") or ""]
    blocks.extend(item.get("text") or "" for item in source.get("excerpts", [])
                  if isinstance(item, dict))
    facts = []
    seen = set()
    for block in dict.fromkeys(blocks):
        if not block:
            continue
        results = await extract("<main>" + escape(block) + "</main>", url)
        for result in results:
            if result.field_key != "ielts_overall" or not result.snippet:
                continue
            key = (repr(sorted((result.normalized or {}).items())), result.snippet)
            if key not in seen:
                seen.add(key)
                facts.append({"field": result.field_key, "value": result.value,
                              "normalized": result.normalized, "quote": result.snippet,
                              "method": result.method})
    source["facts"] = [f for f in source.get("facts", [])
                       if not str(f.get("field", "")).startswith("ielts_")] + facts
    source["_ieltsFactsVersion"] = IELTS_FACTS_VERSION
    return source


async def cached_source(service, thread_id, turn_id, run_id, url, home, inspect, timeout, *,
                        fresh=False, html_table_schema=None, html_delivery_schema=None,
                        html_intake_schema=None, html_fee_links_schema=None,
                        online_exclusion_schema=None, html_english_scope_schema=None):
    from app.services.scrape_assistant_tools import official_url
    try:
        url = official_url(url, home)
    except ValueError:
        # Invalid/foreign URLs must still be rejected by the normal reader,
        # never satisfied from another provider's cached data.
        return await asyncio.wait_for(inspect(url, home), timeout=timeout)
    registry_enabled = getattr(service, "SOURCE_ACCESS_REGISTRY", False) is True
    if registry_enabled:
        from app.services.university_source_access import entry, refusal
        async with service.AsyncSessionLocal() as db:
            held = refusal(await entry(db, url, home))
        if held:
            # Apply policy before even private-session evidence reuse.
            return held
    if not fresh:
        async with service.AsyncSessionLocal() as db:
            thread = await db.get(ScrapeAssistantThread, thread_id)
            if thread:
                for message in reversed(thread.messages):
                    result = message.get("_sourceChecks", {}).get(url)
                    if not result or result.get("_sourceScopeVersion") != 2:
                        continue
                    from app.services.worcester_course_source import is_course, SCHEMA as worcester_schema
                    if (is_course(url) and result.get("verified")
                            and result.get("_worcesterEnglishSchema") != worcester_schema):
                        break
                    from app.services.assistant_html_excerpts import SCHEMA as excerpt_schema
                    if (result.get("verified") and result.get("sourceType") == "html"
                            and online_exclusion_schema is not None
                            and result.get("_onlineExclusionSchema") != online_exclusion_schema):
                        from app.services.assistant_online_exclusion import retention_only_proof
                        # Recheck every potential exclusion, not already-safe
                        # retention decisions, after the attendance-veto upgrade.
                        if not retention_only_proof(result, online_exclusion_schema):
                            break
                    if (result.get("verified") and result.get("sourceType") == "html"
                            and result.get("sourceOrigin") != "retained_scrape_page_text"
                            and html_fee_links_schema is not None
                            and result.get("_htmlFeeLinksSchema") != html_fee_links_schema):
                        # Plain cached text cannot recover discarded hrefs.
                        # Re-read once; the new reader extracts owned tuition
                        # HTML links, not just tuition PDFs.
                        break
                    if result.get("sourceOrigin") == "retained_scrape_page_text":
                        from app.services.assistant_retained_source import recent_capture
                        if not recent_capture(result.get("sourceCapturedAt")):
                            break
                    if (result.get("verified") and result.get("sourceType") != "pdf"
                            and html_intake_schema is not None
                            and result.get("_intakeFactsVersion") != html_intake_schema):
                        # A first-option-only cached extraction cannot establish
                        # the selected start. Refresh the permitted source once.
                        break
                    if (result.get("verified") and result.get("sourceType") != "pdf"
                            and result.get("sourceOrigin") != "retained_scrape_page_text"
                            and html_delivery_schema is not None
                            and result.get("_deliveryFactsVersion") != html_delivery_schema):
                        # Old flattened text cannot prove ownership of a
                        # Location label. Read the permitted raw body once.
                        break
                    if (html_english_scope_schema is not None and result.get("verified")
                            and result.get("sourceType") == "html"):
                        from app.services.scraper.extractors.aru_linked_english import is_course_url
                        if (is_course_url(url)
                                and result.get("_aruEnglishScopeVersion") != html_english_scope_schema):
                            # Flattened text cannot establish ownership of an
                            # English referral or distinguish foundation entry.
                            break
                    checked_at = result.get("_sourceCheckedAt")
                    age = wall_time() - checked_at if isinstance(checked_at, (int, float)) else None
                    reusable_failure = (
                        not result.get("verified")
                        and age is not None and 0 <= age < FAILURE_REUSE_SECONDS
                    )
                    if result.get("verified") or reusable_failure:
                        if (result.get("verified") and result.get("sourceType") != "pdf"
                                and html_table_schema is not None
                                and result.get("_englishTablesSchema") != html_table_schema):
                            # Old text-only evidence cannot recover discarded
                            # table columns. Refresh once, never a cached refusal.
                            break
                        cached = deepcopy(result)
                        if (cached.get("verified") and cached.get("sourceType") == "html"
                                and cached.get("_htmlExcerptsSchema") != excerpt_schema):
                            # A short retained `text` is contiguous; use it,
                            # never the cache's prefix-plus-quotations _fullText.
                            from app.services.assistant_html_excerpts import html_windows
                            cached["excerpts"] = html_windows(
                                cached.get("text") or "", cached.get("excerpts") or [])
                            cached["_htmlExcerptsSchema"] = excerpt_schema
                        cached.setdefault("requestedUrl", url)
                        cached.setdefault("urlHandling", "preserved")
                        if cached.get("accessIssue") in {"robots_unavailable", "robots_disallowed"}:
                            cached.setdefault("failureStage", "robots")
                            cached.setdefault("sourceRequestAttempted", False)
                        cached["_sourceCacheHit"] = True
                        if reusable_failure:
                            from app.services.assistant_retained_source import retained_course_source
                            retained = await retained_course_source(
                                service, thread_id, turn_id, run_id, url, cached)
                            if retained:
                                retained["_sourceCacheHit"] = True
                                return retained
                        return await refresh_ielts_facts(cached, url)
                    # An expired latest failure cannot revive an older success.
                    break
    if registry_enabled:
        from app.services.university_source_access import guarded_read
        result = await guarded_read(service.AsyncSessionLocal, url, home, inspect, timeout)
    else:
        result = await asyncio.wait_for(inspect(url, home), timeout=timeout)
    if not fresh:
        from app.services.assistant_retained_source import retained_course_source
        retained = await retained_course_source(service, thread_id, turn_id, run_id, url, result)
        if retained:
            result = retained
    if result.get("verified") and result.get("sourceType") == "html":
        from app.services.worcester_course_source import is_course, SCHEMA as worcester_schema
        if is_course(url):
            result["_worcesterEnglishSchema"] = worcester_schema
        from app.services.assistant_html_excerpts import SCHEMA as excerpt_schema
        result["_htmlExcerptsSchema"] = excerpt_schema
    # A time-budget stop is not a failed read; never reuse it as one.
    if (isinstance(result.get("verified"), bool) and result.get("failureStage") != "access_in_progress"
            and not result.get("timedOut")):
        async with service.AsyncSessionLocal() as db:
            thread = (await db.execute(select(ScrapeAssistantThread).where(
                ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
                ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
            ).with_for_update())).scalar_one_or_none()
            if thread:
                messages = deepcopy(thread.messages)
                request = next(m for m in reversed(messages) if m["role"] == "user")
                # Keep cited text, not a second unbounded copy of the whole page.
                saved = {k: v for k, v in result.items() if k != "_fullText"}
                saved["_sourceScopeVersion"] = 2
                saved["_ieltsFactsVersion"] = IELTS_FACTS_VERSION
                saved["_sourceCheckedAt"] = wall_time()
                saved["_fullText"] = result.get("text", "") + "\n" + "\n".join(
                    item.get("text", "") for item in result.get("excerpts", [])
                )
                request.setdefault("_sourceChecks", {})[url] = saved
                thread.messages = messages
                await db.commit()
    return result
