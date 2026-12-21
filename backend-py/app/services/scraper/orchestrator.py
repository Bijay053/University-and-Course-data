"""Top-level scraping orchestrator.

For a runtime job: discover course URLs from the university's scrape_url,
run the per-course extractor pipeline IN PARALLEL, then stage results
SERIALLY against a single AsyncSession (SQLAlchemy AsyncSession is not
safe for concurrent task use). Failures in one course never abort the
whole run; exceptions from gather() are surfaced into the summary so
the job is never silently marked complete with hidden failures.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, text as _sql_text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.worker_fencing import OwnershipLost as WorkerOwnershipLost
from app.database import AsyncSessionLocal
from app.models import ScrapeRuntimeJob, University
from app.services.scraper.discovery import discover_course_links, _unwrap_funnelback_redirect
from app.services.scraper.per_course_vision import (
    VisionImageCache,
    new_vision_image_cache,
)
from app.services.scraper.http_fetcher import ScrapedoAccountError
from app.services.scraper.guards import filter_non_degree_candidates
from app.services.scraper.warning_rules import normalize_skip_reason_key
from app.services.scraper.pipelines.single_course import extract_course
from app.services.scraper.pipelines.university_pdfs import load_university_pdf_data
from app.services.scraper.stage_course import stage_course
from app.services.scraper.review_policy import prepare_full_catalogue_review, persist_review_policy, run_full_catalogue_review
from app.services.scraper.autonomous_verification import (
    VerificationBudgetExceeded,
    cap_verification_links,
    checkpoint_report_urls,
    checkpoint_report_exclusions,
    persist_verification_metadata,
    run_bounded_verification,
    schedule_snapshot,
    validate_verification,
)
from app.services.scraper.url_identity import (
    canonical_course_url_key,
    canonicalize_uwa_sitecore_course_urls,
    deduplicate_sit_course_urls,
    deduplicate_latest_course_year_queries,
    strip_and_deduplicate_course_query_parameters,
)
from app.services.scraper.course_deadline import (
    reset_course_deadline,
    set_course_deadline,
)


class BrowserDiscoveryDeadlineExceeded(RuntimeError):
    """Terminal live-discovery phase timeout."""


class CataloguePagesUnavailable(RuntimeError):
    """Catalogue transport failed; do not stage a partial BFS discovery."""


async def _iter_surrey_extraction_batches(
    links, max_courses, *, parallel, batch_size, on_progress, stop_flag,
    on_prepared, fetch=None, fetch_gate=None,
):
    """Hand ready sources to the serial resume/staging owner, not to DB tasks."""
    from contextlib import aclosing
    from app.services.scraper.extractors.uk_course_facts import iter_expanded_links

    # Dedup exact source identities before the provider cap, then exact option
    # identities before staging. Parent URLs must never stand in for siblings.
    by_source = {}
    for link in links:
        by_source.setdefault(_normalize_course_url(link["url"]), link)
    sources = list(by_source.values())
    seen = set()
    async with aclosing(iter_expanded_links(
        sources, max_courses, fetch, parallel=parallel,
        on_progress=on_progress, stop_flag=stop_flag, fetch_gate=fetch_gate,
    )) as stream:
        async for group in stream:
            unique = []
            for link in group:
                key = _normalize_course_url(link.get("url"))
                if key not in seen:
                    seen.add(key)
                    unique.append(link)
            if not unique:
                continue
            remaining = await on_prepared(unique)
            for index in range(0, len(remaining), batch_size):
                if stop_flag[0]:
                    raise asyncio.CancelledError()
                yield remaining[index:index + batch_size]


def _surrey_preparation_failure(link):
    """Keep unavailable sources out of extraction, staging and recovery fetches."""
    reason = link.get("_surrey_prepare_error")
    if not reason:
        return None
    return {
        "url": link.get("url"), "name": link.get("name") or "?",
        "error": f"prepare: {reason}",
        "_surrey_prepare_error": reason,
    }


def _preparation_failure_guard(summary):
    count = summary.get("preparation_failed", 0)
    if not count:
        return None
    return {
        "status": "completed_with_warnings" if summary.get("staged", 0) else "failed_degraded",
        "message": (
            f"{count} source page(s) could not be prepared; other sources were processed. "
            "Saved pending rows are preserved. See source-preparation errors for URLs and reasons."
        ),
    }


def _record_surrey_prepared_group(
    job, group, *, links, checkpoints, pending_rows, source_count,
):
    """Update preparation/resume metadata without settling new extraction work.

    Called only by the serial staging owner. Return exact pending replacements
    and the number of previously settled options separately from new work.
    """
    links.extend({k: v for k, v in link.items() if k != "_surrey_html"}
                 for link in group)
    job.total_found = max(source_count, len(links))
    keys, ids, source_jobs = _matched_resume_provenance(group, checkpoints)
    remaining = [link for link in group
                 if _normalize_course_url(link.get("url")) not in keys]
    if ids:
        payload = dict(job.request_payload or {})
        payload["resumeCourseIds"] = sorted(set(payload.get("resumeCourseIds", [])) | set(ids))
        payload["resumeSourceJobIds"] = sorted(set(payload.get("resumeSourceJobIds", [])) | set(source_jobs))
        job.request_payload = payload
    bypassed_ids = {
        course_id for link in group
        for course_id in pending_rows.get(_normalize_course_url(link.get("url")), [])
    }
    dc = dict(job.discovered_config or {})
    stats = dict(dc.get("pipeline_stats") or {})
    stats["expanded_course_options"] = len(links)
    dc["pipeline_stats"] = stats
    job.discovered_config = dc
    return remaining, len(group) - len(remaining), bypassed_ids


async def _run_browser_discovery_with_deadline(
    browser_discover,
    *,
    scrape_url: str,
    max_courses: int,
    emit,
    deadline: float,
    timeout_s: int,
) -> list[dict]:
    """Run browser discovery inside the shared live-discovery deadline.

    A timeout is terminal, matching the BFS timeout contract: raising prevents
    sitemap, Wayback, and every later live fallback from starting after the
    phase budget has already expired.
    """
    remaining = deadline - time.monotonic()
    try:
        return await asyncio.wait_for(
            browser_discover(scrape_url, max_courses=max_courses, emit=emit),
            timeout=max(remaining, 0.001),
        )
    except asyncio.TimeoutError as exc:
        timeout_msg = (
            f"Discovery phase exceeded {timeout_s}s deadline during browser "
            "discovery. Job marked failed so the worker slot is freed; no later "
            "discovery fallback will run after the deadline."
        )
        log.error("%s", timeout_msg)
        if emit:
            await emit(
                "error",
                f"[DISCOVER] {timeout_msg}",
                phase="discover",
                kind="discovery_timeout",
            )
        raise BrowserDiscoveryDeadlineExceeded(timeout_msg) from exc


def _link_has_authoritative_course_provenance(link: dict) -> bool:
    """Return whether this exact link was emitted by a course-record provider."""
    payload = link.get("payload")
    return isinstance(payload, dict) and payload.get("_provider") == "algolia"


def _link_matches_post_discovery_block(
    link: dict,
    patterns: list[re.Pattern[str]],
) -> bool:
    """Provider-owned course records bypass BFS-oriented URL deny rules."""
    if _link_has_authoritative_course_provenance(link):
        return False
    url = link.get("url") or ""
    return any(pattern.search(url) for pattern in patterns)


def _link_matches_post_discovery_allow(
    link: dict,
    patterns: list[re.Pattern[str]],
) -> bool:
    """Provider-owned course records bypass BFS-oriented URL allow rules."""
    if _link_has_authoritative_course_provenance(link):
        return True
    url = link.get("url") or ""
    return any(pattern.search(url) for pattern in patterns)


def _restore_submitted_report_links(
    links: list[dict],
    submitted_links: dict[str, dict],
) -> list[dict]:
    """Restore exact validated report targets removed by discovery recipes."""
    existing = {
        canonical_course_url_key(link.get("url"))
        for link in links
        if isinstance(link, dict)
    }
    return [
        *links,
        *(
            link for key, link in submitted_links.items()
            if key and key not in existing
        ),
    ]


def _report_checkpoint_retained_links(
    retained: list[dict],
    submitted_links: dict[str, dict],
    *,
    catalogue_filters_pending: bool,
) -> list[dict]:
    """Do not settle a report target that a later step will restore.

    Catalogue discovery filters are allowed to remove an exact submitted URL
    from the working list temporarily.  Until their restoration boundary, the
    durable exclusion checkpoint must view those URLs as retained; otherwise
    the resume gate sees ``completed_urls`` and skips them after restoration.
    Global pre-extraction and non-degree/eligibility guards remain outside this
    exception.
    """
    if not catalogue_filters_pending:
        return list(retained)
    return _restore_submitted_report_links(retained, submitted_links)


log = logging.getLogger(__name__)


def merge_recipe_evidence(payload: dict, extraction_evidence: list[dict] | None) -> list[dict]:
    """Move transient recipe provenance into the stage evidence stream."""
    merged = list(extraction_evidence or [])
    for item in payload.pop("evidence", []) or []:
        if not any(
            item == existing
            or (
                item.get("field_key") == existing.get("field_key")
                and item.get("source_url") == existing.get("source_url")
                and item.get("method") == existing.get("method")
            )
            for existing in merged
        ):
            merged.append(item)
    return merged


def apply_runtime_recipe(payload: dict, recipe: dict, extraction_evidence: list[dict] | None) -> list[dict]:
    """Production recipe boundary used immediately before stage_course."""
    from app.services.scraper.recipe_rules import apply_recipe_rules
    apply_recipe_rules(payload, recipe)
    return merge_recipe_evidence(payload, extraction_evidence)


def recipe_central_prefetch_config(effective_config: dict, scrape_config: dict | None, scrape_url: str, allowed_hosts=()) -> dict:
    """Add a validated recipe English source to central-page config."""
    config = dict(effective_config or {})
    pages = dict(config.get("uniPages") or {})
    recipe = (scrape_config or {}).get("recipe") or {}
    url = ((recipe.get("audience_recipe") or {}).get("english") or {}).get("central_page")
    if url:
        from app.services.scraper.ai_repair_live import official_url
        if official_url(url, scrape_url, allowed_hosts):
            pages.setdefault("requirementsPage", url)
    if pages:
        config["uniPages"] = pages
    return config


async def _stage_claimed_result(db, *, job, **kwargs):
    """Fence the real staging transaction, including stage_course's commit."""
    if (job.request_payload or {}).get("selectiveRetry"):
        from app.services.selective_retry import guard_source
        await guard_source(db, job)
    return await stage_course(db, **kwargs)


async def stage_runtime_extraction(db, *, scrape_job_id: str, university_id: int,
                                   course_name: str, source_url: str,
                                   extracted: dict, recipe: dict,
                                   targeted_retry: bool = False,
                                   preserve_existing: bool = False,
                                   central_sources: list[dict] | None = None):
    """Single production boundary for normal and recovery staging."""
    payload = dict(extracted.get("payload") or {})
    evidence = apply_runtime_recipe(payload, recipe, extracted.get("evidence"))
    from app.services.scraper.stage_course import stage_course
    job = await db.get(ScrapeRuntimeJob, scrape_job_id)
    if job and (job.request_payload or {}).get("selectiveRetry"):
        from app.services.selective_retry import guard_source
        await guard_source(db, job)
    request = (job.request_payload or {}) if job else {}
    reuse_pending = "autonomousVerification" not in request and bool(
        targeted_retry or request.get("fullCatalogueReviewOnly")
    )
    effective_url = (extracted.get("url") or source_url or "").strip() or source_url
    return await stage_course(
        db, scrape_job_id=scrape_job_id, university_id=university_id,
        course_name=course_name, source_url=effective_url, payload=payload,
        evidence=evidence, targeted_retry=targeted_retry,
        preserve_existing=preserve_existing,
        reuse_pending=reuse_pending,
        fetched_html=extracted.get("_fetched_html"),
        central_sources=central_sources,
    )

_PER_COURSE_EXTRACTION_TIMEOUT_SECONDS = float(
    getattr(settings, "per_course_extraction_timeout_s", 135.0)
)


async def _persist_and_deliver_discovery_failure_alert(
    db: AsyncSession,
    *,
    job: ScrapeRuntimeJob,
    uni_id: int,
    uni_name: str,
    scrape_url: str,
    candidates_found: int,
    diagnostic: dict[str, Any],
) -> None:
    """Persist a discovery failure and dispatch its operator notification."""
    from app.models.discovery_failure_alert import DiscoveryFailureAlert
    from app.services.scraper.alert_delivery import deliver_discovery_failure_alert

    diagnostic["job_id"] = str(job.runtime_job_id)
    alert = DiscoveryFailureAlert(
        university_id=uni_id,
        candidates_found=candidates_found,
        diagnostic=diagnostic,
        delivery_attempts=1,
        delivery_attempted_at=datetime.now(timezone.utc),
    )
    db.add(alert)
    await db.commit()

    async def _deliver_and_record() -> None:
        from app.database import AsyncSessionLocal

        try:
            result = await asyncio.to_thread(
                deliver_discovery_failure_alert,
                uni_name=uni_name,
                uni_id=uni_id,
                scrape_url=scrape_url,
                candidates_found=candidates_found,
                diagnostic=diagnostic,
            )
            if not isinstance(result, dict) or "status" not in result:
                result = {
                    "status": "failed",
                    "transports": {},
                    "error": "delivery helper returned no outcome",
                }
        except Exception as exc:  # delivery state must survive unexpected helpers
            log.exception("Discovery failure alert delivery crashed")
            result = {
                "status": "failed",
                "transports": {},
                "error": str(exc)[:500],
            }
        async with AsyncSessionLocal() as delivery_db:
            await delivery_db.execute(
                update(DiscoveryFailureAlert)
                .where(
                    DiscoveryFailureAlert.id == alert.id,
                    DiscoveryFailureAlert.delivery_attempts == 1,
                )
                .values(
                    delivery_status=str(result["status"]),
                    delivery_detail=result,
                )
            )
            await delivery_db.commit()

    asyncio.create_task(_deliver_and_record())


def _extraction_failure_details(
    error: object,
    *,
    result: dict | None = None,
) -> dict[str, object]:
    """Classify a failed extraction for recovery and operator diagnostics.

    The per-course pipeline intentionally returns error sentinels rather than
    letting one bad page abort the scrape.  Keep the original sentinel for
    backwards-compatible counters, but attach a stable reason/action so the
    runtime log is useful without reading worker stdout.
    """
    raw = str(error or "unknown_extraction_error").strip()
    normalized = raw.lower()
    result = result or {}

    if result.get("_surrey_prepare_error"):
        return {
            "reason": "source_preparation_failed",
            "detail": str(result["_surrey_prepare_error"]),
            "retryable": False,
        }
    error_type = str(result.get("error_type") or "").lower()
    if result.get("_scrape_do_auth_error") or "scrapedoaccount" in error_type:
        return {
            "reason": "provider_account_failure",
            "detail": str(
                result.get("error_reason")
                or "The configured provider account is unavailable or unauthorized."
            ),
            "retryable": False,
        }
    if "challenge" in normalized or "challenge" in error_type:
        return {
            "reason": "challenge_page",
            "detail": str(
                result.get("error_reason")
                or "The configured transport returned a bot-protection challenge."
            ),
            "retryable": bool(result.get("retryable", False)),
        }
    explicit_kind = str(result.get("fetch_failure_kind") or "").strip()
    if explicit_kind:
        return {
            "reason": explicit_kind,
            "detail": str(
                result.get("error_reason")
                or "The configured fetch transport returned no usable content."
            ),
            "retryable": bool(result.get("retryable", False)),
        }

    if normalized == "per_course_timeout":
        return {
            "reason": "per_course_timeout",
            "detail": str(
                result.get("error_reason")
                or (
                    f"Extraction exceeded the "
                    f"{_PER_COURSE_EXTRACTION_TIMEOUT_SECONDS:.0f}-second "
                    "per-course safety cap; "
                    "the provider/browser fallback chain did not settle in time."
                )
            ),
            "retryable": True,
        }
    if normalized == "central_fee_schedule_unavailable":
        return {
            "reason": "central_fee_schedule_unavailable",
            "detail": (
                "The authoritative international programme fee schedule was "
                "unavailable; retry when the central source can be fetched."
            ),
            "retryable": True,
        }
    if normalized.startswith("fetch") or "fetch_failed" in normalized:
        return {
            "reason": "fetch_failed",
            "detail": (
                "No usable course content was returned after the configured "
                "transport fallback chain."
            ),
            "retryable": True,
        }
    if normalized.startswith("extract:"):
        return {
            "reason": "extract_exception",
            "detail": raw.removeprefix("extract:").strip() or raw,
            # Extractor exceptions include deterministic parser errors, shared
            # PDF dedup sentinels, and the Scrape.do account circuit-breaker.
            # Unlike explicit transient fetch/timeout sentinels, retrying
            # them can repeat a known-dead provider request or duplicate work.
            "retryable": False,
        }
    return {
        "reason": "non_retryable_extraction_error",
        "detail": raw,
        "retryable": False,
    }


def _retry_failure_details(result):
    if isinstance(result, Exception):
        return _extraction_failure_details(str(result))
    if isinstance(result, dict) and (result.get("error") or result.get("_retry_after")):
        if result.get("_retry_after"):
            return {"reason": "rate_limited", "retryable": True}
        return _extraction_failure_details(result["error"], result=result)
    return None


def _inject_yaml_fee_page(effective_config: dict, yaml_fees: object) -> bool:
    """Bridge the typed YAML fee source into the legacy central-page config.

    Required schedule policies are authoritative and must replace stale
    operator/auto-discovered fee pages. Optional central pages retain the
    historical fill-only behavior.
    """
    central_page = str(getattr(yaml_fees, "central_page", "") or "").strip()
    if not central_page:
        return False
    pages = effective_config.setdefault("uniPages", {})
    if not (
        bool(getattr(yaml_fees, "require_central_fee_match", False))
        or not pages.get("feePage")
    ):
        return False
    pages["feePage"] = central_page
    return True


def _select_yaml_config(context_config: object, loaded_config: object) -> object:
    """Use the loaded config when the task-local context is no longer set."""
    return context_config or loaded_config


def _apply_central_page_overrides(
    effective_config: dict,
    overrides: dict[str, str | None],
    yaml_fees: object | None,
) -> list[str]:
    """Apply request overrides without replacing a required YAML fee source."""
    required_fee_source = bool(
        yaml_fees
        and getattr(yaml_fees, "require_central_fee_match", False)
        and getattr(yaml_fees, "central_page", None)
    )
    applied: list[str] = []
    for key, value in overrides.items():
        if not value or (key == "feePage" and required_fee_source):
            continue
        effective_config.setdefault("uniPages", {})[key] = value
        applied.append(f"{key}={value}")
    return applied


def _select_recovery_work(
    links: list[dict],
    max_items: int,
) -> tuple[list[dict], list[dict]]:
    """Split transient failures into attempted work and item-budget overflow."""
    limit = max(0, int(max_items))
    return links[:limit], links[limit:]


def _queue_recovery_sweep_candidate(
    result: dict,
    *,
    counter: str,
    links: list[dict],
    url_keys: set[str],
    details: dict[str, object] | None = None,
) -> bool:
    """Queue one retryable extraction failure, deduplicated by normalized URL."""
    failure_details = details or _extraction_failure_details(
        result.get("error"),
        result=result,
    )
    if not failure_details["retryable"]:
        return False
    sweep_url = (result.get("url") or "").strip()
    if not sweep_url:
        return False
    key = _normalize_course_url(sweep_url)
    if key in url_keys:
        return False
    url_keys.add(key)
    candidate = {
        "url": sweep_url,
        "name": result.get("name", "?"),
        "counter": counter,
        "source_error": result.get("error"),
        "reason": failure_details["reason"],
    }
    discovery_payload = result.get("_discovery_payload")
    if isinstance(discovery_payload, dict):
        candidate["payload"] = dict(discovery_payload)
    links.append(candidate)
    return True


def _recovery_time_remaining(
    started_at: float,
    budget_seconds: float,
    *,
    now: float | None = None,
) -> float:
    """Return the non-negative wall-clock budget left for recovery."""
    current = time.monotonic() if now is None else now
    return max(0.0, float(budget_seconds) - (current - started_at))


def _recovery_accounting(
    *,
    total: int,
    attempted: int,
    recovered: int,
) -> dict[str, int]:
    """Build counter-conserving recovery summary values."""
    safe_total = max(0, int(total))
    safe_attempted = min(safe_total, max(0, int(attempted)))
    safe_recovered = min(safe_attempted, max(0, int(recovered)))
    return {
        "recovery_queued": safe_total,
        "recovery_attempted": safe_attempted,
        "recovery_recovered": safe_recovered,
        "recovery_unresolved": safe_total - safe_recovered,
    }

def format_fast_mode_cap_message(
    selected_count: int,
    total_available: int,
    *,
    fast_mode: bool,
) -> str:
    """Format a clear discovery status line that surfaces Fast mode capping."""
    if fast_mode:
        if total_available > selected_count:
            return (
                f"Fast mode: first {selected_count} of {total_available} "
                f"candidate links (capped; run a full scrape for the entire catalogue)."
            )
        return (
            f"Fast mode: capped at {selected_count} candidate links "
            f"(run a full scrape for the entire catalogue)."
        )
    return f"Read {selected_count} candidate links from the official source."


def _record_skip(
    summary: dict[str, Any],
    skip_reasons: dict[str, int],
    reason: str | None,
) -> str:
    """Increment the completed skip total and exactly one stable reason bucket."""
    key = normalize_skip_reason_key(reason)
    summary["skipped"] = summary.get("skipped", 0) + 1
    skip_reasons[key] = skip_reasons.get(key, 0) + 1
    return key


def _record_staged_quality_payload(
    staged_payloads: list[dict[str, Any]],
    payload: dict[str, Any],
    stage_result: Any,
    *,
    source_url: str | None,
) -> bool:
    """Retain a payload for QA only when staging actually saved its row."""
    if not getattr(stage_result, "saved", False):
        return False
    if (getattr(stage_result, "extra", None) or {}).get("reused_pending"):
        return False
    staged_payloads.append(
        {
            "payload": dict(payload),
            "url": source_url or payload.get("course_website") or "",
            "scraped_course_id": getattr(stage_result, "scraped_course_id", None),
        }
    )
    return True


def _per_course_timeout_result(
    link: dict,
    timeout_seconds: float = _PER_COURSE_EXTRACTION_TIMEOUT_SECONDS,
) -> dict:
    """Return the stable sentinel used when an extraction exceeds its cap."""
    result = {
        "name": (link.get("name") or "").strip() or "?",
        "url": link.get("url"),
        "error": "per_course_timeout",
        "error_type": "TimeoutError",
        "error_reason": (
            f"Extraction exceeded the {float(timeout_seconds):.0f}-second "
            "per-course safety cap"
        ),
        "retryable": True,
        "fetch_failed": True,
        "_timed_out": True,
    }
    if isinstance(link.get("payload"), dict):
        result["_discovery_payload"] = dict(link["payload"])
    return result


async def _extract_with_hard_timeout(
    link: dict,
    country: str | None,
    uni_pdf_data: dict | None = None,
    emit=None,
    vision_image_cache: VisionImageCache | None = None,
    central_data: dict | None = None,
    extraction_rules: dict | None = None,
    seen_pdf_urls: set[str] | None = None,
    *,
    timeout_seconds: float = _PER_COURSE_EXTRACTION_TIMEOUT_SECONDS,
) -> dict:
    """Run one extraction with the cap used by both normal and recovery passes."""
    deadline_token = set_course_deadline(timeout_seconds)
    timed_out = False
    try:
        return await asyncio.wait_for(
            _extract_only(
                link,
                country,
                uni_pdf_data,
                emit=emit,
                vision_image_cache=vision_image_cache,
                central_data=central_data,
                extraction_rules=extraction_rules,
                seen_pdf_urls=seen_pdf_urls,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        reset_course_deadline(deadline_token)

    if timed_out and emit:
        await emit(
            "status",
            f"[COURSE TIMEOUT] {link.get('url') or '?'} exceeded the shared "
            f"{float(timeout_seconds):.0f}s extraction deadline",
            phase="extract",
            kind="per_course_timeout",
            url=link.get("url"),
            timeout_seconds=float(timeout_seconds),
            level="warn",
        )
    return _per_course_timeout_result(link, timeout_seconds)


async def _extract_for_recovery_sweep(
    link: dict,
    country: str | None,
    *,
    scrape_do_dead_flag: list[bool],
    uni_pdf_data: dict | None = None,
    emit=None,
    vision_image_cache: VisionImageCache | None = None,
    central_data: dict | None = None,
    extraction_rules: dict | None = None,
    seen_pdf_urls: set[str] | None = None,
    timeout_seconds: float = max(_PER_COURSE_EXTRACTION_TIMEOUT_SECONDS, 150.0),
) -> dict | None:
    """Run one replay only while the shared provider circuit remains healthy."""
    if scrape_do_dead_flag[0]:
        return None
    try:
        return await _extract_with_hard_timeout(
            link,
            country,
            uni_pdf_data,
            emit=emit,
            vision_image_cache=vision_image_cache,
            central_data=central_data,
            extraction_rules=extraction_rules,
            seen_pdf_urls=seen_pdf_urls,
            timeout_seconds=timeout_seconds,
        )
    except ScrapedoAccountError as exc:
        # A bad token or exhausted account discovered during the sweep is just
        # as terminal as one discovered during the primary pass.  Open the
        # shared circuit so every remaining queued URL short-circuits.
        scrape_do_dead_flag[0] = True
        return {
            "name": (link.get("name") or "").strip() or "?",
            "url": link.get("url"),
            "error": f"extract: {exc}",
            "error_type": type(exc).__name__,
            "error_reason": str(exc) or type(exc).__name__,
            "_scrape_do_auth_error": True,
        }


def _strip_provider_name_from_title(
    course_name: str,
    uni_name: str,
    scrape_url: str = "",
    aliases: tuple[str, ...] = (),
) -> str:
    """Remove university-name suffixes from a course title.

    Delegates to :func:`course_name_cleaner.clean_course_name_with_config`
    which is the single authoritative implementation supporting all separator
    patterns (``|``, ``-``, ``–``, ``—``, ``at``, ``@``, ``:``) and
    YAML-configured aliases (e.g. "UEL" for University of East London).

    Example: "Bachelor of Business - Aibi" → "Bachelor of Business"
             "Msc Artificial Intelligence | University of East London"
             → "Msc Artificial Intelligence"
             "BSc Psychology | UEL" → "BSc Psychology"
             "BA Architecture at University of East London"
             → "BA Architecture"
    """
    if not course_name:
        return course_name

    from app.services.scraper.course_name_cleaner import clean_course_name_with_config

    cleaned, suffix = clean_course_name_with_config(
        course_name,
        university_name=uni_name,
        scrape_url=scrape_url,
        aliases=aliases,
    )
    if suffix:
        log.info(
            "[COURSE NAME] stripped provider suffix %r from %r → %r",
            suffix.strip(),
            course_name,
            cleaned,
        )
    return cleaned


def _resolve_stage_course_name(result: dict, payload: dict) -> str:
    """Use the final extracted name instead of a stale discovery/SEO title."""
    return (
        (payload.get("course_name") or "").strip()
        or (result.get("name") or "").strip()
    )


def _catalogue_floor_guard(
    *,
    raw_discovered: int,
    extractable: int,
    staged: int,
    expected_min_courses: int | None,
    targeted_retry: bool = False,
) -> dict[str, Any] | None:
    """Classify an empty or below-floor full scrape before finalizing status."""
    expected = int(expected_min_courses or 0)
    if targeted_retry:
        return None

    # A run which discovered URLs but extracted/staged none is never an
    # ordinary success, even when the university has not configured an
    # expected_min_courses floor.  Previously the expected-floor early return
    # let a 100% post-discovery filter drop finish as ``completed``.  Keep the
    # configured-floor behaviour for a genuine zero-discovery run; the caller's
    # earlier discovery guard handles the no-floor zero-discovery case.
    collapsed = extractable == 0 or staged == 0
    if raw_discovered <= 0 and expected <= 0:
        return None
    if not collapsed and (expected <= 0 or extractable >= expected):
        return None
    return {
        "status": "failed_degraded" if collapsed else "completed_with_warnings",
        "kind": "discovery_filter_collapse" if collapsed else "catalogue_below_expected_min",
        "level": "error" if collapsed else "warning",
        "message": (
            f"Catalogue coverage below configured minimum: {raw_discovered} raw candidates "
            f"became {extractable} extractable URLs and {staged} staged courses; "
            + (
                f"expected at least {expected}. "
                if expected
                else "no configured catalogue floor was present. "
            )
            + (
                "Discovery/filter collapse detected; existing published and Review rows "
                "were left unchanged."
                if collapsed
                else "The run cannot be reported as an ordinary successful completion."
            )
        ),
        "raw_discovered": raw_discovered,
        "extractable": extractable,
        "staged": staged,
        "expected_min_courses": expected,
    }


def _has_per_university_yaml(yaml_root: Path, slug: str) -> bool:
    """Return whether a slug has either a shared or ID-specific YAML recipe."""
    normalized_slug = (slug or "").strip().lower()
    if not normalized_slug:
        return False
    return (yaml_root / f"{normalized_slug}.yaml").exists() or any(
        yaml_root.glob(f"{normalized_slug}_*.yaml")
    )


def _listing_page_summary(
    configured_pages: list[str], outcomes: list[dict], *, limit: int = 100,
) -> dict:
    """Bound the persisted detail while retaining exact aggregate coverage."""
    pages = [
        outcomes[index] if index < len(outcomes) else {
            "url": url, "status": "not_attempted", "attempts": 0, "links_added": 0,
        }
        for index, url in enumerate(configured_pages)
    ]
    succeeded = sum(page["status"] == "succeeded" for page in pages)
    failed = sum(page["status"] == "failed" for page in pages)
    retried = sum(page["attempts"] > 1 for page in pages)
    # Put unavailable pages first so the bounded sample remains useful.
    visible = sorted(
        pages, key=lambda page: {"failed": 0, "not_attempted": 1, "succeeded": 2}[page["status"]],
    )
    return {
        "coverage": "complete" if succeeded == len(pages) else "incomplete",
        "configured": len(pages),
        "succeeded": succeeded,
        "failed": failed,
        "not_attempted": len(pages) - succeeded - failed,
        "retried": retried,
        "pages": visible[:limit],
        "omitted": max(0, len(pages) - limit),
    }


async def _apply_render_listing_pages(
    *,
    links: list[dict],
    scrape_url: str,
    render_pages: list[str],
    allow_patterns: list[str],
    block_patterns: list[str],
    render_static: bool = False,
    emit=None,
    _fetch_fn=None,
    _sleep_fn=None,
    page_outcomes: list[dict] | None = None,
) -> int:
    """Fetch rendered listing pages via Scrape.do and harvest course links.

    Extracted from :func:`run_scrape` so the filter logic is independently
    testable without mocking the entire orchestrator pipeline.

    *links* is mutated in-place; returns the number of **new** links added.

    The *_fetch_fn* keyword argument is injectable for integration tests so
    the real Scrape.do HTTP call is never made during the test suite::

        added = await _apply_render_listing_pages(
            ...,
            _fetch_fn=fake_fetch,
        )

    When *_fetch_fn* is ``None`` (the default, production path) the real
    ``fetch_html_scrape_do`` is imported lazily to avoid a module-level
    circular dependency.

    Key invariant: both ``allow_url_patterns`` and ``block_url_patterns`` are
    matched against the **full** URL (scheme + host + path), not path-only.
    This mirrors the Phase A.5b post-filter in :func:`run_scrape` and is the
    fix for the bug where hostname-prefixed patterns silently dropped every
    link harvested from rendered pages.
    """
    from urllib.parse import urlparse as _urlparse_rlp

    from app.services.scraper.http_fetcher import get_last_fetch_error
    if _fetch_fn is None:
        from app.services.scraper.http_fetcher import fetch_html_scrape_do
        _fetch_fn = fetch_html_scrape_do

    # _sleep_fn defaults to asyncio.sleep (real production path).
    # Tests pass an instant no-op to avoid 12/24/36 s retry waits.
    _sleep = _sleep_fn if _sleep_fn is not None else asyncio.sleep

    if emit is None:
        async def emit(event: str, message: str, **kwargs: Any) -> None:  # noqa: E306
            pass

    _rlp_allow = [re.compile(p) for p in allow_patterns]
    _rlp_block = [re.compile(p) for p in block_patterns]
    _existing_urls: set[str] = {item["url"] for item in links}
    _rlp_parsed_base = _urlparse_rlp(scrape_url)
    _rlp_base = f"{_rlp_parsed_base.scheme}://{_rlp_parsed_base.netloc}"
    _rlp_host = _rlp_parsed_base.netloc
    _rlp_render = not render_static

    log.info(
        "[RENDER_PAGES] fetching %d listing page(s) via Scrape.do (render=%s)",
        len(render_pages), _rlp_render,
    )
    await emit(
        "status",
        f"[DISCOVER] Scanning {len(render_pages)} catalogue page(s) for course links "
        f"(each page lists many courses — this is not the final course count)...",
        phase="discover",
    )

    _rlp_total_added = 0
    _last_page_added = 0
    for _page_number, _rlp_url in enumerate(render_pages, 1):
        _outcome = {
            "url": _rlp_url,
            "status": "failed",
            "attempts": 0,
            "links_added": 0,
        }
        if page_outcomes is not None:
            page_outcomes.append(_outcome)
        _last_page_error = "empty response"
        try:
            _rlp_html = None
            for _rlp_attempt in range(3):
                _outcome["attempts"] += 1
                _fetch_started = time.time()
                try:
                    # The listing loop owns retries. Avoid multiplying its three
                    # attempts by the fetcher's own retry ladder.
                    try:
                        _rlp_html = await _fetch_fn(
                            _rlp_url, render=_rlp_render, rate_limit=False, max_retries=0,
                        )
                    except TypeError:
                        # _fetch_fn may be a test double / injected callable that
                        # doesn't accept rate_limit — fall back gracefully.
                        _rlp_html = await _fetch_fn(_rlp_url, render=_rlp_render)
                except ScrapedoAccountError:
                    raise
                except Exception as _fetch_exc:
                    _rlp_html = None
                    _last_page_error = (
                        f"{type(_fetch_exc).__name__}: {str(_fetch_exc) or 'fetch exception'}"
                    )[:300]
                if _rlp_html:
                    break
                _fetch_error = get_last_fetch_error(_rlp_url)
                if (
                    _fetch_error
                    and _fetch_error.get("ts", 0) >= _fetch_started
                    and _fetch_error.get("detail")
                ):
                    _last_page_error = str(_fetch_error["detail"])[:300]
                elif _rlp_html is None and _last_page_error == "empty response":
                    _last_page_error = "fetch returned no usable HTML"
                _rotation_failed = bool(
                    _fetch_error
                    and _fetch_error.get("ts", 0) >= _fetch_started
                    and "ROTATION_FAILED" in str(_fetch_error.get("detail", ""))
                )
                if _rotation_failed and not _rlp_render:
                    _rlp_render = True
                    await emit(
                        "status",
                        "[DISCOVER] Static catalogue proxy cannot reach this site; "
                        "switching to rendered pages.",
                        phase="discover",
                    )
                    continue
                # Static ROTATION_FAILED needs a different transport, which we
                # switched to above. A rendered-page ROTATION_FAILED can be a
                # transient residential-pool failure; retry this exact page
                # within the bounded listing budget before failing closed.
                if _rlp_attempt == 2:
                    break
                _rlp_wait = (_rlp_attempt + 1) * 12
                log.warning(
                    "[RENDER_PAGES] render=%s failed for %s — retry %d/3 in %ds",
                    _rlp_render, _rlp_url, _rlp_attempt + 1, _rlp_wait,
                )
                await _sleep(_rlp_wait)
            if not _rlp_html:
                _failure_detail = _last_page_error[:300]
                _failure_message = (
                    f"Catalogue page unavailable after {_outcome['attempts']} attempt(s): "
                    f"{_rlp_url}; last error: {_failure_detail}"
                )
                log.warning("[RENDER_PAGES] %s", _failure_message)
                await emit(
                    "status", f"[DISCOVER] {_failure_message}",
                    phase="discover",
                )
                await emit(
                    "status",
                    f"[ERROR] {_failure_message}",
                    phase="discover",
                    level="error",
                )
                raise CataloguePagesUnavailable(_failure_message)
            _rlp_hrefs = re.findall(r'href=["\']([^"\'<> ]+)["\']', _rlp_html)
            _added_this = 0
            for _h in _rlp_hrefs:
                if _h.startswith("http"):
                    _abs = _h
                elif _h.startswith("/"):
                    _abs = _rlp_base + _h
                else:
                    continue
                # Funnelback/Squiz search redirect unwrap (handoff: Ulster
                # job_ec86dc5866cb, 2026-07-03). Course links on JS-search
                # listing pages are rendered as
                # `/s/redirect?collection=...&url=<url-encoded target>`.
                # Without unwrapping, `_path` below is the bare
                # `/s/redirect` for every link (the real target is only in
                # the discarded query string), so allow_url_patterns never
                # matches and the whole listing page silently yields 0
                # course links even though the fetch succeeded.
                _abs = _unwrap_funnelback_redirect(_abs)
                _p = _urlparse_rlp(_abs)
                if _p.netloc != _rlp_host:
                    continue
                _path = _p.path
                # Match against the FULL URL (scheme+host+path) so patterns that
                # include the hostname (e.g. 'port\.ac\.uk/study/courses/') match
                # correctly.  Path-only patterns (e.g. '/courses/[^/?]+') also
                # work because the full URL contains the path as a suffix.
                _full_url_for_filter = _abs
                if _rlp_allow and not any(p.search(_full_url_for_filter) for p in _rlp_allow):
                    continue
                if _rlp_block and any(p.search(_full_url_for_filter) for p in _rlp_block):
                    continue
                _abs_clean = f"{_rlp_base}{_path}"
                if _abs_clean not in _existing_urls:
                    links.append({"url": _abs_clean, "name": ""})
                    _existing_urls.add(_abs_clean)
                    _added_this += 1
                    _rlp_total_added += 1
            log.info("[RENDER_PAGES] %s → +%d new link(s)", _rlp_url[:90], _added_this)
            _outcome["status"] = "succeeded"
            _outcome["links_added"] = _added_this
            _last_page_added = _added_this
            await emit(
                "status",
                f"[DISCOVER] Catalogue page {_page_number}/{len(render_pages)}: "
                f"+{_added_this} course links (total +{_rlp_total_added})",
                phase="discover",
            )
        except ScrapedoAccountError:
            raise
        except CataloguePagesUnavailable:
            raise
        except Exception as _rlp_exc:
            _error_detail = (
                f"{type(_rlp_exc).__name__}: "
                f"{str(_rlp_exc) or 'page processing error'}"
            )[:300]
            _failure_message = (
                f"Catalogue page failed after {_outcome['attempts']} attempt(s): "
                f"{_rlp_url}; last error: {_error_detail}"
            )
            log.warning("[RENDER_PAGES] %s", _failure_message)
            await emit(
                "status", f"[ERROR] {_failure_message}",
                phase="discover", level="error",
            )
            raise CataloguePagesUnavailable(_failure_message) from _rlp_exc

    # Universal auto-pagination guard: when a university's catalogue grows past
    # its last configured numbered listing page (e.g. page=11 still returned new
    # course links), automatically probe page=12, 13, ... (up to +10 pages)
    # until a page yields 0 new course links so tail courses (like PhDs) are
    # never silently truncated.
    if len(render_pages) >= 2 and _last_page_added > 0:
        _last_url = render_pages[-1]
        _pg_m = re.search(r"([?&](?:page|p)=)(\d+)(?=&|$)", _last_url)
        if _pg_m:
            _pg_prefix = _last_url[: _pg_m.start()] + _pg_m.group(1)
            _pg_suffix = _last_url[_pg_m.end():]
            _next_num = int(_pg_m.group(2)) + 1
            for _extra_i in range(10):
                _extra_url = f"{_pg_prefix}{_next_num + _extra_i}{_pg_suffix}"
                if _extra_url in render_pages:
                    continue
                try:
                    try:
                        _extra_html = await _fetch_fn(
                            _extra_url, render=_rlp_render, rate_limit=False, max_retries=0,
                        )
                    except TypeError:
                        _extra_html = await _fetch_fn(_extra_url, render=_rlp_render)
                except ScrapedoAccountError:
                    raise
                except Exception:
                    break
                if not _extra_html:
                    break
                from bs4 import BeautifulSoup as _BS_extra
                _extra_soup = _BS_extra(_extra_html, "html.parser")
                _extra_added = 0
                for _a in _extra_soup.find_all("a", href=True):
                    _href = (_a.get("href") or "").strip()
                    if not _href or _href.startswith(("#", "javascript:", "mailto:", "tel:")):
                        continue
                    _abs = urljoin(_rlp_base, _href)
                    if _urlparse_rlp(_abs).netloc != _rlp_host:
                        continue
                    _abs_clean = _abs.split("#", 1)[0].rstrip("/")
                    if _rlp_block and any(p.search(_abs_clean) for p in _rlp_block):
                        continue
                    if _rlp_allow and not any(p.search(_abs_clean) for p in _rlp_allow):
                        continue
                    if _abs_clean not in _existing_urls:
                        links.append({"url": _abs_clean, "name": ""})
                        _existing_urls.add(_abs_clean)
                        _extra_added += 1
                        _rlp_total_added += 1
                log.info("[RENDER_PAGES AUTO-NEXT] %s → +%d new link(s)", _extra_url[:90], _extra_added)
                if _extra_added == 0:
                    break


    if _rlp_total_added:
        log.info(
            "[RENDER_PAGES] +%d total new course link(s) from rendered listing pages",
            _rlp_total_added,
        )
        await emit(
            "status",
            f"[DISCOVER] Rendered listing pages: +{_rlp_total_added} new course link(s)",
            phase="discover",
        )

    return _rlp_total_added


# Bug E: ordered (prefix-or-keyword, level) pairs the UI uses to colour
# log lines. We tag every emit with one of these so the front-end can
# style errors red, warnings amber, [SAMPLE✓] green, etc., without
# having to re-parse messages in the browser. The order matters —
# more-specific tags must be checked before generic ones (a "[STAGE]
# error" line should be red, not the neutral "stage" colour).
_LEVEL_RULES: tuple[tuple[str, str], ...] = (
    ("[ERROR]", "error"),
    ("[STAGE] error", "error"),
    ("[STAGE] exception", "error"),
    ("[STAGE] failed", "error"),
    ("[STAGE] skipped", "warn"),
    ("[STAGE] dedup", "warn"),
    ("[STAGE] saved", "success"),
    ("[STAGE] staged", "success"),
    ("[SAMPLE\u2713]", "success"),
    ("[SAMPLE]", "info"),
    ("[DISCOVER]", "discover"),
    ("[CLASSIFY]", "discover"),
    ("[EXTRACT]", "extract"),
    ("[FALLBACK]", "fallback"),
    ("[STAGE]", "stage"),
)


def infer_log_level(message: str) -> str:
    """Map a log message to a UI colour bucket.

    Lower-cased, substring match. Public so the level-inference unit test
    can call it directly without standing up a runtime job. Returns
    ``"info"`` when no rule matches — the UI default.
    """
    if not message:
        return "info"
    lowered = message.lower()
    for needle, level in _LEVEL_RULES:
        if needle.lower() in lowered:
            return level
    return "info"


async def _emit(db, runtime_job_id: str, sequence: int, event: str, message: str, payload: dict | None = None) -> None:
    """Write a row to ``scrape_runtime_logs`` so the UI can show progress.

    The ``db`` argument is intentionally ignored — emits originate from many
    concurrent extract coroutines and SQLAlchemy ``AsyncSession`` is not safe
    for concurrent use on a single connection. Opening a fresh session per
    emit keeps the orchestrator's main session free for other work and lets
    parallel ``[EXTRACT]`` / ``[FALLBACK]`` lines stream in without the
    "another operation is in progress" race.
    """
    from sqlalchemy import text as _text
    from datetime import datetime as _dt, timezone as _tz
    import json as _json
    p = {"message": message}
    if payload:
        p.update(payload)
    try:
        async with AsyncSessionLocal() as emit_db:
            await emit_db.execute(_text("""
                INSERT INTO scrape_runtime_logs (runtime_job_id, sequence, event, payload, created_at)
                VALUES (:rid, :seq, :ev, CAST(:pl AS jsonb), :ts)
            """), {"rid": runtime_job_id, "seq": sequence, "ev": event, "pl": _json.dumps(p), "ts": _dt.now(_tz.utc)})
            await emit_db.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning("emit log failed: %s", exc)


_MAX_COURSES_PER_JOB = 1000
_MAX_PARALLEL_FETCH = 12
# Courses extracted and staged per batch before the next batch starts.
# Higher values reduce staging overhead on large universities.
# 100 covers most large unis (>500 courses) in 5 batches instead of 10.
_EXTRACTION_BATCH_SIZE = 100
# How long a pending/rejected scraped_courses row may sit before the next
# scrape is allowed to wipe it. Anything older than this is considered
# left-over from a failed prior run and is safe to clear so dedup does not
# block a fresh attempt. Human-reviewed rejections take far longer than
# this window to age in, so they are unaffected during normal use.
_STALE_DEDUP_MINUTES = 10

# How often the background poller re-reads ``stop_requested`` from the DB
# while a scrape is running. The UI's POST to /api/scrape/stop/{jobId}
# only flips a flag — the worker has to notice. 3s is the same cadence
# the UI polls /status with, so a stop click typically takes 3–6s to
# observably halt new work.
_STOP_POLL_INTERVAL_SEC = 3


# How often the dedicated heartbeat pulser writes ``heartbeat_at`` for the
# running job. The /active endpoint reaps any job whose heartbeat is older
# than 5 minutes (see ``routers/scrape.py``); 30s gives a 10x safety margin
# against transient DB / event-loop hiccups while keeping the write rate
# trivial. This pulser runs on its OWN AsyncSession spanning BOTH the
# extraction phase (asyncio.gather over per-course fetches) and the
# staging phase, because either phase alone can exceed 5 minutes on
# Torrens-scale unis (~152 courses). Without this, the in-memory mutations
# of ``job.heartbeat_at`` inside the orchestrator's main session are
# invisible to the reaper until they're committed — which during a long
# extract phase never happens, so the reaper kills the job mid-flight.
_HEARTBEAT_PULSE_INTERVAL_SEC = 30


async def _heartbeat_pulser(runtime_job_id: str, stop_flag: list[bool]) -> None:
    """Background task: keep ``heartbeat_at`` fresh for the whole scrape.

    Uses its own AsyncSession so it never contends with the orchestrator's
    main session or the per-course staging sessions. Exits cleanly when
    the scrape signals stop or when the task is cancelled at scrape end.
    """
    from sqlalchemy import text as _text
    while not stop_flag[0]:
        try:
            async with AsyncSessionLocal() as pulse_db:
                await pulse_db.execute(
                    _text(
                        "UPDATE scrape_runtime_jobs "
                        "SET heartbeat_at = NOW() "
                        "WHERE runtime_job_id = :j "
                        "  AND status = 'running'"
                    ),
                    {"j": runtime_job_id},
                )
                await pulse_db.commit()
        except Exception as exc:  # noqa: BLE001 — never crash the pulser
            log.warning("heartbeat pulser write failed for %s: %s", runtime_job_id, exc)
        try:
            await asyncio.sleep(_HEARTBEAT_PULSE_INTERVAL_SEC)
        except asyncio.CancelledError:
            return


async def _persist_runtime_progress(runtime_job_id: str, current: int) -> None:
    """Write in-flight extraction progress independently of the main session."""
    from sqlalchemy import text as _text

    async with AsyncSessionLocal() as progress_db:
        await progress_db.execute(
            _text(
                "UPDATE scrape_runtime_jobs "
                "SET current = :current, updated_at = NOW() "
                "WHERE runtime_job_id = :job_id "
                "AND status IN ('running', 'awaiting_approval')"
            ),
            {"current": current, "job_id": runtime_job_id},
        )
        await progress_db.commit()


def _cumulative_imported(summary: dict[str, Any], resumed: int) -> int:
    """Courses available from this run plus preserved resume checkpoints."""
    return int(summary.get("staged", 0) or 0) + max(0, int(resumed or 0))

def _reconciled_imported(
    summary: dict[str, Any],
    resumed_staged: int,
    *,
    actual_same_job_rows: int | None,
    same_job_resumed_staged: int = 0,
    in_place_staged: int = 0,
) -> int:
    """Return the authoritative reviewable count without double-counting rows.

    A normal resume reuses rows from older jobs, so those rows must be added to
    the current job's DB row count. Verification recovery instead reuses rows
    already owned by this same job; they are already present in that DB count.
    In-place reused/promoted rows (from prior jobs confirmed during this run)
    keep their original scrape_job_id, so they are passed in ``in_place_staged``
    after DB verification so a healthy re-scrape never collapses to 0 staged.
    """
    if actual_same_job_rows is None:
        return _cumulative_imported(summary, resumed_staged)
    cross_job_resumed = max(
        0,
        int(resumed_staged or 0) - max(0, int(same_job_resumed_staged or 0)),
    )
    return max(0, int(actual_same_job_rows or 0)) + max(0, int(in_place_staged or 0)) + cross_job_resumed
def _attempted_course_count(summary: dict[str, Any], resumed: int) -> int:
    """Courses this worker invocation actually settled, including skips/errors."""
    discovered = int(summary.get("discovered", 0) or 0)
    return max(0, discovered - max(0, int(resumed or 0)))

def _verification_resume_keys(
    recovered_urls: list[str | None],
    completed_urls: list[str | None],
) -> tuple[set[str], set[str]]:
    """Separate staged recovery rows from settled URL acknowledgements."""
    staged_keys = {
        key
        for url in recovered_urls
        if (key := canonical_course_url_key(url))
    }
    processed_keys = staged_keys | {
        key
        for url in completed_urls
        if (key := canonical_course_url_key(url))
    }
    return staged_keys, processed_keys
async def _settle_course_with_retries(
    link: dict,
    attempt,
    record_complete,
    *,
    sleep=asyncio.sleep,
    max_retries: int = 2,
    max_elapsed_seconds: float | None = None,
    record_settled=None,
    retry_errors=False,
    minimum_backoff=0.0,
    initial_delay=0.0,
    runtime_gate=None,
):
    """Run bounded cooldown retries and advance progress once after settlement."""
    from app.services.worker_fencing import OwnershipLost
    started_at = time.monotonic()
    retry_delay = initial_delay
    retry_count = 0
    while True:
        if runtime_gate is not None:
            await runtime_gate.refresh()
        if retry_delay:
            await sleep(retry_delay)
            retry_delay = 0.0
        try:
            result = await attempt()
        except OwnershipLost:
            raise
        except Exception as course_exc:  # noqa: BLE001
            result = course_exc
        if (
            ((isinstance(result, dict) and result.get("_retry_after"))
             or (retry_errors and _retry_failure_details(result)
                 and _retry_failure_details(result)["retryable"]))
            and retry_count < (min(max_retries, runtime_gate.values["retries"]) if runtime_gate else max_retries)
        ):
            retry_delay = max(minimum_backoff, float(result.get("_retry_after") or 0) if isinstance(result, dict) else 0)
            if runtime_gate is not None:
                # Never shorten Retry-After or the provider's own cooldown.
                retry_delay = max(retry_delay, runtime_gate.values["backoffSeconds"])
            if (
                max_elapsed_seconds is not None
                and time.monotonic() - started_at + retry_delay
                >= max(0.0, float(max_elapsed_seconds))
            ):
                if record_settled is not None:
                    await record_settled(link, result)
                await record_complete(link)
                return result
            retry_count += 1
            continue
        if record_settled is not None:
            await record_settled(link, result)
        await record_complete(link)
        return result


async def _checkpoint_extraction_outcome(db, job, limits, link, result):
    # Success has not reached staging yet and must remain resumable. Failures
    # and skips are settled once retry handling above is exhausted.
    if isinstance(result, Exception) or (
        isinstance(result, dict) and (result.get("error") or result.get("_retry_after"))
    ):
        await checkpoint_report_urls(
            db, job, limits, [link.get("url")], outcome="error",
        )


async def _filter_report_non_degree_candidates(db, job, limits, links, **kwargs):
    retained, dropped = filter_non_degree_candidates(links, **kwargs)
    await checkpoint_report_exclusions(db, job, limits, links, retained)
    return retained, dropped


async def _stop_poller(runtime_job_id: str, stop_flag: list[bool]) -> None:
    """Background task: tail ``stop_requested`` so the worker can bail.

    Uses its own AsyncSession because the orchestrator holds ``db`` open
    for the whole run. Sets ``stop_flag[0] = True`` once the user has
    clicked Stop; the orchestrator's gather/staging loop checks the flag
    at safe breakpoints and exits cleanly.
    """
    from sqlalchemy import text as _text
    while not stop_flag[0]:
        try:
            async with AsyncSessionLocal() as poll_db:
                row = (await poll_db.execute(
                    _text(
                        "SELECT stop_requested FROM scrape_runtime_jobs "
                        "WHERE runtime_job_id = :j"
                    ),
                    {"j": runtime_job_id},
                )).first()
            if row and row[0]:
                stop_flag[0] = True
                log.info("stop_requested observed for job %s", runtime_job_id)
                return
        except Exception as exc:  # noqa: BLE001 — never crash the poller
            log.warning("stop poller read failed for %s: %s", runtime_job_id, exc)
        try:
            await asyncio.sleep(_STOP_POLL_INTERVAL_SEC)
        except asyncio.CancelledError:
            return


async def _expand_uel_course_links_for_run(
    links: list[dict], *, max_courses: int, targeted_retry: bool,
    emit=None, stop_flag: list[bool] | None = None,
) -> list[dict]:
    """Cap source work and scale its bounded budget for a real catalogue."""
    from app.services.scraper.extractors.uel_variants import (
        is_uel_course_url, uel_source_url, uel_variant_key,
    )

    candidates = links if targeted_retry else links[:max_courses]
    sources = {
        _normalize_course_url(uel_source_url(link["url"]))
        for link in candidates
        if is_uel_course_url(link.get("url") or "")
        and not uel_variant_key(link["url"]) and not link.get("_uel_html")
    }
    # Eight wall-clock seconds per source gives the four-worker queue room
    # for proxy latency/recovery without granting an unbounded discovery phase.
    budget = min(1800.0, max(180.0, len(sources) * 8.0))
    return await _expand_uel_course_links(
        candidates, emit=emit, stop_flag=stop_flag, phase_timeout=budget,
    )


async def _expand_uel_course_links(
    links: list[dict], *, emit=None, stop_flag: list[bool] | None = None,
    deadline: float | None = None, phase_timeout: float = 180.0,
) -> list[dict]:
    """Expand route identities before caps/checkpoints, fetching each page once.

    Retain raw HTML (one shared string per source page) so each extraction,
    including a retry, independently selects its own bounded route. Never
    clone provider payloads: those describe the undifferentiated parent page.
    """
    from app.services.scraper.extractors.uel_variants import (
        is_uel_course_url,
        parse_uel_variants,
        uel_source_url,
        uel_variant_key,
    )
    from app.services.scraper.uel_transport import fetch_uel_source

    if stop_flag and stop_flag[0]:
        raise asyncio.CancelledError("UEL expansion stopped")
    phase_deadline = min(
        deadline if deadline is not None else float("inf"),
        time.monotonic() + phase_timeout,
    )
    sources = {
        _normalize_course_url(uel_source_url(link["url"])): uel_source_url(link["url"])
        for link in links if is_uel_course_url(link.get("url") or "")
        and not uel_variant_key(link["url"])
    }
    if not sources:
        return links
    semaphore = asyncio.Semaphore(4)

    async def fetch_source(key: str, url: str):
        async with semaphore:
            if stop_flag and stop_flag[0]:
                raise asyncio.CancelledError("UEL expansion stopped")
            try:
                # The source helper already tries HTTP and static proxy. Do
                # not multiply its bounded transport chain by three here.
                html = await fetch_uel_source(url)
                return key, (html, None)
            except ScrapedoAccountError:
                raise
            except Exception as exc:
                return key, (None, f"{type(exc).__name__}: {exc}")

    pages: dict[str, tuple[str | None, str | None]] = {}
    for link in links:
        if link.get("_uel_html") and is_uel_course_url(link.get("url") or ""):
            pages[_normalize_course_url(uel_source_url(link["url"]))] = (
                link["_uel_html"], None,
            )
    tasks = {
        asyncio.create_task(fetch_source(key, url))
        for key, url in sources.items() if key not in pages
    }
    pending = tasks.copy()
    try:
        while pending:
            if stop_flag and stop_flag[0]:
                raise asyncio.CancelledError("UEL expansion stopped")
            remaining = phase_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("UEL route expansion exceeded its phase deadline")
            done, pending = await asyncio.wait(
                pending, timeout=min(0.25, remaining),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                key, page = task.result()
                pages[key] = page
                if emit:
                    await asyncio.wait_for(
                        emit(
                            "status", f"[UEL] checked {len(pages)}/{len(sources)} source page(s)",
                            phase="extract", kind="uel_variant_expansion_progress",
                            completed=len(pages), total=len(sources),
                        ),
                        timeout=max(0.001, phase_deadline - time.monotonic()),
                    )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    expanded: list[dict] = []
    seen: set[str] = set()
    for link in links:
        await asyncio.sleep(0)
        if stop_flag and stop_flag[0]:
            raise asyncio.CancelledError("UEL expansion stopped")
        if time.monotonic() >= phase_deadline:
            raise TimeoutError("UEL route expansion exceeded its phase deadline")
        url = link.get("url") or ""
        if not is_uel_course_url(url):
            expanded.append(link)
            continue
        page_key = _normalize_course_url(uel_source_url(url))
        if page_key not in pages:
            # Selected URLs already are record identities. Defer their source
            # fetch until AFTER resume filtering instead of paying to discover
            # siblings that this targeted request did not ask to process.
            expanded.append(link)
            continue
        html, error = pages[page_key]
        if error:
            # Preserve ordinary/browser recovery for an unselected source.
            # The late raw-source guard rejects any recovered multi-route page.
            candidates = [
                link if uel_variant_key(url) else {**link, "_uel_skip_preflight": True}
            ]
        else:
            try:
                variants = parse_uel_variants(html, url)
                selected = uel_variant_key(url)
                if selected:
                    variants = [variant for variant in variants if variant.key == selected]
                    if not variants:
                        raise ValueError(f"UEL variant {selected!r} no longer exists")
                candidates = [
                    {"name": variant.name, "url": variant.url, "_uel_html": html}
                    for variant in variants
                ] if variants else [{**link, "_uel_html": html}]
            except ValueError as exc:
                candidates = [{**link, "_uel_expansion_error": str(exc)}]
        for candidate in candidates:
            identity = _normalize_course_url(candidate["url"])
            if identity not in seen:
                seen.add(identity)
                expanded.append(candidate)
    if emit:
        await asyncio.wait_for(
            emit(
                "status",
                f"[UEL] resolved {len(sources)} source page(s) into "
                f"{len(seen)} independent course route(s)",
                phase="extract",
                kind="uel_variant_expansion",
            ),
            timeout=max(0.001, phase_deadline - time.monotonic()),
        )
    return expanded


async def _extract_only(
    link: dict,
    country: str | None,
    uni_pdf_data: dict | None = None,
    emit=None,
    vision_image_cache: VisionImageCache | None = None,
    central_data: dict | None = None,
    extraction_rules: dict | None = None,
    seen_pdf_urls: set[str] | None = None,
    ai_provider: str = "gemini",
) -> dict:
    """Network-bound work — safe to parallelise across coroutines.

    ``vision_image_cache`` is a per-scrape-run dict (created by the
    caller before the ``asyncio.gather`` over courses) that lets the
    per-course vision fallback OCR each unique image at most once and
    reuse the parsed values across sibling courses that link the same
    screenshot. See :func:`per_course_vision.maybe_vision_refetch` for
    why this matters (eliminates the per-course non-determinism that
    left 3/4 ASA Master pages with IELTS=— while one sibling came back
    with IELTS=6.5 from the same MaSTER.png).

    ``central_data`` is the pre-fetched central-pages payload (Bug 2).
    Passed through to ``extract_course`` where it is applied as a
    last-resort fallback after all per-course and PDF extractors.

    ``seen_pdf_urls`` is an optional mutable set shared across all
    ``_extract_only`` calls for a single repair run (or any caller that
    wants cross-course PDF deduplication).  When the target URL is a PDF
    (detected by content-type or ``.pdf`` extension) and its normalised
    URL is already present in the set, the function returns an error
    result immediately without fetching the document again.  New PDF
    URLs are added to the set before extraction begins so that any
    concurrent caller racing on the same URL is blocked.  This mirrors
    the ``seen_pdf_urls`` guard in ``recovery/extractor.py`` and
    ``repair.py``, extending dedup to PDFs that are linked *from* HTML
    course pages rather than being the direct repair-target URL.
    """
    # Custom-provider short-circuit: a provider (e.g. searchstax_hud or
    # swiftype_mmu) may embed a fully-formed result under ``searchstax_result``
    # or ``swiftype_result``. Return it verbatim — no network fetch, no
    # extraction. Shape matches this function's normal output:
    # {name, url, payload, evidence}.
    if link.get("_uel_expansion_error"):
        return {
            "name": link.get("name") or "Unknown course",
            "url": link["url"],
            "error": f"extract: UEL variant expansion failed: {link['_uel_expansion_error']}",
        }
    _pre = link.get("searchstax_result") or link.get("swiftype_result")
    if _pre is not None:
        # Save the JSON payload as a snapshot so replay can re-apply guards
        # independently of the HTML path.
        schedule_snapshot(
            _save_api_json_snapshot_safe(link["url"], _pre)
        )
        return _pre

    # Scrapy rich-mode: spider pre-built the full payload + evidence rows.
    # Falls through to normal extraction when the spider used discovery-only
    # mode (no "payload" key in item → no "scrapy_result" in link).
    _scrapy_pre = link.get("scrapy_result")
    if _scrapy_pre is not None:
        return _scrapy_pre

    name = (link.get("name") or "").strip() or "Unknown course"
    url = link["url"]
    # CDU's yearless course route omits the international tuition block even
    # though the current-year route contains it. Normalize at this shared
    # extraction entry point so full scrapes, repairs, and UI re-extraction
    # all fetch the same authoritative catalogue variant.
    try:
        from app.services.scraper.cdu_static_extract import ensure_cdu_catalogue_year
        url = ensure_cdu_catalogue_year(url)
        if url != link["url"]:
            link = {**link, "url": url}
    except Exception as exc:  # noqa: BLE001
        log.debug("CDU catalogue-year normalization failed for %s: %s", url, exc)

    # PDF dedup guard — mirrors the seen_pdf_urls check in repair.py and
    # recovery/extractor.py, but operates at the _extract_only level so it
    # catches PDFs linked from HTML course pages in addition to direct PDF
    # target URLs.  The repair.py pre-call guard handles the common case
    # (url.endswith(".pdf")) before we get here; this guard covers any PDF
    # URLs that slip through (e.g. non-.pdf extension redirects) and also
    # makes the dedup contract explicit at the extractor boundary.
    if seen_pdf_urls is not None and url.lower().endswith(".pdf"):
        if url in seen_pdf_urls:
            log.debug(
                "[EXTRACT] PDF %r already fetched in this run — skipping (seen_pdf_urls guard)",
                url,
            )
            return {
                "name": name,
                "url": url,
                "error": "extract:pdf_already_fetched",
            }
        seen_pdf_urls.add(url)
    # Extraction rules from auto_config (Phase 2) — passed to Stage 0 inside
    # extract_course() so generated CSS/XPath/regex rules run before regex
    # heuristics and before per-course Gemini, reducing per-course AI cost.
    try:
        from app.services.scraper import result_reuse
        scope = result_reuse.current_scope(
            country=country, title=name, central=central_data,
            pdf=uni_pdf_data, rules=extraction_rules, ai_provider=ai_provider,
        )
        source = None

        async def current_source(source_url, source_html):
            nonlocal source
            from app.services.scraper.snapshot_context import is_current_source
            if not is_current_source(source_url, source_html):
                return None
            source = (source_url, source_html)
            return await result_reuse.lookup(source_url, source_html, scope)

        async def fresh_extraction():
            return await extract_course(
            url,
            country=country,
            uni_pdf_data=uni_pdf_data,
            emit=emit,
            vision_image_cache=vision_image_cache,
            central_data=central_data,
            extraction_rules=extraction_rules,
            seen_pdf_urls=seen_pdf_urls,
            discovery_title=name,
            ai_provider=ai_provider,
            **({"html": link.get("_uel_html") or link.get("_surrey_html")}
               if link.get("_uel_html") or link.get("_surrey_html") else {}),
            **({"_uel_skip_preflight": True} if link.get("_uel_skip_preflight") else {}),
            **({"_current_source": current_source}
               if not (link.get("_uel_html") or link.get("_surrey_html")) else {}),
        )
        current_html = link.get("_uel_html") or link.get("_surrey_html")
        if current_html:
            out = await result_reuse.reuse(url, current_html, scope, fresh_extraction)
            if isinstance(out, dict) and not out.get("_fetched_html"):
                out["_fetched_html"] = current_html
        else:
            from app.services.scraper.snapshot_context import (
                current_source_scope,
                get_current_source_capture,
            )
            captured_source = None
            with current_source_scope():
                out = await fresh_extraction()
                captured_source = get_current_source_capture()
            if source is not None and not out.get("_result_cache_hit"):
                await result_reuse.remember(*source, scope, out)
            if isinstance(out, dict) and not out.get("_fetched_html") and not out.get("error"):
                if source is not None and source[1]:
                    out["_fetched_html"] = source[1]
                elif isinstance(captured_source, dict):
                    _cap_html = captured_source.get("content")
                    if isinstance(_cap_html, str) and len(_cap_html.strip()) >= 200:
                        from app.services.scraper.challenge_shell import is_challenge_shell
                        if not is_challenge_shell(_cap_html):
                            out["_fetched_html"] = _cap_html
        if out.get("_result_cache_hit") and emit:
            await emit("status", "Reused matching current-source extraction evidence",
                       kind="selective_retry_cache_hit", url=url)
    except WorkerOwnershipLost:
        raise
    except ScrapedoAccountError:
        raise  # propagate — caller sets scrape_do_dead_flag to abort remaining courses
    except Exception as exc:  # noqa: BLE001
        # Preserve the exception type as well as its text.  The former is
        # searchable and actionable when a provider returns an unhelpful empty
        # message, while the latter remains compatible with existing logs.
        result = {
            "name": name,
            "url": url,
            "error": f"extract: {type(exc).__name__}: {exc}",
            "error_type": type(exc).__name__,
            "error_reason": str(exc) or type(exc).__name__,
        }
        if isinstance(link.get("payload"), dict):
            result["_discovery_payload"] = dict(link["payload"])
        return result

    if (
        isinstance(link.get("payload"), dict)
        and (out.get("error") or out.get("_retry_after"))
    ):
        out["_discovery_payload"] = dict(link["payload"])

    # Algolia can carry authoritative international-catalogue metadata alongside
    # a discovery link. Merge it only after the full HTML/AI pipeline so the
    # provider corrects WSU's domestic-default fee panel and noisy AI durations.
    _algolia_payload = link.get("payload")
    if isinstance(_algolia_payload, dict) and not out.get("_uel_variant"):
        try:
            from app.services.scraper.algolia_provider import merge_algolia_payload
            out = merge_algolia_payload(out, _algolia_payload, url=url)
        except Exception as exc:  # noqa: BLE001
            log.warning("[ALGOLIA] provider payload merge failed for %s: %s", url, exc)

    # Save the final HTML snapshot + original extraction result.
    # Fires after extract_course() succeeds — only the winning HTML is saved,
    # not retries or intermediate fallbacks.
    if not out.get("_retry_after") and not out.get("error") and not out.get("_result_cache_hit"):
        schedule_snapshot(
            _save_extraction_snapshot_safe(out)
        )

    # Prefer the course_name the extractor produced (e.g. "MBA – Digital
    # Management") over the discovery-phase slug-derived name (e.g.
    # "Digital Management").  The extractor has access to the page's H1,
    # <title>, and URL-based MBA-prefix logic; the discovery name is a
    # best-effort slug decode that can never reconstruct the prefix.
    extracted_name = ((out.get("payload") or {}).get("course_name") or "").strip()
    final_name = extracted_name if extracted_name else name
    return {"name": final_name, "url": url, **out}


async def _save_extraction_snapshot_safe(extraction_result: dict) -> None:
    """Fire-and-forget wrapper — swallows all exceptions."""
    try:
        from app.services.scraper.snapshot_save import save_extraction_snapshot
        await save_extraction_snapshot(extraction_result)
    except Exception as exc:
        log.debug("_save_extraction_snapshot_safe: %s", exc)


async def _save_api_json_snapshot_safe(url: str, api_result: dict) -> None:
    """Fire-and-forget wrapper for API JSON snapshots — swallows all exceptions."""
    try:
        from app.services.scraper.snapshot_save import save_api_json_snapshot
        payload = api_result.get("payload") or api_result
        await save_api_json_snapshot(url, payload, api_result)
    except Exception as exc:
        log.debug("_save_api_json_snapshot_safe: %s", exc)


async def _clear_stale_dedup(
    db: AsyncSession,
    university_id: int,
    *,
    minutes: int = _STALE_DEDUP_MINUTES,
    current_job_id: str | None = None,
) -> int:
    """Delete replaceable *pending* rows older than ``minutes``.

    Solves the "0 staged" symptom that surfaces when a previous failed run
    leaves rows behind that pile up in the review UI. ``created_at`` is the
    age signal; a 10-minute window is far longer than a healthy scrape
    (~minutes) so we never wipe rows mid-flight, but short enough that
    retries after a crash are not blocked.

    Why ``pending`` only: Bug #7 (``stage_course``) blocks re-staging a course
    name that was previously *rejected* within ``rejection_block_days`` —
    that lock represents a reviewer decision and must be preserved. Failed
    scrape runs only ever leave ``pending`` rows behind (status defaults to
    ``'pending'`` and the scraper never auto-rejects), so narrowing to
    ``pending`` cures the symptom without trampling reviewer history.

    Fresh staging replaces only the same canonical course URL (see
    ``stage_course`` cross-job alias dedup). Pending rows attached to any known
    runtime job remain reviewable history until an operator decides them; age
    alone must never erase that work. This cleanup now removes only true orphan
    pending rows left without a runtime-job record.
    """
    from sqlalchemy import text as _text

    # Only orphan pending rows are eligible. A known completed/failed/stopped
    # job can still own unresolved operator review, and a fresh scrape already
    # replaces matching canonical URLs individually during staging.
    #
    # RESUME CHECKPOINT preservation (large-scrape reliability):
    #   1. NEVER wipe the current job's OWN rows.  A re-dispatched / re-claimed
    #      job (status briefly flips out of 'running') must keep the courses it
    #      already staged so it can resume instead of restarting from course 0.
    #   2. When resume is enabled, also preserve pending rows from a *recently
    #      interrupted* run of this university — a job that timed out (failed),
    #      is still queued (worker restart re-dispatch), or was MANUALLY STOPPED
    #      by the operator — within the resume window.  These are the partial
    #      progress of a large scrape; the new run skips their URLs (see the
    #      resume filter in run_scrape) so the catalogue completes across runs.
    #      'stopped' is included so a deliberate stop → re-trigger resumes too,
    #      not just crashes/timeouts.  Genuinely old / completed / orphaned
    #      leftovers (outside the window, or from completed runs) are still
    #      wiped so the review UI never accumulates dead rows.
    params: dict = {"uid": university_id, "m": str(minutes)}
    _preserve_current = ""
    if current_job_id:
        _preserve_current = "AND sc.scrape_job_id <> :cur_job"
        params["cur_job"] = current_job_id

    res = await db.execute(
        _text(
            f"""
            DELETE FROM scraped_courses sc
            WHERE sc.university_id = :uid
              AND sc.status = 'pending'
              AND sc.created_at < NOW() - (:m || ' minutes')::interval
              {_preserve_current}
              AND NOT EXISTS (
                  SELECT 1 FROM scrape_runtime_jobs j
                  WHERE j.runtime_job_id = sc.scrape_job_id
              )
            """
        ),
        params,
    )
    await db.commit()
    return res.rowcount or 0


def _normalize_course_url(url: str | None) -> str:
    """Canonicalise a course URL for resume-checkpoint matching.

    Strips the scheme, a leading ``www.``, and any trailing slash so that
    ``https://uni.edu/course/x`` and ``http://www.uni.edu/course/x/`` compare
    equal.  Query strings ARE preserved because some universities key the
    international-fee view off a query param (``?international=true``) and those
    pages are genuinely distinct course views.
    """
    return canonical_course_url_key(url)


def _resume_checkpoint_policy_allows(uni_config: object) -> bool:
    """Return whether pending rows can safely satisfy resume checkpoints.

    Rows staged by an older interrupted run do not retain enough provenance to
    prove which central fee schedule supplied their fee. Universities that
    require an exact central-schedule match must therefore re-extract rather
    than inherit those rows.
    """
    extraction = getattr(uni_config, "extraction", None)
    fees = getattr(extraction, "fees", None)
    return not bool(
        fees
        and getattr(fees, "require_central_fee_match", False)
        and getattr(fees, "central_page", None)
    )


async def _discard_bypassed_resume_rows(
    db: AsyncSession, course_ids: list[int]
) -> int:
    """Delete exact superseded pending checkpoints after a clean replacement."""
    if not course_ids:
        return 0
    from sqlalchemy import delete as _delete
    from app.models.scraped_course import ScrapedCourse as _ScrapedCourse

    result = await db.execute(
        _delete(_ScrapedCourse).where(
            _ScrapedCourse.id.in_(course_ids),
            _ScrapedCourse.status == "pending",
        )
    )
    return result.rowcount or 0


async def _already_staged_checkpoint_rows(
    db: AsyncSession, university_id: int, *, current_job_id: str | None = None
) -> dict[str, tuple[int, str]]:
    """Return normalized URL -> (staged row ID, source job ID) checkpoints.

    Task #229 resume checkpoint: a large scrape that died on the time ceiling
    leaves its partial progress in ``scraped_courses``.  On the next run we skip
    every course URL already staged so the catalogue completes across runs instead
    of restarting from course 0.

    Scope is intentionally narrow to avoid blocking legitimate re-scrapes:

    * Only ``pending`` rows count.  Approved/published courses are never skipped
      so each scrape refreshes them and reviewers see up-to-date data.
    * Only rows from jobs that are still "in-flight" (queued / running) or from
      recently interrupted runs (failed / stopped, within the resume window) count.
      Rows from *completed* jobs are not protected — a completed run is done and
      the next run should replace its pending rows with fresh data.
    * The current job's own rows are never in the skip set (they are the partial
      progress being written right now; skipping them would cause duplicates).

    Rejected rows are intentionally NOT treated as "already done": a reviewer
    rejection means the course should be re-evaluated, and ``stage_course`` owns
    the rejection-block window.
    """
    from sqlalchemy import text as _text
    from app.config import settings as _settings

    window_minutes = _settings.scrape_resume_window_minutes
    params: dict = {"uid": university_id, "rw": str(window_minutes)}

    not_current = ""
    if current_job_id:
        not_current = "AND j.runtime_job_id <> :cur_job"
        params["cur_job"] = current_job_id

    rows = (await db.execute(
        _text(
            f"""
            SELECT sc.id, sc.course_website, sc.scrape_job_id
            FROM scraped_courses sc
            JOIN scrape_runtime_jobs j ON j.runtime_job_id = sc.scrape_job_id
            WHERE sc.university_id = :uid
              AND sc.status = 'pending'
              AND j.status IN ('queued', 'running', 'stopped', 'failed', 'failed_degraded', 'failed_provider', 'completed_with_warnings')
              AND j.updated_at > NOW() - (:rw || ' minutes')::interval
              AND sc.course_website IS NOT NULL
              AND sc.course_website <> ''
              {not_current}
            ORDER BY sc.created_at DESC
            """
        ),
        params,
    )).all()

    checkpoints: dict[str, tuple[int, str]] = {}
    for course_id, course_url, source_job_id in rows:
        key = _normalize_course_url(course_url)
        if key and key not in checkpoints:
            # If interrupted attempts contain the same URL, use only the newest
            # pending row. This prevents duplicate review rows after a resume.
            checkpoints[key] = (int(course_id), str(source_job_id))
    return checkpoints


async def _pending_review_rows_for_replacement(
    db: AsyncSession, university_id: int, *, current_job_id: str | None = None
) -> dict[str, list[int]]:
    """Return all prior pending URL rows eligible for exact replacement.

    Required-fee full scrapes supersede pending review data from completed jobs
    as well as interrupted resume checkpoints. The caller must intersect this
    map with the current discovery set and delete only after clean completion.
    """
    from sqlalchemy import text as _text

    params: dict = {"uid": university_id}
    not_current = ""
    if current_job_id:
        not_current = "AND sc.scrape_job_id <> :cur_job"
        params["cur_job"] = current_job_id
    rows = (
        await db.execute(
            _text(
                f"""
                SELECT sc.id, sc.course_website
                FROM scraped_courses sc
                WHERE sc.university_id = :uid
                  AND sc.status = 'pending'
                  AND sc.course_website IS NOT NULL
                  AND sc.course_website <> ''
                  {not_current}
                ORDER BY sc.created_at DESC
                """
            ),
            params,
        )
    ).all()

    pending: dict[str, list[int]] = {}
    for course_id, course_url in rows:
        key = _normalize_course_url(course_url)
        if key:
            pending.setdefault(key, []).append(int(course_id))
    return pending


async def _already_staged_urls(
    db: AsyncSession, university_id: int, *, current_job_id: str | None = None
) -> set[str]:
    """Compatibility wrapper returning only normalized resume-checkpoint URLs."""
    return set(
        await _already_staged_checkpoint_rows(
            db, university_id, current_job_id=current_job_id
        )
    )


def _matched_resume_provenance(
    links: list[dict],
    checkpoints: dict[str, tuple[int, str]],
) -> tuple[set[str], list[int], list[str]]:
    """Return exact checkpoint rows and source jobs used by this work list."""
    matched_keys = {
        key
        for link in links
        if (key := _normalize_course_url(link.get("url"))) in checkpoints
    }
    course_ids = sorted({checkpoints[key][0] for key in matched_keys})
    source_job_ids = sorted({checkpoints[key][1] for key in matched_keys})
    return matched_keys, course_ids, source_job_ids


def _target_course_urls_from_payload(payload: dict | None) -> list[str]:
    """Return a bounded, deduplicated list of explicitly requested course URLs.

    Focused retries are deliberately carried through the normal scrape worker
    instead of using a shortcut extractor.  This helper only decides whether
    discovery should be skipped; all timeout, circuit-breaker, staging, and
    delivery-filter safeguards remain on the regular execution path.
    """
    from urllib.parse import urlparse

    raw_urls = (payload or {}).get("courseUrls") or (payload or {}).get("course_urls") or []
    if not isinstance(raw_urls, list):
        return []

    urls: list[str] = []
    seen: set[str] = set()
    for raw_url in raw_urls[:200]:
        if not isinstance(raw_url, str):
            continue
        url = raw_url.strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        key = _normalize_course_url(url)
        if key in seen:
            continue
        seen.add(key)
        urls.append(url)
    return urls


def _browser_discovery_policy(discovery_config: object) -> tuple[bool, bool]:
    """Return whether browser discovery is primary and whether it is disabled.

    Browser suppression is absolute. If both controls are true, BFS must still
    run instead of skipping BFS and then skipping browser discovery as well.
    """
    browser_is_disabled = bool(
        getattr(discovery_config, "skip_browser_discovery", False)
    )
    browser_is_primary = bool(
        getattr(discovery_config, "always_browser_discover", False)
    ) and not browser_is_disabled
    return browser_is_primary, browser_is_disabled


def _filter_sit_international_catalogue_links(
    links: list[dict],
    central_records: list[dict],
    course_aliases: dict[str, str],
) -> tuple[list[dict], list[dict]]:
    """Keep only SIT links with an exact row in the international catalogue."""
    from urllib.parse import unquote, urlparse

    from app.services.scraper.central_pages import match_central_fee

    kept: list[dict] = []
    dropped: list[dict] = []
    for link in links:
        url = str(link.get("url") or "")
        url_name = unquote(urlparse(url).path.rstrip("/").split("/")[-1])
        candidate_name = str(link.get("name") or "").strip() or url_name
        matched, confidence = match_central_fee(
            candidate_name,
            central_records,
            exact_only=True,
            course_url=url,
            course_aliases=course_aliases,
        )
        if matched is None and candidate_name != url_name:
            matched, confidence = match_central_fee(
                url_name,
                central_records,
                exact_only=True,
                course_url=url,
                course_aliases=course_aliases,
            )
        (kept if matched is not None and confidence == "exact" else dropped).append(link)
    return kept, dropped


def _audit_sit_international_catalogue_rows(
    links: list[dict],
    central_records: list[dict],
    course_aliases: dict[str, str],
    *,
    allow_schedule_only_staging: bool = False,
) -> list[dict]:
    """Return one explicit public-page or schedule-only outcome per SIT row."""
    from urllib.parse import unquote, urlparse

    from app.services.scraper.central_pages import match_central_fee

    matched_record_ids: set[int] = set()
    for link in links:
        url = str(link.get("url") or "")
        candidate_names = [
            str(link.get("name") or "").strip(),
            unquote(urlparse(url).path.rstrip("/").split("/")[-1]),
        ]
        for candidate_name in candidate_names:
            if not candidate_name:
                continue
            matched, confidence = match_central_fee(
                candidate_name,
                central_records,
                exact_only=True,
                course_url=url,
                course_aliases=course_aliases,
            )
            if matched is not None and confidence == "exact":
                matched_record_ids.add(id(matched))
                break

    outcomes: list[dict] = []
    for record in central_records:
        represented = id(record) in matched_record_ids
        outcomes.append(
            {
                "program": str(record.get("program_pattern") or "").strip(),
                "outcome": (
                    "verified_public_detail_page"
                    if represented
                    else (
                        "schedule_only_staged"
                        if allow_schedule_only_staging
                        else "schedule_only_not_staged"
                    )
                ),
                "reason": (
                    "exact_schedule_row_match"
                    if represented
                    else (
                        "reviewed_policy_permits_schedule_only_staging"
                        if allow_schedule_only_staging
                        else "no_verified_public_detail_page_and_policy_forbids_synthesis"
                    )
                ),
                "intake_months": list(record.get("intake_months") or []),
                "intake_text": record.get("intake_text"),
            }
        )
    return outcomes


def _is_targeted_retry_payload(payload: dict | None) -> bool:
    """Return whether this job must preserve its parent review rows."""
    return bool(_target_course_urls_from_payload(payload))


def _record_selected_staging_outcome(
    failures: dict[str, str], result: Any, *, source_url: str | None,
) -> None:
    """Keep alert-only staging failures without changing legacy skip counters."""
    key = canonical_course_url_key(source_url or "")
    if not key:
        return
    reason = str(result.reason or "")
    # stage_course uses rejected: for deliberate URL/category/eligibility
    # gates and same-job duplicates. These are settled exclusions or existing
    # review rows, not failed persistence. Successful retries clear old failures.
    if result.saved or reason.startswith("rejected:"):
        failures.pop(key, None)
    else:
        failures[key] = reason[:500] or "staging failed without a reason"


async def _alert_failed_selected_course_recovery(
    db, *, job, uni_id: int, uni_name: str, scrape_url: str, summary: dict,
    staging_failures: dict[str, str] | None = None,
) -> None:
    """Alert on selected-course outcomes, never on their deliberately small scope.

    courseUrls/course_urls are the same bounded request scope used to bypass
    discovery. A courseReport label, fast mode, or retry source alone is not
    enough. Settled/excluded URLs are not proof of successful staging; use the
    existing error counters and terminal status instead of progress counts.
    """
    selected = _target_course_urls_from_payload(job.request_payload)
    if not selected or job.status == "stopped":
        return
    if (
        job.status not in {"failed", "failed_degraded"}
        and not summary.get("errors")
        and not summary.get("fetch_failed")
        and not staging_failures
    ):
        return
    report = (job.request_payload or {}).get("courseReport")
    diagnostic = {
        "scope": "selected_course_recovery",
        "scrape_url": scrape_url,
        "selected_count": len(selected),
        "candidates_found": int(summary.get("discovered_raw", summary.get("discovered", 0)) or 0),
        "staged": int(job.imported or 0),
        "errors": int(summary.get("errors", 0) or 0),
        "fetch_failed": int(summary.get("fetch_failed", 0) or 0),
        "status": job.status,
        "source_job_id": (
            report.get("source_job_id") if isinstance(report, dict) else None
        ) or (job.request_payload or {}).get("retrySourceJobId"),
    }
    if staging_failures:
        diagnostic["staging_failures"] = dict(staging_failures)
    try:
        await _persist_and_deliver_discovery_failure_alert(
            db, job=job, uni_id=uni_id, uni_name=uni_name,
            scrape_url=scrape_url,
            candidates_found=diagnostic["candidates_found"],
            diagnostic=diagnostic,
        )
    except Exception as exc:  # notification failure must not change recovery
        log.error("[TIER7] Failed to persist/deliver selected-course alert: %s", exc)


def _targeted_retry_all_filtered_diagnostic(
    *,
    selected_urls: list[str],
    retained_urls: list[str],
    extraction_urls: list[str] | None = None,
    resolved_urls: list[str] | None = None,
    retry_source_job_id: str | None = None,
    source_review_job_id: str | None = None,
) -> dict | None:
    """Describe a targeted retry that URL filters reduced to no work.

    A retry whose selected URLs are already represented by durable review rows
    is a successful no-op, not a filter failure. Classification must use the
    final extraction set: a retained URL can subsequently be removed by a
    resume checkpoint, leaving a different selected URL blocked by filters.
    """
    selected = list(dict.fromkeys(url for url in selected_urls if url))
    resolved_keys = {
        canonical_course_url_key(url)
        for url in (resolved_urls or [])
        if canonical_course_url_key(url)
    }
    selected_keys = {
        canonical_course_url_key(url)
        for url in selected
        if canonical_course_url_key(url)
    }
    # ``extraction_urls`` is the set left after resume checkpoint filtering.
    # Defaulting to retained URLs preserves callers which only classify an
    # all-filtered pre-resume result.
    extraction_keys = {
        canonical_course_url_key(url)
        for url in (
            retained_urls if extraction_urls is None else extraction_urls
        )
        if canonical_course_url_key(url)
    }
    retained_keys = {
        canonical_course_url_key(url)
        for url in retained_urls
        if canonical_course_url_key(url)
    }
    if not selected_keys or extraction_keys:
        return None

    # Route expansion can change URL identity. Only classify actual zero work,
    # and attribute rejection to the filter snapshot, not to later transforms.
    filtered_keys = selected_keys - retained_keys - resolved_keys
    if not filtered_keys:
        return None
    filtered_urls = [
        url for url in selected
        if canonical_course_url_key(url) in filtered_keys
    ]
    resolved_count = len(selected_keys & resolved_keys)
    source_review_job_id = source_review_job_id or retry_source_job_id
    message = (
        "No selected courses were processed; "
        f"{len(filtered_urls)} unresolved selected course "
        f"{'URL was' if len(filtered_urls) == 1 else 'URLs were'} rejected "
        "by URL filters."
    )
    return {
        "error_type": "targeted_retry_all_filtered",
        "message": message,
        "selected_count": len(selected),
        "filtered_count": len(filtered_urls),
        "resolved_count": resolved_count,
        "processed_count": 0,
        "selected_urls": selected,
        "filtered_urls": filtered_urls,
        "retry_source_job_id": retry_source_job_id,
        "source_review_job_id": source_review_job_id,
        "recovery_action": "report_official_course_urls",
        "next_action": (
            "Submit the exact official course URLs using the established "
            "reporting form."
        ),
    }


def _prior_targeted_retry_resolved_urls(
    discovered_config: dict | None,
) -> list[str]:
    """Return checkpoints that a later delivery may treat as resolved.

    Course-report completion checkpoints include eligibility exclusions.  A
    checkpoint's atomic exclusion provenance survives death before the final
    diagnostic. Also honor older completed deliveries' diagnostics.
    """
    config = discovered_config or {}
    metadata = config.get("autonomousVerification") or {}
    diagnostic = config.get("targeted_retry_diagnostic") or {}
    error_keys = {
        canonical_course_url_key(url)
        for url, outcome in (metadata.get("url_outcomes") or {}).items()
        if outcome == "error" and canonical_course_url_key(url)
    }
    filtered_keys = {
        canonical_course_url_key(url)
        for url in [
            *metadata.get("excluded_urls", []),
            *diagnostic.get("filtered_urls", []),
        ]
        if canonical_course_url_key(url)
    }
    return [
        url
        for url in metadata.get("completed_urls", [])
        if canonical_course_url_key(url) not in filtered_keys | error_keys
    ]


def _is_safe_restart_smoke_payload(payload: dict | None) -> bool:
    """Return whether this is the one-URL production restart smoke sample."""
    return bool(
        isinstance(payload, dict)
        and payload.get("safeRestartSmoke") is True
        and len(_target_course_urls_from_payload(payload)) == 1
    )


def _should_auto_discover_fee_page(
    *,
    has_fee_page: bool,
    has_links: bool,
    targeted_retry: bool,
) -> bool:
    """Targeted retries must not re-run course-sample discovery probes."""
    return not has_fee_page and has_links and not targeted_retry


def _inject_extra_course_urls(
    links: list[dict],
    extra_urls: list[str],
    *,
    targeted_retry: bool,
) -> tuple[int, int]:
    """Apply the YAML discovery override, never expanding a focused retry."""
    if targeted_retry:
        return 0, 0

    insert_pos = max(0, len(links) // 3)
    injected = 0
    moved = 0
    for extra_url in extra_urls:
        existing_idx = next(
            (i for i, item in enumerate(links) if item["url"] == extra_url), None
        )
        if existing_idx is not None:
            item = links.pop(existing_idx)
            adjusted_pos = (
                insert_pos
                if existing_idx >= insert_pos
                else max(0, insert_pos - 1)
            )
            links.insert(adjusted_pos, item)
            moved += 1
        else:
            links.insert(insert_pos, {"url": extra_url, "name": ""})
            injected += 1
    return injected, moved


_ARCHIVE_ONLY_PROVIDER_DEFAULTS: dict[str, object] = {
    "manchester_xml": None,
    "searchstax": None,
    "swiftype": None,
    "tafensw_api": None,
    "melbournepolytechnic_api": None,
    "ssr_prop_discovery": None,
    "lancaster_listing": False,
    "scrapy": None,
    "generic_search_api": None,
    "algolia": None,
    "vuw_api": None,
    "sruc_api": None,
    "seed_page_click_pagination": None,
    "elastic_api_bootstrap": None,
    "auto_api_discovery": False,
    "static_course_urls_file": None,
}


def _without_live_discovery_providers(uni_config):
    """Return an archive-only config immune to merged DB provider settings."""
    return uni_config.model_copy(
        update={
            "discovery": uni_config.discovery.model_copy(
                update=_ARCHIVE_ONLY_PROVIDER_DEFAULTS
            )
        }
    )


async def _discover_archive_only(
    *,
    scrape_url: str,
    discovery_config,
    max_courses: int,
    emit,
) -> list[dict]:
    """Run the sole external discovery provider allowed by archive-only mode."""
    from app.services.scraper.wayback_discover import wayback_discover

    return await wayback_discover(
        scrape_url,
        max_courses=max_courses,
        emit=emit,
        cdx_url_prefix=getattr(discovery_config, "wayback_cdx_prefix", None),
    )


async def run_scrape(db: AsyncSession, runtime_job_id: str) -> dict:
    """Fence autonomous children, including all their independent DB sessions."""
    from app.services.worker_fencing import (
        claim, ownership_scope, acknowledge_stop, OwnershipLost,
    )
    job = await db.get(ScrapeRuntimeJob, runtime_job_id)
    selective = bool(job and (job.request_payload or {}).get("selectiveRetry"))
    if not job or ("autonomousVerification" not in (job.request_payload or {}) and not selective):
        return await _run_scrape_entry(db, runtime_job_id)
    if job.status != "queued":
        await db.rollback()
        return {"ok": False, "reason": "already_claimed"}
    if selective and job.request_payload["selectiveRetry"].get("capacityRelease"):
        await db.rollback()
        return {"ok": False, "reason": "capacity_released"}
    owner = await claim(db, f"{'selective-retry' if selective else 'verification'}:{runtime_job_id}")
    if owner is None:
        await db.rollback()
        return {"ok": False, "reason": "already_claimed"}
    if selective:
        from copy import deepcopy
        # Refresh AFTER the claim's exclusive lock. A delayed initial delivery
        # may have read the queued row before the previous generation stopped.
        await db.refresh(job)
        policy = job.request_payload["selectiveRetry"]
        if policy.get("capacityGeneration") or policy.get("capacityRelease"):
            await db.rollback()
            return {"ok": False, "reason": "already_claimed"}
        # Bind accounting to the same durable claim as all network/staging work.
        # A legacy unbound child remains conservatively reserved until this
        # fenced execution has authoritatively stopped.
        if policy.get("capacityAccounting") == 1:
            payload = deepcopy(job.request_payload)
            payload["selectiveRetry"]["capacityGeneration"] = owner.generation
            job.request_payload = payload
    try:
        with ownership_scope(owner):
            return await _run_scrape_entry(db, runtime_job_id)
    except OwnershipLost:
        await db.rollback()
        return {"ok": False, "reason": "ownership_revoked"}
    finally:
        await acknowledge_stop(db, owner)


async def _run_scrape_entry(db: AsyncSession, runtime_job_id: str) -> dict:
    """Execute one scrape job.

    Note: ``db`` is used only for the job-lifecycle bookkeeping (running →
    completed/failed). Per-course staging uses a fresh AsyncSession from
    AsyncSessionLocal so we never share a session across coroutines.
    """
    from app.services.scraper.job_claim import claim_runtime_job

    # Atomic claim: only succeed if the job is still in 'queued' state.
    # Two Celery workers can both dequeue the same Celery task message when
    # Redis delivers it at-least-once (e.g. redelivery after an ack timeout).
    # Without this guard both workers set status='running' and run a full
    # duplicate scrape in parallel — producing duplicate scraped_courses rows
    # and duplicate log streams that confuse the UI.
    #
    # The UPDATE returns the claimed row. If it returns 0 rows the job was
    # already claimed by another worker (or cancelled) and we bail immediately.
    if not await claim_runtime_job(db, runtime_job_id):
        log.warning(
            "run_scrape: job %s already claimed or not queued — aborting duplicate run",
            runtime_job_id,
        )
        return {"ok": False, "reason": "already_claimed"}

    job = await db.get(ScrapeRuntimeJob, runtime_job_id)
    if not job:
        log.warning("run_scrape: no job %s", runtime_job_id)
        return {"ok": False, "reason": "job_not_found"}

    # Validate before any stale-row cleanup, discovery, or billable work.
    try:
        from app.services.selective_retry import validate_before_run
        await validate_before_run(db, job)
        full_review = prepare_full_catalogue_review(job)
        verification = await validate_verification(db, job)
    except ValueError as exc:
        job.status = "failed_degraded"
        job.error_message = str(exc)[:1000]
        job.completed_at = datetime.now(timezone.utc)
        from app.services.scraper.review_policy import persist_review_outcome
        persist_review_outcome(job, interrupted_by="ValueError")
        await db.commit()
        return {"ok": False, "reason": str(exc)}
    if verification:
        result = await run_bounded_verification(
            db, job, verification,
            lambda: _run_claimed_scrape(db, job, verification),
        )
        if (
            result.get("reason") in {"time_budget_exhausted", "gemini_primary_budget_exhausted"}
            and _is_targeted_retry_payload(job.request_payload)
        ):
            # The wrapper owns cancellation and authoritative row reconciliation.
            # Alert only AFTER it commits the exhausted outcome; the inner runner
            # cannot reliably distinguish its cancellation from an operator stop.
            await _alert_failed_selected_course_recovery(
                db, job=job, uni_id=job.university_id,
                uni_name=f"University {job.university_id}",
                scrape_url=job.url or "",
                summary={"discovered": job.total_found or 0},
            )
        return result
    if full_review:
        return await run_full_catalogue_review(
            db, job, lambda: _run_claimed_scrape(db, job),
        )
    return await _run_claimed_scrape(db, job)


async def _run_claimed_scrape(db: AsyncSession, job, _verification=None) -> dict:
    """Run the existing pipeline with optional internal isolation policy."""
    _full_review = prepare_full_catalogue_review(job)
    _preserve_review = bool(_verification) or _full_review or bool((job.request_payload or {}).get("selectiveRetry"))
    runtime_job_id = job.runtime_job_id
    # Start per-job Scrape.do call counter.  All coroutines spawned within
    # this job share the same mutable dict via ContextVar, so gather() batches
    # also contribute their counts without any explicit plumbing.
    from app.services.scraper.http_fetcher import (
        _challenge_job_counters as _challenge_cv,
        _scrape_do_job_counters as _sd_cv,
    )
    _sd_job_ctrs: dict = {"render": 0, "static": 0}
    _sd_cv.set(_sd_job_ctrs)
    _challenge_job_ctrs: dict = {"rejections": {}, "unresolved": {}}
    _challenge_cv.set(_challenge_job_ctrs)

    # Snapshot context — makes university_id + runtime_job_id available to
    # http_fetcher's _save_html_snapshot() without threading them through every
    # call in the pipeline.  Reset in the finally block at job end.
    from app.services.scraper.snapshot_context import (
        _snapshot_university_id as _snap_uid_cv,
        _snapshot_job_id as _snap_jid_cv,
    )
    _snap_uid_token = _snap_uid_cv.set(job.university_id)
    _snap_jid_token = _snap_jid_cv.set(runtime_job_id)

    _seq = [1]

    # ── Per-job emit buffer ───────────────────────────────────────────────────
    # Problem: _emit() opens one new DB connection per log line. Large
    # universities (Manchester ~934, Ulster ~987 courses) with ~67 emit
    # call-sites in single_course.py generate 60 000+ individual DB sessions
    # per run. At 16 concurrent extraction slots the SQLAlchemy pool
    # (size=20, overflow=10) exhausts → asyncio event loop stalls waiting for
    # a free connection → the scraper appears to "freeze".
    #
    # Fix: buffer rows in-memory; a background task bulk-inserts them every
    # _EMIT_FLUSH_INTERVAL seconds using ONE session per flush.  This converts
    # ~60 000 individual DB sessions → ~1 000 bulk-insert sessions per run.
    # Terminal events ("complete"/"error"/"stopped") and full buffers trigger
    # an immediate flush so the final status row is always persisted.
    _emit_buf: list[dict] = []
    _catalogue_inventory: list[dict] = []
    _catalogue_outcomes: dict[str, dict] = {}
    _application_coverage = None
    _emit_flush_lock = asyncio.Lock()
    _EMIT_FLUSH_INTERVAL: float = 0.8   # seconds between background flushes
    _EMIT_FLUSH_BATCH: int = 30         # also flush when buffer hits this size
    _emit_flush_stop = asyncio.Event()

    async def _flush_emit_buf() -> None:
        """Bulk-insert all buffered emit rows in a single DB round-trip."""
        async with _emit_flush_lock:
            if not _emit_buf:
                return
            rows = _emit_buf[:]
            from sqlalchemy import text as _sql_t
            from datetime import datetime as _dte, timezone as _tze
            now = _dte.now(_tze.utc)
            try:
                async with AsyncSessionLocal() as _edb:
                    await _edb.execute(
                        _sql_t(
                            "INSERT INTO scrape_runtime_logs "
                            "(runtime_job_id, sequence, event, payload, created_at) "
                            "VALUES (:rid, :seq, :ev, CAST(:pl AS jsonb), :ts)"
                        ),
                        [{"rid": r["rid"], "seq": r["seq"], "ev": r["ev"],
                          "pl": r["pl"], "ts": now} for r in rows],
                    )
                    await _edb.commit()
                    # Do not discard evidence until the transaction commits.
                    # Cancellation rolls back the transaction and leaves these
                    # rows available for the final drain. Keep concurrent
                    # flushes serialized, but preserve newly appended rows.
                    del _emit_buf[:len(rows)]
            except Exception as _efx:  # noqa: BLE001
                log.warning("emit buffer flush failed (%d rows): %s", len(rows), _efx)

    async def _emit_flush_loop() -> None:
        """Background task: drain emit buffer every _EMIT_FLUSH_INTERVAL seconds."""
        while not _emit_flush_stop.is_set():
            await asyncio.sleep(_EMIT_FLUSH_INTERVAL)
            await _flush_emit_buf()
        await _flush_emit_buf()  # final drain after stop signal

    _emit_flush_task = asyncio.create_task(_emit_flush_loop())

    async def emit(event: str, message: str, **kw):
        _url = kw.get("url")
        _kind = kw.get("kind") or event
        if _url and _kind in {"staged", "skipped", "extract_error", "stage_error", "sweep_recovered"}:
            _outcome = ("staged" if _kind in {"staged", "sweep_recovered"}
                        else "skipped" if _kind == "skipped" else "error")
            _catalogue_outcomes[str(_url).rstrip("/")] = {
                "outcome": _outcome, "reason": kw.get("reason") or _outcome,
                "reason_codes": kw.get("reason_codes", []),
                "eligibility_verified": _outcome == "staged",
            }
            if kw.get("bucket") in {"held", "excluded"}:
                _catalogue_outcomes[str(_url).rstrip("/")]["outcome"] = kw["bucket"]
        # Allocate the sequence number BEFORE awaiting — asyncio is cooperatively
        # scheduled so this read-then-increment is atomic between awaits.
        seq = _seq[0]
        _seq[0] += 1
        # Bug E: derive a UI-facing colour bucket from the message prefix
        # unless the caller passed an explicit ``level`` (which always wins).
        if "level" not in kw:
            kw["level"] = infer_log_level(message)
        import json as _json_e
        p: dict = {"message": message}
        p.update(kw)
        _emit_buf.append({
            "rid": runtime_job_id, "seq": seq, "ev": event,
            "pl": _json_e.dumps(p),
        })
        # Flush immediately on terminal events or when the buffer is full.
        # Background loop handles routine flushing for in-progress messages.
        if event in ("done", "complete", "error", "stopped") or len(_emit_buf) >= _EMIT_FLUSH_BATCH:
            await _flush_emit_buf()

    from app.release_info import get_release_revision

    _release_revision = get_release_revision()
    _targeted_retry = _is_targeted_retry_payload(job.request_payload)
    _safe_restart_smoke = _is_safe_restart_smoke_payload(job.request_payload)
    _targeted_retry_filter_diagnostic: dict | None = None
    _targeted_retry_url_filter_retained_urls: list[str] = []
    _targeted_retry_resolved_urls: list[str] = []
    # Current-run filter checkpoints acknowledge exclusions, not prior work.
    # Keep the pre-run checkpoint set separate for zero-work classification.
    _prior_report_completed_urls = _prior_targeted_retry_resolved_urls(
        job.discovered_config
    )

    summary = {"discovered": 0, "staged": 0, "skipped": 0, "errors": 0, "fetch_failed": 0}
    _sit_staged_links: list[dict] = []
    # Track why courses were skipped: {guard_name: count}
    skip_reasons: dict[str, int] = {}
    # Sample URLs+names per skip reason (capped at 10 per reason) for diagnostics.
    # Populated only for category_landing_page_* sub-reasons so operators can
    # see exactly which pages were rejected and why without reading raw logs.
    skip_reason_samples: dict[str, list[dict]] = {}

    # Stop signalling: shared list-of-bool (mutable across closures) plus a
    # background poller that watches scrape_runtime_jobs.stop_requested. The
    # API endpoint POST /api/scrape/stop/{jobId} (and its alias) flips that
    # column; without this poller the worker never noticed and "Stop Scrape"
    # silently did nothing past flipping a DB flag.
    stop_flag: list[bool] = [False]
    # Circuit-breaker for Scrape.do 401 (token invalid / credits exhausted).
    # When the first ScrapedoAccountError is caught in the per-course loop,
    # this flag is set so all remaining queued coroutines short-circuit
    # immediately rather than each making a doomed fetch and failing one by one.
    scrape_do_dead_flag: list[bool] = [False]
    stop_poll_task = asyncio.create_task(_stop_poller(runtime_job_id, stop_flag))
    # Dedicated heartbeat pulser — see ``_heartbeat_pulser`` docstring.
    # Spans extract + stage phases so /active never reaps a still-working
    # job just because the orchestrator's main session hasn't committed.
    heartbeat_task = asyncio.create_task(_heartbeat_pulser(runtime_job_id, stop_flag))

    # Per-university Redis lock state — initialised here so the finally
    # block can always reference them regardless of where we exit.
    _uni_lock_redis: Any | None = None
    _uni_lock_key: str | None = None
    _uni_lock_acquired: bool = False
    from app.services.worker_fencing import current_owner
    from app.services.scraper import fenced_redis_locks
    _worker_owner = current_owner.get()

    # Task #229: global concurrency slot state (fleet-wide cap on simultaneous
    # scrapes so the shared Scrape.do/Gemini accounts aren't overrun).  Disabled
    # when settings.max_concurrent_scrapes <= 0.
    _global_slot_redis: Any | None = None
    _global_slot_acquired: bool = False
    _GLOBAL_SLOT_KEY = "scrape:active_runs"
    # Must exist before any early stop path can call _finalize_stopped().
    _resume_already_staged = 0
    _resume_processed_offset = 0
    _same_job_resume_staged = 0
    _bypassed_resume_course_ids: list[int] = []
    _selected_staging_failures: dict[str, str] = {}
    # Exception-path alerts may run before the university lookup succeeds.
    uni_id = job.university_id
    uni_name = f"University {uni_id}"
    scrape_url = ""

    async def _finalize_stopped() -> dict:
        """Mark the job as user-stopped and emit a terminal log row."""
        log.info("Scrape %s stopped by user request", runtime_job_id)
        await emit(
            "status",
            "Stopped by user — no further courses will be processed",
            phase="complete",
            kind="stopped",
            level="warn",
        )
        _stopped_total = _cumulative_imported(summary, _resume_already_staged)
        await emit(
            "done",
            f"══ STOPPED ══ Found:{summary.get('discovered', 0)} | "
            f"Staged:{_stopped_total} | "
            f"Skipped:{summary.get('skipped', 0)} | "
            f"Errors:{summary.get('errors', 0)}",
            phase="complete",
            totalFound=summary.get("discovered", 0),
            imported=_stopped_total,
            skipped=summary.get("skipped", 0),
            errors=summary.get("errors", 0),
            skip_reasons=skip_reasons,
            level="warn",
        )
        job.status = "stopped"
        job.total_found = summary.get("discovered", 0)
        job.imported = _stopped_total
        job.skipped = summary.get("skipped", 0)
        job.errors = summary.get("errors", 0)
        job.completed_at = datetime.now(timezone.utc)
        await db.commit()
        return {"ok": True, "stopped": True, **summary}

    try:
        # All awaits after background-task creation live inside this try/finally
        # so the verification deadline also cleans up during early setup.
        await emit(
            "status",
            "Worker claimed queued scrape job "
            f"(job_id={runtime_job_id}, release_revision={_release_revision})",
            phase="queue", release_revision=_release_revision,
        )
        if _preserve_review or _targeted_retry:
            await emit(
                "status",
                "Verification: preserved all existing review rows; fresh extraction"
                if _preserve_review else
                "Targeted retry: preserved pending review rows from the source job",
                phase="cleanup", cleared=0,
                kind="verification_preserve_review" if _preserve_review
                else "targeted_retry_preserve_review",
            )
        else:
            try:
                cleared = await _clear_stale_dedup(
                    db, job.university_id, current_job_id=runtime_job_id
                )
                await emit(
                    "status",
                    f"Cleared {cleared} orphan pending scraped_courses rows "
                    f"(>{_STALE_DEDUP_MINUTES}m old) for university {job.university_id}",
                    phase="cleanup", cleared=cleared,
                    window_minutes=_STALE_DEDUP_MINUTES,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("stale dedup cleanup failed for uni %s: %s", job.university_id, exc)
                await emit(
                    "status", f"Stale-dedup cleanup failed (continuing): {exc}",
                    phase="cleanup", error=str(exc)[:200],
                )
        # ── Per-university Redis distributed lock ────────────────────────────
        # Prevents multiple Celery workers from scraping the same university
        # concurrently.  This can happen because:
        #   • task_acks_late=True keeps the Celery message unacked until the
        #     task returns; a Redis blip or a Node-reaper status reset (queued
        #     → running) can let a second worker claim a different job_id for
        #     the same university and both clear the DB atomic-claim guard.
        #   • The user may submit while a previous job is still running.
        # Strategy: SET NX (only if not exists) with a 4-hour TTL that matches
        # the Celery soft-time-limit ceiling.  The lock value is the job_id so
        # the rightful holder can identify and release it.  If Redis is
        # unavailable we fail open (allow the scrape to proceed unlocked) so a
        # Redis outage never blocks ordinary scraping entirely. Autonomous
        # verification instead uses a generation sidecar and fails closed;
        # only proven revoked lineage can refresh its same-job predecessor.
        _uni_lock_key = f"scrape:uni_lock:{job.university_id}"
        try:
            import redis.asyncio as _aioredis
            _uni_lock_redis = _aioredis.from_url(
                settings.redis_url, decode_responses=True, socket_timeout=3
            )
            if _worker_owner:
                _uni_lock_acquired = await fenced_redis_locks.acquire_university_lock(
                    db, _uni_lock_redis, _uni_lock_key, runtime_job_id,
                )
            else:
                _uni_lock_acquired = bool(
                    await _uni_lock_redis.set(
                        _uni_lock_key, runtime_job_id, nx=True, ex=14400
                    )
                )
        except Exception as _lock_err:  # noqa: BLE001
            if _worker_owner:
                raise  # Autonomous executions must not bypass generation CAS.
            log.warning(
                "Could not connect to Redis for uni lock (failing open): %s", _lock_err
            )
            _uni_lock_acquired = True  # fail open — allow the scrape

        if not _uni_lock_acquired:
            _holder = "unknown"
            try:
                if _uni_lock_redis is not None:
                    _holder = (await _uni_lock_redis.get(_uni_lock_key)) or "unknown"
            except Exception:  # noqa: BLE001
                pass

            # ── Stale-lock detection ─────────────────────────────────────────
            # If the job that holds the lock is no longer active in the DB
            # (completed, stopped, failed, etc.) the lock is stale — steal it
            # so the new scrape can proceed rather than being falsely blocked.
            _lock_is_stale = False
            if not _worker_owner and _holder != "unknown" and _uni_lock_redis is not None:
                try:
                    _holder_row = await db.execute(
                        _sql_text(
                            "SELECT status FROM scrape_runtime_jobs "
                            "WHERE runtime_job_id = :jid"
                        ),
                        {"jid": _holder},
                    )
                    _holder_status = _holder_row.scalar()
                    if (
                        _holder_status not in (None, "running", "queued")
                        and not await _uni_lock_redis.get(_uni_lock_key + ":generation")
                    ):
                        _lock_is_stale = True
                        log.warning(
                            "Uni lock %s held by %s has status=%s — "
                            "treating as stale, stealing lock for %s",
                            _uni_lock_key, _holder, _holder_status, runtime_job_id,
                        )
                except Exception as _check_err:  # noqa: BLE001
                    log.warning("Could not verify holder job status: %s", _check_err)

            if _lock_is_stale:
                try:
                    _uni_lock_acquired = await fenced_redis_locks.replace_legacy_university_lock(
                        _uni_lock_redis, _uni_lock_key, _holder, runtime_job_id,
                    )
                except Exception as _steal_err:  # noqa: BLE001
                    log.warning("Could not steal stale lock: %s", _steal_err)
                    _uni_lock_acquired = True  # fail open

            if not _uni_lock_acquired:
                log.warning(
                    "University %d already being scraped (lock held by %s) — "
                    "aborting duplicate job %s",
                    job.university_id, _holder, runtime_job_id,
                )
                await emit(
                    "status",
                    f"Duplicate scrape aborted — university {job.university_id} "
                    f"is already being scraped by job {_holder}",
                    phase="queue",
                    level="warn",
                )
                await db.execute(
                    _sql_text(
                        "UPDATE scrape_runtime_jobs "
                        "SET status = 'stopped', completed_at = NOW(), "
                        "error_message = 'Aborted: another scrape for this university "
                        "is already running' "
                        "WHERE runtime_job_id = :jid AND status = 'running'"
                    ),
                    {"jid": runtime_job_id},
                )
                await db.commit()
                return {"ok": False, "reason": "concurrent_university_scrape"}

        # ── Task #229: fleet-wide concurrency cap ────────────────────────────
        # The 8 Celery prefork workers share ONE Scrape.do account and ONE
        # Gemini quota.  When too many large scrapes run at once they collude to
        # storm those shared accounts with 429s.  A global slot counter (Redis
        # ZSET of active run-ids, scored by start time) caps the number of
        # simultaneous scrapes.  Stale entries (older than the hard ceiling) are
        # swept on each acquire so a crashed worker never permanently leaks a
        # slot.  Disabled when max_concurrent_scrapes <= 0; fail-open on any
        # Redis error.  Because the resume checkpoint makes re-runs cheap, an
        # over-cap job is safely aborted (operator/beat can re-trigger; it will
        # resume) rather than risk corrupting the requeue machinery.
        _max_concurrent = settings.max_concurrent_scrapes
        if _max_concurrent and _max_concurrent > 0:
            try:
                import redis.asyncio as _aioredis
                _global_slot_redis = _aioredis.from_url(
                    settings.redis_url, decode_responses=True, socket_timeout=3
                )
                _now_ts = datetime.now(timezone.utc).timestamp()
                _stale_before = _now_ts - float(settings.scrape_task_hard_time_limit_s)
                # Atomic acquire: sweep crashed/leaked slots, count current
                # holders, and claim a slot — all in one Redis round-trip so two
                # workers starting simultaneously can never both pass a stale
                # check-then-add and exceed the cap.  Returns -1 on success, or
                # the current active count when the cap is already reached.
                if _worker_owner:
                    # A dead predecessor already occupies this deterministic
                    # member. Adopt it before testing the cap, rather than
                    # incorrectly counting our own recovered job against us.
                    _owned_slot = await fenced_redis_locks.acquire_global_slot(
                        db, _global_slot_redis, _GLOBAL_SLOT_KEY, runtime_job_id,
                        now=_now_ts, limit=_max_concurrent,
                    )
                    _slot_res = -1 if _owned_slot else await _global_slot_redis.zcard(_GLOBAL_SLOT_KEY)
                else:
                    _slot_res = await fenced_redis_locks.acquire_legacy_global_slot(
                        _global_slot_redis, _GLOBAL_SLOT_KEY, runtime_job_id,
                        now=_now_ts, stale_before=_stale_before, limit=_max_concurrent,
                    )
                _active = int(_slot_res)
                if _active >= 0:
                    log.warning(
                        "Global scrape slot cap reached (%d/%d active) — "
                        "deferring job %s (will resume on re-trigger)",
                        _active, _max_concurrent, runtime_job_id,
                    )
                    await emit(
                        "status",
                        f"Deferred — {_active} scrapes already running "
                        f"(max {_max_concurrent}). Re-trigger to resume.",
                        phase="queue",
                        level="warn",
                    )
                    await db.execute(
                        _sql_text(
                            "UPDATE scrape_runtime_jobs "
                            "SET status = 'stopped', completed_at = NOW(), "
                            "error_message = 'Deferred: global scrape "
                            "concurrency cap reached' "
                            "WHERE runtime_job_id = :jid AND status = 'running'"
                        ),
                        {"jid": runtime_job_id},
                    )
                    await db.commit()
                    return {"ok": False, "reason": "max_concurrent_scrapes"}
                # _slot_res == -1 → the Lua script already claimed our slot.
                _global_slot_acquired = True
            except Exception as _slot_err:  # noqa: BLE001 — fail open
                if _worker_owner:
                    raise
                log.warning(
                    "Global slot check failed (failing open): %s", _slot_err
                )
                _global_slot_acquired = False

        # ── Snapshot uni fields to plain locals ──────────────────────────────
        # The session will be used by other coroutines during gather() and we
        # must NOT touch `uni` after that point.
        uni = (
            await db.execute(select(University).where(University.id == job.university_id))
        ).scalar_one_or_none()
        if not uni:
            raise RuntimeError("University not found")
        uni_id = uni.id
        uni_name = uni.name
        uni_country = uni.country
        uni_scrape_url = uni.scrape_url or ""
        uni_scrape_config = dict(uni.scrape_config) if uni.scrape_config else None
        # Use the URL captured on the job at API time, fall back to uni snapshot.
        scrape_url = (job.url or "").strip() or uni_scrape_url.strip()
        if not scrape_url:
            raise RuntimeError("University missing scrape_url")

        # ── Week-1: Load per-university config and set contextvar ─────────────
        # The UniConfig is built from:
        #   defaults.yaml → DB scrape_config translation → per-uni YAML
        # The contextvar is set here and available to all coroutines for the
        # duration of this job.  No extractor reads it yet (Week 1 is pure
        # infrastructure / no behaviour change).  Week-2 migrations will wire
        # it into discovery, fee extraction, english extraction, and filters.
        from urllib.parse import urlparse as _urlparse_cfg
        from pathlib import Path as _Path_cfg
        from app.services.scraper.config import get_config_for_host, set_uni_config
        _cfg_host = (_urlparse_cfg(scrape_url).netloc or "").lower()
        _uni_cfg = get_config_for_host(
            hostname=_cfg_host,
            name=uni_name,
            scrape_url=scrape_url,
            university_id=uni_id,
            db_scrape_config=uni_scrape_config,
        )
        set_uni_config(_uni_cfg)
        # Preserve the filter configuration that was actually used by this
        # run. Diagnostics must not silently substitute a newer admin/YAML
        # config when an operator edits the university while a scrape is in
        # flight (the generic portal recovery case).
        _filter_config_snapshot = {
            "allow_url_patterns": list(_uni_cfg.discovery.allow_url_patterns or []),
            "must_contain": list(_uni_cfg.discovery.must_contain or []),
            "block_url_patterns": list(_uni_cfg.discovery.block_url_patterns or []),
            "course_detail_url_patterns": list(
                _uni_cfg.discovery.course_detail_url_patterns or []
            ),
        }
        _start_dc = dict(job.discovered_config or {})
        _start_dc["filter_config"] = _filter_config_snapshot
        job.discovered_config = _start_dc
        await db.commit()
        # Task #233: start a fresh per-run browser-only tally (see
        # per_course_browser.reset_browser_only_hosts).  Reset here — at run
        # start, alongside set_uni_config — so a prior run on the same Celery
        # worker cannot carry stale "confirmed browser-only" state into this run.
        from app.services.scraper.per_course_browser import reset_browser_only_hosts as _reset_browser_only
        _reset_browser_only()
        from app.services.skip_counters import reset_skip_counters as _reset_skip_counters
        _reset_skip_counters()
        from app.services.scraper.metrics import reset_run_event_metrics as _reset_run_event_metrics
        _reset_run_event_metrics()
        from app.services.html_compaction_counters import (
            reset_html_compaction_stats as _reset_html_compaction_stats,
        )
        _reset_html_compaction_stats()
        _cfg_id_filename = f"{_uni_cfg.slug}_{uni_id}.yaml"
        _cfg_id_path = (
            _Path_cfg(__file__).resolve().parents[3]
            / "scraper_config"
            / "unis"
            / _cfg_id_filename
        )
        _cfg_yaml_filename = (
            _cfg_id_filename if _cfg_id_path.exists() else f"{_uni_cfg.slug}.yaml"
        )
        log.info(
            "UniConfig loaded: slug=%r yaml_file=%r always_browser=%r always_sitemap=%r stealth=%r",
            _uni_cfg.slug,
            f"scraper_config/unis/{_cfg_yaml_filename}",
            _uni_cfg.discovery.always_browser_discover,
            _uni_cfg.discovery.always_sitemap_supplement,
            getattr(_uni_cfg.discovery, "use_stealth_browser", False),
        )
        # ── Log active auto_config so scrape runs are traceable ───────────────
        _ac_strategy = "unknown"  # initialise before conditional so CASCADE can always read it
        _ac_ladder: list[str] = []
        _ac_ext_rules: dict | None = None  # Phase-2 extraction rules (Stage 0)
        if uni_scrape_config and uni_scrape_config.get("auto_config"):
            _ac = uni_scrape_config["auto_config"]
            _ac_strategy = _ac.get("_strategy", "unknown")
            _ac_ext_rules = _ac.get("extraction_rules") or None
            _ac_disc = _ac.get("discovery") or {}
            log.info(
                "[AUTO_CONFIG] Active for uni_id=%s slug=%r strategy=%r "
                "sitemap=%r patterns=%s stealth=%s always_sitemap=%s",
                uni_id, _uni_cfg.slug, _ac_strategy,
                str(_ac_disc.get("sitemap_url", ""))[:80] or None,
                _ac_disc.get("allow_url_patterns", [])[:5],
                _ac_disc.get("use_stealth_browser", False),
                _ac_disc.get("always_sitemap_supplement", False),
            )
        # ─────────────────────────────────────────────────────────────────────

        max_pages = 12 if job.fast_mode else 25
        max_courses = 20 if job.fast_mode else _MAX_COURSES_PER_JOB
        # Per-university overrides for BFS page/course budgets.
        from urllib.parse import urlparse as _urlparse_mp
        _scrape_host = (_urlparse_mp(scrape_url).netloc or "").lower()
        if not job.fast_mode:
            # UOW has ~62 listing pages — raise the BFS page budget so all
            # pre-seeded pagination URLs (?page=N) can be visited in one pass.
            if _scrape_host in ("www.uow.edu.au", "uow.edu.au"):
                max_pages = 80
            # Flinders listing puts pure Masters after position 255; add the
            # postgraduate seed and raise the course cap to capture all ~250
            # eligible courses (bachelors + masters + combined programs).
            if _scrape_host in ("www.flinders.edu.au", "flinders.edu.au"):
                max_courses = 400
            # UniSQ: raise BFS page budget so the pre-seeded international
            # listing pages (?studentType=international) are all visited within
            # one pass and the full course catalogue is harvested.
            if _scrape_host in ("www.unisq.edu.au", "unisq.edu.au"):
                max_pages = 60
            # Federation: sitemap publishes ~223 /courses/ URLs (kept for
            # historical reference; the 250 hardcode is now below the default
            # 500 cap and is effectively a no-op, but left for documentation).
            if _scrape_host in ("www.federation.edu.au", "federation.edu.au"):
                max_courses = 250
            # Per-uni YAML override (`discovery.max_candidates`) — used for
            # large catalogues with year-variant URLs or many facet pages whose
            # allow_url_patterns-matching URL count exceeds the default 500 cap.
            try:
                _yaml_cap = getattr(_uni_cfg.discovery, "max_candidates", None)
                if _yaml_cap and int(_yaml_cap) > max_courses:
                    max_courses = int(_yaml_cap)
            except Exception:  # noqa: BLE001
                pass
            # Per-uni YAML override (`discovery.bfs_page_budget`) — used
            # for sites with many listing pages (UOW pagination, La Trobe
            # category subtrees) where the default 25-page BFS budget runs
            # out before reaching all faculty index pages. Honoured here
            # alongside the hardcoded UOW/UniSQ overrides above so newly-
            # onboarded unis can opt in via YAML without a code change.
            try:
                _yaml_pb = getattr(_uni_cfg.discovery, "bfs_page_budget", None)
                if _yaml_pb is not None:
                    max_pages = int(_yaml_pb)
            except Exception:  # noqa: BLE001
                pass
        # Apply the internal bound AFTER every university/YAML override.
        if _full_review:
            # Discovery APIs accept integer bounds. Remove the runtime sample/
            # catalogue truncation while retaining crawl/time/provider guards.
            import sys
            max_courses = sys.maxsize
        if _verification:
            max_courses = min(max_courses, _verification.max_courses)
        # C4 (fetch-layer brief): per-phase wall-clock marks for the ══ DONE ══
        # summary line — Discovery / Extraction / Sweep / Staging.  The 30-min
        # budget can't be managed without seeing where the time goes.
        _ph_marks: dict[str, float] = {"disc_start": time.monotonic()}
        _target_course_urls = _target_course_urls_from_payload(job.request_payload)
        if _targeted_retry:
            log.info(
                "Targeted retry for %s selected course URL(s) (fast_mode=%s)",
                len(_target_course_urls), job.fast_mode,
            )
            await emit(
                "status",
                f"[TARGETED RETRY] retrying {len(_target_course_urls)} selected course URL(s) without discovery",
                phase="discover",
                kind="targeted_retry",
                count=len(_target_course_urls),
                retry_source_job_id=(job.request_payload or {}).get("retrySourceJobId"),
            )
        else:
            log.info("Discovering course links from %s (fast_mode=%s)", scrape_url, job.fast_mode)
            await emit("status", f"Fetching {scrape_url}...", phase="fetch")
            await emit("status", "Discovering candidate course pages...", phase="discover")

        # CSU international listing is a React SPA — plain HTTP returns 0 links
        # and the sitemap only has domestic /courses/ URLs.  Use Playwright to
        # render the listing page and extract /international/courses/<slug> links
        # before falling back to the normal BFS discovery.
        # Bug 7: collect fee-page URLs that discovery blocked (they are real fee
        # pages, just not course pages — we want to send them to the central fee
        # parser later instead of discarding them).
        _discover_blocked_fee_urls: list[str] = []
        links: list[dict] = [
            {"url": url, "name": "Targeted retry"}
            for url in _target_course_urls
        ]
        # True only while ``links`` is the successful result of a provider that
        # already proved each record is a course. Configuration presence alone
        # is insufficient: disabled providers and targeted retries still need
        # their normal URL gates.
        _provider_owns_current_links = False
        _archive_only = bool(
            not _targeted_retry
            and getattr(_uni_cfg.discovery, "archive_only", False)
        )
        _archive_wayback_done = False
        if _archive_only:
            # Archive-only is an ordering guarantee, not just a transport hint.
            # Clear every schema-backed discovery provider that a stale DB
            # auto-config may have merged before the id-specific YAML. Raw
            # recipe/_api_provider paths are gated explicitly below.
            _uni_cfg = _without_live_discovery_providers(_uni_cfg)
            set_uni_config(_uni_cfg)

        # Read browser-first flag early so we can skip BFS when configured.
        # When always_browser_discover=True, the browser discovery step below
        # covers all faculties (including Cloudflare-protected ones) via
        # _HOST_EXTRA_SEEDS.  Running BFS first on a CF-protected domain burns
        # time, triggers sitemap + 7 alt-path probes that all fail, and may
        # extend the Cloudflare rate-limit window — all for zero gain since
        # browser discovery subsumes the BFS result set.
        _always_browser, _skip_browser_discovery = _browser_discovery_policy(
            _uni_cfg.discovery
        )
        if _targeted_retry:
            _always_browser = False
        try:
            from urllib.parse import urlparse as _urlparse
            _discovery_hostname = (_urlparse(scrape_url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            _discovery_hostname = ""
        _is_mq_host = _discovery_hostname in {"mq.edu.au", "www.mq.edu.au"}

        # ── C1 (fetch-layer brief): 7-day discovery URL cache ────────────────
        # A fresh discovery pass (BFS crawl + sitemap probes + browser + Wayback)
        # costs 2-5 minutes and dozens of Scrape.do calls, yet a university's
        # course-URL list barely changes week to week.  When a cache row exists,
        # is younger than 7 days, and holds >= 5 links, pre-seed `links` from it:
        # every pre-BFS provider and the BFS itself is gated on `if not links`,
        # so they are all skipped naturally; browser discovery is disabled via
        # _always_browser=False and the Wayback supplement checks _disc_cache_hit.
        # Bypassed when: the run was started with forceDiscovery=true, or the
        # uni uses a SearchStax provider (its link dicts embed large prebuilt
        # payloads that must never be served stale — and the provider is a
        # single fast Solr call anyway), or the uni uses generic_search_api
        # (a single fast API call replaces BFS entirely; serving stale BFS
        # links from cache defeats the purpose of the YAML provider).
        # Read errors fail open to normal discovery.  Post-discovery filters
        # (must_contain, allow/block patterns, year-dedup) still run on
        # cached links as usual.
        _disc_cache_hit = False
        _c1_rp = job.request_payload or {}
        _c1_force = bool(_c1_rp.get("forceDiscovery") or _c1_rp.get("force_discovery"))
        from app.services.scraper.discovery_cache_scope import (
            DISCOVERY_CACHE_SCOPE_VERSION as _DISCOVERY_CACHE_SCOPE_VERSION,
            discovery_cache_coverage_sufficient as _discovery_cache_coverage_sufficient,
            discovery_cache_scope_key as _discovery_cache_scope_key,
        )
        _c1_scope_key: str | None = None
        try:
            _c1_scope_key = _discovery_cache_scope_key(
                scrape_url=scrape_url,
                discovery_config=_uni_cfg.discovery,
                recipe=(uni_scrape_config or {}).get("recipe") or {},
            )
        except Exception as _c1_scope_exc:  # noqa: BLE001 — cache is optional
            log.warning(
                "[DISCOVER] cache scope fingerprint failed (cache disabled, "
                "full discovery continues): %s",
                _c1_scope_exc,
            )
        _c1_expected_min = getattr(
            _uni_cfg.discovery,
            "expected_min_courses",
            None,
        )
        _c1_has_api_provider = (
            getattr(_uni_cfg.discovery, "searchstax", None) is not None
            or getattr(_uni_cfg.discovery, "generic_search_api", None) is not None
            or getattr(_uni_cfg.discovery, "algolia", None) is not None
            or getattr(_uni_cfg.discovery, "tafensw_api", None) is not None
            or getattr(_uni_cfg.discovery, "melbournepolytechnic_api", None) is not None
            or _is_mq_host
        )
        if (
            not _targeted_retry
            and not _archive_only
            and not _c1_force
            and not _c1_has_api_provider
            and _c1_scope_key
        ):
            try:
                from app.models import DiscoveryUrlCache as _DUC
                _c1_row = await db.get(_DUC, uni_id)
                if _c1_row is not None and _c1_row.links:
                    _c1_meta = next(
                        (
                            _lk for _lk in _c1_row.links
                            if isinstance(_lk, dict) and _lk.get("cache_meta")
                        ),
                        None,
                    )
                    _c1_age_s = (
                        datetime.now(timezone.utc) - _c1_row.discovered_at
                    ).total_seconds()
                    _c1_age_d = _c1_age_s / 86400.0
                    # Rows persist two entry kinds: course links, and BFS-blocked
                    # fee-page URLs (marked fee_page=True) so the Bug-7 central-
                    # fee-page fallback still works on cached runs where BFS is
                    # skipped. Cache coverage counts COURSE links only and uses
                    # max(5, discovery.expected_min_courses).
                    _c1_course = [
                        dict(_lk) for _lk in _c1_row.links
                        if (
                            isinstance(_lk, dict)
                            and _lk.get("url")
                            and not _lk.get("fee_page")
                            and not _lk.get("cache_meta")
                        )
                    ]
                    _c1_scope_matches = bool(
                        _c1_meta
                        and _c1_meta.get("scope_version") == _DISCOVERY_CACHE_SCOPE_VERSION
                        and _c1_meta.get("scope_key") == _c1_scope_key
                    )
                    from app.services.scraper.discovery_cache_scope import reusable_course_count
                    _c1_coverage_ok = _discovery_cache_coverage_sufficient(
                        course_count=reusable_course_count(_c1_course),
                        expected_min_courses=_c1_expected_min,
                    )
                    if (
                        _c1_scope_matches
                        and _c1_age_d < 7.0
                        and _c1_coverage_ok
                    ):
                        links = _c1_course
                        _discover_blocked_fee_urls.extend(
                            _lk["url"] for _lk in _c1_row.links
                            if (
                                isinstance(_lk, dict)
                                and _lk.get("url")
                                and _lk.get("fee_page")
                            )
                        )
                        _c1_wayback_timestamps = (
                            _c1_meta.get("wayback_timestamps") or {}
                        )
                        if _c1_wayback_timestamps:
                            from app.services.scraper.http_fetcher import (
                                set_wayback_timestamps as _restore_wayback_timestamps,
                            )
                            _restore_wayback_timestamps(_c1_wayback_timestamps)
                            log.info(
                                "[DISCOVER] restored %d cached Wayback timestamps",
                                len(_c1_wayback_timestamps),
                            )
                        elif getattr(_uni_cfg.discovery, "use_wayback", False):
                            # Legacy URL-cache rows predate timestamp persistence.
                            # One wildcard CDX query restores every timestamp at
                            # once; without it, each rendered-fetch failure pays
                            # for an individual archive lookup during extraction.
                            from app.services.scraper.wayback_discover import (
                                wayback_discover as _preload_wayback_timestamps,
                            )
                            from app.services.scraper.http_fetcher import (
                                export_wayback_timestamps as _export_wayback_timestamps,
                            )
                            await _preload_wayback_timestamps(
                                scrape_url,
                                max_courses=5,
                                emit=emit,
                                cdx_url_prefix=getattr(
                                    _uni_cfg.discovery,
                                    "wayback_cdx_prefix",
                                    None,
                                ),
                            )
                            _c1_wayback_timestamps = _export_wayback_timestamps()
                            if _c1_wayback_timestamps:
                                _updated_meta = dict(_c1_meta)
                                _updated_meta["wayback_timestamps"] = (
                                    _c1_wayback_timestamps
                                )
                                _c1_row.links = [
                                    (
                                        _updated_meta
                                        if isinstance(_lk, dict)
                                        and _lk.get("cache_meta")
                                        else _lk
                                    )
                                    for _lk in _c1_row.links
                                ]
                                await db.commit()
                                log.info(
                                    "[DISCOVER] preloaded and backfilled %d "
                                    "Wayback timestamps into legacy cache row",
                                    len(_c1_wayback_timestamps),
                                )
                        _disc_cache_hit = True
                        _always_browser = False
                        log.info(
                            "[DISCOVER] cache hit — %d URLs, age %.1fd",
                            len(links), _c1_age_d,
                        )
                        await emit(
                            "status",
                            f"[DISCOVER] cache hit — {len(links)} URLs, age "
                            f"{_c1_age_d:.1f}d (start with forceDiscovery=true "
                            f"to re-crawl)",
                            phase="discover",
                            kind="discovery_cache_hit",
                            count=len(links),
                            age_days=round(_c1_age_d, 1),
                        )
                    elif not _c1_scope_matches:
                        _c1_cached_scope = (
                            "legacy/unscoped"
                            if not _c1_meta
                            else "different start URL or discovery config"
                        )
                        log.info(
                            "[DISCOVER] cache scope mismatch (%s) — full discovery",
                            _c1_cached_scope,
                        )
                        await emit(
                            "status",
                            f"[DISCOVER] cache ignored — {_c1_cached_scope}; "
                            "running full discovery",
                            phase="discover",
                            kind="discovery_cache_scope_miss",
                        )
                    elif not _c1_coverage_ok:
                        _c1_required = max(5, int(_c1_expected_min or 0))
                        log.warning(
                            "[DISCOVER] cache coverage insufficient (%d < %d) "
                            "— full discovery",
                            len(_c1_course),
                            _c1_required,
                        )
                        await emit(
                            "status",
                            f"[DISCOVER] cache ignored — only "
                            f"{len(_c1_course)} course URLs, expected "
                            f"{_c1_required}+; running full discovery",
                            phase="discover",
                            kind="discovery_cache_coverage_miss",
                            count=len(_c1_course),
                            expected_min=_c1_required,
                            level="warning",
                        )
                    elif _c1_age_d >= 7.0:
                        log.info(
                            "[DISCOVER] cache stale (age %.1fd >= 7d) — full discovery",
                            _c1_age_d,
                        )
            except Exception as _c1_exc:  # noqa: BLE001 — cache must never block discovery
                log.warning(
                    "[DISCOVER] discovery_url_cache read failed (fail-open): %s",
                    _c1_exc,
                )
        elif _c1_force:
            log.info("[DISCOVER] forceDiscovery=true — bypassing discovery URL cache")

        if _archive_only:
            await emit(
                "status",
                "[DISCOVER] archive_only=True — bypassing recipes, APIs, BFS, "
                "sitemap, and browser; querying Wayback CDX directly...",
                phase="discover",
                kind="archive_only",
            )
            links = await _discover_archive_only(
                scrape_url=scrape_url,
                discovery_config=_uni_cfg.discovery,
                max_courses=max_courses,
                emit=emit,
            )
            _archive_wayback_done = True
            _always_browser = False

        # ── Advanced Recipe: JSON API discovery ───────────────────────────────
        # When the operator stored a recipe with discovery_strategy=json_api
        # (via the Advanced Recipe Editor in the portal) the orchestrator fetches
        # courses straight from the configured JSON endpoint, skipping all
        # BFS / browser / sitemap tiers.  On 0 results, falls through to
        # fallback_strategy (default: bfs) unless fallback_strategy='none'.
        _recipe: dict = (uni_scrape_config or {}).get("recipe") or {}

        # ── Merge recipe discovery overrides into _uni_cfg ─────────────────────
        # Recipe seed_urls are ADDED to the YAML seeds (not replacing them) so
        # the operator can supplement without losing YAML-configured listing pages.
        # browser_time_budget_s and browser_early_stop_courses come from the
        # loader (admin_config.discovery.*) automatically — only seeds need merging
        # here because they live in the recipe dict, not admin_config.discovery.
        _recipe_seeds = [s for s in (_recipe.get("seed_urls") or []) if s]
        if _recipe_seeds:
            _yaml_seeds = list(_uni_cfg.discovery.seed_urls or [])
            _merged_seeds = list(dict.fromkeys(_yaml_seeds + _recipe_seeds))
            _uni_cfg = _uni_cfg.model_copy(
                update={"discovery": _uni_cfg.discovery.model_copy(update={"seed_urls": _merged_seeds})}
            )
            set_uni_config(_uni_cfg)
            log.info(
                "[RECIPE] merged %d recipe seed URL(s) into uni config (total seeds: %d)",
                len(_recipe_seeds), len(_merged_seeds),
            )

        if (
            not _targeted_retry
            and not _archive_only
            and _recipe.get("discovery_strategy") == "json_api"
            and _recipe.get("api")
        ):
            _api_endpoint = (_recipe.get("api") or {}).get("endpoint", "")
            log.info(
                "[RECIPE] discovery_strategy=json_api endpoint=%s — "
                "routing to json_api_discovery provider",
                _api_endpoint[:80],
            )
            _recipe_error: str | None = None
            try:
                from app.services.scraper.json_api_discovery import fetch_json_api_links
                _recipe_links = await fetch_json_api_links(_recipe, emit=emit)
            except Exception as _rexc:
                log.error("[RECIPE] json_api provider failed: %s", _rexc, exc_info=True)
                _recipe_links = []
                _recipe_error = str(_rexc)

            if _recipe_links:
                links = _recipe_links
                _always_browser = False
                log.info("[RECIPE] %d links from json_api provider", len(links))
            else:
                _fallback = _recipe.get("fallback_strategy", "bfs")
                if _fallback == "none":
                    _failure_msg = (
                        f"Advanced Recipe json_api provider returned 0 links and "
                        f"fallback_strategy=none — aborting. "
                        f"Error: {_recipe_error or 'check endpoint and root_path config'}."
                    )
                    log.error(_failure_msg)
                    job.status = "failed"
                    job.error_message = _failure_msg
                    await db.commit()
                    return
                elif _fallback == "browser":
                    _always_browser = True
                    log.warning("[RECIPE] json_api returned 0 links — falling through to browser discovery")
                else:
                    log.warning("[RECIPE] json_api returned 0 links — falling through to BFS discovery")

        # ── SRUC (Scotland's Rural College) JSON API provider ────────────────
        # When discovery.sruc_api is set, fetch the Umbraco CourseApi/GetCourses
        # endpoint, replicate the "Full time" client-side filter, and flatten
        # each matching course's qualifications (capsule buttons) into
        # individual course links. Per-course HTML extraction still runs
        # normally on each qualification's own page (links-only provider).
        _sruc_api_cfg = getattr(_uni_cfg.discovery, "sruc_api", None)
        if not _targeted_retry and _sruc_api_cfg is not None and getattr(_sruc_api_cfg, "enabled", True):
            from app.services.scraper.sruc_api import fetch_sruc_links
            log.info("[SRUC_API] sruc_api discovery configured — querying CourseApi ...")
            _sruc_error: str | None = None
            try:
                links = await fetch_sruc_links(_sruc_api_cfg, emit=emit)
            except Exception as _sruc_exc:  # noqa: BLE001
                log.error("[SRUC_API] provider failed: %s", _sruc_exc, exc_info=True)
                links = []
                _sruc_error = str(_sruc_exc)
            _always_browser = False  # links-only provider — normal per-course HTML extraction follows
            if not links:
                _failure_msg = (
                    "SRUC API provider returned 0 links — aborting. "
                    "Check that /Umbraco/Api/CourseApi/GetCourses is reachable and "
                    "study_mode_filter matches a 'Study modes' filterOptions entry. "
                    f"Provider error: {_sruc_error or 'none'}."
                )
                log.error(_failure_msg)
                job.status = "failed"
                job.error_message = _failure_msg
                await db.commit()
                return
            _provider_owns_current_links = True

        # ── Manchester XML catalogue provider ─────────────────────────────────
        # When discovery.manchester_xml is set, fetch all courses from the
        # three public XML feeds (UG/PGT/PGR) — no BFS, no browser needed for
        # discovery.  Per-course HTML extraction still runs normally (links-only
        # provider).  Per-course pages are Cloudflare-protected; the extractor
        # must route via scrape.do (extraction.use_scrape_do: true in YAML).
        _manchester_xml_cfg = getattr(_uni_cfg.discovery, "manchester_xml", None)
        if not _targeted_retry and _manchester_xml_cfg is not None and getattr(_manchester_xml_cfg, "enabled", True):
            from app.services.scraper.manchester_xml import fetch_manchester_xml_links
            log.info("[MANCHESTER-XML] XML discovery configured — fetching feeds …")
            _mx_error: str | None = None
            try:
                links = await fetch_manchester_xml_links(_manchester_xml_cfg, emit=emit)
            except Exception as _mx_exc:  # noqa: BLE001
                log.error("[MANCHESTER-XML] provider failed: %s", _mx_exc, exc_info=True)
                links = []
                _mx_error = str(_mx_exc)
            _always_browser = False  # XML feeds don't need browser discovery
            if not links:
                _failure_msg = (
                    "Manchester XML provider returned 0 links — aborting. "
                    "Check that the XML feed URLs are reachable and ug_year is correct. "
                    f"Provider error: {_mx_error or 'none'}."
                )
                log.error(_failure_msg)
                job.status = "failed"
                job.error_message = _failure_msg
                await db.commit()
                return
            _provider_owns_current_links = True

        # ── SearchStax Solr provider (e.g. University of Huddersfield) ────────
        # ── Swiftype API provider ─────────────────────────────────────────────
        # When discovery.swiftype is set, fetch all courses from the Swiftype
        # public search API — no HTML crawling, no browser, no Cloudflare.
        # Each record carries structured metadata + full body text; fees and
        # IELTS are extracted by regex in swiftype_mmu.py. The prebuilt result
        # is returned verbatim by _extract_only (same short-circuit as SearchStax).
        _swiftype_cfg = getattr(_uni_cfg.discovery, "swiftype", None)
        if not _targeted_retry and _swiftype_cfg is not None and getattr(_swiftype_cfg, "enabled", True):
            from app.services.scraper.swiftype_mmu import fetch_swiftype_links
            log.info("[SWIFTYPE] swiftype discovery configured — querying API ...")
            _sw_error: str | None = None
            try:
                links = await fetch_swiftype_links(_swiftype_cfg, emit=emit)
            except Exception as _sw_exc:  # noqa: BLE001
                log.error("[SWIFTYPE] provider failed: %s", _sw_exc, exc_info=True)
                links = []
                _sw_error = str(_sw_exc)
            _always_browser = False  # never fall through to browser/BFS
            if not links:
                _failure_msg = (
                    f"Swiftype provider returned 0 links — aborting. "
                    f"Check that engine_key is correct and the API is reachable. "
                    f"Provider error: {_sw_error or 'none'}."
                )
                log.error(_failure_msg)
                job.status = "failed"
                job.error_message = _failure_msg
                await db.commit()
                return
            _provider_owns_current_links = True

        # ── VUW (Victoria University of Wellington) JSON API provider ────────
        # When discovery.vuw_api is set, fetch all 4 VUW catalogue JSON endpoints
        # and build pre-populated results. The course pages are a React SPA that
        # returns a loading shell — this provider bypasses them entirely.
        _vuw_api_cfg = getattr(_uni_cfg.discovery, "vuw_api", None)
        if not _targeted_retry and _vuw_api_cfg is not None and getattr(_vuw_api_cfg, "enabled", True):
            from app.services.scraper.vuw_api import fetch_vuw_links
            log.info("[VUW_API] vuw_api discovery configured — querying 4 endpoints ...")
            _vuw_error: str | None = None
            try:
                links = await fetch_vuw_links(_vuw_api_cfg, emit=emit)
            except Exception as _vuw_exc:  # noqa: BLE001
                log.error("[VUW_API] provider failed: %s", _vuw_exc, exc_info=True)
                links = []
                _vuw_error = str(_vuw_exc)
            _always_browser = False  # never fall through to browser/BFS
            if not links:
                _failure_msg = (
                    f"VUW API provider returned 0 links — aborting. "
                    f"Check that the 4 VUW endpoints are reachable. "
                    f"Provider error: {_vuw_error or 'none'}."
                )
                log.error(_failure_msg)
                job.status = "failed"
                job.error_message = _failure_msg
                await db.commit()
                return

        # ── Static course URL list ────────────────────────────────────────────
        # When discovery.static_course_urls_file is set in the per-uni YAML,
        # load pre-harvested course URLs from that file and use them directly as
        # discovery candidates — bypassing BFS, sitemap, browser, and Wayback.
        # This is a recovery path for universities where the sitemap/Funnelback
        # is temporarily unavailable (e.g. Scrape.do proxy-pool outage for that
        # host) but the URL list can be obtained by another means.
        _static_urls_file = getattr(_uni_cfg.discovery, "static_course_urls_file", None)
        if _static_urls_file and not links:
            import os as _os
            _static_path = _static_urls_file if _os.path.isabs(_static_urls_file) else (
                _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(
                    _os.path.dirname(_os.path.abspath(__file__))))), _static_urls_file)
            )
            try:
                with open(_static_path) as _sf:
                    _static_raw = [ln.strip() for ln in _sf if ln.strip() and not ln.startswith("#")]
                # Apply block_url_patterns filter so YAML blocks still apply
                _block_pats = list(_uni_cfg.discovery.block_url_patterns or [])
                if _block_pats:
                    import re as _re
                    _static_raw = [
                        u for u in _static_raw
                        if not any(_re.search(p, u) for p in _block_pats)
                    ]
                links = [
                    {"name": u.rstrip("/").split("/")[-1].replace("-", " ").title(), "url": u}
                    for u in _static_raw
                ]
                _always_browser = False
                emit(f"[STATIC_URLS] Loaded {len(links)} course URLs from {_static_urls_file}")
                log.info("[STATIC_URLS] %d links from %s", len(links), _static_urls_file)
            except Exception as _sf_exc:  # noqa: BLE001
                log.error("[STATIC_URLS] Failed to load %s: %s", _static_urls_file, _sf_exc)

        # When a uni's YAML declares a discovery.searchstax block, the course
        # catalogue is fetched straight from its SearchStax Solr core. Each doc
        # already carries structured fields + full page text, so we build
        # fully-formed staged-course records here and skip HTML discovery,
        # browser rendering, AND per-course extraction (the prebuilt result is
        # returned verbatim by _extract_only). See searchstax_hud.py.
        _searchstax_cfg = getattr(_uni_cfg.discovery, "searchstax", None)
        if not _targeted_retry and _uni_cfg.discovery.official_catalogue_fallback:
            from app.services.scraper.ai_repair_live import LiveRepairEvidence
            from app.services.scraper.official_catalogue_repair import discover_official_catalogue, NEXT_ACTION
            replay = LiveRepairEvidence({
                "scrape_url": scrape_url, "effective_config": _uni_cfg,
            })
            catalogue = await discover_official_catalogue(
                replay, candidate_limit=max_courses,
            )
            links = [{"url": url, "name": ""} for url in catalogue["candidates"]]
            _cat_total = int(catalogue.get("total_candidates") or len(links))
            await emit(
                "status",
                f"[CATALOGUE] {format_fast_mode_cap_message(len(links), _cat_total, fast_mode=bool(job.fast_mode))} "
                "Course eligibility and field verification still follow.",
                phase="discover",
                kind="official_catalogue_replay",
                count=len(links),
                total_candidates=_cat_total,
                fast_mode=bool(job.fast_mode),
            )
            _searchstax_cfg = None
            if not links:
                job.status = "failed"
                job.error_message = "Official catalogue discovery could not be verified. " + NEXT_ACTION
                await db.commit()
                return
        _ss_filter_stats: dict = {}  # populated only when links_only SearchStax runs
        if not _targeted_retry and _searchstax_cfg is not None:
            from app.services.scraper.searchstax_hud import fetch_searchstax_links
            # Extract fee/IELTS defaults from UniConfig and pass directly so
            # fetch_searchstax_links never needs to touch the ContextVar.
            _ss_fees_cfg = getattr(getattr(_uni_cfg, "extraction", None), "fees", None)
            _ss_fee_defs = dict(getattr(_ss_fees_cfg, "degree_level_defaults", {}) or {})
            _ss_force_fee = bool(getattr(_ss_fees_cfg, "force_central_fee_stage", False))
            _ss_eng_cfg = getattr(getattr(_uni_cfg, "extraction", None), "english", None)
            _ss_default_ielts = getattr(_ss_eng_cfg, "default_ielts", None)
            _ss_ielts_raw = dict(getattr(_ss_eng_cfg, "degree_level_defaults", {}) or {})
            _ss_ielts_defs = {
                k: (v.model_dump() if hasattr(v, "model_dump") else dict(v))
                for k, v in _ss_ielts_raw.items()
            }
            log.info(
                "[SEARCHSTAX] fee_defaults=%s force_fee=%s ielts_defs=%s default_ielts=%s",
                _ss_fee_defs, _ss_force_fee, list(_ss_ielts_defs.keys()), _ss_default_ielts,
            )
            _ss_error: str | None = None
            try:
                _ss_result = await fetch_searchstax_links(
                    _searchstax_cfg,
                    emit=emit,
                    fee_defaults=_ss_fee_defs,
                    force_fee_stage=_ss_force_fee,
                    ielts_defaults=_ss_ielts_defs,
                    default_ielts=_ss_default_ielts,
                )
                # links_only mode returns (links, filter_stats); full mode returns list
                if isinstance(_ss_result, tuple):
                    links, _ss_filter_stats = _ss_result
                else:
                    links = _ss_result
            except Exception as _ss_exc:  # noqa: BLE001
                from app.services.scraper.provider_failure import ProviderAccessDenied
                log.error("SearchStax provider failed (%s)", type(_ss_exc).__name__)
                links = []
                _ss_error = "The course search could not be accessed."
                if isinstance(_ss_exc, ProviderAccessDenied):
                    job.discovered_config = {
                        **(job.discovered_config or {}),
                        "provider_failure": _ss_exc.provider_failure,
                    }
            _always_browser = False  # never run browser discovery for these
            # Fail fast: when SearchStax is configured it is the ONLY discovery
            # path for this university (the live site is a CF-protected SPA that
            # will always yield 0 candidates from BFS/browser/Wayback).  If the
            # provider returns nothing, mark the job failed with a clear message
            # rather than burning 2+ minutes on tiers that cannot possibly work.
            if not links:
                _failure_msg = (
                    "The university's course search returned no courses. "
                    "No courses were changed. Use Repair discovery to check official course pages, "
                    "or provide an official university catalogue or course page URL."
                )
                log.error(_failure_msg)
                job.status = "failed"
                job.error_message = _failure_msg
                await db.commit()
                return
            _provider_owns_current_links = True

        # ── TAFE NSW internal API provider ────────────────────────────────────
        # discovery.tafensw_api bypasses BFS/sitemap entirely: calls the Nuxt
        # SPA's internal /api/international/course/search endpoint, expands
        # coursePackage arrays (mirroring the JS composable), and builds
        # /international/courses/<slug>--<id> URLs for all ~153 international
        # courses.  Returns bare link dicts so normal extraction runs on each.
        _tafensw_cfg = getattr(_uni_cfg.discovery, "tafensw_api", None)
        if not _targeted_retry and _tafensw_cfg is not None:
            from app.services.scraper.tafensw import fetch_tafensw_links
            try:
                _tn_links = await fetch_tafensw_links(_tafensw_cfg, emit=emit)
                if _tn_links:
                    links = _tn_links
                    _always_browser = False
                else:
                    log.error("[TAFENSW] provider returned 0 links — aborting")
                    job.status = "failed"
                    job.error_message = "TAFE NSW API provider returned 0 links."
                    await db.commit()
                    return
            except Exception as _tn_exc:  # noqa: BLE001
                log.error("[TAFENSW] provider failed: %s", _tn_exc, exc_info=True)
                job.status = "failed"
                job.error_message = f"TAFE NSW API provider failed: {_tn_exc}"
                await db.commit()
                return

        # ── Melbourne Polytechnic internal API provider ───────────────────────
        # discovery.melbournepolytechnic_api bypasses BFS/sitemap entirely:
        # POSTs to /umbraco/api/courseSearchApi/Search with studentType=1 to
        # get exactly the 48 international courses, builds full URLs from each
        # item's url field, returns bare link dicts for normal extraction.
        _melbpoly_cfg = getattr(_uni_cfg.discovery, "melbournepolytechnic_api", None)
        if not _targeted_retry and _melbpoly_cfg is not None:
            from app.services.scraper.melbournepolytechnic import fetch_melbournepolytechnic_links
            try:
                _mp_links = await fetch_melbournepolytechnic_links(_melbpoly_cfg, emit=emit)
                if _mp_links:
                    links = _mp_links
                    _always_browser = False
                else:
                    log.error("[MELBPOLY] provider returned 0 links — aborting")
                    job.status = "failed"
                    job.error_message = "Melbourne Polytechnic API provider returned 0 links."
                    await db.commit()
                    return
            except Exception as _mp_exc:  # noqa: BLE001
                log.error("[MELBPOLY] provider failed: %s", _mp_exc, exc_info=True)
                job.status = "failed"
                job.error_message = f"Melbourne Polytechnic API provider failed: {_mp_exc}"
                await db.commit()
                return

        # ── Generic SSR-prop discovery ────────────────────────────────────────
        # When discovery.ssr_prop_discovery is set in the per-uni YAML, fetch
        # each configured listing page with plain httpx, extract the named HTML
        # attribute (e.g. :courses-data for Vue, data-courses for React) which
        # contains a JSON array of course objects, and build course URLs from
        # the slug field.  No browser required — the JSON is server-rendered.
        # A Playwright browser fallback fires automatically if the prop is
        # missing.  Any university can use this — just add ssr_prop_discovery:
        # to their YAML.  See SsrPropDiscoveryConfig in config/schema.py.
        _ssr_cfg = getattr(_uni_cfg.discovery, "ssr_prop_discovery", None)
        if not links and _ssr_cfg is not None:
            _ssr_year = getattr(_uni_cfg.discovery, "lancaster_listing_year", None)
            log.info(
                "[SSR_PROP] ssr_prop_discovery configured — fetching %d listing page(s) (year=%s)",
                len(getattr(_ssr_cfg, "listing_pages", [])),
                _ssr_year or "current",
            )
            await emit(
                "status",
                "[DISCOVER] SSR-prop: extracting course list from server-rendered JSON...",
                phase="discover",
            )
            try:
                from app.services.scraper.ssr_prop_discovery import fetch_ssr_prop_links
                _ssr_links = await fetch_ssr_prop_links(_ssr_cfg, year=_ssr_year, emit=emit)
            except Exception as _ssr_exc:
                log.error("[SSR_PROP] provider failed: %s", _ssr_exc, exc_info=True)
                _ssr_links = []
            if _ssr_links:
                links = _ssr_links
                _always_browser = False
                log.info(
                    "[SSR_PROP] %d course links from SSR prop — skipping BFS",
                    len(links),
                )
                await emit(
                    "status",
                    f"[DISCOVER] SSR-prop: {len(links)} courses found — skipping BFS",
                    phase="discover",
                )
            else:
                log.warning(
                    "[SSR_PROP] provider returned 0 links — falling through to BFS"
                )

        # ── Algolia search-API discovery ──────────────────────────────────────
        # When discovery.algolia is set in the per-uni YAML, query the
        # configured Algolia index (paginated) to obtain all course URLs and
        # return them as {name, url} discovery links.  Per-course HTML
        # extraction runs normally on each URL.  Falls through to BFS if the
        # provider returns 0 links.  See AlgoliaDiscoveryConfig in schema.py.
        _algolia_cfg = getattr(_uni_cfg.discovery, "algolia", None)
        if not links and _algolia_cfg is not None:
            log.info(
                "[ALGOLIA] discovery.algolia configured — index=%s facet=%s",
                getattr(_algolia_cfg, "index_name", "?"),
                getattr(_algolia_cfg, "facet_filter", None) or "(none)",
            )
            await emit(
                "status",
                "[DISCOVER] Algolia: querying course index...",
                phase="discover",
            )
            try:
                from app.services.scraper.algolia_provider import fetch_algolia_links
                _algolia_links = await fetch_algolia_links(_algolia_cfg, emit=emit)
            except Exception as _alg_exc:
                log.error("[ALGOLIA] provider failed: %s", _alg_exc, exc_info=True)
                _algolia_links = []
            if _algolia_links:
                links = _algolia_links
                _always_browser = False
                log.info(
                    "[ALGOLIA] %d course links — skipping BFS/sitemap",
                    len(links),
                )
            else:
                log.warning("[ALGOLIA] provider returned 0 links — falling through to BFS")

        # ── Lancaster shorthand (legacy alias for ssr_prop_discovery) ─────────
        # lancaster_listing: true in the YAML is a convenience shorthand that
        # wires up Lancaster's two listing pages automatically.  New universities
        # should use the full ssr_prop_discovery block instead.
        _lancaster_listing = getattr(_uni_cfg.discovery, "lancaster_listing", False)
        if not links and _lancaster_listing:
            _lancaster_year = getattr(_uni_cfg.discovery, "lancaster_listing_year", None)
            log.info(
                "[LANCASTER] lancaster_listing=true — calling generic SSR-prop provider (year=%s)",
                _lancaster_year or "current",
            )
            await emit(
                "status",
                "[DISCOVER] Lancaster: extracting course list from SSR listing pages...",
                phase="discover",
            )
            try:
                from app.services.scraper.lancaster_listing import (
                    fetch_lancaster_listing_links,
                )
                _lancaster_links = await fetch_lancaster_listing_links(
                    year=_lancaster_year,
                    emit=emit,
                )
            except Exception as _lanc_exc:
                log.error(
                    "[LANCASTER] listing provider failed: %s", _lanc_exc, exc_info=True
                )
                _lancaster_links = []
            if _lancaster_links:
                links = _lancaster_links
                _always_browser = False
                log.info(
                    "[LANCASTER] %d course links from listing pages — skipping BFS",
                    len(links),
                )
                await emit(
                    "status",
                    f"[DISCOVER] Lancaster: {len(links)} courses found in listing pages",
                    phase="discover",
                )
            else:
                log.warning(
                    "[LANCASTER] listing provider returned 0 links — falling through to BFS"
                )

        # ── YAML-driven generic search API ───────────────────────────────────
        # When discovery.generic_search_api is set in the per-uni YAML, run
        # it NOW — before BFS/browser/Wayback — so operator-configured APIs
        # always take priority.  Falls through to BFS if 0 links returned.
        _yaml_api_cfg = getattr(_uni_cfg.discovery, "generic_search_api", None)
        if not links and _yaml_api_cfg is not None and getattr(_yaml_api_cfg, "enabled", True):
            _yapi_url = getattr(_yaml_api_cfg, "url", "?")
            log.info(
                "[YAML_API] discovery.generic_search_api configured — "
                "routing to YAML generic API before BFS (url=%s)",
                _yapi_url[:80],
            )
            await emit(
                "status",
                f"[DISCOVER] API: querying configured search API ({_yapi_url[:60]})...",
                phase="discover",
            )
            try:
                from app.services.scraper.generic_search_api import fetch_yaml_api_links
                _yaml_api_links = await fetch_yaml_api_links(_yaml_api_cfg, emit=emit)
            except Exception as _yapi_exc:
                log.error("[YAML_API] provider failed: %s", _yapi_exc, exc_info=True)
                await emit(
                    "status",
                    f"[DISCOVER] API: request failed ({_yapi_exc}) — falling through to browser discovery",
                    phase="discover",
                )
                _yaml_api_links = []
            if _yaml_api_links:
                links = _yaml_api_links
                _always_browser = False
                _yaml_api_wants_supplement = getattr(
                    _uni_cfg.discovery, "always_sitemap_supplement", False
                )
                _yaml_api_expected_min = getattr(
                    _uni_cfg.discovery, "expected_min_courses", None
                )
                _yaml_api_partial = (
                    _yaml_api_wants_supplement
                    or (_yaml_api_expected_min and len(links) < _yaml_api_expected_min)
                )
                log.info(
                    "[YAML_API] %d links from YAML generic_search_api (supplement=%s)",
                    len(links), _yaml_api_partial,
                )
                _suffix = (
                    " — sitemap/BFS supplement will follow"
                    if _yaml_api_partial
                    else " — skipping browser discovery"
                )
                await emit(
                    "status",
                    f"[DISCOVER] API: found {len(links)} course link(s){_suffix}",
                    phase="discover",
                )
            else:
                # API returned 0 — use first configured seed_url as BFS start
                # instead of the generic scrape_url (homepage).  seed_urls are
                # set to the operator-verified course listing pages (e.g.
                # /int/study/qualifications/) so BFS starts inside the catalogue
                # rather than crawling from the homepage breadth-first.
                _api_seed_urls = list(_uni_cfg.discovery.seed_urls or [])
                if _api_seed_urls:
                    _api_fallback_url = _api_seed_urls[0]
                    log.info(
                        "[YAML_API] API returned 0 — BFS will start from seed_url %s "
                        "(not homepage %s)",
                        _api_fallback_url, scrape_url,
                    )
                    # Inject this as the BFS starting URL by prepending to seed_urls
                    # so discover_course_links uses it as primary entry point.
                    # We don't change scrape_url (it's used for other purposes), but
                    # the orchestrator will pass discovery_config (which includes
                    # seed_urls) to discover_course_links.  The first seed_url wins
                    # as the primary crawl target because discovery.py processes
                    # seed_urls before scrape_url.
                log.warning(
                    "[YAML_API] generic_search_api returned 0 links — "
                    "falling through to BFS/browser discovery"
                )
                await emit(
                    "status",
                    "[DISCOVER] API: returned 0 links — falling through to browser discovery",
                    phase="discover",
                )

        # ── Auto-config generic search API routing ────────────────────────────
        # When the probe detected a hosted search API (SearchStax, Algolia…)
        # it wrote _api_provider + _api_endpoint_hint into auto_config.
        # Route to the generic provider here if no YAML override already
        # handled it (the YAML searchstax block above sets links if non-empty).
        # This is what makes "enter URL → autonomous scrape" work for any
        # university whose site embeds a known search API — no YAML required.
        if (
            not links
            and not _archive_only
            and not _is_mq_host
            and not _uni_cfg.discovery.skip_auto_api_discovery
            and uni_scrape_config
        ):
            _auto_cfg = uni_scrape_config.get("auto_config") or {}
            _auto_provider = _auto_cfg.get("_api_provider", "")
            _auto_endpoint = _auto_cfg.get("_api_endpoint_hint", "")
            if _auto_provider and _auto_endpoint and _searchstax_cfg is None:
                log.info(
                    "[GENERIC_API] Auto-config detected provider=%r endpoint=%s — "
                    "routing to generic_search_api (no YAML required)",
                    _auto_provider, _auto_endpoint[:80],
                )
                try:
                    from app.services.scraper.generic_search_api import fetch_generic_api_links
                    _generic_links = await fetch_generic_api_links(
                        provider=_auto_provider,
                        endpoint_hint=_auto_endpoint,
                        auto_config=_auto_cfg,
                        emit=emit,
                    )
                    if _generic_links:
                        links = _generic_links
                        _always_browser = False  # API replaces discovery tiers
                        log.info(
                            "[GENERIC_API] %d links from %r provider",
                            len(links), _auto_provider,
                        )
                    else:
                        log.warning(
                            "[GENERIC_API] provider=%r returned 0 links — "
                            "falling through to BFS/browser discovery",
                            _auto_provider,
                        )
                except Exception as _gap_exc:
                    log.error(
                        "[GENERIC_API] provider=%r failed: %s",
                        _auto_provider, _gap_exc, exc_info=True,
                    )

        # ── Scrapy spider provider ────────────────────────────────────────────
        # When a uni's YAML declares a discovery.scrapy block, run the named
        # spider in a subprocess (isolating Scrapy's Twisted loop from asyncio)
        # and collect course links.  Unlike SearchStax this is a supplemental
        # tier — if the spider returns 0 links the job falls through to BFS,
        # sitemap, and browser tiers rather than aborting.
        _scrapy_cfg = getattr(_uni_cfg.discovery, "scrapy", None)
        if _scrapy_cfg is not None and not links:
            from app.services.scraper.scrapy_bridge import run_scrapy_spider
            try:
                _scrapy_links = await run_scrapy_spider(_scrapy_cfg, emit=emit)
            except Exception as _scrapy_exc:  # noqa: BLE001
                log.error("Scrapy provider failed: %s", _scrapy_exc, exc_info=True)
                _scrapy_links = []
            if _scrapy_links:
                links = _scrapy_links
                log.info(
                    "[SCRAPY] %d link(s) from spider '%s'",
                    len(links), _scrapy_cfg.spider,
                )
                _always_browser = False  # spider already discovered; skip browser
            else:
                log.warning(
                    "[SCRAPY] spider '%s' returned 0 links — falling through to BFS",
                    _scrapy_cfg.spider,
                )

        if not links and "study.csu.edu.au/international/courses" in scrape_url:
            _csu_skip_browser = getattr(_uni_cfg.discovery, "skip_browser_discovery", False)
            if _csu_skip_browser:
                log.info(
                    "CSU browser discovery skipped — skip_browser_discovery=True in YAML "
                    "(Cloudflare Enterprise; Wayback CDX will supply course URLs)"
                )
            else:
                try:
                    from app.services.scraper.csu_browser_discover import (
                        browser_discover_csu_international,
                    )
                    links = await browser_discover_csu_international(
                        emit=emit,
                        max_courses=max_courses,
                    )
                except Exception as _csu_disc_exc:  # noqa: BLE001
                    log.warning("CSU browser discovery failed: %s — falling back to BFS", _csu_disc_exc)

        # Macquarie (mq.edu.au) — Cloudflare-protected + Svelte SPA whose
        # course URLs use /study/find-a-course/(undergraduate|postgraduate)/
        # <slug>, which the generic browser-discover's _NAV_LINK_SELECTOR
        # ('a[href*="/courses/"]', ...) cannot match.  Use a dedicated
        # MQ-shape sweep BEFORE BFS / generic browser so we never have to
        # fall back to wandering nav links and harvesting junk category
        # pages.  Falls through to BFS / generic browser / Wayback when
        # the module returns [] (Cloudflare challenge etc.).
        # Host guard reused below to short-circuit generic browser + Wayback
        # tiers once MQ has produced links — those tiers would either
        # double-harvest the same SPA (generic browser, which can't match
        # MQ URL shapes anyway) or stall on archive.org for a Cloudflare-
        # walled host that Wayback hasn't crawled deeply.
        # Use canonical hostname parsing (not substring matching) so a URL
        # like "https://example.com/?ref=mq.edu.au" can't accidentally
        # trigger the MQ branch.
        if not links and _is_mq_host:
            try:
                from app.services.scraper.mq_browser_discover import (
                    MqEnrichmentCoverageError,
                    browser_discover_mq,
                    _DISCOVERY_FLOOR as _MQ_DISCOVERY_FLOOR,
                )
                links = await browser_discover_mq(
                    emit=emit,
                    max_courses=max_courses,
                )
                # Defense-in-depth: even when ≥1 link is harvested, persist
                # a discovery_failure_alerts row whenever we undershoot the
                # MQ soft floor (~150 vs the ~300-course catalogue).  The
                # downstream Tier-7 gate only fires when the FINAL link
                # count is <3; a partial harvest of e.g. 40 links is a
                # silent regression without this alert.
                #
                # NOTE on the 0 < lower bound: the literal "<150" reading
                # would include len(links)==0, but the universal Tier-7
                # path at orchestrator.py:~1035 already persists a
                # DiscoveryFailureAlert + fires deliver_discovery_failure_alert
                # for that case (after all fallback tiers run).  Emitting
                # a second alert here would double-notify the operator
                # for every empty MQ run, so we deliberately exclude 0.
                if 0 < len(links) < _MQ_DISCOVERY_FLOOR:
                    try:
                        _mq_diag = {
                            "scrape_url": scrape_url,
                            "candidates_found": len(links),
                            "discovery_floor": _MQ_DISCOVERY_FLOOR,
                            "source": "mq_browser_discover",
                            "fast_mode": bool(job.fast_mode),
                            "discovered_at": datetime.now(timezone.utc).isoformat(),
                            "uni_slug": _uni_cfg.slug,
                        }
                        await _persist_and_deliver_discovery_failure_alert(
                            db,
                            job=job,
                            uni_id=uni_id,
                            uni_name=uni_name,
                            scrape_url=scrape_url,
                            candidates_found=len(links),
                            diagnostic=_mq_diag,
                        )
                        log.warning(
                            "[MQ DISCOVERY] Below-floor alert persisted "
                            "(harvested=%d, floor=%d, job=%s)",
                            len(links), _MQ_DISCOVERY_FLOOR, job.runtime_job_id,
                        )
                    except Exception as _mq_alert_exc:  # noqa: BLE001
                        log.error(
                            "[MQ DISCOVERY] Failed to persist below-floor "
                            "alert: %s", _mq_alert_exc,
                        )
            except MqEnrichmentCoverageError as _mq_coverage_exc:
                log.error(
                    "[MQ DISCOVERY] Structured international-data coverage "
                    "gate failed: %s",
                    _mq_coverage_exc,
                )
                job.status = "failed"
                job.error_message = str(_mq_coverage_exc)
                await db.commit()
                return
            except Exception as _mq_disc_exc:  # noqa: BLE001
                log.warning(
                    "MQ browser discovery failed: %s — falling back to BFS",
                    _mq_disc_exc,
                )

        # Skip BFS when always_browser_discover=True — the browser step below
        # is the primary discovery mechanism for Cloudflare-protected sites.
        # Also run when the YAML API returned a partial result and sitemap
        # supplement is requested (_yaml_api_partial), merging the two sets.
        _yaml_api_partial = locals().get("_yaml_api_partial", False)
        # When seed_urls are configured in the YAML, ALWAYS use seed_urls[0]
        # as the BFS start URL — regardless of whether a YAML API was configured
        # or returned results.  The old condition (_yaml_api_returned_zero) only
        # honoured seed_urls when a YAML API was present and returned 0 links,
        # which meant universities with auto_api_discovery=false (like ARU) had
        # their seed_urls silently ignored and BFS started from scrape_url
        # (the marketing homepage) instead.
        #
        # Precedence: seed_urls[0] > scrape_url (homepage).
        # All seed_urls are pre-seeded into the BFS queue inside discover_course_links
        # via the discovery_config argument, so only the first URL needs to be passed
        # as start_url here; the rest are injected generically in discovery.py.
        _yaml_api_returned_zero = (
            locals().get("_yaml_api_links") is not None
            and len(locals().get("_yaml_api_links", [])) == 0
        )
        _bfs_seed_urls: list[str] = list(_uni_cfg.discovery.seed_urls or [])
        if _bfs_seed_urls:
            _bfs_start_url = _bfs_seed_urls[0]
            log.info(
                "[SEED_URL] BFS starting from seed_urls[0]=%s (overriding homepage %s)",
                _bfs_start_url, scrape_url,
            )
        else:
            _bfs_start_url = scrape_url
        # Capture block_url_patterns drop counts emitted inside discover_course_links
        # so they can be stored in pipeline_stats for the diagnosis endpoint.
        _filter_funnel_stats: dict = {}
        _emit_for_discover = emit
        async def _tracking_emit(type_: str, message: str, **kwargs: object) -> None:
            if kwargs.get("kind") == "block_url_filter":
                _filter_funnel_stats["block_dropped"] = int(kwargs.get("dropped", 0))
                _filter_funnel_stats["after_block"] = int(kwargs.get("kept", 0))
            await _emit_for_discover(type_, message, **kwargs)

        # One deadline covers whichever live HTML discovery path is active.
        # In browser-first mode this also bounds the configured sitemap
        # supplement below; it must not start a fresh full timeout after the
        # browser has already consumed most of the discovery budget.
        _disc_timeout = int(
            getattr(_uni_cfg.discovery, "discovery_phase_timeout_s", None)
            or settings.discovery_phase_timeout_s
        )
        _disc_deadline = time.monotonic() + _disc_timeout

        if (
            not _targeted_retry
            and not _archive_only
            and (not links or _yaml_api_partial)
            and not _always_browser
        ):
            _pre_bfs_links = list(links)
            try:
                links = await asyncio.wait_for(
                    discover_course_links(
                        _bfs_start_url,
                        max_pages=max_pages,
                        max_courses=max_courses,
                        emit=_tracking_emit,
                        _blocked_fee_urls_sink=_discover_blocked_fee_urls,
                        discovery_config=_uni_cfg.discovery,
                        scrape_url=scrape_url,
                    ),
                    timeout=_disc_timeout,
                )
            except asyncio.TimeoutError:
                # Discovery-phase deadline (Ulster job_ec86dc5866cb,
                # 2026-07-03): a BFS/sitemap probe stuck in the
                # httpx->curl_cffi->Wayback->Scrape.do fallback chain held
                # a worker claim indefinitely with no further log output.
                # Raising here lets the existing `except Exception` handler
                # in scrape_university call `_mark_failed()` with a clear
                # reason, releasing the claim instead of blocking the queue
                # for the full scrape_task_soft_time_limit_s ceiling.
                _timeout_msg = (
                    f"Discovery phase exceeded {_disc_timeout}s "
                    "deadline — a BFS/sitemap fetch likely stuck on a blocked "
                    "transport (Cloudflare-block, rate limit, or hung retry "
                    "chain). Job marked failed so the worker slot is freed."
                )
                log.error("run_scrape %s: %s", runtime_job_id, _timeout_msg)
                if _tracking_emit:
                    await _tracking_emit(
                        "error",
                        f"[DISCOVER] {_timeout_msg}",
                        phase="discover",
                        kind="discovery_timeout",
                    )
                raise RuntimeError(_timeout_msg)
            # Merge YAML API links (pre-BFS) with BFS/sitemap results.
            # For URLs discovered by BOTH the API and BFS, prefer the API link
            # dict so the API's clean course name wins over BFS anchor text.
            # BFS anchor text is often a breadcrumb concatenation such as
            # "Postgraduate Courses Master of Laws LLM X" (extracted from the
            # sidebar navigation of a depth-4 course listing page), which
            # triggers the category_landing_page_title_block extraction gate and
            # silently drops valid courses.  The API name is authoritative.
            if _yaml_api_partial and _pre_bfs_links:
                _pre_bfs_url_map: dict[str, dict] = {
                    lk["url"]: lk for lk in _pre_bfs_links if lk.get("url")
                }
                _seen_urls: set[str] = {lk["url"] for lk in links}
                _api_only = [lk for lk in _pre_bfs_links if lk["url"] not in _seen_urls]
                # Replace BFS link dicts with API link dicts for overlapping URLs.
                # This ensures the clean API name reaches the extraction gate
                # instead of the potentially-messy BFS anchor text.
                _overlap_count = sum(
                    1 for lk in links if lk.get("url") in _pre_bfs_url_map
                )
                links = [
                    _pre_bfs_url_map.get(lk.get("url"), lk) for lk in links
                ]
                if _api_only:
                    links = links + _api_only
                log.info(
                    "[YAML_API] merged %d API-only link(s) with %d BFS/sitemap link(s)"
                    " → %d total (%d overlapping URLs used API name)",
                    len(_api_only), len(links) - len(_api_only), len(links),
                    _overlap_count,
                )

        # ── Fallback 1 / Primary: Generic Playwright browser discovery ────────
        # When always_browser_discover=True: browser is the PRIMARY discovery
        # mechanism (BFS was skipped above).  _HOST_EXTRA_SEEDS in
        # browser_discover_generic.py seed every faculty listing page for hosts
        # like UTAS so the full catalogue is swept without relying on BFS.
        #
        # When always_browser_discover=False: fires only when BFS returned 0,
        # which happens on Cloudflare-protected or JS-rendered sites (e.g. UEL).
        # Short-circuit for MQ: when the MQ-specific sweep produced links,
        # skip the generic browser tier — generic_NAV_LINK_SELECTOR cannot
        # match MQ's /study/find-a-course/<level>/<slug> URL shape, so the
        # tier would only re-harvest junk nav pages (the original symptom
        # of Task #85 before this fix).
        if (
            not _targeted_retry
            and not _archive_only
            and (not links or _always_browser)
            and not (_is_mq_host and links)
            and not _skip_browser_discovery
        ):
            try:
                from app.services.scraper.browser_discover_generic import (
                    browser_discover_generic,
                )
                _bfs_had_links = bool(links)
                if _bfs_had_links:
                    await emit(
                        "status",
                        f"[DISCOVER] always_browser_discover=True — running browser "
                        f"discovery in addition to {len(links)} BFS links to sweep "
                        f"Cloudflare-protected faculty pages...",
                        phase="discover",
                    )
                elif _always_browser:
                    await emit(
                        "status",
                        "[DISCOVER] Browser: primary discovery mode "
                        "(BFS skipped — Cloudflare/JS-heavy site, seed URLs queued)...",
                        phase="discover",
                    )
                else:
                    await emit(
                        "status",
                        "[DISCOVER] BFS returned 0 links — trying browser-based discovery "
                        "(handles Cloudflare / JS-heavy sites)...",
                        phase="discover",
                    )
                _browser_links = await _run_browser_discovery_with_deadline(
                    browser_discover_generic,
                    scrape_url=scrape_url,
                    max_courses=max_courses,
                    emit=emit,
                    deadline=_disc_deadline,
                    timeout_s=_disc_timeout,
                )
                if _browser_links:
                    log.info(
                        "browser_discover_generic: found %d course links for %s",
                        len(_browser_links), uni_name,
                    )
                if _bfs_had_links and _browser_links:
                    # Merge mode: add browser-found URLs not already in BFS results.
                    _existing_urls = {item["url"] for item in links}
                    _added = 0
                    for _item in _browser_links:
                        if _item["url"] not in _existing_urls:
                            links.append(_item)
                            _existing_urls.add(_item["url"])
                            _added += 1
                    log.info(
                        "browser_discover_generic merge: +%d new URLs (total now %d) for %s",
                        _added, len(links), uni_name,
                    )
                elif _browser_links:
                    links = _browser_links
            except BrowserDiscoveryDeadlineExceeded:
                # Terminal phase deadline: do not continue to sitemap,
                # Wayback, or any later live fallback.
                raise
            except Exception as _br_exc:  # noqa: BLE001
                log.warning(
                    "browser_discover_generic failed for %s: %s — trying Wayback CDX",
                    uni_name, _br_exc,
                )

        # Browser-first discovery bypasses discover_course_links(), where an
        # explicit sitemap is normally merged. Preserve the same contract here:
        # configured sitemap_url supplements partial browser results without
        # requiring always_sitemap_supplement. Restrict this branch to
        # _always_browser so a normal BFS run cannot fetch the sitemap twice.
        _browser_sitemap_url = getattr(_uni_cfg.discovery, "sitemap_url", None)
        if (
            not _targeted_retry
            and not _archive_only
            and _always_browser
            and _browser_sitemap_url
            and not getattr(_uni_cfg.discovery, "skip_sitemap_fallback", False)
            and not _disc_cache_hit
        ):
            _browser_sm_remaining = _disc_deadline - time.monotonic()
            if _browser_sm_remaining >= 5:
                try:
                    from app.services.scraper.sitemap import discover_from_sitemap

                    _browser_sm_allow: list[re.Pattern[str]] = []
                    for _pattern in list(
                        getattr(_uni_cfg.discovery, "allow_url_patterns", None) or []
                    ):
                        try:
                            _browser_sm_allow.append(re.compile(_pattern, re.IGNORECASE))
                        except re.error:
                            log.warning(
                                "discovery.allow_url_patterns: invalid regex skipped "
                                "(browser sitemap supplement): %s",
                                _pattern,
                            )
                    _browser_sm_links = await asyncio.wait_for(
                        discover_from_sitemap(
                            scrape_url,
                            emit=emit,
                            sitemap_url=_browser_sitemap_url,
                            offset=int(
                                getattr(_uni_cfg.discovery, "sitemap_offset", None) or 0
                            ),
                            allow_url_patterns=_browser_sm_allow or None,
                        ),
                        timeout=max(_browser_sm_remaining, 1.0),
                    )
                    _known_browser_urls = {
                        str(_item.get("url") or "") for _item in links
                    }
                    _browser_sm_added = 0
                    for _item in _browser_sm_links:
                        _url = str(_item.get("url") or "")
                        if _url and _url not in _known_browser_urls:
                            links.append(_item)
                            _known_browser_urls.add(_url)
                            _browser_sm_added += 1
                    log.info(
                        "browser sitemap supplement: +%d new URLs (total now %d) "
                        "for %s",
                        _browser_sm_added,
                        len(links),
                        uni_name,
                    )
                except asyncio.TimeoutError:
                    log.warning(
                        "browser sitemap supplement timed out within remaining "
                        "discovery budget for %s",
                        uni_name,
                    )
                except Exception as _browser_sm_exc:  # noqa: BLE001
                    log.warning(
                        "browser sitemap supplement failed for %s: %s",
                        uni_name,
                        _browser_sm_exc,
                    )
            else:
                log.warning(
                    "browser sitemap supplement skipped for %s — only %.1fs "
                    "remain in discovery budget",
                    uni_name,
                    _browser_sm_remaining,
                )

        # ── Fallback 2: Wayback Machine CDX API ──────────────────────────────
        # If even the browser is blocked (aggressive bot detection, CAPTCHA,
        # IP bans), the Internet Archive CDX index gives us the full set of
        # URLs Wayback has ever crawled for this domain — completely free,
        # no API key, and cannot be blocked because we query archive.org.
        #
        # Three firing modes (tri-state use_wayback):
        #   - True  → supplemental: ALWAYS run CDX after BFS+browser and merge.
        #             Use for sites where BFS+browser structurally undercount
        #             the catalogue (e.g. QUT: CF-walled + JS-SPA ~56/~200).
        #   - None  → fallback-only (default): run CDX only when all other
        #             discovery tiers returned 0 links.
        #   - False → never: skip Wayback entirely, even when links==0.
        #             Use for Cloudflare-blocked sites where archive.org has
        #             no useful coverage and the 10s CDX query is pure waste
        #             (e.g. JCU).
        _use_wayback = _uni_cfg.discovery.use_wayback  # Optional[bool]: True/None/False
        # Short-circuit for MQ: when MQ-specific sweep produced links, skip
        # Wayback — archive.org has shallow coverage of this Cloudflare-
        # walled host and the tier would just add latency / noise.
        if (
            not _targeted_retry
            and not _archive_wayback_done
            and _use_wayback is not False
            and (not links or _use_wayback)
            and not (_is_mq_host and links)
            and not _disc_cache_hit
        ):
            try:
                from app.services.scraper.wayback_discover import wayback_discover
                if links and _use_wayback:
                    await emit(
                        "status",
                        f"[DISCOVER] use_wayback=True — running Wayback CDX "
                        f"in addition to {len(links)} BFS+browser link(s) to "
                        f"sweep the full archived catalogue...",
                        phase="discover",
                    )
                else:
                    await emit(
                        "status",
                        "[DISCOVER] Browser discovery returned 0 links — "
                        "trying Wayback Machine CDX archive...",
                        phase="discover",
                    )
                _wb_links = await wayback_discover(
                    scrape_url,
                    max_courses=max_courses,
                    emit=emit,
                    cdx_url_prefix=getattr(
                        _uni_cfg.discovery, "wayback_cdx_prefix", None
                    ),
                )
                if _wb_links:
                    log.info(
                        "wayback_discover: found %d course URLs for %s",
                        len(_wb_links), uni_name,
                    )
                if links and _wb_links:
                    _existing_urls = {item["url"] for item in links}
                    _added = 0
                    for _item in _wb_links:
                        if _item["url"] not in _existing_urls:
                            links.append(_item)
                            _existing_urls.add(_item["url"])
                            _added += 1
                    log.info(
                        "wayback_discover merge: +%d new URLs (total now %d) for %s",
                        _added, len(links), uni_name,
                    )
                elif _wb_links:
                    links = _wb_links
            except Exception as _wb_exc:  # noqa: BLE001
                log.warning(
                    "wayback_discover failed for %s: %s", uni_name, _wb_exc
                )

        # ── UTAS Wayback URL normalisation ───────────────────────────────────
        # The Wayback CDX archives pre-2016 UTAS URLs in the legacy format:
        #   /courses/2015/<faculty>/courses/<code>-<name>
        # The current UTAS site uses:
        #   /courses/<faculty>/courses/<code>-<name>
        # Rewrite the old format to the new so that (a) allow_url_patterns
        # accepts them and (b) the actual HTTP fetch hits the live page.
        if _scrape_host in ("www.utas.edu.au", "utas.edu.au") and links:
            import re as _re
            _utas_legacy = _re.compile(r"(/courses)/\d{4}/([^/]+/courses/)")
            _normalised = 0
            for _lnk in links:
                _new = _utas_legacy.sub(r"\1/\2", _lnk["url"])
                if _new != _lnk["url"]:
                    _lnk["url"] = _new
                    _normalised += 1
            if _normalised:
                log.info(
                    "utas_wayback_normalise: rewrote %d legacy /courses/YYYY/… URLs "
                    "to current /courses/… format for %s",
                    _normalised, uni_name,
                )
                # Dedup in case normalisation created collisions
                _seen_norm: set[str] = set()
                _deduped: list[dict] = []
                for _lnk in links:
                    if _lnk["url"] not in _seen_norm:
                        _seen_norm.add(_lnk["url"])
                        _deduped.append(_lnk)
                links = _deduped

        # ── Autonomous XHR/Fetch API discovery ───────────────────────────────
        # When discovery.auto_api_discovery: true is set in the per-uni YAML
        # AND all preceding tiers (YAML API, auto_config API, BFS, browser,
        # Wayback) produced fewer than 10 course links, run the XHR bridge:
        #   1. Open the listing page in Playwright and intercept JSON calls.
        #   2. Classify the best candidate (SearchStax, Algolia, Solr, REST…).
        #   3. Build a GenericSearchApiConfig and immediately fetch links.
        #   4. Persist discovered endpoint to auto_config for future scrapes.
        _auto_api_enabled = getattr(_uni_cfg.discovery, "auto_api_discovery", False)
        _AUTO_API_THRESHOLD = 10
        if not _targeted_retry and _auto_api_enabled and len(links) < _AUTO_API_THRESHOLD:
            log.info(
                "[AUTO_API] auto_api_discovery=True and only %d links so far — "
                "running XHR intercept on %s",
                len(links), scrape_url,
            )
            await emit(
                "status",
                f"[AUTO DISCOVER] only {len(links)} course links from standard tiers "
                f"— scanning XHR traffic to find search API…",
                phase="discover",
            )
            try:
                from app.services.scraper.auto_api_discovery import run_auto_api_discovery
                _auto_links = await run_auto_api_discovery(
                    listing_url=scrape_url,
                    university_id=uni_id,
                    db=db,
                    emit=emit,
                )
                if _auto_links:
                    log.info(
                        "[AUTO_API] %d course links from auto-discovered API — "
                        "replacing %d standard-tier links",
                        len(_auto_links), len(links),
                    )
                    links = _auto_links
                    await emit(
                        "status",
                        f"[AUTO DISCOVER] found {len(links)} course links via "
                        f"auto-discovered API — skipping BFS/browser for next run",
                        phase="discover",
                    )
                else:
                    log.info(
                        "[AUTO_API] no API found or 0 links returned — keeping "
                        "%d links from standard tiers",
                        len(links),
                    )
            except Exception as _aad_exc:
                log.error(
                    "[AUTO_API] auto_api_discovery failed: %s",
                    _aad_exc, exc_info=True,
                )

        # ── Extra course URLs (surgical YAML override) ───────────────────────
        # Explicit URLs listed under discovery.extra_course_urls in the per-uni
        # YAML are injected here, AFTER all discovery tiers, bypassing BFS /
        # sitemap / browser / Wayback entirely.  Only use for known-CRICOS
        # courses that every discovery tier consistently misses.
        _extra_urls = getattr(_uni_cfg.discovery, "extra_course_urls", [])
        _extras_fallback_only = bool(
            getattr(
                _uni_cfg.discovery,
                "extra_course_urls_fallback_only",
                False,
            )
        )
        _yaml_api_succeeded = bool(locals().get("_yaml_api_links"))
        if _extra_urls and not (_extras_fallback_only and _yaml_api_succeeded):
            # Insert / move extra URLs to the 1/3 mark of the discovered list.
            # Position 0 (front) is too early: the browser discovery session
            # just finished and Cloudflare's rate-limit counter hasn't cleared
            # yet — the course gets 429 immediately.  Position N-1 (back) is
            # too late: accumulated requests have re-triggered the rate-limit.
            # The 1/3 mark lands ~10 min into the extraction run (empirically
            # validated on UTAS), right when the rate limit window resets and
            # arts-soc pages become accessible — matching the timing of other
            # arts-soc courses (e7h, e6j, e5n) that successfully stage.
            _insert_pos = max(0, len(links) // 3)
            _injected, _moved = _inject_extra_course_urls(
                links, _extra_urls, targeted_retry=_targeted_retry,
            )
            if _injected or _moved:
                log.info(
                    "extra_course_urls: injected %d new + moved %d existing URL(s) "
                    "to position %d/%d for %s",
                    _injected, _moved, _insert_pos, len(links), uni_name,
                )
        elif _extra_urls and _extras_fallback_only and _yaml_api_succeeded:
            log.info(
                "extra_course_urls: skipped %d fallback-only URL(s) because "
                "generic_search_api returned a fresh catalogue for %s",
                len(_extra_urls),
                uni_name,
            )

        if (
            not _targeted_retry
            and getattr(
                _uni_cfg.discovery,
                "segi_wordpress_supplement",
                False,
            )
        ):
            try:
                from app.services.scraper.segi_wordpress_discover import (
                    discover_segi_wordpress_courses,
                )

                _segi_links = await discover_segi_wordpress_courses(emit=emit)
                _known = {str(item.get("url") or "") for item in links}
                _added = 0
                for _item in _segi_links:
                    if _item["url"] not in _known:
                        links.append(_item)
                        _known.add(_item["url"])
                        _added += 1
                log.info(
                    "[DISCOVER] SEGi Colleges supplement added %d/%d pages",
                    _added,
                    len(_segi_links),
                )
            except Exception as _segi_exc:  # noqa: BLE001
                log.error(
                    "SEGi Colleges WordPress supplement failed: %s",
                    _segi_exc,
                    exc_info=True,
                )

        # ── Rendered listing pages: Scrape.do render for Angular/React SPA catalogues ──
        # When discovery.render_listing_pages is set the orchestrator renders each URL
        # via Scrape.do headless Chrome and harvests course links from the live DOM.
        # Use for paginated SPA search pages that expose different courses per page=N
        # and whose full catalogue is invisible to plain static fetching (e.g. UWL
        # Angular search at /courses/search?query=&page=N, 37 results per page).
        # Runs AFTER all other tiers so it supplements rather than replaces BFS.
        _render_pages = list(getattr(_uni_cfg.discovery, "render_listing_pages", None) or [])
        if not _targeted_retry and _render_pages:
            # When render_listing_pages_static is set, the listing pages are
            # server-side rendered and the course links are present in the raw
            # HTML without JS — use the cheaper render=False call (~1 credit vs ~5).
            _listing_outcomes: list[dict] = []
            try:
                await _apply_render_listing_pages(
                    links=links,
                    scrape_url=scrape_url,
                    render_pages=_render_pages,
                    allow_patterns=list(_uni_cfg.discovery.allow_url_patterns or []),
                    block_patterns=list(_uni_cfg.discovery.block_url_patterns or []),
                    render_static=bool(getattr(_uni_cfg.discovery, "render_listing_pages_static", False)),
                    emit=emit,
                    page_outcomes=_listing_outcomes,
                )
            finally:
                # Keep the evidence even when the provider aborts discovery.
                _dc_pages = dict(job.discovered_config or {})
                _dc_pages["listing_page_summary"] = _listing_page_summary(
                    _render_pages, _listing_outcomes,
                )
                _dc_pages["listing_page_summary"]["expected_min_courses"] = (
                    getattr(_uni_cfg.discovery, "expected_min_courses", None)
                )
                job.discovered_config = _dc_pages
                await db.commit()

        # ── Raw discovery count (before any post-filter like must_contain) ───────
        # summary["discovered"] will be updated again after must_contain filtering
        # so the DB and UI always reflect the *extractable* count, not the raw one.
        summary["discovered_raw"] = len(links)
        summary["discovered"] = len(links)   # placeholder — overwritten below
        _ph_marks["disc_end"] = time.monotonic()  # C4 phase timing
        # C1: capture a sanitized (name+url only) snapshot of the RAW discovered
        # links for the 7-day cache.  Skipped when this run itself was served
        # from the cache, or when link dicts embed provider payloads
        # (SearchStax/Swiftype prebuilt results must never be cached — they'd
        # be served stale and are huge).  Written at end-of-run only if the
        # run stayed healthy (configured coverage floor, fetch-fail rate <30%).
        _c1_links_for_cache: list[dict] = []
        if not _targeted_retry and not _disc_cache_hit and links:
            _c1_payload_keys = ("searchstax_result", "swiftype_result", "payload")
            _c1_has_payload = any(
                any(_k in _lk for _k in _c1_payload_keys) for _lk in links[:20]
            )
            if not _c1_has_payload:
                _c1_links_for_cache = [
                    {"name": _lk.get("name"), "url": _lk.get("url")}
                    for _lk in links
                    if _lk.get("url")
                ]
        # Course-link count BEFORE fee-page entries are appended — the
        # write-through health gate must count real course links only.
        _c1_course_link_n = len(_c1_links_for_cache)
        if _c1_links_for_cache and _discover_blocked_fee_urls:
            # Persist BFS-blocked fee-page URLs alongside the course links so
            # the central-fee-page fallback keeps working on cache-hit runs.
            _c1_links_for_cache.extend(
                {"url": _u, "fee_page": True}
                for _u in dict.fromkeys(_discover_blocked_fee_urls)
            )
        if _c1_links_for_cache and _c1_scope_key:
            from app.services.scraper.discovery_cache_scope import (
                discovery_cache_metadata as _discovery_cache_metadata,
            )
            _c1_metadata = _discovery_cache_metadata(
                scrape_url=scrape_url,
                scope_key=_c1_scope_key,
            )
            from app.services.scraper.http_fetcher import (
                export_wayback_timestamps as _export_wayback_timestamps_for_cache,
            )
            _c1_wayback_timestamps = _export_wayback_timestamps_for_cache()
            if _c1_wayback_timestamps:
                _c1_metadata["wayback_timestamps"] = _c1_wayback_timestamps
            _c1_links_for_cache.append(_c1_metadata)
        elif _c1_links_for_cache:
            # A cache row without scope metadata would be intentionally
            # unreadable. Avoid writing one when fingerprinting failed.
            log.warning(
                "[DISCOVER] cache snapshot discarded — scope fingerprint "
                "unavailable; full discovery result remains usable"
            )
            _c1_links_for_cache = []
        if not _targeted_retry and _uni_cfg.discovery.static_catalogue_urls:
            from app.services.scraper.catalogue_inventory import read_static_catalogue
            _inventory = await read_static_catalogue(
                _uni_cfg.discovery.static_catalogue_urls, scrape_url,
                _uni_cfg.discovery.allow_url_patterns, _uni_cfg.discovery.block_url_patterns,
                max_courses=max_courses,
                prefer_current_year_slug=_uni_cfg.discovery.prefer_current_year_slug,
            )
            links = _inventory["selected"]
            _catalogue_inventory = _inventory["inventory"]
            job.discovered_config = {
                **(job.discovered_config or {}),
                "catalogue_inventory": _catalogue_inventory,
                "catalogue_total": _inventory.get("catalogue_total") or _inventory["total"],
                "effective_catalogue_total": _inventory.get("effective_catalogue_total") or _inventory["total"],
                "catalogue_found": len(links),
                "catalogue_gap_pct": _inventory.get("catalogue_gap_pct", 0.0),
                "catalogue_gap_warning": bool(_inventory.get("catalogue_gap_warning")),
                "joint_honours_hubs_skipped": _inventory.get("joint_honours_hubs_skipped", 0),
            }
            if _inventory.get("catalogue_gap_warning"):
                await emit(
                    "status",
                    f"[DISCOVER WARNING] Official catalogue gap > 2%: found {len(links)} of "
                    f"{_inventory.get('effective_catalogue_total', _inventory['total'])} "
                    f"(reported total {_inventory.get('catalogue_total', _inventory['total'])}, "
                    f"gap {_inventory.get('catalogue_gap_pct', 0.0)}%)",
                    phase="discover",
                    kind="catalogue_coverage_gap",
                    count=len(links),
                    total_candidates=_inventory.get("catalogue_total") or _inventory["total"],
                    gap_pct=_inventory.get("catalogue_gap_pct", 0.0),
                )
            await emit("status", format_fast_mode_cap_message(
                len(links), _inventory.get("catalogue_total") or _inventory["total"], fast_mode=bool(job.fast_mode)),
                phase="discover", kind="static_catalogue_inventory",
                count=len(links), total_candidates=_inventory.get("catalogue_total") or _inventory["total"])
        elif not _targeted_retry and links and not _catalogue_inventory:
            _catalogue_inventory = [
                {
                    "url": str(l["url"]).rstrip("/"),
                    "name": (l.get("name") or "").strip(),
                    "warnings": [],
                    "outcome": "selected",
                    "reason": None,
                }
                for l in links
                if isinstance(l, dict) and l.get("url")
            ]
        if not _targeted_retry and links and _uni_cfg.discovery.prefer_current_year_slug:
            from app.services.scraper.discovery import filter_archived_year_slugs as _filter_archived_slugs

            links, _archived_excluded = _filter_archived_slugs(links)
            for _arch in _archived_excluded:
                _catalogue_outcomes[_arch["url"].rstrip("/")] = {
                    "outcome": "excluded", "reason": "archived_year_slug",
                }
                # Discovery exclusions are not completed extraction skips.
                _samples = skip_reason_samples.setdefault("archived_year_slug", [])
                if len(_samples) < 25:
                    _samples.append({
                        "url": _arch["url"],
                        "name": _arch.get("name") or "",
                        "reason": "archived_year_slug",
                    })
                log.info(
                    "[DISCOVER SKIP] archived_year_slug url=%s canonical_present=%s",
                    _arch["url"],
                    _arch.get("canonical_present"),
                )
            if _archived_excluded:
                await emit(
                    "status",
                    f"[DISCOVER] Excluded {len(_archived_excluded)} archived year-suffixed course slug(s) in favour of current pages",
                    phase="discover",
                    count=len(_archived_excluded),
                    reason="archived_year_slug",
                )
        log.info(
            "Discovered %d raw candidate course link(s) for %s",
            len(links), uni_name,
        )
        await emit(
            "status",
            (
                format_fast_mode_cap_message(len(links), len(links), fast_mode=True)
                if job.fast_mode
                else f"Discovered {len(links)} raw candidate course link(s)"
            ),
            phase="discover",
            count=len(links),
            fast_mode=bool(job.fast_mode),
        )
        # Update progress counters so UI sees total_found (pre-filter for now;
        # overwritten after must_contain below with the post-filter count).
        job.total_found = len(links)
        job.heartbeat_at = datetime.now(timezone.utc)
        await db.commit()

        # ── Tier 7: operator alert when all discovery tiers yield < 3 candidates ──
        # A threshold of 3 (not 1 or 0) catches "almost empty" runs that
        # currently complete silently but produce no usable data.  We persist
        # the alert to discovery_failure_alerts and push via Slack/email so
        # operators see it without tailing logs.
        _TIER7_THRESHOLD = 3
        # Explicit selected URLs bypass catalogue discovery. Their outcome is
        # checked at finalization, not against a whole-catalogue size floor.
        if not _targeted_retry and len(links) < _TIER7_THRESHOLD:
            try:
                _diag = {
                    "scrape_url": scrape_url,
                    "candidates_found": len(links),
                    "fast_mode": bool(job.fast_mode),
                    "discovered_at": datetime.now(timezone.utc).isoformat(),
                    "uni_slug": _uni_cfg.slug,
                }
                await _persist_and_deliver_discovery_failure_alert(
                    db,
                    job=job,
                    uni_id=uni_id,
                    uni_name=uni_name,
                    scrape_url=scrape_url,
                    candidates_found=len(links),
                    diagnostic=_diag,
                )
                log.warning(
                    "[TIER7] Discovery failure alert persisted for %s "
                    "(candidates=%d, job=%s)",
                    uni_name, len(links), job.runtime_job_id,
                )
            except Exception as _t7_exc:  # noqa: BLE001
                log.error("[TIER7] Failed to persist/deliver discovery alert: %s", _t7_exc)

        # ── Expected minimum courses warning ─────────────────────────────────
        _expected_min = getattr(getattr(_uni_cfg, "discovery", None), "expected_min_courses", None)
        if _expected_min and len(links) < _expected_min:
            _min_warn = (
                f"[WARN] Discovery incomplete: expected {_expected_min}+ courses, "
                f"found {len(links)}.  "
                f"Add course listing URLs as discovery.seed_urls in the YAML/Recipe Editor "
                f"and rerun.  Suggested listing pages: /study/undergraduate/courses, "
                f"/study/postgraduate/courses, /courses, /courses/search."
            )
            log.warning(
                "[EXPECTED_MIN] University %s: expected≥%d found=%d — "
                "discovery may be incomplete.  Consider adding seed_urls.",
                uni_name, _expected_min, len(links),
            )
            await emit("status", _min_warn, phase="discover", kind="expected_min_warning", level="warning")

        # Zero-discovery = hard failure. The site is either blocking our
        # crawler (403/Cloudflare), misconfigured, or the URL changed.
        # Marking as "completed" with 0 found hides the real error and
        # causes the UI to silently show the job as successful even though
        # nothing was scraped — and any automated retry loop will keep
        # spinning up new jobs that all fail the same way.
        if len(links) == 0:
            err_msg = (
                f"Discovery returned 0 course links from {scrape_url}. "
                "The site may be blocking the crawler (403/Cloudflare) or "
                "the scrape URL is incorrect. No courses were staged."
            )
            await emit(
                "status",
                f"[ERROR] {err_msg}",
                phase="discover",
                kind="discovery_failed",
                level="error",
            )
            await emit(
                "done",
                f"══ FAILED ══ Found:0 | Staged:0 | Skipped:0 | Errors:0",
                phase="complete",
                totalFound=0,
                imported=0,
                skipped=0,
                errors=0,
                level="error",
            )
            job.status = "failed"
            job.error_message = err_msg[:1000]
            job.completed_at = datetime.now(timezone.utc)
            await db.commit()
            # The outer try-finally will cancel stop_poll_task / heartbeat_task.
            return {"ok": False, "reason": "discovery_failed", **summary}

        # University-level PDF data (fee schedule, admissions/IELTS policy)
        # — fetched ONCE per job, used as last-resort fallback for every course.
        #
        # Per-uni YAML override: extraction.fees.fees_pdf_url (and the english
        # equivalent) must be merged into uni_scrape_config BEFORE this call,
        # because load_university_pdf_data reads scrape_config["uniPages"]["feesPdf"]
        # — not the YAML directly. The same overrides are also injected into
        # effective_config below (Priority 0.5) for prefetch_central_pages.
        # Both injections are opt-in via YAML; empty defaults are no-ops with
        # zero global impact. Without this merge, per-uni PDF URLs (e.g.
        # Federation's HE fee schedule) would be invisible to the per-course
        # PDF matcher even though they're in the YAML.
        try:
            from app.services.scraper.config.context import get_uni_config as _get_uc
            _pdf_yaml_cfg = _get_uc()
        except Exception:  # noqa: BLE001
            _pdf_yaml_cfg = None
        if _pdf_yaml_cfg is not None:
            if uni_scrape_config is None:
                uni_scrape_config = {}
            _pdf_pages = uni_scrape_config.setdefault("uniPages", {})
            _pdf_fees = _pdf_yaml_cfg.extraction.fees
            if _pdf_fees.fees_pdf_url and not _pdf_pages.get("feesPdf"):
                _pdf_pages["feesPdf"] = _pdf_fees.fees_pdf_url
                log.info(
                    "[YAML] injected fees_pdf_url into uni_scrape_config: %s",
                    _pdf_fees.fees_pdf_url,
                )
            _pdf_eng = _pdf_yaml_cfg.extraction.english
            if _pdf_eng.requirements_pdf_url and not _pdf_pages.get("requirementsPdf"):
                _pdf_pages["requirementsPdf"] = _pdf_eng.requirements_pdf_url
                log.info(
                    "[YAML] injected english requirements_pdf_url into uni_scrape_config: %s",
                    _pdf_eng.requirements_pdf_url,
                )

        # Phase 6: Autonomous PDF discovery — when feesPdf or requirementsPdf
        # is still unconfigured after YAML injection, crawl the university's
        # main page and fee/admission sub-paths to discover and classify PDFs.
        # Discovered URLs are cached in auto_config["_discovered_pdfs"] so
        # subsequent scrapes reuse them without re-probing the site.
        try:
            _p6_pages = (uni_scrape_config or {}).setdefault("uniPages", {})
            _p6_needs_fee = not _p6_pages.get("feesPdf")
            _p6_needs_req = not _p6_pages.get("requirementsPdf")
            if (_p6_needs_fee or _p6_needs_req) and scrape_url:
                _p6_ac = (uni_scrape_config or {}).get("auto_config") or {}
                _p6_cached: list[dict] = _p6_ac.get("_discovered_pdfs") or []
                if not _p6_cached:
                    from app.services.scraper.pdf_link_discoverer import (
                        discover_pdf_links_for_university as _p6_discover,
                    )
                    _p6_links = await _p6_discover(scrape_url, emit=emit)
                    _p6_cached = [lnk.to_dict() for lnk in _p6_links[:10]]
                    if _p6_cached:
                        # Persist into auto_config for reuse on next run.
                        # IMPORTANT: if uni_scrape_config was None when _p6_pages
                        # was created (line above), _p6_pages pointed at a temporary
                        # detached dict.  After reassigning uni_scrape_config to a
                        # real dict we must re-anchor _p6_pages so that subsequent
                        # _p6_pages["feesPdf"] writes reach the live config dict
                        # (otherwise effective_config never sees feesPdf, has_fee_page
                        # stays False, and discover_fee_url_from_course_pages fires
                        # unexpectedly — its exception silently aborts central_pages).
                        if uni_scrape_config is None:
                            uni_scrape_config = {}
                            _p6_pages = uni_scrape_config.setdefault("uniPages", {})
                        uni_scrape_config.setdefault("auto_config", {}).update(
                            {"_discovered_pdfs": _p6_cached}
                        )
                        log.info(
                            "[P6] Discovered %d PDF candidates for %s; cached in auto_config",
                            len(_p6_cached), scrape_url[:60],
                        )
                for _p6_item in _p6_cached:
                    _p6_cat = (_p6_item.get("best_category") or "").strip()
                    _p6_url = (_p6_item.get("url") or "").strip()
                    if not _p6_url:
                        continue
                    if _p6_cat == "fee_schedule" and _p6_needs_fee:
                        _p6_pages["feesPdf"] = _p6_url
                        _p6_needs_fee = False
                        log.info("[P6] Auto-injected feesPdf: %s", _p6_url[:80])
                        await emit(
                            "status",
                            f"[PDF] Auto-discovered fee schedule PDF: {_p6_url.split('/')[-1][:50]}",
                            phase="discover",
                            pdf_auto_fee=_p6_url,
                        )
                    elif _p6_cat == "entry_requirements" and _p6_needs_req:
                        _p6_pages["requirementsPdf"] = _p6_url
                        _p6_needs_req = False
                        log.info("[P6] Auto-injected requirementsPdf: %s", _p6_url[:80])
                        await emit(
                            "status",
                            f"[PDF] Auto-discovered requirements PDF: {_p6_url.split('/')[-1][:50]}",
                            phase="discover",
                            pdf_auto_req=_p6_url,
                        )
        except Exception as _p6_exc:  # noqa: BLE001
            log.warning("[P6] PDF auto-discovery failed: %s", _p6_exc)

        try:
            uni_pdf_data = await load_university_pdf_data(uni_scrape_config, uni_country)
        except Exception as exc:  # noqa: BLE001
            log.warning("uni-pdf load failed: %s", exc)
            uni_pdf_data = {}
        if uni_pdf_data:
            await emit(
                "status",
                f"Loaded uni-level PDF data: fee={'yes' if uni_pdf_data.get('fee') else 'no'} english={'yes' if uni_pdf_data.get('english') else 'no'} entry_req={'yes' if uni_pdf_data.get('entry_requirements') else 'no'}",
                phase="discover",
                pdf_fee=bool(uni_pdf_data.get("fee")),
                pdf_english=bool(uni_pdf_data.get("english")),
            )

        # Bug 2: central-pages pre-fetch — scrape_config['uniPages']['feePage'] /
        # ['entryPage'] ONCE before the course loop, cache results in memory for
        # the duration of this job.  Universities like KBS publish fees and IELTS
        # requirements on a single central page rather than per course.
        #
        # Auto-discovery: if no feePage is manually configured in scrape_config,
        # sample a few discovered course pages and vote for the most-cited fee
        # URL (anchor-text + path heuristics).  Inject the winner into a local
        # copy of scrape_config so prefetch_central_pages can fetch it.
        central_data: dict | None = None
        try:
            from app.services.scraper.central_pages import (
                discover_english_url_from_course_pages,
                discover_fee_url_from_course_pages,
                prefetch_central_pages,
            )

            effective_config = dict(uni_scrape_config or {})

            # ── Priority 0: host-based defaults (injected before UI overrides
            # so the UI can still override them if needed) ───────────────────
            # UOW does not persist its english-requirements URL in scrape_config
            # but publishes a stable central page that we can hard-code here.
            # Absence of this injection means every UOW scrape stages courses
            # with no IELTS/PTE values despite the information being publicly
            # available.
            _scrape_host_eff = (_scrape_host or "").lower()
            if _scrape_host_eff in ("www.uow.edu.au", "uow.edu.au"):
                _uow_pages = effective_config.setdefault("uniPages", {})
                if not _uow_pages.get("entryPage") and not _uow_pages.get("requirementsPage"):
                    _uow_pages["entryPage"] = (
                        "https://www.uow.edu.au/study/apply/english-requirements/"
                    )

            # Bond University: fees and IELTS are JS-rendered (XHR-loaded) so
            # Playwright and Gemini both see empty content for those fields.
            # Bond publishes a stable central English-requirements page that we
            # can hard-code here — same pattern as UOW above.  Without this,
            # every Bond course stages with blank IELTS/PTE/TOEFL values.
            if _scrape_host_eff in ("bond.edu.au", "www.bond.edu.au"):
                _bond_pages = effective_config.setdefault("uniPages", {})
                if not _bond_pages.get("entryPage") and not _bond_pages.get("requirementsPage"):
                    _bond_pages["entryPage"] = (
                        "https://bond.edu.au/international-students/"
                        "english-language-requirements"
                    )

            # ── Priority 0.5: per-uni YAML overrides ────────────────────────
            # extraction.fees.central_page / fees_pdf_url from per-uni YAML
            # are injected here, BEFORE UI overrides (Priority 1) so the UI
            # can still override. Opt-in via YAML only — empty defaults are
            # no-ops, no global impact. Fixes universities like Federation
            # whose individual course pages don't expose international fees
            # but publish a stable central fee schedule URL.
            try:
                from app.services.scraper.config.context import get_uni_config
                _yaml_cfg = _select_yaml_config(get_uni_config(), _uni_cfg)
            except Exception:  # noqa: BLE001
                _yaml_cfg = _uni_cfg
            if _yaml_cfg is not None:
                _yaml_fees = _yaml_cfg.extraction.fees
                _yaml_pages = effective_config.setdefault("uniPages", {})
                if _inject_yaml_fee_page(effective_config, _yaml_fees):
                    await emit(
                        "status",
                        f"[YAML] fee page from per-uni config: {_yaml_fees.central_page}",
                        phase="discover",
                        kind="yaml_fee_page",
                        url=_yaml_fees.central_page,
                    )
                if _yaml_fees.fees_pdf_url and not _yaml_pages.get("feesPdf"):
                    _yaml_pages["feesPdf"] = _yaml_fees.fees_pdf_url
                    await emit(
                        "status",
                        f"[YAML] fees PDF from per-uni config: {_yaml_fees.fees_pdf_url}",
                        phase="discover",
                        kind="yaml_fees_pdf",
                        url=_yaml_fees.fees_pdf_url,
                    )
                _yaml_eng = _yaml_cfg.extraction.english
                if _yaml_eng.central_page and not (
                    _yaml_pages.get("entryPage") or _yaml_pages.get("requirementsPage")
                ):
                    _yaml_pages["entryPage"] = _yaml_eng.central_page
                    _yaml_pages["requirementsPage"] = _yaml_eng.central_page
                    await emit(
                        "status",
                        f"[YAML] english page from per-uni config: {_yaml_eng.central_page}",
                        phase="discover",
                        kind="yaml_english_page",
                        url=_yaml_eng.central_page,
                    )
                # Degree-level-specific English pages (central_page_ug / central_page_pg).
                # These override the general central_page for their respective degree
                # levels and are fetched separately so UG courses never inherit PG IELTS.
                if _yaml_eng.central_page_ug and not _yaml_pages.get("entryPageUG"):
                    _yaml_pages["entryPageUG"] = _yaml_eng.central_page_ug
                    await emit(
                        "status",
                        f"[YAML] undergraduate english page: {_yaml_eng.central_page_ug}",
                        phase="discover",
                        kind="yaml_english_page_ug",
                        url=_yaml_eng.central_page_ug,
                    )
                if _yaml_eng.central_page_pg and not _yaml_pages.get("entryPagePG"):
                    _yaml_pages["entryPagePG"] = _yaml_eng.central_page_pg
                    await emit(
                        "status",
                        f"[YAML] postgraduate english page: {_yaml_eng.central_page_pg}",
                        phase="discover",
                        kind="yaml_english_page_pg",
                        url=_yaml_eng.central_page_pg,
                    )

            # ── Priority 1: request-body overrides (UI Advanced fields) ─────
            # The router stores these in job.request_payload so the orchestrator
            # can apply them without touching the persistent scrape_config.
            # Precedence: UI override > DB scrape_config > auto-discovery.
            rp = job.request_payload or {}
            _ui_overrides: dict[str, str | None] = {
                # feePage maps directly
                "feePage": rp.get("feePage"),
                # requirementsPage from UI → both entry-point keys in central_pages
                "entryPage": rp.get("requirementsPage"),
                "requirementsPage": rp.get("requirementsPage"),
                "scholarshipPage": rp.get("scholarshipPage"),
                "academicRequirementsPage": rp.get("academicRequirementsPage"),
            }
            _applied_overrides = _apply_central_page_overrides(
                effective_config,
                _ui_overrides,
                _yaml_cfg.extraction.fees if _yaml_cfg is not None else None,
            )
            if _applied_overrides:
                await emit(
                    "status",
                    f"[OVERRIDE] Applying {len(_applied_overrides)} UI advanced field(s): {', '.join(_applied_overrides[:2])}{'...' if len(_applied_overrides) > 2 else ''}",
                    phase="discover",
                    kind="config_override",
                    overrides=_applied_overrides,
                )

            _eff_uni_pages = effective_config.get("uniPages") or {}
            has_fee_page = bool(
                # feePage: explicit HTML fee schedule URL
                _eff_uni_pages.get("feePage")
                # feesPdf: YAML fees_pdf_url (e.g. Federation's HE tuition PDF).
                # Without this check, a university whose YAML configures
                # fees_pdf_url (→ uniPages["feesPdf"]) but has no HTML feePage
                # incorrectly sees has_fee_page=False, triggers
                # discover_fee_url_from_course_pages, and the vote-based
                # auto-discovery picks a generic nav link (e.g. /apply/) instead
                # of the configured PDF — flooding the review queue with
                # blank-fee courses.
                or _eff_uni_pages.get("feesPdf")
            )
            if _should_auto_discover_fee_page(
                has_fee_page=has_fee_page,
                has_links=bool(links),
                targeted_retry=_targeted_retry,
            ):
                # Bug 7: discovery may have encountered a real fee-page URL and
                # blocked it (correct — it's not a course page) but saved it in
                # _discover_blocked_fee_urls.  Use that URL as the fee candidate
                # BEFORE running the slower discover_fee_url_from_course_pages
                # auto-detection scan, which can return the wrong URL when the
                # site doesn't link to the fee page from individual course pages.
                discovered = None
                if _discover_blocked_fee_urls:
                    discovered = _discover_blocked_fee_urls[0]
                    await emit(
                        "status",
                        f"[CENTRAL] fee page from discover blocked list: {discovered}",
                        phase="discover",
                        kind="central_fee_discovered",
                        url=discovered,
                    )
                if not discovered:
                    course_sample = [lk["url"] for lk in links[:5] if lk.get("url")]
                    base_domain = (uni.website or uni.scrape_url or "").rstrip("/")
                    if not base_domain and course_sample:
                        from urllib.parse import urlparse as _urlparse
                        _p = _urlparse(course_sample[0])
                        if _p.scheme and _p.netloc:
                            base_domain = f"{_p.scheme}://{_p.netloc}"
                            log.warning(
                                "uni %s has empty website/scrape_url; derived base_domain=%s from first course link",
                                uni.id, base_domain,
                            )
                    if not base_domain:
                        log.warning(
                            "skipping fee-page auto-discovery for uni %s: no base_domain available",
                            uni.id,
                        )
                        discovered = None
                    else:
                        try:
                            discovered = await asyncio.wait_for(
                                discover_fee_url_from_course_pages(course_sample, base_domain),
                                timeout=120,
                            )
                        except asyncio.TimeoutError:
                            log.warning(
                                "discover_fee_url_from_course_pages timed out after 120s for %s — skipping",
                                base_domain,
                            )
                            discovered = None
                    if discovered:
                        await emit(
                            "status",
                            f"[CENTRAL] auto-discovered fee page: {discovered}",
                            phase="discover",
                            kind="central_fee_discovered",
                            url=discovered,
                        )
                if discovered:
                    effective_config.setdefault("uniPages", {})["feePage"] = discovered

            # A validated audience recipe may point at the official English
            # requirements page without an admin_config uniPages entry. Feed
            # that URL through the same bounded central prefetch path BEFORE
            # auto-discovery so recipe URLs are not bypassed by a discovery pass.
            effective_config = recipe_central_prefetch_config(
                effective_config,
                uni_scrape_config,
                scrape_url,
                getattr(_uni_cfg.discovery, "allowed_extra_hostnames", ()),
            )

            # Auto-discover central English language requirements page from sampled
            # course pages when none is configured in uniPages or recipe.
            _eng_pages = effective_config.get("uniPages") or {}
            _has_eng_page = bool(
                _eng_pages.get("entryPage")
                or _eng_pages.get("requirementsPage")
                or _eng_pages.get("entryPageUG")
                or _eng_pages.get("entryPagePG")
            )
            if not _has_eng_page and discovered_links:
                _eng_sample = [
                    lnk["url"] for lnk in discovered_links[:5] if lnk.get("url")
                ]
                _eng_base = (
                    f"{urlparse(uni.website or uni.scrape_url).scheme}://"
                    f"{urlparse(uni.website or uni.scrape_url).netloc}"
                    if (uni.website or uni.scrape_url)
                    else ""
                )
                if not _eng_base and _eng_sample:
                    _ep = urlparse(_eng_sample[0])
                    if _ep.scheme and _ep.netloc:
                        _eng_base = f"{_ep.scheme}://{_ep.netloc}"
                if _eng_base and _eng_sample:
                    try:
                        _discovered_eng = await asyncio.wait_for(
                            discover_english_url_from_course_pages(_eng_sample, _eng_base),
                            timeout=60,
                        )
                    except asyncio.TimeoutError:
                        log.warning(
                            "discover_english_url_from_course_pages timed out after 60s for %s — skipping",
                            _eng_base,
                        )
                        _discovered_eng = None
                    if _discovered_eng:
                        effective_config.setdefault("uniPages", {})["requirementsPage"] = _discovered_eng
                        await emit(
                            "status",
                            f"[CENTRAL] auto-discovered english page: {_discovered_eng}",
                            phase="discover",
                            kind="central_english_discovered",
                            url=_discovered_eng,
                        )

            central_data = await prefetch_central_pages(
                effective_config, emit=emit, university_id=uni.id
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("central_pages prefetch failed: %s", exc)
            await emit(
                "status",
                f"[CENTRAL ERROR] prefetch failed: {type(exc).__name__}: {exc}",
                phase="discover",
                kind="central_error",
                error=str(exc),
            )
            central_data = None

        if ((uni_scrape_config or {}).get("recipe") or {}).get("linked_fee_repair") is True:
            central_data = dict(central_data or {})
            central_data["linked_fee_repair"] = True

        # Phase A.5 — pre-extraction gate.  Drop candidates whose URL or
        # link text matches the central blocklist BEFORE we spend any
        # network/extraction budget on them.  Discovery already filters,
        # but it can only see anchor text + URL — once we have the
        # finalised candidate list we run one more strict pass with the
        # canonical ``is_blocked_page`` rules so user-reported leaks
        # like "Pathways to uni", "Saved courses", "Study online",
        # "Year 12 entry" never reach extraction or the staging table.
        try:
            from app.services.scraper.guards import is_blocked_page
        except Exception:  # noqa: BLE001 — never abort the run on import failure
            is_blocked_page = None  # type: ignore[assignment]
        # Pre-compile course_detail_url_patterns once here so they are
        # accessible both in the pre-extraction link gate below AND later
        # at the stage_course call site (which needs skip_url_block=True for
        # URLs that match — see ~line 3663).  Initialised unconditionally so
        # the variable is always in scope even when the is_blocked_page import
        # fails or links is empty at this point.
        _gate_detail_pats_raw = list(
            getattr(_uni_cfg.discovery, "course_detail_url_patterns", None) or []
        )
        _gate_detail_pats: list[re.Pattern] = []
        for _gdp in _gate_detail_pats_raw:
            try:
                _gate_detail_pats.append(re.compile(_gdp))
            except Exception:  # noqa: BLE001 — skip invalid regex
                pass
        await checkpoint_report_urls(
            db, job, _verification, [],
            candidate_urls=[link["url"] for link in links if link.get("url")],
        )
        if is_blocked_page is not None and links:
            kept: list[dict] = []
            block_counts: dict[str, int] = {}

            for _lk in links:
                _u = (_lk.get("url") or "").strip()
                _n = (_lk.get("name") or "").strip()
                # If the URL is explicitly whitelisted by course_detail_url_patterns,
                # bypass the global block-list entirely.
                if _gate_detail_pats and any(p.search(_u) for p in _gate_detail_pats):
                    kept.append(_lk)
                    continue
                try:
                    _b, _r = is_blocked_page(_u, _n)
                except Exception:  # noqa: BLE001
                    _b, _r = (False, "")
                if _b:
                    block_counts[_r] = block_counts.get(_r, 0) + 1
                    await checkpoint_report_urls(
                        db, job, _verification, [_u], excluded=True,
                    )
                    await emit(
                        "status",
                        f"[EXTRACT] gate dropped ({_r}): {_n or _u}",
                        phase="extract",
                        kind="extract_gate_drop",
                        reason=_r,
                        url=_u,
                    )
                    continue
                kept.append(_lk)
            if block_counts:
                _summary = ", ".join(f"{k}={v}" for k, v in sorted(block_counts.items()))
                await emit(
                    "status",
                    f"[EXTRACT] gate dropped {len(links) - len(kept)} non-course candidate(s) — {_summary}",
                    phase="extract",
                    kind="extract_gate_summary",
                    dropped=len(links) - len(kept),
                    kept=len(kept),
                    counts=block_counts,
                )
            links = kept

        # Accumulate dropped URL samples across all filter passes so we can
        # persist them in pipeline_stats for the repair-candidates endpoint.
        _filter_dropped_sample: list[str] = []
        _report_filter_links = list(links)
        _submitted_report_keys = {
            canonical_course_url_key(url)
            for url in (
                ((job.request_payload or {}).get("autonomousVerification") or {})
                .get("submitted_urls", [])
            )
            if isinstance(url, str) and canonical_course_url_key(url)
        }
        # Submission-time validation already limits these to exact detail-shaped
        # URLs on the configured official host. Preserve the links that passed
        # the shared pre-extraction gate so stale discovery recipes cannot
        # discard the course before extraction gets a chance to verify it.
        _direct_report_links = {
            canonical_course_url_key(link.get("url")): link
            for link in links
            if (
                isinstance(link, dict)
                and canonical_course_url_key(link.get("url"))
                in _submitted_report_keys
            )
        }
        _catalogue_report_filters_pending = True

        async def _checkpoint_filtered_report_links(retained):
            nonlocal _report_filter_links
            checkpoint_retained = _report_checkpoint_retained_links(
                list(retained),
                _direct_report_links,
                catalogue_filters_pending=_catalogue_report_filters_pending,
            )
            await checkpoint_report_exclusions(
                db, job, _verification, _report_filter_links, checkpoint_retained,
            )
            _report_filter_links = checkpoint_retained

        # ── Domain Safety Guard ───────────────────────────────────────────────
        # Reject any discovered link whose apex domain differs from the scrape
        # URL's apex domain.  This prevents a slug-collision YAML (e.g. two
        # universities both named "Canterbury" mapping to slug "canterbury") from
        # injecting seed_urls / sitemap / central-pages from the wrong domain and
        # silently staging courses that belong to a different university.
        #
        # Apex domain: strip leading "www." from the hostname.
        # allowed_extra_hostnames (from YAML discovery section) opts specific
        # partner / CDN / handbook hostnames into the allowed set.
        #
        # If ALL links are from the wrong domain the scrape is aborted rather
        # than producing an empty (but misleading) staging result.
        _dom_guard_parsed = _urlparse_mp(scrape_url)
        _dom_scrape_host = (_dom_guard_parsed.netloc or "").lower().removeprefix("www.")
        # SearchStax field_map_as_payload builds payloads entirely from Solr
        # document fields — no pages are fetched.  The "URL" in each link dict
        # may be a bare course code (e.g. "WR006J01UMU"), not a real HTTP URL,
        # so the domain guard would fire on 100% of links and abort the scrape.
        # Bypass the guard in this mode; data-contamination risk is zero because
        # the orchestrator never issues HTTP requests against those identifiers.
        if (
            _searchstax_cfg is not None
            and getattr(_searchstax_cfg, "field_map_as_payload", False)
        ):
            _dom_scrape_host = ""  # empty string disables the guard block below
        if _dom_scrape_host:
            _extra_hosts: list[str] = list(
                getattr(getattr(_uni_cfg, "discovery", None), "allowed_extra_hostnames", None)
                or []
            )
            _dom_ok_links: list[dict] = []
            _dom_bad_links: list[dict] = []
            for _lnk in links:
                _lnk_url = _lnk if isinstance(_lnk, str) else _lnk.get("url", "")
                _lnk_host = (_urlparse_mp(_lnk_url).netloc or "").lower().removeprefix("www.")
                _host_ok = (
                    _lnk_host == _dom_scrape_host
                    or _lnk_host.endswith("." + _dom_scrape_host)
                    or any(
                        _lnk_host == _xh.lower().removeprefix("www.")
                        or _lnk_host.endswith("." + _xh.lower().removeprefix("www."))
                        for _xh in _extra_hosts
                    )
                )
                if _host_ok:
                    _dom_ok_links.append(_lnk)
                else:
                    _dom_bad_links.append(_lnk)

            if _dom_bad_links:
                await _checkpoint_filtered_report_links(_dom_ok_links)
                _bad_sample = [
                    (_b if isinstance(_b, str) else _b.get("url", ""))
                    for _b in _dom_bad_links[:5]
                ]
                _bad_pct = int(100 * len(_dom_bad_links) / max(len(links), 1))
                _dom_msg = (
                    f"[DOMAIN GUARD] {len(_dom_bad_links)}/{len(links)} links ({_bad_pct}%) "
                    f"are from a foreign domain and have been BLOCKED. "
                    f"Expected apex domain: {_dom_scrape_host!r}. "
                    f"Sample foreign URLs: {_bad_sample}. "
                    f"This usually means a per-uni YAML has seed_urls / sitemap from the wrong "
                    f"domain (slug collision). Check scraper_config/unis/{_uni_cfg.slug}*.yaml."
                )
                if not _dom_ok_links:
                    log.critical(
                        "DOMAIN GUARD: ALL %d discovered links are from foreign domains — "
                        "aborting scrape to prevent data contamination. "
                        "scrape_url=%r expected_apex=%r sample_foreign=%s",
                        len(_dom_bad_links),
                        scrape_url,
                        _dom_scrape_host,
                        _bad_sample,
                    )
                    await emit(
                        "error",
                        _dom_msg,
                        phase="discover",
                        kind="domain_guard_abort",
                        scrape_url=scrape_url,
                        expected_apex=_dom_scrape_host,
                        foreign_count=len(_dom_bad_links),
                        sample_foreign=_bad_sample,
                    )
                    summary["stage"] = "domain_guard_abort"
                    summary["domain_guard_foreign_count"] = len(_dom_bad_links)
                    summary["domain_guard_expected_apex"] = _dom_scrape_host
                    if _targeted_retry:
                        # A bounded report may use the university's website host
                        # while discovery uses a different catalogue host. Keep
                        # this guard intact, but persist the failed outcome and
                        # alert through the normal exception finalizer.
                        raise RuntimeError(_dom_msg)
                    return {
                        "status": "error",
                        "error": _dom_msg,
                        "summary": summary,
                        "errors": summary.get("errors", 0),
                        "staged": summary.get("staged", 0),
                    }
                else:
                    log.warning(
                        "DOMAIN GUARD: dropped %d foreign-domain link(s) (%d%%) "
                        "from discovered set. scrape_url=%r expected_apex=%r sample=%s",
                        len(_dom_bad_links),
                        _bad_pct,
                        scrape_url,
                        _dom_scrape_host,
                        _bad_sample,
                    )
                    await emit(
                        "warning",
                        _dom_msg,
                        phase="discover",
                        kind="domain_guard_partial",
                        expected_apex=_dom_scrape_host,
                        foreign_count=len(_dom_bad_links),
                        ok_count=len(_dom_ok_links),
                        sample_foreign=_bad_sample,
                    )
                    links = _dom_ok_links
        # ── End Domain Safety Guard ───────────────────────────────────────────

        # Authoritative API-provider short-circuit: these providers already
        # return course records, so every link IS a course.  Post-discovery URL
        # patterns are for BFS/sitemap discovery where arbitrary pages must be
        # filtered. Applying stale generated/admin patterns to provider-owned
        # links drops real courses (for example WLV SearchStax returned 61
        # valid /courses/<slug>/ records that a stale detail allowlist reduced
        # to zero).
        _skip_url_filters_searchstax = _provider_owns_current_links
        if _skip_url_filters_searchstax and links:
            log.info(
                "[EXTRACT] api-provider active — skipping post-discovery URL "
                "filters (API already filtered to course docs; %d links)",
                len(links),
            )

        # Phase A.5b-pre — per-uni YAML block_url_patterns deny-list re-applied.
        # discovery.block_url_patterns is applied inside discover_course_links
        # (BFS phase) but NOT after the browser-discovery merge, so unwanted
        # URLs picked up by the browser pass (e.g. UTAS "-domestic" URLs) still
        # reach extraction.  Re-apply the deny-list here as a final chokepoint,
        # AFTER all discovery tiers, so any URL matching a block pattern is
        # dropped before a browser slot is consumed.  Empty list = no-op.
        _block_pats_raw_a5b: list[str] = (
            list(getattr(_uni_cfg.discovery, "block_url_patterns", None) or [])
            if _uni_cfg and _uni_cfg.discovery else []
        )
        if _block_pats_raw_a5b and links and not _skip_url_filters_searchstax:
            _compiled_block_a5b: list[re.Pattern[str]] = []
            for _bp_str in _block_pats_raw_a5b:
                try:
                    _compiled_block_a5b.append(re.compile(_bp_str, re.IGNORECASE))
                except re.error:
                    log.warning(
                        "discovery.block_url_patterns: invalid regex skipped (Phase A.5b): %s",
                        _bp_str,
                    )
            if _compiled_block_a5b:
                _pre_block_a5b = len(links)
                _block_kept_lks: list[dict] = []
                _block_dropped_detail: list[dict] = []
                for _lk in links:
                    _lk_url = _lk.get("url") or ""
                    if not _link_matches_post_discovery_block(
                        _lk,
                        _compiled_block_a5b,
                    ):
                        _block_kept_lks.append(_lk)
                        continue
                    _drop_rule: str | None = None
                    for _bp_str, _bp_re in zip(_block_pats_raw_a5b, _compiled_block_a5b):
                        if _bp_re.search(_lk_url):
                            _drop_rule = _bp_str
                            break
                    if _drop_rule:
                        _block_dropped_detail.append({"url": _lk_url, "rule": _drop_rule})
                    else:
                        _block_kept_lks.append(_lk)
                links = _block_kept_lks
                _block_dropped_a5b = len(_block_dropped_detail)
                if _block_dropped_a5b:
                    _block_drop_pct = round(_block_dropped_a5b / _pre_block_a5b * 100, 1) if _pre_block_a5b else 0
                    _block_pat_counts: dict[str, int] = {}
                    for _bdd in _block_dropped_detail:
                        _r = _bdd["rule"]
                        _block_pat_counts[_r] = _block_pat_counts.get(_r, 0) + 1
                    _block_dropped_sample = [_bdd["url"] for _bdd in _block_dropped_detail[:10]]
                    _filter_dropped_sample.extend(_block_dropped_sample)
                    log.info(
                        "[EXTRACT] block_url_patterns: dropped %d / %d blocked URLs (%d remain)",
                        _block_dropped_a5b, _pre_block_a5b, len(links),
                    )
                    await emit(
                        "status",
                        f"[EXTRACT] block_url_patterns: dropped {_block_dropped_a5b} blocked URL(s) "
                        f"({len(links)} remain)",
                        phase="extract",
                        kind="extract_block_url_filter",
                        dropped=_block_dropped_a5b,
                        kept=len(links),
                        drop_pct=_block_drop_pct,
                        dropped_sample=_block_dropped_sample,
                        pattern_breakdown=_block_pat_counts,
                        patterns=_block_pats_raw_a5b,
                    )

        # Phase A.5b — per-uni YAML allow_url_patterns whitelist.
        # discovery.allow_url_patterns is applied inside discover_course_links
        # (BFS phase) but NOT after the browser-discovery merge, so non-course
        # URLs picked up by the browser pass still reach extraction.  Re-apply
        # the whitelist here as a final chokepoint, AFTER all discovery tiers
        # and the is_blocked_page gate above, so only URLs matching at least
        # one pattern survive.  Empty list (default) = no-op.
        _allow_pats_raw: list[str] = (
            list(getattr(_uni_cfg.discovery, "allow_url_patterns", None) or [])
            if _uni_cfg and _uni_cfg.discovery else []
        )
        if _allow_pats_raw and links and not _skip_url_filters_searchstax:
            _compiled_allow: list[re.Pattern[str]] = []
            for _ap_str in _allow_pats_raw:
                try:
                    _compiled_allow.append(re.compile(_ap_str, re.IGNORECASE))
                except re.error:
                    log.warning(
                        "discovery.allow_url_patterns: invalid regex skipped: %s", _ap_str
                    )
            if _compiled_allow:
                _pre_allow = len(links)
                _kept_links = [
                    _lk for _lk in links
                    if _link_matches_post_discovery_allow(_lk, _compiled_allow)
                ]
                _dropped_links = [
                    _lk for _lk in links
                    if not _link_matches_post_discovery_allow(_lk, _compiled_allow)
                ]
                links = _kept_links
                _allow_dropped = _pre_allow - len(links)
                if _allow_dropped:
                    await _checkpoint_filtered_report_links(links)
                    _drop_pct = (_allow_dropped / _pre_allow * 100) if _pre_allow else 0
                    _dropped_sample_urls = [
                        _lk.get("url", "") for _lk in _dropped_links[:10] if _lk.get("url")
                    ]
                    _filter_dropped_sample.extend(_dropped_sample_urls)
                    _log_fn = log.warning if _drop_pct > 50 else log.info
                    _log_fn(
                        "[EXTRACT] allow_url_patterns: kept %d / %d (dropped %d = %.0f%% of discovered URLs)%s",
                        len(links), _pre_allow, _allow_dropped, _drop_pct,
                        " — HIGH DROP RATE: the allow_url_patterns may be filtering out"
                        " real course pages; check that the regex matches individual"
                        " course detail URLs, not just category/listing pages."
                        if _drop_pct > 50 else "",
                    )
                    if _drop_pct > 50:
                        for _ds_url in _dropped_sample_urls:
                            log.warning("[EXTRACT] allow_url_patterns dropped: %s", _ds_url)
                    await emit(
                        "status",
                        (
                            f"⚠ URL filter dropped {_allow_dropped} / {_pre_allow} URLs ({_drop_pct:.0f}%) — "
                            f"this may be removing real course pages. "
                            f"Sample dropped: {', '.join(_dropped_sample_urls[:3]) or 'n/a'}"
                            if _drop_pct > 50 else
                            f"[EXTRACT] allow_url_patterns: dropped {_allow_dropped} / {_pre_allow}"
                            f" URL(s) ({_drop_pct:.0f}%) not matching per-uni whitelist"
                            f" ({len(links)} remain)"
                        ),
                        phase="extract",
                        kind="extract_allow_url_filter",
                        dropped=_allow_dropped,
                        kept=len(links),
                        drop_pct=round(_drop_pct, 1),
                        dropped_sample=_dropped_sample_urls,
                        patterns=_allow_pats_raw,
                    )

        # Phase A.5b — per-uni YAML must_contain substring whitelist.
        # discovery.must_contain is applied inside discover_course_links (BFS
        # phase) but NOT after browser/Wayback merges, so URLs picked up by
        # those tiers can bypass the substring requirement.  Re-apply here as
        # the final chokepoint so opt-in unis (e.g. QUT must_contain=["/courses/"])
        # actually drop merged Wayback URLs that lack the required substring
        # (e.g. /about/, /research/ archive cruft).  Empty list (default) = no-op.
        _must_contain_raw: list[str] = (
            list(getattr(_uni_cfg.discovery, "must_contain", None) or [])
            if _uni_cfg and _uni_cfg.discovery else []
        )
        if _must_contain_raw and links:
            _pre_mc = len(links)
            _mc_lower = [_s.lower() for _s in _must_contain_raw if _s]
            _links_before_mc = links  # snapshot before filter for dropped-URL logging
            links = [
                _lk for _lk in links
                if any(_sub in (_lk.get("url") or "").lower() for _sub in _mc_lower)
            ]
            _mc_dropped = _pre_mc - len(links)
            if _mc_dropped:
                await _checkpoint_filtered_report_links(links)
                log.info(
                    "[EXTRACT] must_contain=%s: kept %d / %d (dropped %d URLs)",
                    _mc_lower, len(links), _pre_mc, _mc_dropped,
                )
                # Log the actual dropped URLs so operators can tune the filter
                _dropped_urls = [
                    _lk.get("url", "")
                    for _lk in _links_before_mc
                    if not any(_sub in (_lk.get("url") or "").lower() for _sub in _mc_lower)
                ]
                _filter_dropped_sample.extend(_dropped_urls[:10])
                for _du in _dropped_urls[:20]:
                    log.info("[EXTRACT] must_contain drop: %s", _du)
                if len(_dropped_urls) > 20:
                    log.info(
                        "[EXTRACT] must_contain: ... and %d more dropped URLs",
                        len(_dropped_urls) - 20,
                    )
                await emit(
                    "status",
                    f"[EXTRACT] must_contain={_mc_lower}: dropped {_mc_dropped} URL(s) "
                    f"({len(links)} remain). First dropped: "
                    f"{_dropped_urls[0] if _dropped_urls else 'n/a'}",
                    phase="extract",
                    kind="extract_must_contain_filter",
                    dropped=_mc_dropped,
                    kept=len(links),
                    dropped_sample=_dropped_urls[:5],
                    patterns=_must_contain_raw,
                )

        # Phase A.5c — per-uni YAML course_detail_url_patterns final extraction gate.
        # When non-empty, only candidate URLs matching at least one regex are kept
        # for extraction.  Unlike allow_url_patterns (which restricts BFS crawling),
        # this filter runs AFTER all discovery tiers and lets the BFS crawl listing /
        # category pages freely while restricting extraction to URLs that look like
        # genuine course-detail pages.  Logs each dropped/kept URL so operators can
        # confirm the filter is working correctly.
        _cdp_raw: list[str] = (
            list(getattr(_uni_cfg.discovery, "course_detail_url_patterns", None) or [])
            if _uni_cfg and _uni_cfg.discovery else []
        )
        if _cdp_raw and links and not _skip_url_filters_searchstax:
            _compiled_cdp: list[re.Pattern[str]] = []
            for _cdp_str in _cdp_raw:
                try:
                    _compiled_cdp.append(re.compile(_cdp_str, re.IGNORECASE))
                except re.error:
                    log.warning(
                        "discovery.course_detail_url_patterns: invalid regex skipped: %s",
                        _cdp_str,
                    )
            if _compiled_cdp:
                _pre_cdp = len(links)
                _cdp_kept: list[dict] = []
                _cdp_dropped: list[dict] = []
                for _lk in links:
                    _lk_url = _lk.get("url") or ""
                    if any(_cp.search(_lk_url) for _cp in _compiled_cdp):
                        log.info(
                            "[DISCOVER] YAML course detail filter: kept %s", _lk_url
                        )
                        if emit:
                            await emit(
                                "status",
                                f"[DISCOVER] YAML course detail filter: kept {_lk_url}",
                                phase="discover",
                                kind="course_detail_kept",
                                url=_lk_url,
                            )
                        _cdp_kept.append(_lk)
                    else:
                        log.info(
                            "[DISCOVER] YAML course detail filter: dropped listing URL %s",
                            _lk_url,
                        )
                        await checkpoint_report_urls(
                            db, job, _verification, [_lk_url], excluded=True,
                        )
                        _cdp_dropped.append(_lk)
                links = _cdp_kept
                _cdp_n_dropped = _pre_cdp - len(links)
                if _cdp_n_dropped:
                    await _checkpoint_filtered_report_links(links)
                    _filter_dropped_sample.extend(
                        d.get("url", "") for d in _cdp_dropped[:10] if d.get("url")
                    )
                    _cdp_drop_pct = (_cdp_n_dropped / _pre_cdp * 100) if _pre_cdp else 0
                    log.info(
                        "[EXTRACT] course_detail_url_patterns: kept %d / %d"
                        " (dropped %d = %.0f%% non-detail URLs)",
                        len(links), _pre_cdp, _cdp_n_dropped, _cdp_drop_pct,
                    )
                    await emit(
                        "status",
                        f"[EXTRACT] course_detail_url_patterns: kept {len(links)} / {_pre_cdp}"
                        f" ({_cdp_drop_pct:.0f}% dropped as non-course-detail URLs). "
                        f"Sample dropped: {', '.join(d.get('url','') for d in _cdp_dropped[:3]) or 'n/a'}",
                        phase="extract",
                        kind="extract_course_detail_filter",
                        dropped=_cdp_n_dropped,
                        kept=len(links),
                        drop_pct=round(_cdp_drop_pct, 1),
                        dropped_sample=[d.get("url", "") for d in _cdp_dropped[:5]],
                        patterns=_cdp_raw,
                    )

        # SIT's international catalogue is the eligibility authority. Drop
        # unlisted programmes before detail fetching rather than paying to
        # extract them and rejecting them only at the fee gate.
        if links and _discovery_hostname in {"sit.ac.nz", "www.sit.ac.nz"}:
            _sit_records = (
                central_data.get("fees")
                if isinstance(central_data, dict)
                else None
            ) or []
            if _sit_records:
                _sit_fee_cfg = _uni_cfg.extraction.fees
                links, _sit_unlisted = _filter_sit_international_catalogue_links(
                    links,
                    _sit_records,
                    dict(_sit_fee_cfg.central_fee_course_aliases or {}),
                )
                if _sit_unlisted:
                    await _checkpoint_filtered_report_links(links)
                    _filter_dropped_sample.extend(
                        item.get("url", "") for item in _sit_unlisted[:10]
                    )
                    await emit(
                        "status",
                        (
                            "[EXTRACT] SIT international catalogue: kept "
                            f"{len(links)} listed programme(s), dropped "
                            f"{len(_sit_unlisted)} unlisted programme(s)"
                        ),
                        phase="extract",
                        kind="sit_international_catalogue_filter",
                        kept=len(links),
                        dropped=len(_sit_unlisted),
                        dropped_sample=[
                            item.get("url", "") for item in _sit_unlisted[:5]
                        ],
                    )

        # Phase A.5c — Known canonical course-path aliases before extraction ─────
        # SIT discovery exposes case, encoding, and route aliases for the same
        # programme. Collapse them before any detail fetch, retaining the
        # current public /Programme/Course/ representative when available.
        if links and _discovery_hostname in {"sit.ac.nz", "www.sit.ac.nz"}:
            links, _sit_duplicates = deduplicate_sit_course_urls(links)
            if _sit_duplicates:
                await _checkpoint_filtered_report_links(links)
                summary["discovery_duplicates"] = (
                    int(summary.get("discovery_duplicates", 0) or 0)
                    + _sit_duplicates
                )
                log.info(
                    "[EXTRACT] SIT canonical URL dedup: dropped %d aliases",
                    _sit_duplicates,
                )
                await emit(
                    "status",
                    (
                        "[EXTRACT] SIT canonical URL dedup: dropped "
                        f"{_sit_duplicates} duplicate programme alias(es)"
                    ),
                    phase="extract",
                    kind="sit_canonical_url_dedup",
                    dropped=_sit_duplicates,
                    kept=len(links),
                    duplicate_total=summary["discovery_duplicates"],
                )

        # UWA's sitemap exposes internal Sitecore copies of public study pages.
        # Rewrite those copies even when no public link was discovered, and when
        # both forms exist retain the public discovery item regardless of order.
        if links and _discovery_hostname in {"uwa.edu.au", "www.uwa.edu.au"}:
            links, _uwa_rewritten, _uwa_duplicates = (
                canonicalize_uwa_sitecore_course_urls(links)
            )
            _report_filter_links = list(links)
            if _uwa_rewritten or _uwa_duplicates:
                log.info(
                    "[EXTRACT] UWA Sitecore canonicalization: rewrote %d URLs; "
                    "dropped %d duplicates",
                    _uwa_rewritten,
                    _uwa_duplicates,
                )
                await emit(
                    "status",
                    (
                        f"[EXTRACT] UWA Sitecore canonicalization: rewrote "
                        f"{_uwa_rewritten} internal URL(s) and dropped "
                        f"{_uwa_duplicates} duplicate(s)"
                    ),
                    phase="extract",
                    kind="uwa_sitecore_url_canonicalization",
                    rewritten=_uwa_rewritten,
                    dropped=_uwa_duplicates,
                    kept=len(links),
                )

        # Phase A.5c.1 — Configured query cleanup before year dedup/extraction ───
        # Some catalogues publish stale query-selected variants while the
        # yearless canonical page tracks the currently published entry year.
        # This must rewrite the URL actually fetched (not merely its identity key)
        # and collapse duplicates before extraction. It is opt-in per university
        # because unknown query parameters can select a real audience/view.
        _strip_query_params = (
            list(_uni_cfg.discovery.strip_query_parameters)
            if _uni_cfg is not None
            else []
        )
        if _strip_query_params and links:
            links, _query_rewritten, _query_duplicates = (
                strip_and_deduplicate_course_query_parameters(
                    links,
                    _strip_query_params,
                )
            )
            _report_filter_links = list(links)
            if _query_rewritten or _query_duplicates:
                log.info(
                    "[YAML] stripped query parameters %s from %d URLs; "
                    "dropped %d rewritten duplicates",
                    _strip_query_params,
                    _query_rewritten,
                    _query_duplicates,
                )
                await emit(
                    "status",
                    (
                        f"[YAML] Canonicalized {_query_rewritten} course URLs "
                        f"(removed query parameters: {', '.join(_strip_query_params)}; "
                        f"dropped {_query_duplicates} duplicates)"
                    ),
                    phase="extract",
                    kind="yaml_query_parameter_strip",
                    rewritten=_query_rewritten,
                    dropped_duplicates=_query_duplicates,
                    parameters=_strip_query_params,
                )

        # Phase A.5c.2 — Global latest-year query deduplication ─────────────────
        # Prefer a yearless canonical candidate when discovery found one;
        # otherwise retain the highest ?year=20xx variant. Other semantic query
        # parameters remain in the group key and are never collapsed.
        if links:
            links, _query_year_duplicates = deduplicate_latest_course_year_queries(links)
            if _query_year_duplicates:
                await _checkpoint_filtered_report_links(links)
                log.info(
                    "[EXTRACT] latest-year query dedup: dropped %d older variants",
                    _query_year_duplicates,
                )
                await emit(
                    "status",
                    (
                        "[EXTRACT] Latest-year query dedup: dropped "
                        f"{_query_year_duplicates} older course URL variants"
                    ),
                    phase="extract",
                    kind="latest_year_query_dedup",
                    dropped=_query_year_duplicates,
                    kept=len(links),
                )

        # Phase A.5d — Recipe year filter + year-based URL deduplication ──────────
        # Reads course_year config from the recipe (stored in uni_scrape_config["recipe"]).
        # Three operations applied in order:
        #   1. Drop URLs matching ignore_urls_matching substrings (exact substring match)
        #   2. Drop URLs whose path contains any explicitly ignored year value
        #   3. Deduplicate by URL slug-without-year (keep preferred / latest year)
        _cy_cfg: dict = _recipe.get("course_year") or {}
        _cy_mode_r: str = _cy_cfg.get("mode", "keep_all")
        _cy_preferred_r: int | None = None
        try:
            _cy_preferred_r = int(_cy_cfg["preferred_year"]) if _cy_cfg.get("preferred_year") else None
        except (TypeError, ValueError):
            pass
        _cy_ignore_yrs_r: list[int] = []
        for _raw_yr_r in (_cy_cfg.get("ignore_years") or []):
            try:
                _cy_ignore_yrs_r.append(int(_raw_yr_r))
            except (TypeError, ValueError):
                pass
        _cy_dup_key_r: str = _cy_cfg.get("duplicate_key", "none")
        _ignore_url_pats_r: list[str] = list(_recipe.get("ignore_urls_matching") or [])
        _prefer_url_pats_r: list[str] = list(_recipe.get("prefer_urls_matching") or [])

        import re as _re_yr_r
        # Restrict to 20xx years so 4-digit course codes (e.g. "5350" in
        # "admin-5350/2027/") are not mistaken for the year segment.
        _YEAR_SEG_R = _re_yr_r.compile(r"[/_\-](20\d{2})[/_\-\?]|[/_\-](20\d{2})$")

        def _url_year_r(url: str) -> "int | None":
            m = _YEAR_SEG_R.search(url)
            if m:
                return int(m.group(1) or m.group(2))
            return None

        def _strip_year_r(url: str) -> str:
            return _YEAR_SEG_R.sub("/YYYY/", url)

        # Step 0: recipe block_url_patterns — substring deny-list from the UI recipe editor.
        # Unlike YAML discovery.block_url_patterns (which applies during BFS), these run
        # here so they can be set through the recipe UI without a YAML deploy.
        _recipe_block_pats_r: list[str] = list(_recipe.get("block_url_patterns") or [])
        if _recipe_block_pats_r and links:
            _pre_rbp_r = len(links)
            links = [
                _lk for _lk in links
                if not any(pat in (_lk.get("url") or "") for pat in _recipe_block_pats_r)
            ]
            _rbp_dropped_r = _pre_rbp_r - len(links)
            if _rbp_dropped_r:
                await _checkpoint_filtered_report_links(links)
                log.info(
                    "[RECIPE] block_url_patterns=%s: dropped %d URLs (%d remain)",
                    _recipe_block_pats_r, _rbp_dropped_r, len(links),
                )
                await emit(
                    "status",
                    f"[RECIPE] block_url_patterns: dropped {_rbp_dropped_r} blocked URL(s) ({len(links)} remain)",
                    phase="extract",
                    kind="recipe_block_url_patterns",
                    dropped=_rbp_dropped_r,
                    kept=len(links),
                )

        # Step 1: ignore_urls_matching — drop URLs containing any configured substring
        if _ignore_url_pats_r and links:
            _pre_iym_r = len(links)
            links = [
                _lk for _lk in links
                if not any(pat in (_lk.get("url") or "") for pat in _ignore_url_pats_r)
            ]
            _iym_dropped_r = _pre_iym_r - len(links)
            if _iym_dropped_r:
                await _checkpoint_filtered_report_links(links)
                log.info(
                    "[RECIPE] ignore_urls_matching: dropped %d URLs (%d remain)",
                    _iym_dropped_r, len(links),
                )
                await emit(
                    "status",
                    f"[RECIPE] Year URL filter: dropped {_iym_dropped_r} URLs matching ignore_urls_matching ({len(links)} remain)",
                    phase="extract",
                    kind="recipe_ignore_url_matching",
                    dropped=_iym_dropped_r,
                    kept=len(links),
                )

        # Step 2: ignore_years — drop URLs whose path contains an ignored year value
        if _cy_ignore_yrs_r and links:
            _pre_ign_r = len(links)
            links = [
                _lk for _lk in links
                if _url_year_r(_lk.get("url") or "") not in _cy_ignore_yrs_r
            ]
            _ign_yr_dropped_r = _pre_ign_r - len(links)
            if _ign_yr_dropped_r:
                await _checkpoint_filtered_report_links(links)
                log.info(
                    "[RECIPE] course_year.ignore_years=%s: dropped %d URLs (%d remain)",
                    _cy_ignore_yrs_r, _ign_yr_dropped_r, len(links),
                )
                await emit(
                    "status",
                    f"[RECIPE] Year filter: dropped {_ign_yr_dropped_r} URLs with ignore_years={_cy_ignore_yrs_r} ({len(links)} remain)",
                    phase="extract",
                    kind="recipe_year_ignore",
                    dropped=_ign_yr_dropped_r,
                    kept=len(links),
                )

        # Step 3: slug-without-year deduplication
        if _cy_dup_key_r == "slug_without_year" and _cy_mode_r != "keep_all" and links:
            from collections import defaultdict as _ddict_r
            import datetime as _dt_yr_r
            _yr_groups_r: "dict[str, list[tuple[int, dict]]]" = _ddict_r(list)
            _no_yr_links_r: "list[dict]" = []
            for _lk_r in links:
                _url_r = _lk_r.get("url") or ""
                _yr_r = _url_year_r(_url_r)
                if _yr_r is None:
                    _no_yr_links_r.append(_lk_r)
                else:
                    _yr_groups_r[_strip_year_r(_url_r)].append((_yr_r, _lk_r))

            _kept_r: "list[dict]" = list(_no_yr_links_r)
            _dedup_dropped_r = 0
            for _sk_r, _versions_r in _yr_groups_r.items():
                if len(_versions_r) == 1:
                    _kept_r.append(_versions_r[0][1])
                    continue
                # Multiple year versions — pick winner.
                # 1. If prefer_urls_matching patterns are set, try them first:
                #    the first candidate whose URL contains any prefer pattern wins.
                _winner_r = None
                if _prefer_url_pats_r:
                    for _yr_r2, _v_r2 in _versions_r:
                        _u_r2 = _v_r2.get("url") or ""
                        if any(pat in _u_r2 for pat in _prefer_url_pats_r):
                            _winner_r = _v_r2
                            break
                # 2. Fall back to year-mode logic if no prefer pattern matched.
                if _winner_r is None:
                    if _cy_mode_r == "keep_preferred_year" and _cy_preferred_r:
                        _winner_r = next(
                            (v for yr, v in _versions_r if yr == _cy_preferred_r), None
                        )
                        if _winner_r is None:
                            _winner_r = sorted(_versions_r, key=lambda x: x[0], reverse=True)[0][1]
                    elif _cy_mode_r == "keep_latest":
                        _winner_r = sorted(_versions_r, key=lambda x: x[0], reverse=True)[0][1]
                    elif _cy_mode_r == "keep_current":
                        _cur_yr_r = _dt_yr_r.datetime.now().year
                        _winner_r = min(_versions_r, key=lambda x: abs(x[0] - _cur_yr_r))[1]
                    else:
                        _winner_r = _versions_r[0][1]
                _kept_r.append(_winner_r)
                _dedup_dropped_r += len(_versions_r) - 1

            if _dedup_dropped_r:
                await _checkpoint_filtered_report_links(_kept_r)
                log.info(
                    "[RECIPE] year dedup (mode=%s preferred=%s): dropped %d duplicate-year URLs, kept %d / %d",
                    _cy_mode_r, _cy_preferred_r, _dedup_dropped_r, len(_kept_r), len(links),
                )
                await emit(
                    "status",
                    f"[RECIPE] Year dedup: kept {len(_kept_r)} unique courses (dropped {_dedup_dropped_r} year duplicates, mode={_cy_mode_r}, preferred={_cy_preferred_r})",
                    phase="extract",
                    kind="recipe_year_dedup",
                    dropped=_dedup_dropped_r,
                    kept=len(_kept_r),
                )
            links = _kept_r

        # Phase A.5e — YAML-driven year dedup ────────────────────────────────────
        # Alternative to the UI-recipe Phase A.5c above.  When the per-uni YAML
        # sets ``discovery.year_dedup_mode`` to anything other than "none", groups
        # discovered URLs by slug-without-year and keeps ONE URL per group.
        # Key difference from Phase A.5c: courses whose slug exists in only ONE
        # year are ALWAYS kept — only true duplicates (same slug, multiple years)
        # are collapsed.  Skipped when Phase A.5c already ran (prevents double-dedup).
        _yaml_dedup_already_ran = (
            _cy_dup_key_r == "slug_without_year" and _cy_mode_r != "keep_all"
        )
        _yd_mode_y = (
            _uni_cfg.discovery.year_dedup_mode
            if _uni_cfg is not None
            else "none"
        )
        if (
            not _yaml_dedup_already_ran
            and _yd_mode_y not in ("none", "keep_all", "")
            and links
        ):
            from collections import defaultdict as _ddict_y
            import datetime as _dt_y
            import re as _re_y
            _yd_preferred_y = (
                _uni_cfg.discovery.year_dedup_preferred_year
                if _uni_cfg is not None
                else None
            )
            # BCU-aware regex: matches YYYY-YY pairs (2026-27), 6-digit compact
            # academic years (202627, 202728 — Ulster-style), and bare YYYY (2027).
            # Order matters: pair form first so '-2026-27' captures as '2026-27'
            # not '2026'; compact 6-digit form second so '202627' captures as
            # '202627' not just '2026'; bare YYYY last.
            _YEAR_SEG_Y = _re_y.compile(
                r"[/_\-](20\d{2}-\d{2})(?=[/_\?\#]|$)"   # YYYY-YY pair first
                r"|[/_\-](20\d{4})(?=[/_\?\#]|$)"          # YYYYNN compact second (202627)
                r"|[/_\-](20\d{2})(?=[/_\?\#]|$)"          # bare YYYY third
            )
            _yd_strip_id_y: bool = (
                _uni_cfg.discovery.year_dedup_strip_trailing_id
                if _uni_cfg is not None
                else False
            )

            def _url_year_y(u: str) -> "int | None":
                m = _YEAR_SEG_Y.search(u)
                if m:
                    raw = m.group(1) or m.group(2) or m.group(3) or ""
                    return int(raw[:4])  # start-year as sort key
                return None

            def _strip_year_y(u: str) -> str:
                # Replace the year token (and its leading separator) so that
                # marketing-msc-2026-27 and marketing-msc-2027-28 both become
                # marketing-msc-YYYY and are grouped as the same course.
                stripped = _YEAR_SEG_Y.sub("-YYYY", u)
                if _yd_strip_id_y:
                    # Strip trailing -<numeric-id> (4-6 digits) from each path
                    # segment so that /courses/202627/law-40288 and
                    # /courses/202728/law-41910 both reduce to /courses-YYYY/law
                    # and are recognised as the same course.  Confined to
                    # 4-6 digit IDs to avoid stripping short numeric tokens
                    # like course-level-3 or mba-2-year.
                    stripped = _re_y.sub(r"-\d{4,6}(?=[/?#]|$)", "", stripped)
                return stripped

            _yr_groups_y: "dict[str, list[tuple[int, dict]]]" = _ddict_y(list)
            _no_yr_links_y: "list[dict]" = []
            for _lk_y in links:
                _url_y = _lk_y.get("url") or ""
                _yr_y = _url_year_y(_url_y)
                if _yr_y is None:
                    _no_yr_links_y.append(_lk_y)
                else:
                    _yr_groups_y[_strip_year_y(_url_y)].append((_yr_y, _lk_y))

            _kept_y: "list[dict]" = list(_no_yr_links_y)
            _dedup_dropped_y = 0
            _dedup_kept_single_y = 0  # courses with only one year — always kept
            for _sk_y, _versions_y in _yr_groups_y.items():
                if len(_versions_y) == 1:
                    # Only one year for this slug → always keep, no dedup needed
                    _kept_y.append(_versions_y[0][1])
                    _dedup_kept_single_y += 1
                    continue
                # Multiple year versions: pick winner per mode
                _winner_y = None
                if _yd_mode_y == "keep_preferred_year" and _yd_preferred_y:
                    _winner_y = next(
                        (v for yr, v in _versions_y if yr == _yd_preferred_y), None
                    )
                # Fall back to latest for keep_preferred_year when preferred not found,
                # and always use latest for keep_latest mode
                if _winner_y is None and _yd_mode_y in ("keep_preferred_year", "keep_latest"):
                    _winner_y = sorted(_versions_y, key=lambda x: x[0], reverse=True)[0][1]
                elif _winner_y is None and _yd_mode_y == "keep_current":
                    _cur_y = _dt_y.datetime.now().year
                    _winner_y = min(_versions_y, key=lambda x: abs(x[0] - _cur_y))[1]
                if _winner_y is None:
                    # Final fallback: keep latest
                    _winner_y = sorted(_versions_y, key=lambda x: x[0], reverse=True)[0][1]
                _kept_y.append(_winner_y)
                _dedup_dropped_y += len(_versions_y) - 1

            if _dedup_dropped_y or _dedup_kept_single_y:
                await _checkpoint_filtered_report_links(_kept_y)
                log.info(
                    "[YAML] year dedup (mode=%s preferred=%s): dropped %d year-duplicate URLs, "
                    "kept %d unique (%d single-year courses kept unconditionally)",
                    _yd_mode_y, _yd_preferred_y,
                    _dedup_dropped_y, len(_kept_y), _dedup_kept_single_y,
                )
                await emit(
                    "status",
                    (
                        f"[YAML] Year dedup (mode={_yd_mode_y}): kept {len(_kept_y)} unique courses "
                        f"(dropped {_dedup_dropped_y} older-year duplicates; "
                        f"{_dedup_kept_single_y} single-year courses always kept)"
                    ),
                    phase="extract",
                    kind="yaml_year_dedup",
                    dropped=_dedup_dropped_y,
                    kept=len(_kept_y),
                    kept_single_year=_dedup_kept_single_y,
                )
            links = _kept_y

        # Discovery recipes describe catalogue-wide URL shapes and can become
        # stale. They must not discard an exact official course page reported
        # by a user after that URL passed the shared safety gate above. Restore
        # only those exact links, then run the global non-degree and staging
        # guards normally.
        if _direct_report_links:
            _before_report_restore = len(links)
            links = _restore_submitted_report_links(
                links, _direct_report_links
            )
            _restored_report_links = links[_before_report_restore:]
            if _restored_report_links:
                await emit(
                    "status",
                    (
                        "[REPORT] restored "
                        f"{len(_restored_report_links)} exact submitted course "
                        "URL(s) after catalogue discovery filters"
                    ),
                    phase="extract",
                    kind="course_report_target_restored",
                    restored=len(_restored_report_links),
                )
        # From this boundary onward, submitted targets are back in the actual
        # work set. Any global non-degree filter below is a real eligibility
        # exclusion and must be checkpointed normally.
        _catalogue_report_filters_pending = False
        _report_filter_links = list(links)

        # Phase A.5f — shared non-degree candidate gate ─────────────────────────
        # Apply once after every discovery provider and URL/year filter has
        # settled, but before final count/capping/extraction. Unknown candidates
        # fail open; recognized award titles override default CPD-path signals.
        _non_degree_prefetch_count = 0
        _non_degree_prefetch_sample: list[dict[str, str]] = []
        _ng_cfg = getattr(
            getattr(_uni_cfg, "discovery", None),
            "non_degree_classifier",
            None,
        )
        if links and _ng_cfg is not None and getattr(_ng_cfg, "enabled", True):
            links, _ng_dropped = await _filter_report_non_degree_candidates(
                db, job, _verification, links,
                enabled=True,
                allow_url_patterns=list(getattr(_ng_cfg, "allow_url_patterns", []) or []),
                allow_title_patterns=list(getattr(_ng_cfg, "allow_title_patterns", []) or []),
                force_url_patterns=list(getattr(_ng_cfg, "force_url_patterns", []) or []),
                force_title_patterns=list(getattr(_ng_cfg, "force_title_patterns", []) or []),
            )
            _non_degree_prefetch_count = len(_ng_dropped)
            await _checkpoint_filtered_report_links(links)
            if _non_degree_prefetch_count:
                summary["non_degree_prefetch_skipped"] = (
                    summary.get("non_degree_prefetch_skipped", 0)
                    + _non_degree_prefetch_count
                )
                _non_degree_prefetch_sample = [
                    {
                        "url": str(_lk.get("url") or ""),
                        "name": str(_lk.get("name") or ""),
                        "reason": str(_lk.get("non_degree_reason") or ""),
                    }
                    for _lk in _ng_dropped[:10]
                ]
                _filter_dropped_sample.extend(
                    str(_lk.get("url") or "") for _lk in _ng_dropped[:10]
                )
                log.info(
                    "[NON-DEGREE] prefetch gate dropped %d obvious candidate(s); kept %d",
                    _non_degree_prefetch_count,
                    len(links),
                )
                await emit(
                    "status",
                    (
                        f"[NON-DEGREE] skipped {_non_degree_prefetch_count} obvious "
                        f"non-degree candidate(s) before fetch; {len(links)} remain"
                    ),
                    phase="extract",
                    kind="non_degree_prefetch_summary",
                    dropped=_non_degree_prefetch_count,
                    kept=len(links),
                    browser_launches_avoided=_non_degree_prefetch_count,
                    ai_calls_avoided=_non_degree_prefetch_count,
                    sample=_non_degree_prefetch_sample,
                )

        # ── Post-filter discovered count ──────────────────────────────────────────
        # Now that must_contain (and any other post-discovery filters) have run,
        # lock in the true extractable count.  This is what the UI and DB show
        # as "total_found" so operators immediately see when filters drop everything.
        _raw = summary["discovered_raw"]
        summary["discovered"] = len(links)
        if len(links) != _raw:
            log.info(
                "[EXTRACT] post-filter: %d raw → %d extractable link(s) for %s",
                _raw, len(links), uni_name,
            )
            await emit(
                "status",
                f"[FILTER] {_raw} raw → {len(links)} extractable link(s) after URL filters",
                phase="extract",
                raw=_raw,
                extractable=len(links),
            )
        # Overwrite job.total_found so the completed job row in the DB and UI
        # reflects the post-filter count, not the inflated raw count.
        job.total_found = len(links)
        # Store raw vs post-filter counts in discovered_config so the diagnostic
        # endpoint can distinguish "0 links found" from "links found but filtered out".
        _dc = dict(job.discovered_config or {})
        _block_dropped_n = _filter_funnel_stats.get("block_dropped", 0)
        _after_block_n = _filter_funnel_stats.get("after_block", _raw)
        _pre_block_n = _raw + _block_dropped_n  # true raw before any URL filtering
        _dc["pipeline_stats"] = {
            "raw_discovered": _raw,
            "pre_block_discovered": _pre_block_n,
            "block_dropped_count": _block_dropped_n,
            "block_dropped_pct": round(_block_dropped_n / _pre_block_n * 100) if _pre_block_n else 0,
            "after_block": _after_block_n,
            "after_filter": len(links),
            "filter_drop_count": _raw - len(links),
            "filter_drop_pct": round((_raw - len(links)) / _raw * 100) if _raw else 0,
            "dropped_sample": _filter_dropped_sample[:10],
            "filter_config": _dc.get("filter_config") or {},
            "non_degree_prefetch_skipped": _non_degree_prefetch_count,
            "non_degree_prefetch_sample": _non_degree_prefetch_sample,
            "non_degree_browser_launches_avoided": _non_degree_prefetch_count,
            "non_degree_ai_calls_avoided": _non_degree_prefetch_count,
        }
        if _targeted_retry:
            # Freeze the post-URL-filter set before resume checkpoints remove
            # already-resolved review rows. Terminal classification happens
            # after resume so those successful no-op retries cannot be failed.
            _targeted_retry_url_filter_retained_urls = [
                str(link.get("url") or "")
                for link in links
                if isinstance(link, dict)
            ]
        job.discovered_config = _dc
        job.heartbeat_at = datetime.now(timezone.utc)
        await db.commit()

        # Post-filter category page detection — after all URL filters have run,
        # check if the surviving links look like category/subject-area pages
        # (names carry no degree qualifier) rather than individual course detail
        # pages.  If >70% look like category pages and staged count is ≤ 30,
        # emit a critical warning so operators see it in the live log immediately.
        _staging_cfg = getattr(
            getattr(_uni_cfg, "extraction", None),
            "staging",
            None,
        )
        _skip_degree_qualifier_warning = bool(
            getattr(_staging_cfg, "skip_degree_qualifier_check", False)
        )
        _req_pl = job.request_payload if isinstance(job.request_payload, dict) else {}
        _is_targeted_recovery_run = bool(
            _req_pl.get("selectedUrls")
            or _req_pl.get("selected_urls")
            or _req_pl.get("retrySourceJobId")
            or _req_pl.get("retry_source_job_id")
            or _req_pl.get("sourceCourseUrls")
            or _req_pl.get("source_course_urls")
        )
        if links and not _is_targeted_recovery_run:
            from app.services.scraper.guards import _name_has_degree_qualifier  # noqa: PLC0415
            from app.services.scraper.warning_rules import (  # noqa: PLC0415
                should_emit_category_pages_warning,
            )
            _cat_count = sum(
                1 for _lk in links
                if not _name_has_degree_qualifier((_lk.get("name") or _lk.get("url") or "").split("/")[-1].replace("-", " "))
            )
            _cat_pct = (_cat_count / len(links) * 100) if links else 0
            if should_emit_category_pages_warning(
                category_count=_cat_count,
                total_count=len(links),
                skip_degree_qualifier_check=_skip_degree_qualifier_warning,
            ):
                log.warning(
                    "[EXTRACT] %d / %d remaining URLs appear to be category/subject-area pages"
                    " (no degree qualifier in name). Expected: individual course detail pages."
                    " Check allow_url_patterns — category pages will stage 0 courses.",
                    _cat_count, len(links),
                )
                await emit(
                    "status",
                    f"⚠ Wrong pages selected: {_cat_count} / {len(links)} remaining URLs look like "
                    f"category listing pages, not individual course pages. "
                    f"allow_url_patterns is keeping the wrong URLs. Staged courses will be 0.",
                    phase="extract",
                    kind="category_pages_detected",
                    category_count=_cat_count,
                    total_kept=len(links),
                    category_pct=round(_cat_pct, 1),
                )

        await emit("status", f"Extracting course details ({len(links)} pages)...", phase="extract")

        # 1) Extraction phase — parallel network calls, no shared staging state.
        # Dispatch and completion are deliberately tracked separately.  The
        # runtime row and structured progress events represent courses that
        # have FINISHED extraction, not merely coroutines that acquired a slot.
        # Per-uni YAML can tune the semaphore above OR below the global default.
        # Lower it to avoid Cloudflare 429 storms (e.g. UTAS = 2).
        # Raise it for Scrape.do-only sites where network latency is the
        # bottleneck and there is no per-host rate limit (e.g. UWL = 8).
        # Hard ceiling: 16 slots (beyond that we risk OOM on the Celery worker).
        _MAX_PER_UNI_PARALLEL = 16
        try:
            # Use _uni_cfg directly (already loaded local variable) rather than
            # get_uni_config() contextvar, which can silently return None when
            # asyncio context propagation drops the ContextVar between the
            # set_uni_config() call and here, causing the except to fire and
            # silently fall back to the global default concurrency of 4.
            _cfg_for_parallel = _uni_cfg if "_uni_cfg" in dir() else get_uni_config()
            _uc_max = getattr(
                _cfg_for_parallel.extraction if _cfg_for_parallel is not None else None,
                "max_parallel_fetch",
                None,
            )
            _effective_parallel = (
                min(_uc_max, _MAX_PER_UNI_PARALLEL) if _uc_max else _MAX_PARALLEL_FETCH
            )
        except Exception:  # noqa: BLE001
            _effective_parallel = _MAX_PARALLEL_FETCH
        if _effective_parallel != _MAX_PARALLEL_FETCH:
            log.info(
                "[CONCURRENCY] per-uni max_parallel_fetch=%d (global default=%d)",
                _effective_parallel, _MAX_PARALLEL_FETCH,
            )
        _effective_course_timeout = _PER_COURSE_EXTRACTION_TIMEOUT_SECONDS
        try:
            _configured_course_timeout = getattr(
                _cfg_for_parallel.extraction if _cfg_for_parallel is not None else None,
                "per_course_timeout_seconds",
                None,
            )
            if _configured_course_timeout is not None:
                _effective_course_timeout = float(_configured_course_timeout)
        except (TypeError, ValueError):
            pass
        log.info(
            "[TIMEOUT] per-course extraction deadline configured at %.1fs",
            _effective_course_timeout,
        )
        _selected_retry_policy = (job.request_payload or {}).get("selectiveRetry") or {}
        from app.services.scrape_runtime_controls import RuntimeGate, generation
        sem = RuntimeGate(runtime_job_id, _effective_parallel, generation(job))
        from app.services.scraper.application_source import verification_gate
        _application_gate_token = verification_gate.set(sem)

        async def _runtime_control_pulse():
            while True:
                await asyncio.sleep(2)
                await sem.refresh()
        # ``total`` is the full discovered catalogue size. On a resumed run,
        # ``links`` is filtered later to only the remaining work, while progress
        # must continue against the original catalogue denominator.
        total = job.total_found or len(links)
        dispatched = [0]
        progress_lock = asyncio.Lock()

        async def _record_extraction_complete(link: dict) -> None:
            """Persist and emit one ordered, course-completion progress step."""
            async with progress_lock:
                completed[0] += 1
                current = min(completed[0], job.total_found or total)
                nm = (link.get("name") or "").strip() or link.get("url", "?")
                await _persist_runtime_progress(runtime_job_id, current)
                await emit(
                    "progress",
                    f"Processed {current}/{job.total_found or total}: {nm}",
                    phase="extract",
                    current=current,
                    total=job.total_found or total,
                    courseName=nm,
                    url=link.get("url"),
                )
        # Per-scrape-run vision OCR cache, keyed by absolute image URL.
        # Many universities (ASA being the canonical example) embed the
        # exact same English-requirements screenshot on every variant of
        # a course family — MaSTER.png lives on all 4 IT Master pages,
        # one shared screenshot covers all 4 Bachelor of Business pages.
        # Without a shared cache we (a) pay Gemini per course and (b)
        # get non-deterministic per-call OCR results that leave sibling
        # courses inconsistent. One per gather() run is the right
        # scope: not so wide it leaks across universities, not so narrow
        # it misses the cross-course wins. The cache stores asyncio
        # Futures (see ``VisionImageCache``) so concurrent siblings on
        # the same image URL coalesce to a single Gemini call instead
        # of racing past the cache check.
        vision_image_cache: VisionImageCache = new_vision_image_cache()

        # Cross-course PDF dedup — mirrors the seen_pdf_urls guard already
        # present in repair.py and recovery/extractor.py.  Universities that
        # link the same fee-schedule PDF from dozens of course pages would
        # otherwise download (and Gemini-process) it once per course.
        #
        # Thread-safety: asyncio.gather() uses cooperative multitasking on a
        # single OS thread.  Coroutines only yield at `await` points, so two
        # coroutines can never mutate the set simultaneously.  A plain set is
        # therefore safe here — no asyncio.Lock is required.
        seen_pdf_urls: set[str] = set()

        async def _bounded(link: dict) -> dict:
            preparation_failure = _surrey_preparation_failure(link)
            if preparation_failure:
                return preparation_failure
            # Loop supports at most one 429-cooldown retry per URL.
            # When extract_course returns {"_retry_after": N, ...} the
            # semaphore is released (we've exited the `async with sem:` block)
            # BEFORE sleeping N seconds, so other courses can proceed in the
            # meantime.  Previously the sleep happened inside the sem block,
            # freezing every concurrent slot simultaneously on a 429 storm.
            _dispatch_index: list[int | None] = [None]

            async def _attempt():
                async with sem:
                    # Stop check INSIDE the semaphore so all queued coroutines
                    # waiting on the sem also short-circuit once the user has
                    # clicked Stop. Returning a sentinel keeps gather() honest
                    # — the staging loop already filters non-dict results.
                    if stop_flag[0]:
                        return {
                            "name": (link.get("name") or "").strip() or "?",
                            "url": link.get("url"),
                            "error": "stopped",
                        }
                    # Scrape.do circuit-breaker: if any earlier course raised
                    # ScrapedoAccountError (bad token / credits exhausted),
                    # all remaining courses share the same fate — skip them
                    # immediately rather than repeating the doomed fetch.
                    if scrape_do_dead_flag[0]:
                        result = {
                            "name": (link.get("name") or "").strip() or "?",
                            "url": link.get("url"),
                            "error": "extract: Scrape.do auth/credits error HTTP 401 — check SCRAPE_DO_TOKEN and account balance",
                        }
                        return result
                    _first_attempt = _dispatch_index[0] is None
                    if _first_attempt:
                        dispatched[0] += 1
                        _dispatch_index[0] = dispatched[0]
                    idx = _dispatch_index[0]
                    nm = (link.get("name") or "").strip() or link.get("url", "?")
                    await emit("status", f"Course extraction started: {nm}",
                               phase="extract", kind="course_extraction_start", url=link.get("url"))
                    # Throttle textual [EXTRACT] status messages for large runs.
                    # For universities with >200 courses, emitting every single
                    # course floods the log table and adds DB pressure.  We emit
                    # every _emit_tick-th course so the live log always shows
                    # ~50 progress lines regardless of total course count.
                    _emit_tick = max(1, total // 50) if total > 200 else 1
                    if _first_attempt and (
                        idx % _emit_tick == 0 or idx == 1 or idx == total
                    ):
                        await emit(
                            "status",
                            f"[EXTRACT] {idx}/{total}: {nm}",
                            phase="extract",
                            kind="extract_start",
                            index=idx,
                            total=total,
                            url=link.get("url"),
                        )
                    # Pass the emit hook into extract_course so AI fallback can
                    # stream "[FALLBACK] AI enriching ... (missing: ...)" lines.
                    # central_data is the pre-fetched central-pages payload (Bug 2).
                    #
                    # Shared per-course cap: if a course exceeds the configured
                    # deadline (e.g. browser fallback + Scrape.do chain stalled on a
                    # broken URL), the batch never completes and the job stays
                    # in_progress permanently when the Celery worker is restarted.
                    # Every nested remote stage also clamps itself to the time
                    # remaining here. The same wrapper is used by the sequential
                    # recovery sweep so a retry cannot undo this liveness guarantee.
                    try:
                        result = await _extract_with_hard_timeout(
                            link,
                            uni_country,
                            uni_pdf_data or None,
                            emit=emit,
                            vision_image_cache=vision_image_cache,
                            central_data=central_data,
                            extraction_rules=_ac_ext_rules,
                            seen_pdf_urls=seen_pdf_urls,
                            timeout_seconds=_effective_course_timeout,
                        )
                    except ScrapedoAccountError as _sd_auth_exc:
                        _sd_url = (link.get("url") or "?")[:80]
                        log.error(
                            "[SCRAPE.DO DEAD] HTTP 401 for %s — setting circuit-breaker;"
                            " all remaining courses will be skipped. Refresh SCRAPE_DO_TOKEN.",
                            _sd_url,
                        )
                        scrape_do_dead_flag[0] = True
                        await checkpoint_report_urls(
                            db, job, _verification, [link.get("url")],
                            outcome="error",
                        )
                        await emit(
                            "status",
                            "[SCRAPE.DO DEAD] Scrape.do returned HTTP 401 (token invalid or"
                            " credits exhausted) — aborting remaining extractions."
                            " Refresh SCRAPE_DO_TOKEN and top up account balance.",
                            phase="extract",
                            kind="scrape_do_dead",
                        )
                        result = {
                            "name": (link.get("name") or "").strip() or "?",
                            "url": link.get("url"),
                            "error": f"extract: {_sd_auth_exc}",
                        }
                    except Exception as _course_exc:  # noqa: BLE001
                        # Preserve gather's existing per-course error behavior,
                        # but turn the exception into a settled result so this
                        # completed course advances the durable progress counter.
                        result = _course_exc
                    if isinstance(result, dict) and result.get("_timed_out"):
                        _timed_url = (link.get("url") or "?")[:80]
                        log.warning(
                            "[BOUNDED] per-course extraction exceeded %.1fs"
                            " for %s — marking fetch_failed and moving on",
                            _effective_course_timeout,
                            _timed_url,
                        )
                return result

            async def _cooldown_sleep(delay: float) -> None:
                log.info(
                    "[429 COOLDOWN] semaphore released — sleeping %.0fs for %s",
                    delay, (link.get("url") or "?")[:70],
                )
                await asyncio.sleep(delay)

            async def _selected_attempt():
                from app.services.selective_retry import reserve_attempt, finish_attempt
                reservation = await reserve_attempt(runtime_job_id, link["url"])
                if reservation is None:
                    return {"name": link.get("name") or "Unknown course", "url": link["url"],
                            "error": "selective_retry_attempts_exhausted"}
                attempt_id, ordinal = reservation
                await emit("status", f"Selected retry attempt {ordinal}", kind="selective_retry_attempt",
                           url=link["url"], attempt=ordinal)
                result = await _attempt()
                await finish_attempt(attempt_id, result)
                return result

            _selected_budget = int(_selected_retry_policy.get("budgets", {}).get(link["url"], 0))
            return await _settle_course_with_retries(
                link,
                _selected_attempt if _selected_retry_policy else _attempt,
                _record_extraction_complete,
                sleep=_cooldown_sleep,
                runtime_gate=sem,
                **({"max_retries": max(0, _selected_budget - 1), "retry_errors": True,
                    "minimum_backoff": _selected_retry_policy["backoffSeconds"],
                    "initial_delay": _selected_retry_policy["backoffSeconds"]} if _selected_retry_policy else {}),
                max_elapsed_seconds=(_effective_course_timeout * max(1, _selected_budget)
                    + _selected_retry_policy.get("backoffSeconds", 0) * max(1, _selected_budget))
                    if _selected_retry_policy else _effective_course_timeout,
                record_settled=lambda link, result: _checkpoint_extraction_outcome(
                    db, job, _verification, link, result,
                ),
            )

        # UEL source pages contain independently reviewable awards/routes.
        # Expand BEFORE resume matching: a staged MSc must not hide its
        # placement-year sibling, nor may an old parent-URL checkpoint hide both.
        # Bound source-page fetches as well as the final expanded record count.
        # Otherwise a fast/small scrape still fetched an entire UEL catalogue
        # merely to truncate its expanded variants immediately afterwards.
        if _verification:
            persist_verification_metadata(
                job, _verification, discovered_candidates=len(links),
                **({"candidate_urls": list(dict.fromkeys([
                    *(((job.discovered_config or {}).get("autonomousVerification") or {}).get("candidate_urls") or []),
                    *(link["url"] for link in links if link.get("url")),
                ]))} if (job.request_payload or {}).get("courseReport") else {}),
            )
            # Freeze the complete known set before the expansion helper's
            # source-fetch cap can drop the unattempted tail.
            await db.commit()
            if (job.request_payload or {}).get("courseReport"):
                links = links[:min(max_courses, _verification.max_courses)]
        _source_candidates_before_options = len(links)
        _surrey_source_links = None
        _stream_resume_rows = {}
        _stream_pending_rows = {}
        try:
            from app.services.scraper.extractors.uk_course_facts import expand_links as expand_surrey_links
            from urllib.parse import urlsplit as _option_urlsplit
            async def _surrey_prepare_progress(**observation):
                message = (
                    f"[OPTIONS] Source unavailable: {observation['url']} — {observation['error']}. Continuing with other sources."
                    if observation["kind"] == "course_prepare_error"
                    else f"Preparing course options: {observation['completed']}/{observation['total']} — {observation['url']}"
                )
                await emit("status",
                    message,
                    phase="prepare", **observation)
            # Bounded verification freezes a deterministic sample before any
            # extraction. Full Surrey catalogues can stream completion order;
            # selected retries already carry their exact option identities.
            if (not _targeted_retry and not _verification and links and all(
                _option_urlsplit(link.get("url", "")).hostname in
                {"www.surrey.ac.uk", "surrey.ac.uk"} for link in links
            )):
                _surrey_source_links = list(links)
            if not _targeted_retry:
                if _surrey_source_links is None:
                    links = await expand_surrey_links(links, max_courses,
                        parallel=_effective_parallel, on_progress=_surrey_prepare_progress, stop_flag=stop_flag)
            links = await _expand_uel_course_links_for_run(
                links, max_courses=max_courses, targeted_retry=_targeted_retry,
                emit=emit, stop_flag=stop_flag,
            )
        except asyncio.CancelledError:
            if stop_flag[0]:
                return await _finalize_stopped()
            raise
        summary["discovered"] = len(links)
        job.total_found = len(links)
        _options_dc = dict(job.discovered_config or {})
        _options_stats = dict(_options_dc.get("pipeline_stats") or {})
        _options_stats.update(source_candidates=_source_candidates_before_options,
                              expanded_course_options=0 if _surrey_source_links is not None else len(links))
        _options_dc["pipeline_stats"] = _options_stats
        job.discovered_config = _options_dc
        await db.commit()
        await emit("status",
            ("[OPTIONS] Streaming ready source pages into extraction."
             if _surrey_source_links is not None else
             f"[OPTIONS] {_source_candidates_before_options} source candidates prepared into {len(links)} course options; checking saved checkpoints before extraction."),
            phase="resume_check", kind="course_options_streaming" if _surrey_source_links is not None else "course_options_ready",
            source_candidates=_source_candidates_before_options, total=len(links))

        if _verification:
            links = cap_verification_links(job, _verification, links, max_courses)
            summary["discovered"] = len(links)
            job.total_found = len(links)
            # Generation recovery resumes this SAME deterministic child only.
            # Include reviewed/published/rejected rows: never duplicate or
            # overwrite a human decision when replaying a broker delivery.
            from app.models import ScrapedCourse as _RecoveredCourse
            recovered_urls = (await db.execute(
                select(_RecoveredCourse.course_website).where(
                    _RecoveredCourse.scrape_job_id == runtime_job_id,
                    _RecoveredCourse.university_id == job.university_id,
                )
            )).scalars().all()
            _completed_ack_urls = []
            if (job.request_payload or {}).get("courseReport"):
                _resume_metadata = (
                    (job.discovered_config or {}).get("autonomousVerification") or {}
                )
                _error_outcome_keys = {
                    canonical_course_url_key(url)
                    for url, outcome in (_resume_metadata.get("url_outcomes") or {}).items()
                    if outcome == "error" and canonical_course_url_key(url)
                }
                _completed_ack_urls = [
                    url
                    for url in _resume_metadata.get("completed_urls", [])
                    if canonical_course_url_key(url) not in _error_outcome_keys
                ]
            recovered_keys, _processed_resume_keys = _verification_resume_keys(
                list(recovered_urls),
                _completed_ack_urls,
            )
            _diagnostic_resolved_keys = recovered_keys | {
                canonical_course_url_key(url) for url in _prior_report_completed_urls
            }
            _resume_already_staged = len(recovered_keys)
            _same_job_resume_staged = len(recovered_keys)
            _resume_processed_offset = len(_processed_resume_keys)
            if _targeted_retry:
                _targeted_retry_resolved_urls = sorted(
                    _diagnostic_resolved_keys - {"", None}
                )
            links = [
                link for link in links
                if canonical_course_url_key(link.get("url")) not in _processed_resume_keys
            ]
            await db.commit()

        # ── Apply final hard cap so merged link sets (BFS + sitemap supplement
        # + always_sitemap_supplement) never exceed max_courses regardless of
        # the order in which discovery methods returned results.  This ensures
        # ``_MAX_COURSES_PER_JOB`` (and its per-uni YAML override via
        # ``max_candidates``) is applied to sitemap-sourced links just as it
        # is for BFS links.
        if not _targeted_retry and len(links) > max_courses:
            log.info(
                "[EXTRACT] capping %d discovered links to max_courses=%d for %s",
                len(links), max_courses, uni_name,
            )
            await emit(
                "status",
                f"[EXTRACT] capping {len(links)} links to {max_courses} (max_courses limit)",
                phase="extract",
                kind="links_capped",
                original=len(links),
                capped=max_courses,
            )
            links = links[:max_courses]
            summary["discovered"] = len(links)
            job.total_found = len(links)
            await db.commit()

        # ── Task #229: RESUME CHECKPOINT — skip already-staged courses ─────────
        # A large catalogue that died on the time ceiling left its partial
        # progress in scraped_courses.  Filter those URLs out of the work list so
        # this run continues from where the previous one stopped instead of
        # re-extracting (and re-paying Scrape.do/Gemini for) hundreds of courses
        # that are already staged.  Reviewer-rejected rows are NOT skipped (see
        # _already_staged_urls) so a rejection is always re-evaluated.
        #
        # IMPORTANT (fixed after a real QMUL bug report — "very few courses,
        # out of 409 got very few"): do NOT shrink job.total_found /
        # summary["discovered"] to the post-filter remaining count here. An
        # earlier version of this code did that specifically to stop the
        # finalize step from clobbering the resume-adjusted total back to
        # the true discovery count — but the side effect was that the DB
        # row (and therefore the UI) reported total_found=152 instead of
        # 409, making a healthy 350/409-staged university look like it only
        # has 152 courses. Instead we keep total_found at the true discovery
        # count and fold the already-staged count into `imported` at
        # finalize time (via `_resume_already_staged`) so imported + skipped
        # + errors reconciles against the real total_found with nothing
        # appearing "unaccounted for".
        if (
            settings.scrape_resume_enabled
            and not _safe_restart_smoke
            and not _preserve_review
            and job.university_id
            and links
        ):
            try:
                _resume_allowed = _resume_checkpoint_policy_allows(_uni_cfg)
                if _resume_allowed:
                    _candidate_rows = await _already_staged_checkpoint_rows(
                        db, job.university_id, current_job_id=runtime_job_id
                    )
                    _done_rows = _candidate_rows
                else:
                    _pending_rows = await _pending_review_rows_for_replacement(
                        db, job.university_id, current_job_id=runtime_job_id
                    )
                    _done_rows = {}
                    _current_link_keys = {
                        _normalize_course_url(link.get("url"))
                        for link in links
                        if _surrey_source_links is None and _normalize_course_url(link.get("url"))
                    }
                    _bypassed_resume_course_ids = sorted(
                        {
                            course_id
                            for key in _current_link_keys
                            for course_id in _pending_rows.get(key, [])
                        }
                    )
                    log.info(
                        "[RESUME] bypassed %d pending checkpoints for %s because "
                        "the current recipe requires an exact central fee match",
                        len(_bypassed_resume_course_ids),
                        uni_name,
                    )
                    await emit(
                        "status",
                        "[RESUME] reprocessing prior rows to verify the required "
                        "international fee schedule",
                        phase="extract",
                        kind="resume_checkpoint_bypassed_required_fee",
                        bypassed_rows=len(_bypassed_resume_course_ids),
                        remaining=len(links),
                    )
                _stream_resume_rows = _done_rows
                if not _resume_allowed:
                    _stream_pending_rows = _pending_rows
                # Match only expanded identities in streaming mode, never a
                # parent's checkpoint against all its unprepared options.
                _done_urls = set(_done_rows) if _surrey_source_links is None else set()
                if _done_urls:
                    _before = len(links)
                    (
                        _matched_resume_keys,
                        _resume_course_ids,
                        _resume_source_job_ids,
                    ) = _matched_resume_provenance(links, _done_rows)
                    links = [
                        lk for lk in links
                        if _normalize_course_url(lk.get("url")) not in _done_urls
                    ]
                    _skipped_resume = _before - len(links)
                    if _skipped_resume > 0:
                        _resume_already_staged = _skipped_resume
                        _resume_processed_offset = _skipped_resume
                        if _targeted_retry:
                            _targeted_retry_resolved_urls = sorted(
                                _matched_resume_keys
                            )
                        # Persist exact row provenance so the review API can
                        # reunite this run with only the checkpoints it used.
                        # Counts alone are not a safe scope because unrelated
                        # pending rows can exist for the same university.
                        _payload = dict(job.request_payload or {})
                        _payload["resumeCourseIds"] = _resume_course_ids
                        _payload["resumeSourceJobIds"] = _resume_source_job_ids
                        job.request_payload = _payload
                        await db.commit()
                        log.info(
                            "[RESUME] %s: skipping %d already-staged course(s); "
                            "%d remaining to extract (total_found stays at %d)",
                            uni_name, _skipped_resume, len(links), _before,
                        )
                        await emit(
                            "status",
                            f"[RESUME] resuming interrupted scrape — "
                            f"{_skipped_resume} course(s) already staged, "
                            f"{len(links)} remaining",
                            phase="extract",
                            kind="resume_checkpoint",
                            already_staged=_skipped_resume,
                            remaining=len(links),
                        )
            except Exception as _resume_exc:  # noqa: BLE001 — never abort on resume
                log.warning(
                    "[RESUME] checkpoint filter failed for uni %s (continuing "
                    "with full link set): %s", job.university_id, _resume_exc,
                )

        if _targeted_retry:
            _request_payload = job.request_payload or {}
            _course_report = _request_payload.get("courseReport")
            _source_review_job_id = (
                _course_report.get("source_job_id")
                if isinstance(_course_report, dict)
                else None
            ) or _request_payload.get("retrySourceJobId")
            _targeted_retry_filter_diagnostic = (
                _targeted_retry_all_filtered_diagnostic(
                    selected_urls=_target_course_urls,
                    retained_urls=_targeted_retry_url_filter_retained_urls,
                    extraction_urls=[
                        str(link.get("url") or "")
                        for link in links
                        if isinstance(link, dict)
                    ],
                    resolved_urls=_targeted_retry_resolved_urls,
                    retry_source_job_id=_request_payload.get("retrySourceJobId"),
                    source_review_job_id=_source_review_job_id,
                )
            )
        if _targeted_retry_filter_diagnostic:
            # Keep the original request payload (including courseUrls and
            # retrySourceJobId) intact. The diagnostic is additive so neither
            # source-review linkage nor an earlier error is erased.
            # ``_dc`` was assigned to the JSONB attribute and committed above.
            # Copy it before adding the terminal diagnostic: mutating and
            # reassigning the same dict object is not considered a change by
            # SQLAlchemy, so the diagnostic otherwise survives in logs but is
            # absent after a fresh database/API load.
            _dc = dict(_dc)
            _dc["targeted_retry_diagnostic"] = _targeted_retry_filter_diagnostic
            job.discovered_config = _dc
            job.error_message = (
                job.error_message
                or _targeted_retry_filter_diagnostic["message"]
            )
            summary["errors"] = max(1, int(summary.get("errors", 0) or 0))
            await emit(
                "error",
                _targeted_retry_filter_diagnostic["message"],
                phase="extract",
                kind="targeted_retry_all_filtered",
                **{
                    key: value
                    for key, value in _targeted_retry_filter_diagnostic.items()
                    if key != "message"
                },
            )
            await db.commit()

        # Resume checkpoints are already-processed courses in this catalogue.
        # Seed current only AFTER checkpoint filtering computes the final offset,
        # so the UI begins at e.g. 257/409 rather than 0/409. Retries do not
        # touch this counter until their final result settles, so each discovered
        # course contributes exactly once.
        completed = [_resume_processed_offset]
        job.current = min(_resume_processed_offset, job.total_found or 0)
        await db.commit()
        await emit("status",
            ("[EXTRACT] Source stream ready; saved checkpoints will be matched to each prepared option."
             if _surrey_source_links is not None else
             f"[EXTRACT] Ready: {len(links)} options remaining; {_resume_processed_offset} already processed."),
            phase="extract", kind="extraction_ready",
            remaining=len(links), current=job.current, total=job.total_found)

        # 2) Extraction + staging split into batches so completed courses are
        # staged and freed before the next batch starts.  For large universities
        # (Ulster: 1000 courses) a single asyncio.gather keeps every result
        # dict in memory until all courses complete; batching caps peak memory
        # to ≈ _EXTRACTION_BATCH_SIZE × avg_result_size.
        #
        # Heartbeat is handled by the dedicated ``_heartbeat_pulser`` background
        # task (see top of file) — it spans both extraction and staging phases.
        _total_gemini_cost_usd: float = (
            float(job.total_gemini_cost_usd or 0) if _verification else 0.0
        )
        _total_gemini_in_tokens: int = 0
        _total_gemini_out_tokens: int = 0

        # ── Cost ceiling monitor ──────────────────────────────────────────────
        from app.services.scraper.cost_ceiling import (
            JobCostMonitor as _JCM,
            get_budget_for_university as _get_budget,
        )
        _uni_slug = (uni_name or "").lower().replace(" ", "")
        _cost_monitor = _JCM(
            scrape_run_id=runtime_job_id,
            university_slug=_uni_slug,
            budget_usd=(
                _verification.cost_cap_usd if _verification
                else _get_budget(_uni_slug)
            ),
        )
        if _verification and _total_gemini_cost_usd:
            _cost_monitor.record_call(_total_gemini_cost_usd)

        # Accumulated across all batches — written to gemini_call_log once
        # after every batch has completed so completed-batch calls are always
        # persisted even if the job is interrupted mid-run.
        _all_gemini_calls: list[dict] = []

        # Perf-stat counters — accumulated across batches, used to compute
        # _perf_savings after the batch loop finishes.
        _http_skipped_count: int = 0
        _vision_skipped_count: int = 0
        _empty_text_count: int = 0
        _browser_retry_empty_count: int = 0
        _skipped_empty_count: int = 0
        _fallback_skipped_count: int = 0
        _cpd_skipped_count: int = 0
        _non_degree_static_count: int = 0

        # Collect non-error result dicts across all batches for the data-quality
        # check that runs after staging (it reads payloads, not the DB).
        _all_staged_dicts: list[dict] = []
        _reused_pending_ids: set[int] = set()
        _in_place_staged_ids: set[int] = set()
        # T04 recovery sweep: retryable fetch/extraction failures from the
        # main batch pass.  The sequential replay lets transient provider
        # contention clear while preserving the primary pass's concurrency and
        # per-course timeout safeguards.  A normalized-URL set makes repeated
        # error sentinels harmless and prevents duplicate staging attempts.
        _sweep_links: list[dict] = []
        _sweep_url_keys: set[str] = set()

        def _queue_recovery_sweep(
            result: dict,
            *,
            counter: str,
            details: dict[str, object],
        ) -> bool:
            return _queue_recovery_sweep_candidate(
                result,
                counter=counter,
                links=_sweep_links,
                url_keys=_sweep_url_keys,
                details=details,
            )

        # ── Batch extraction + staging ────────────────────────────────────────
        # Allow per-uni YAML to tune the batch size via `extraction.batch_size`.
        _effective_batch_size = _EXTRACTION_BATCH_SIZE
        _yaml_bs = None
        try:
            _yaml_bs = getattr(get_uni_config().extraction, "batch_size", None)
            if _yaml_bs and int(_yaml_bs) >= 1:
                _effective_batch_size = int(_yaml_bs)
        except Exception:  # noqa: BLE001
            pass
        # Auto-scale batch size for very large universities when no YAML override
        # is present.  Halves the number of sibling-cache + dedup overhead passes:
        #   987-course Ulster: 20 passes (batch=50) → 10 passes (batch=100).
        # Memory impact is bounded — extraction results are mostly small dicts;
        # HTML is not retained past extract_course().
        if not _yaml_bs and len(links) > 400:
            _effective_batch_size = 100

        if _verification:
            # Existing monitor observes costs after extraction, not before API
            # calls. One-course batches prevent a whole concurrent batch from
            # being launched after the ceiling has already been spent.
            _effective_batch_size = 1

        _link_batches = [
            links[i : i + _effective_batch_size]
            for i in range(0, len(links), _effective_batch_size)
        ]
        _n_batches = len(_link_batches)
        if _surrey_source_links is not None:
            _n_batches = 0  # Option batch count is not known until preparation ends.
        if _n_batches > 1:
            log.info(
                "[BATCH] %d courses → %d batch(es) of \u2264%d for %s",
                len(links), _n_batches, _effective_batch_size, uni_name,
            )
            await emit(
                "status",
                f"[BATCH] {len(links)} courses \u2192 {_n_batches} batch(es) of \u2264{_effective_batch_size}",
                phase="extract",
                kind="batch_info",
                n_batches=_n_batches,
                batch_size=_effective_batch_size,
            )

        # Advertise controls only when extraction is ready to consume them.
        await sem.refresh()
        runtime_control_task = asyncio.create_task(_runtime_control_pulse())
        async def _extraction_batches():
            nonlocal links, _resume_already_staged, _resume_processed_offset
            nonlocal _bypassed_resume_course_ids
            if _surrey_source_links is None:
                for batch in _link_batches:
                    yield batch
                return

            links = []
            async def on_prepared(group):
                nonlocal _resume_already_staged, _resume_processed_offset
                nonlocal _bypassed_resume_course_ids
                remaining, skipped, bypassed_ids = _record_surrey_prepared_group(
                    job, group, links=links, checkpoints=_stream_resume_rows,
                    pending_rows=_stream_pending_rows,
                    source_count=_source_candidates_before_options,
                )
                summary["discovered"] = len(links)
                _resume_already_staged += skipped
                _resume_processed_offset += skipped
                completed[0] += skipped
                job.current = completed[0]
                _bypassed_resume_course_ids = sorted(set(_bypassed_resume_course_ids) | bypassed_ids)
                await db.commit()
                return remaining

            from contextlib import aclosing
            try:
                async with aclosing(_iter_surrey_extraction_batches(
                    _surrey_source_links, max_courses, parallel=_effective_parallel,
                    batch_size=_effective_batch_size, on_progress=_surrey_prepare_progress,
                    stop_flag=stop_flag, on_prepared=on_prepared, fetch_gate=sem,
                )) as stream:
                    async for batch in stream:
                        yield batch
            except asyncio.CancelledError:
                if stop_flag[0]:
                    return
                raise
            job.total_found = len(links)
            await db.commit()
            await emit("status",
                f"[OPTIONS] {_source_candidates_before_options} source candidates prepared into {len(links)} course options.",
                phase="prepare", kind="course_options_ready",
                source_candidates=_source_candidates_before_options, total=len(links))

        _batch_stream = _extraction_batches()
        _batch_idx = -1
        async for _batch_links in _batch_stream:
            _batch_idx += 1
            if _n_batches > 1:
                _b_start = _batch_idx * _effective_batch_size + 1
                _b_end = _b_start + len(_batch_links) - 1
                log.info(
                    "[BATCH] extracting batch %d/%d (courses %d\u2013%d)",
                    _batch_idx + 1, _n_batches, _b_start, _b_end,
                )
            results = await asyncio.gather(
                *[_bounded(lk) for lk in _batch_links], return_exceptions=True
            )

            # Honor stop request observed during the gather phase before we
            # spend any time on staging. Anything already extracted is dropped
            # — no half-staged batch lands in scraped_courses.
            if stop_flag[0]:
                return await _finalize_stopped()

            # First-run automatic domain selector learning (Stage 3 auto-config):
            # on an unconfigured university's first batch, infer repeatable CSS
            # selectors from already-fetched HTML, persist into auto_config, and
            # activate them for the remaining batches with full deterministic fallback.
            if _batch_idx == 0 and not _ac_ext_rules:
                try:
                    _samples = [
                        (str(r.get("url") or ""), str(r.get("_fetched_html") or ""))
                        for r in results
                        if isinstance(r, dict) and r.get("_fetched_html") and not r.get("error")
                    ][:5]
                    if len(_samples) >= 2:
                        from app.services.scraper.auto_selector_learner import (
                            learn_domain_selectors,
                            persist_learned_selectors,
                        )
                        _learned_rules = learn_domain_selectors(_samples)
                        if _learned_rules:
                            _ac_ext_rules = await persist_learned_selectors(db, uni_id, _learned_rules)
                except Exception as _learn_exc:  # noqa: BLE001 — non-fatal
                    log.debug("[AUTO-CONFIG] first-run selector learning skipped: %s", _learn_exc)

            # ── SHADOW MODE ──────────────────────────────────────────────────────
            # When SHADOW_MODE_UNI_IDS includes this uni, run all course links
            # through the new extraction code path and diff the results.
            # Only the old-path results (``results``) proceed to staging — shadow
            # mode is verification only. Cutover (new path becomes authoritative)
            # is a separate explicit step via SHADOW_CUTOVER_UNI_IDS.
            #
            # Both paths share the same vision_image_cache (asyncio Future dict).
            # Old path runs first (its gather completes before this block); every
            # image URL it processes is stored as a settled Future. When the new
            # path gather runs, those URLs are already cached → it awaits the same
            # Future and gets identical OCR values without a new Gemini call.
            # This makes the within-run diff immune to vision-OCR non-determinism
            # (Gemini returning different values for the same image on different days
            # cannot affect a single shadow run — both paths see the same cache hit).
            # Cross-run non-determinism (different values across the 5-run streak)
            # is expected and acceptable: each run's old↔new diff will still be
            # clean as long as the new code path is equivalent to the old one.
            from app.services.scraper.shadow.mode import is_shadow_enabled as _shadow_on
            if not _preserve_review and _shadow_on(uni_id):
                from app.services.scraper.shadow.diff import diff_staged_runs as _diff_runs
                from app.services.scraper.shadow.new_path import extract_new_path as _new_path
                from app.services.scraper.shadow.report import write_shadow_report as _write_report

                try:
                    old_dicts = [r for r in results if isinstance(r, dict)]
                    log.info(
                        "shadow[%s/%d] applying new-path transformation to %d extracted results",
                        _uni_cfg.slug, uni_id, len(old_dicts),
                    )
                    # New path transforms the already-extracted old results — no re-fetch,
                    # no second Playwright session, no second Gemini call. This is "Option A"
                    # correctly implemented: one network fetch, both code paths run on the
                    # same already-fetched content. Initially a no-op (deep copy), diverging
                    # only when per-uni config transformations are added in new_path.py.
                    new_dicts = [
                        await _new_path(r, uni_id=uni_id) for r in old_dicts
                    ]
                    shadow_diff = _diff_runs(old_dicts, new_dicts)
                    _write_report(
                        shadow_diff,
                        uni_id=uni_id,
                        slug=_uni_cfg.slug,
                        old_job_id=runtime_job_id,
                        new_job_id=f"{runtime_job_id}:new_path",
                    )
                except Exception as _shadow_exc:
                    log.warning("shadow[%s/%d] failed (non-fatal): %s", _uni_cfg.slug, uni_id, _shadow_exc)
            # ── END SHADOW MODE ───────────────────────────────────────────────────

            # T206: sibling-cache back-fill. Runs after every per-course
            # extract has settled but BEFORE staging — by then we've seen
            # the high-quality english-test slots from siblings that did
            # extract them, and we want every staged row to benefit. Mutates
            # the per-course payload dicts in place.
            try:
                from app.services.scraper.sibling_cache import (
                    backfill_english_from_siblings,
                )

                sibling_dicts = [
                    r for r in results
                    if isinstance(r, dict) and not r.get("_uel_variant")
                ]
                # Bond University: require at least 2 courses to agree on an
                # English score before promoting it to the sibling cache.  Bond's
                # marketing and experience pages mention "IELTS 6.5" in running
                # text; with min_quorum=1 (the default) a single such page seeds
                # the cache and backfills all 50+ siblings with a value that may
                # not apply to the specific program. min_quorum=2 requires a
                # second independent extraction to corroborate the score first.
                # Hosts where a single page can seed the sibling cache with
                # institution-wide English scores that don't apply to specific
                # courses.  min_quorum=2 requires at least two independent
                # per-course extractions to agree before the value is promoted.
                #   Bond: marketing pages mention "IELTS 6.5" in running text.
                #   CDU:  category overview pages contain an English-requirement
                #         image that vision OCR extracts; without quorum=2 the
                #         extracted IELTS score backfills every course in the run.
                # Week 1 Prompt 6 — global minimum is now 2 (set as the
                # ``backfill_english_from_siblings`` default).  Bond / CDU
                # entries are kept here for documentation: they were the
                # original drivers for the higher quorum and remain in the
                # set so a future raise to 3+ can target them explicitly
                # without rediscovery.
                _high_quorum_hosts = frozenset({
                    "bond.edu.au", "www.bond.edu.au",
                    "cdu.edu.au", "www.cdu.edu.au",
                })
                _sibling_quorum = max(2, 2 if _scrape_host in _high_quorum_hosts else 2)
                fills = await backfill_english_from_siblings(
                    sibling_dicts, emit=emit, min_quorum=_sibling_quorum
                )
                if fills:
                    log.info("sibling-cache backfilled %d slot(s) across siblings", fills)
            except Exception as exc:  # noqa: BLE001 — never abort the run on cache failure
                log.warning("sibling-cache backfill failed: %s", exc)
                await emit(
                    "status",
                    f"[EXTRACT] [sibling cache ✗] {exc}",
                    phase="extract",
                    kind="sibling_cache_error",
                )

            # ── per-run performance savings ────────────────────────────────────────
            _http_skipped_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("http_skipped")
            )
            _vision_skipped_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("vision_skipped")
            )
            _empty_text_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("empty_text_static")
            )
            _browser_retry_empty_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("browser_retry_empty_text")
            )
            _skipped_empty_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("skipped_empty_text")
            )
            _fallback_skipped_count += sum(
                1 for _r in results
                if isinstance(_r, dict) and (_r.get("_perf") or {}).get("fallback_skipped_empty_text")
            )
            _non_degree_static_count += sum(
                1 for _r in results
                if isinstance(_r, dict)
                and (_r.get("_perf") or {}).get("non_degree_static_skipped")
            )
            # ── Bug 3: within-batch name dedup ───────────────────────────────────
            # Multiple distinct URLs can yield the same course_name (e.g. Flinders
            # /study/bsc-computing and /study/bsc-biology both produce H1 =
            # "Bachelor of Science"). Stage only the highest-confidence result per
            # (course_name, degree_tier) pair; mark the rest so the staging loop
            # skips them as rejected: duplicate_name_deduplicated.
            #
            # We key on a NORMALISED degree tier rather than the raw degree_level
            # string because one duplicate may have degree_level="Bachelor's" while
            # another (from a different URL that the pipeline processed slightly
            # differently) has degree_level=None.  Both should collapse into the
            # same bucket so dedup actually fires.
            def _degree_tier(name: str, level: str) -> str:
                """Map (course_name, degree_level) → a coarse comparable tier."""
                combined = (name + " " + level).lower()
                if any(w in combined for w in ("doctor", "phd", "doctorate")):
                    return "doctorate"
                if any(w in combined for w in ("master", "mba", "msc", "mphil")):
                    return "master"
                if any(w in combined for w in ("bachelor",)):
                    return "bachelor"
                if "graduate" in combined and "diploma" in combined:
                    return "graduate diploma"
                if "graduate" in combined and "certificate" in combined:
                    return "graduate certificate"
                if any(w in combined for w in ("certificate", "diploma", "associate")):
                    return "cert/diploma"
                return level.strip().lower()

            try:
                from urllib.parse import urlparse  # noqa: PLC0415

                from app.services.scraper.confidence import (  # noqa: PLC0415
                    score_payload as _sc_score,
                )

                def _slug_of(url: str) -> str:
                    """Return the last meaningful path segment of ``url``."""
                    try:
                        p = urlparse(url or "").path.rstrip("/")
                    except Exception:
                        return ""
                    if not p:
                        return ""
                    return p.rsplit("/", 1)[-1].lower()

                def _full_url_path(url: str) -> str:
                    """Return the normalised full URL path (no trailing slash, lower)."""
                    try:
                        return urlparse(url or "").path.rstrip("/").lower()
                    except Exception:
                        return (url or "").lower()

                # Read per-uni dedup mode from YAML staging config.
                # dedup_use_full_url=True → treat any two courses with different
                # full URL paths as distinct (never score-dedup them), regardless
                # of whether their last path segment is identical.
                _dedup_full_url: bool = False
                try:
                    if _uni_cfg and _uni_cfg.extraction and _uni_cfg.extraction.staging:
                        _dedup_full_url = bool(
                            getattr(_uni_cfg.extraction.staging, "dedup_use_full_url", False)
                        )
                except Exception:
                    pass

                def _strip_common_prefix_tokens(slugs: list[str]) -> list[str]:
                    """Strip dash-separated tokens shared by every slug.

                    ``['bits', 'bits-application-development', 'bits-cyber-security']``
                    → ``['', 'application-development', 'cyber-security']`` so the
                    disambiguating suffix is the *unique* tail, not the redundant
                    program-prefix.
                    """
                    token_lists = [s.split("-") if s else [] for s in slugs]
                    common = 0
                    if all(token_lists):
                        for col in zip(*token_lists):
                            if len(set(col)) == 1:
                                common += 1
                            else:
                                break
                    return ["-".join(toks[common:]) for toks in token_lists]

                # First pass: GROUP results by (name, tier) — don't reject yet.
                _groups: dict[tuple[str, str], list[dict]] = {}
                for _r in results:
                    if not isinstance(_r, dict) or _r.get("error"):
                        continue
                    _pl = _r.get("payload") or {}
                    _raw_name = (_pl.get("course_name") or _r.get("name") or "").strip()
                    if not _raw_name:
                        continue
                    _key = (
                        _raw_name.lower(),
                        _degree_tier(_raw_name, _pl.get("degree_level") or ""),
                    )
                    _groups.setdefault(_key, []).append(_r)

                # Second pass: resolve each group.
                #
                # If every member of a multi-result group has a DISTINCT URL slug
                # (e.g. VIT's /bits, /bits/bits-application-development,
                # /bits/bits-cyber-security, …) the pages are legitimately different
                # courses (specialisations / majors of the same parent program),
                # NOT duplicates.  Keep all of them and disambiguate ``course_name``
                # with the slug-derived suffix so they remain distinguishable in
                # the UI and in the staged-row unique constraint.
                #
                # Otherwise (e.g. Flinders' two distinct programs that both expose
                # the H1 "Bachelor of Science" with no slug differentiator the user
                # can read) fall back to the original behaviour: keep the highest-
                # confidence result and reject the rest.
                for _key, _bucket in _groups.items():
                    if len(_bucket) <= 1:
                        continue

                    # When dedup_use_full_url=True, compare full URL paths instead
                    # of just the last slug segment.  This correctly distinguishes
                    # /study/undergraduate/business-management/ from
                    # /study/postgraduate/business-management/ — both have the same
                    # last slug but are genuinely different courses.
                    if _dedup_full_url:
                        _url_paths = [_full_url_path(_r.get("url") or "") for _r in _bucket]
                        if len(_url_paths) >= 2 and all(_url_paths) and len(set(_url_paths)) == len(_url_paths):
                            # Every course in this group has a distinct full URL path
                            # → they are distinct programmes; keep all without renaming.
                            continue
                        # Duplicate full URLs (exact same URL scraped twice) → fall
                        # through to score-based dedup below.

                    _slugs = [_slug_of(_r.get("url") or "") for _r in _bucket]
                    # Gate is strict: EVERY member must have a non-empty slug AND
                    # all slugs must be unique. A single empty slug (e.g. a hostname-
                    # rooted URL like https://uni.edu/) signals an ambiguous parent
                    # page that we cannot safely disambiguate from a sibling, so we
                    # fall through to the score-based dedup.
                    if (
                        len(_slugs) >= 2
                        and all(_slugs)
                        and len(set(_slugs)) == len(_slugs)
                    ):
                        # All members have distinct, non-empty-or-distinguishably-
                        # rooted slugs → distinct courses.  Disambiguate names:
                        # 1. Prefer cleaned <title> when it already disambiguates.
                        # 2. Never append a bare numeric URL slug like "(0)".
                        def _clean_page_title(res_item: dict) -> str:
                            raw_html = str(res_item.get("_fetched_html") or "")
                            if not raw_html:
                                return ""
                            m_t = re.search(r"<title[^>]*>([\s\S]*?)</title>", raw_html, re.I)
                            if not m_t:
                                return ""
                            import html as _html_unesc
                            t = _html_unesc.unescape(re.sub(r"\s+", " ", m_t.group(1))).strip()
                            t = re.split(r"\s*[|•]\s*", t, maxsplit=1)[0].strip()
                            return t

                        _titles = [_clean_page_title(_r) for _r in _bucket]
                        _suffixes = _strip_common_prefix_tokens(_slugs)
                        for _r, _suffix, _pg_title in zip(_bucket, _suffixes, _titles):
                            _pl = _r.get("payload") or {}
                            _orig = (_pl.get("course_name") or "").strip()
                            if (
                                _pg_title
                                and _orig
                                and _orig.lower() in _pg_title.lower()
                                and len(_pg_title) > len(_orig)
                                and len(_pg_title) <= len(_orig) + 60
                                and _titles.count(_pg_title) == 1
                            ):
                                _pl["course_name"] = _pg_title
                                continue
                            if not _suffix:
                                continue
                            if re.fullmatch(r"\d+", _suffix.strip()):
                                _loc = str(_pl.get("course_location") or "").split(",")[0].strip()
                                if _loc and _loc.lower() not in _orig.lower():
                                    _pl["course_name"] = f"{_orig} - {_loc}" if _orig else _loc
                                continue
                            _hint = _suffix.replace("-", " ").replace("_", " ").strip().title()
                            if _hint and _hint.lower() not in _orig.lower():
                                _pl["course_name"] = (
                                    f"{_orig} ({_hint})" if _orig else _hint
                                )
                                _r["payload"] = _pl
                        continue

                    # Slugs are missing or non-distinct → fall back to score-based
                    # dedup; reject all but the highest-confidence member.
                    _best = _bucket[0]
                    _best_score = _sc_score(_best.get("payload") or {})["score"]
                    for _candidate in _bucket[1:]:
                        _new_score = _sc_score(_candidate.get("payload") or {})["score"]
                        if _new_score > _best_score:
                            _best["error"] = "rejected: duplicate_name_deduplicated"
                            _best, _best_score = _candidate, _new_score
                        else:
                            _candidate["error"] = "rejected: duplicate_name_deduplicated"

                _dedup_count = sum(
                    1 for _r in results
                    if isinstance(_r, dict)
                    and _r.get("error") == "rejected: duplicate_name_deduplicated"
                )
                if _dedup_count:
                    await checkpoint_report_urls(db, job, _verification, [
                        result.get("url") for result in results
                        if isinstance(result, dict)
                        and result.get("error") == "rejected: duplicate_name_deduplicated"
                    ])
                    log.info(
                        "[STAGE] dedup: suppressed %d duplicate-name result(s)",
                        _dedup_count,
                    )
                    await emit(
                        "status",
                        f"[STAGE] dedup: {_dedup_count} duplicate-name course(s) suppressed "
                        "(same course_name+degree_level from multiple URLs — "
                        "keeping highest-confidence result per pair)",
                        phase="stage",
                        kind="dedup_name",
                        count=_dedup_count,
                    )
            except Exception as _dedup_exc:  # noqa: BLE001 — never abort on dedup failure
                log.warning("name-dedup pass failed (continuing): %s", _dedup_exc)

            for r in results:
                # Accumulate Gemini PRIMARY cost (zero when Gemini was skipped/unavailable)
                if isinstance(r, dict):
                    _course_cost = r.get("gemini_primary_cost_usd", 0.0)
                    _total_gemini_cost_usd += _course_cost
                    _cost_monitor.record_call(_course_cost)
                    if _verification:
                        job.total_gemini_cost_usd = round(_total_gemini_cost_usd, 8)
                        job.cost_ceiling_hit = _cost_monitor.aborted
                        await db.commit()
                        if not _cost_monitor.can_continue():
                            raise VerificationBudgetExceeded(
                                "Autonomous verification reached its observed per-course "
                                f"Gemini-primary ceiling (${_verification.cost_cap_usd:.2f}); "
                                "partial review sample only. Other AI/transport costs excluded; "
                                "in-flight calls may overshoot."
                            )

                # Stop check between rows: lets the user interrupt mid-batch.
                # Anything left in ``results`` at this point came back from the
                # gather phase BEFORE the stop click — we drop it on the floor
                # rather than persist a partial batch the user just cancelled.
                if stop_flag[0]:
                    return await _finalize_stopped()
                if isinstance(r, Exception):
                    summary["errors"] += 1
                    log.warning("worker raised: %s", r)
                    await checkpoint_report_urls(
                        db, job, _verification,
                        [link["url"] for link in _batch_links],
                        outcome="error",
                    )
                    await emit(
                        "status",
                        f"[STAGE] worker exception: {r}",
                        phase="stage",
                        kind="worker_error",
                    )
                    continue
                if r.get("_retry_after"):
                    # Rate-limited and all retries exhausted — never had a payload.
                    # Skip quickly without calling stage_course (empty payload would
                    # just be rejected at the staging gate anyway, wasting a DB call).
                    summary["fetch_failed"] += 1
                    await checkpoint_report_urls(
                        db, job, _verification, [r.get("url")],
                        outcome="error",
                    )
                    # Queue for T04 sweep so the URL gets a second chance after
                    # all batches have run and the account rate-limit has cleared.
                    _queue_recovery_sweep(
                        r,
                        counter="fetch_failed",
                        details={
                            "reason": "rate_limit_exhausted",
                            "detail": "All in-pass 429 cooldown retries were exhausted.",
                            "retryable": True,
                        },
                    )
                    log.warning(
                        "[429-EXHAUSTED] all retries used up for %s — queued for sweep",
                        r.get("url", "?")[:80],
                    )
                    await emit(
                        "status",
                        f"[STAGE] 429-exhausted (queued for sweep): {r.get('name', '?')}",
                        phase="stage",
                        kind="rate_limited_exhausted",
                        url=r.get("url"),
                    )
                    continue
                if r.get("error"):
                    if r.get("_surrey_prepare_error"):
                        summary["preparation_failed"] = summary.get("preparation_failed", 0) + 1
                    _settled_outcome = (
                        "skipped"
                        if r["error"].startswith(("rejected:", "skipped:"))
                        else "error"
                    )
                    await checkpoint_report_urls(
                        db, job, _verification, [r.get("url")],
                        outcome=_settled_outcome,
                    )
                    _error_details = _extraction_failure_details(
                        r["error"],
                        result=r,
                    )
                    _counter: str | None = None
                    if r["error"].startswith("fetch") or "fetch_failed" in r.get("error", ""):
                        summary["fetch_failed"] += 1
                        _counter = "fetch_failed"
                    elif r["error"] == "rejected: duplicate_name_deduplicated":
                        # Dedup rejections are correct behaviour (same course from
                        # multiple URLs — best version kept).  Count as skipped, not
                        # errors, so the DONE line reflects a real error count.
                        _record_skip(
                            summary,
                            skip_reasons,
                            "duplicate_name_deduplicated",
                        )
                    elif r["error"].startswith("skipped:"):
                        # Content-based skip (e.g. CPD/short-course detected via
                        # skip_staging_keywords in YAML).  Count as skipped, not
                        # errors — these are intentional drops, not failures.
                        _content_skip_reason = r["error"].removeprefix("skipped:")
                        _record_skip(
                            summary,
                            skip_reasons,
                            _content_skip_reason,
                        )
                        if r["error"] == "skipped:cpd_short_course":
                            _cpd_skipped_count += 1
                    else:
                        summary["errors"] += 1
                        _counter = "errors"
                    _queued_for_sweep = bool(
                        _counter
                        and _error_details["retryable"]
                        and _queue_recovery_sweep(
                            r,
                            counter=_counter,
                            details=_error_details,
                        )
                    )
                    _next_action = (
                        "sequential recovery sweep"
                        if _queued_for_sweep
                        else "operator review"
                    )
                    await emit(
                        "status",
                        f"[STAGE] extraction failed for {r.get('name','?')}: "
                        f"{_error_details['reason']} — {_next_action}",
                        phase="stage",
                        kind="extract_error",
                        url=r.get("url"),
                        error=r["error"],
                        reason=_error_details["reason"],
                        detail=_error_details["detail"],
                        retryable=_error_details["retryable"],
                        next_action=_next_action,
                    )
                    continue
                payload = dict(r.get("payload") or {})

                # ── Provider-name suffix strip ────────────────────────────────
                # Some universities embed their own name in H1 elements:
                #   "Bachelor of Business - Aibi" → "Bachelor of Business"
                # The course_name extractor handles well-known suffixes (USQ,
                # Charles Sturt University, etc.) but misses custom short names.
                # Use the actual uni_name + domain short name for a targeted strip
                # so course_name is always provider-free before staging.
                _raw_cn = (payload.get("course_name") or "").strip()
                if _raw_cn:
                    _course_name_aliases = tuple(
                        getattr(
                            getattr(
                                getattr(_uni_cfg, "extraction", None),
                                "course_name",
                                None,
                            ),
                            "university_aliases",
                            (),
                        )
                        or ()
                    )
                    _clean_cn = _strip_provider_name_from_title(
                        _raw_cn,
                        uni_name,
                        uni_scrape_url,
                        aliases=_course_name_aliases,
                    )
                    if _clean_cn != _raw_cn:
                        payload["course_name"] = _clean_cn

                # ── CSU name typo correction ──────────────────────────────────
                # CSU's website HTML occasionally contains misspellings in link
                # text and H1 elements that slip past the HTML extractor.
                # Fix known typos for CSU (university_id=207) only so the
                # correction is scoped and doesn't affect other unis.
                if uni_id == 207:
                    _cn_now = (payload.get("course_name") or "").strip()
                    _cn_fixed = (
                        _cn_now
                        .replace("Busness", "Business")
                        .replace("busness", "business")
                        .replace("Proffessional", "Professional")
                        .replace("proffessional", "professional")
                    )
                    if _cn_fixed != _cn_now:
                        log.info(
                            "[CSU-TYPO] fixed course name %r → %r",
                            _cn_now,
                            _cn_fixed,
                        )
                        payload["course_name"] = _cn_fixed

                # ── Bug 5: defaultStudyMode config override ───────────────────
                # When a university's scrape_config (or UI override) contains
                # "defaultStudyMode", use it as the authoritative mode whenever
                # the extractor returned None (no signal found) or produced a
                # low-confidence "Online" value from the bare-keyword fallback.
                # This lets admins fix false online_only rejections without code
                # changes (e.g. KBS Bachelor of Business marketing copy contains
                # "Apply Online" which fires the \bonline\b fallback).
                _default_mode = (
                    effective_config.get("defaultStudyMode")
                    or rp.get("defaultStudyMode")
                )
                if _default_mode:
                    _cur_mode = (payload.get("study_mode") or "").strip()
                    if not _cur_mode or _cur_mode.lower() == "online":
                        payload["study_mode"] = _default_mode

                # ── parser_error guard (UOW / UniSQ) ─────────────────────────────
                # When the per-course browser pass rendered the page but critical
                # fields (fee, IELTS) remained empty after the full extractor suite,
                # single_course.py sets payload["parser_error"] = True. We skip
                # staging entirely so the review queue is never polluted with
                # obviously-incomplete rows. The URL and missing fields are logged
                # so the problem is visible without the row appearing in the UI.
                #
                # Opt-out: staging.stage_on_parser_error=true bypasses the skip so
                # courses proceed to the normal staging gate (combine with
                # staging.require_international_fee=false so fee-less rows pass).
                # Use for universities where fees are on a separate central page and
                # a browser-rendered-but-fee-missing condition is not an extractor bug.
                if payload.get("parser_error"):
                    _pe_fields = payload.get("parser_error_fields") or []
                    _stage_pe = False
                    try:
                        from app.services.scraper.config.context import (  # noqa: PLC0415
                            get_uni_config as _get_uni_cfg_pe,
                        )
                        _pe_uni_cfg = _get_uni_cfg_pe()
                        if _pe_uni_cfg is not None and _pe_uni_cfg.extraction is not None:
                            _stage_pe = bool(
                                getattr(_pe_uni_cfg.extraction.staging, "stage_on_parser_error", False)
                            )
                    except Exception:  # noqa: BLE001
                        pass
                    if _stage_pe:
                        log.info(
                            "[PARSER ERROR] %s — stage_on_parser_error=true; proceeding "
                            "to staging gate despite missing fields: %s",
                            r.get("url"),
                            ", ".join(_pe_fields) if _pe_fields else "unknown",
                        )
                    else:
                        _record_skip(summary, skip_reasons, "parser_error")
                        await checkpoint_report_urls(db, job, _verification, [r.get("url")])
                        log.warning(
                            "[PARSER ERROR] %s — skipped staging; critical fields missing "
                            "after browser render: %s",
                            r.get("url"),
                            ", ".join(_pe_fields) if _pe_fields else "unknown",
                        )
                        await emit(
                            "status",
                            f"[PARSER ERROR] skipped: {r.get('name','?')} — "
                            f"missing after render: {', '.join(_pe_fields) if _pe_fields else 'unknown'}",
                            phase="stage",
                            kind="parser_error_skip",
                            url=r.get("url"),
                            fields=_pe_fields,
                        )
                        continue

                try:
                    # [FIELD TRACE] — log key fields just before staging so we can
                    # diagnose drop-off between extraction and the DB row.  This
                    # runs BEFORE stage_course (which internally calls
                    # enforce_source_evidence). Any field that appears non-None
                    # here but is NULL in the staged row was dropped by the
                    # source-evidence guard (missing snippet or source_url).
                    _trace_fields = {
                        k: payload.get(k)
                        for k in (
                            "international_fee", "ielts_overall",
                            "duration", "duration_term",
                            "intake_months", "location",
                            "study_mode", "english_test_name",
                        )
                    }
                    log.info(
                        "[FIELD TRACE] %s → fee=%s ielts=%s dur=%s%s intake=%s "
                        "loc=%s mode=%s",
                        r.get("name", "?"),
                        _trace_fields["international_fee"],
                        _trace_fields["ielts_overall"],
                        _trace_fields["duration"],
                        _trace_fields["duration_term"] or "",
                        _trace_fields["intake_months"],
                        _trace_fields["location"],
                        _trace_fields["study_mode"],
                    )

                    # ── Recipe rules (operator no-code transforms) ────────────
                    # Applied BEFORE staging so rule-cleaned values are stored
                    # with full provenance.  Soft-fail: a recipe rule error must
                    # never abort the scrape.
                    _recipe_rules_cfg = dict((uni_scrape_config or {}).get("recipe") or {})
                    # Bridge YAML extraction.fees fee-calculation fields into the
                    # recipe dict so operators can configure them in per-uni YAMLs
                    # without needing a DB-stored recipe entry.  YAML wins when
                    # both YAML and DB recipe set the same key.
                    _yaml_fees_bridge_keys = (
                        "currency_override",
                        "fee_term",
                        "fee_calculation_mode",
                        "fee_prevent_full_course_rollup",
                        "max_annual_fee",
                        # default_currency: YAML wins over AI-filled fee_currency.
                        # Without this, the AI fallback sets fee_currency=AUD for
                        # UK universities (e.g. BCU, WLV) and the YAML GBP config
                        # has no effect on the final stored value.
                        "default_currency",
                    )
                    from app.services.scraper.config.context import get_uni_config as _get_uc_fees
                    _yaml_uni_cfg = _get_uc_fees()
                    if _yaml_uni_cfg is not None:
                        _yaml_fees = _yaml_uni_cfg.extraction.fees
                        for _bk in _yaml_fees_bridge_keys:
                            _bv = getattr(_yaml_fees, _bk, None)
                            if _bv is not None:
                                _recipe_rules_cfg[_bk] = _bv
                        # Bridge YAML extraction.text_cleaning.location fields into the
                        # recipe dict.  YAML non-empty list wins over DB empty-list default.
                        # This allows operators to configure campus allowlists and nav-text
                        # reject patterns in per-uni YAMLs without touching the DB recipe.
                        try:
                            _yaml_loc = _yaml_uni_cfg.extraction.text_cleaning.location
                            if _yaml_loc.reject_values:
                                _recipe_rules_cfg["location_reject_values"] = list(_yaml_loc.reject_values)
                            if _yaml_loc.allowed_values:
                                _recipe_rules_cfg["location_allowed_values"] = list(_yaml_loc.allowed_values)
                            if _yaml_loc.final_strip_patterns:
                                _recipe_rules_cfg["location_final_strip_patterns"] = list(
                                    _yaml_loc.final_strip_patterns)
                        except Exception:  # noqa: BLE001
                            pass
                    if _recipe_rules_cfg:
                        try:
                            from app.services.scraper.recipe_rules import apply_recipe_rules
                            payload = apply_recipe_rules(payload, _recipe_rules_cfg)
                        except Exception as _rr_exc:  # noqa: BLE001
                            log.warning(
                                "[RECIPE] recipe_rules failed for %s: %s",
                                r.get("name", "?"),
                                _rr_exc,
                            )

                    # Recipe transforms append deterministic provenance to the
                    # payload. Merge it into the exact evidence list passed to
                    # stage_course (and remove the transient payload key) so
                    # normal orchestration cannot silently drop recipe proof.
                    _stage_evidence = merge_recipe_evidence(payload, r.get("evidence"))
                    # A direct CourseReport can carry a narrowly validated
                    # foundation/pathway exception.  It is copied only into
                    # this verification child and only for the exact URL that
                    # supplied the page-owned evidence; it never mutates YAML
                    # or weakens the global non-degree/online guards.
                    if _verification and (job.request_payload or {}).get("courseReport"):
                        _report_verification = (
                            job.request_payload.get("autonomousVerification") or {}
                        )
                        _verified_programmes = (
                            _report_verification.get("verified_programmes") or {}
                        )
                        _proof = _verified_programmes.get(r.get("url") or "")
                        if _proof:
                            payload["_verified_report_programme"] = _proof
                        # Exact direct-page delivery proof is generated by the
                        # report endpoint from a structured official label, not
                        # from the user's assertion. It may correct a broad-text
                        # false Online result while preserving all global guards
                        # for actual ODL/online pages.
                        _verified_delivery = (
                            _report_verification.get("verified_delivery_modes") or {}
                        ).get(r.get("url") or "")
                        if (
                            isinstance(_verified_delivery, dict)
                            and _verified_delivery.get("mode") in {"On Campus", "Blended"}
                            and _verified_delivery.get("method") in {
                                "study_mode:span_id_delivery",
                                "study_mode:data_attribute",
                                "study_mode:strong_label",
                                "study_mode:label",
                                "study_mode:title_keyword",
                            }
                        ):
                            payload["study_mode"] = _verified_delivery["mode"]
                            payload["online_only"] = False
                            payload["online_only_utas"] = False
                            _stage_evidence.append({
                                "field_key": "study_mode",
                                "value": _verified_delivery["mode"],
                                "method": "course_report:verified_delivery",
                                "confidence": 0.95,
                                "snippet": _verified_delivery.get("evidence", ""),
                                "source_url": r.get("url"),
                            })

                    async with AsyncSessionLocal() as stage_db:
                        # If the URL already matched course_detail_url_patterns during
                        # the pre-extraction link gate (lines ~2154), skip the global
                        # is_blocked_page() check inside stage_course.  Those patterns
                        # are an explicit allow-list; re-running the block-list would
                        # falsely reject courses whose URL contains a listing-page
                        # substring (e.g. Lancaster /study/postgraduate/…).
                        _cur_url = r.get("url") or ""
                        _skip_url_block = bool(
                            _gate_detail_pats
                            and any(p.search(_cur_url) for p in _gate_detail_pats)
                        )
                        res = await _stage_claimed_result(
                            stage_db,
                            job=job,
                            scrape_job_id=runtime_job_id,
                            university_id=uni_id,
                            course_name=_resolve_stage_course_name(r, payload),
                            payload=payload,
                            # Bug D: pass per-field evidence so it lands in
                            # scraped_field_evidence and the review modal can
                            # render it instead of a blank body.
                            evidence=_stage_evidence,
                            source_url=r.get("url"),
                            skip_url_block=_skip_url_block,
                            targeted_retry=_targeted_retry,
                            preserve_existing=_preserve_review,
                            reuse_pending=not bool(_verification) and (_full_review or _targeted_retry),
                            fetched_html=r.get("_fetched_html"),
                            central_sources=central_data.get("central_sources") if isinstance(central_data, dict) else None,
                        )
                        if _targeted_retry:
                            _record_selected_staging_outcome(
                                _selected_staging_failures, res, source_url=r.get("url"),
                            )
                        _reused_pending_ids.update(res.extra.get("reused_course_ids", []))
                        if res.saved and (
                            res.extra.get("reused_pending")
                            or res.extra.get("promoted_from_hold")
                            or res.extra.get("preserved_confirmed_pending")
                        ):
                            _ip_ids = res.extra.get("reused_course_ids") or (
                                [res.scraped_course_id] if res.scraped_course_id else []
                            )
                            _in_place_staged_ids.update(int(i) for i in _ip_ids if i)
                        await checkpoint_report_urls(db, job, _verification, [r.get("url")])
                        _record_staged_quality_payload(
                            _all_staged_dicts,
                            payload,
                            res,
                            source_url=r.get("url"),
                        )
                        # ── Phase 9: Verification Engine ──────────────────────────
                        # Runs inside the same session (already committed by
                        # stage_course) so evidence rows are visible.  Soft-fail
                        # only — a verification error must never abort the scrape.
                        if res.saved and res.scraped_course_id and not res.extra.get("reused_pending"):
                            if _discovery_hostname in {"sit.ac.nz", "www.sit.ac.nz"}:
                                _sit_staged_links.append(
                                    {
                                        "url": r.get("url"),
                                        "name": payload.get("course_name"),
                                    }
                                )
                            try:
                                from app.services.scraper.verification_engine import (
                                    run_field_verification,
                                )
                                from app.models import ScrapedCourse as _VeSC

                                _vr = await run_field_verification(
                                    stage_db, res.scraped_course_id
                                )
                                if _vr["avg_confidence"] > 0:
                                    _ve_sc = await stage_db.get(
                                        _VeSC, res.scraped_course_id
                                    )
                                    if _ve_sc is not None:
                                        _ve_sc.avg_verification_confidence = _vr[
                                            "avg_confidence"
                                        ]
                                        from app.services.scraper.snapshot_save import (
                                            persist_staged_row_backup as _refresh_staged_backup,
                                        )
                                        await _refresh_staged_backup(
                                            stage_db, _ve_sc, source_url=r.get("url"),
                                        )
                                        await stage_db.commit()
                            except Exception as _ve_exc:  # noqa: BLE001
                                log.warning(
                                    "verification_engine: sc %s failed: %s",
                                    res.scraped_course_id,
                                    _ve_exc,
                                )
                    if res.saved:
                        summary["staged"] += 1
                        await emit(
                            "status",
                            f"[STAGE] saved: {r['name']}",
                            phase="stage",
                            kind="staged",
                            scraped_course_id=res.scraped_course_id,
                            url=r.get("url"),
                        )
                    else:
                        _application_codes = res.extra.get("reason_codes", [])
                        _skip_key = _record_skip(summary, skip_reasons,
                                                 _application_codes[0] if _application_codes else res.reason)
                        # Collect sample URLs for category_landing_page_* sub-reasons
                        # so operators can diagnose root causes without reading raw logs.
                        if res.reason and res.reason.startswith("category_landing_page_"):
                            _samples = skip_reason_samples.setdefault(res.reason, [])
                            if len(_samples) < 10:
                                _samples.append({
                                    "url": r.get("url") or "",
                                    "name": r.get("name") or "",
                                })
                        await emit(
                            "status",
                            f"[STAGE] skipped {r['name']}: {res.reason}",
                            phase="stage",
                            kind="skipped",
                            reason=res.reason,
                            bucket=res.extra.get("bucket"),
                            reason_codes=_application_codes,
                            url=r.get("url"),
                        )
                except Exception as exc:  # noqa: BLE001
                    summary["errors"] += 1
                    log.warning("stage_course failed for %s: %s", r.get("url"), exc)
                    await checkpoint_report_urls(
                        db, job, _verification, [r.get("url")],
                        outcome="error",
                    )
                    await emit(
                        "status",
                        f"[STAGE] error on {r.get('name','?')}: {exc}",
                        phase="stage",
                        kind="stage_error",
                        url=r.get("url"),
                    )

                # ``heartbeat_at`` is kept fresh by the dedicated
                # ``_heartbeat_pulser`` background task on its own session
                # (see top of file). The in-memory assignment below is
                # purely cosmetic for any future code path that reads the
                # local ``job`` instance before the next commit.
                job.heartbeat_at = datetime.now(timezone.utc)
            if _verification and (job.request_payload or {}).get("courseReport"):
                # Verification batches contain one course. Acknowledge only
                # after staging/skip/error handling settles, not after fetch:
                # cancellation between extraction and staging must remain work.
                await checkpoint_report_urls(db, job, _verification, [link["url"] for link in _batch_links])
            if _full_review:
                persist_review_policy(
                    job, counters=dict(summary), skip_reasons=dict(skip_reasons),
                    outcome="running",
                )
                await db.commit()
            # Explicitly free the batch result list so GC can reclaim the
            # memory before the next batch's extraction begins.
            del results

        if stop_flag[0]:
            return await _finalize_stopped()

        # ── T04: End-of-batch recovery sweep ─────────────────────────────────
        # Re-extract only transient failures after the main parallel batch pass.
        # Concurrency stays at one so a recovering provider is never hit with
        # another burst, while per-university item/time/delay limits prevent an
        # unbounded tail from making a job appear stuck after primary extraction.
        # Summary counters are updated in-place so recovered failures no longer
        # look unresolved.
        _ph_marks["sweep_start"] = time.monotonic()  # C4 phase timing
        if _sweep_links and not _preserve_review:
            _sweep_max_items = max(
                0,
                int(getattr(_uni_cfg.extraction, "recovery_sweep_max_items", 100)),
            )
            _sweep_budget_seconds = max(
                0.0,
                float(
                    getattr(
                        _uni_cfg.extraction,
                        "recovery_sweep_time_budget_seconds",
                        300.0,
                    )
                ),
            )
            _sweep_delay_seconds = max(
                0.0,
                float(
                    getattr(
                        _uni_cfg.extraction,
                        "recovery_sweep_delay_seconds",
                        1.0,
                    )
                ),
            )
            _sweep_total_queued = len(_sweep_links)
            _sweep_work, _sweep_overflow = _select_recovery_work(
                _sweep_links,
                _sweep_max_items,
            )
            summary.update(
                _recovery_accounting(
                    total=_sweep_total_queued,
                    attempted=0,
                    recovered=0,
                )
            )
            log.info(
                "[SWEEP] %d transient URL(s) queued; attempting at most %d "
                "within %.1fs (concurrency=1, delay=%.1fs)",
                _sweep_total_queued,
                len(_sweep_work),
                _sweep_budget_seconds,
                _sweep_delay_seconds,
            )
            await emit(
                "status",
                f"[SWEEP] {_sweep_total_queued} transient failure(s) → "
                f"bounded recovery (max {len(_sweep_work)}, "
                f"{_sweep_budget_seconds:.0f}s budget)",
                phase="sweep",
                kind="sweep_start",
                count=_sweep_total_queued,
                max_items=len(_sweep_work),
                time_budget_seconds=_sweep_budget_seconds,
                concurrency=1,
            )
            if _sweep_overflow:
                log.warning(
                    "[SWEEP] %d transient failure(s) exceed the configured item "
                    "budget and remain unresolved",
                    len(_sweep_overflow),
                )
                await emit(
                    "status",
                    f"[SWEEP] {len(_sweep_overflow)} transient failure(s) "
                    "left unresolved by item budget",
                    phase="sweep",
                    kind="sweep_budget_unresolved",
                    reason="sweep_item_budget",
                    count=len(_sweep_overflow),
                    sample_urls=[
                        lk.get("url") for lk in _sweep_overflow[:5]
                    ],
                    next_action="operator review",
                )
            _sweep_recovered = 0
            _sweep_attempted = 0
            _sweep_budget_exhausted = 0
            _sweep_started_at = time.monotonic()
            for _sweep_index, _sweep_lk in enumerate(_sweep_work):
                _sweep_url = (_sweep_lk.get("url") or "?")
                _remaining_before = _recovery_time_remaining(
                    _sweep_started_at,
                    _sweep_budget_seconds,
                )
                if _remaining_before <= 0:
                    _sweep_budget_exhausted = len(_sweep_work) - _sweep_index
                    log.warning(
                        "[SWEEP] %.1fs time budget reached; %d transient "
                        "failure(s) remain unresolved",
                        _sweep_budget_seconds,
                        _sweep_budget_exhausted,
                    )
                    await emit(
                        "status",
                        f"[SWEEP] time budget reached — "
                        f"{_sweep_budget_exhausted} transient failure(s) unresolved",
                        phase="sweep",
                        kind="sweep_budget_unresolved",
                        reason="sweep_time_budget",
                        count=_sweep_budget_exhausted,
                        processed=_sweep_attempted,
                        total=_sweep_total_queued,
                        next_action="operator review",
                    )
                    break
                try:
                    if scrape_do_dead_flag[0]:
                        _remaining_sweeps = len(_sweep_work) - _sweep_index
                        log.warning(
                            "[SWEEP] skipped %d recovery replay(s): Scrape.do "
                            "account circuit is open",
                            _remaining_sweeps,
                        )
                        await emit(
                            "status",
                            f"[SWEEP] {_remaining_sweeps} failure(s) unresolved — "
                            "Scrape.do account circuit is open",
                            phase="sweep",
                            kind="sweep_budget_unresolved",
                            reason="scrape_do_circuit_open",
                            count=_remaining_sweeps,
                            next_action="operator review",
                        )
                        break
                    _remaining_budget = _recovery_time_remaining(
                        _sweep_started_at,
                        _sweep_budget_seconds,
                    )
                    if _sweep_delay_seconds:
                        await asyncio.sleep(
                            min(_sweep_delay_seconds, _remaining_budget)
                        )
                    _remaining_budget = _recovery_time_remaining(
                        _sweep_started_at,
                        _sweep_budget_seconds,
                    )
                    if _remaining_budget <= 0:
                        _sweep_budget_exhausted = (
                            len(_sweep_work) - _sweep_index
                        )
                        await emit(
                            "status",
                            f"[SWEEP] time budget reached — "
                            f"{_sweep_budget_exhausted} transient failure(s) unresolved",
                            phase="sweep",
                            kind="sweep_budget_unresolved",
                            reason="sweep_time_budget",
                            count=_sweep_budget_exhausted,
                            processed=_sweep_attempted,
                            total=_sweep_total_queued,
                            next_action="operator review",
                        )
                        break
                    _sweep_attempted += 1
                    _sw_r = await _extract_for_recovery_sweep(
                        _sweep_lk,
                        uni_country,
                        scrape_do_dead_flag=scrape_do_dead_flag,
                        uni_pdf_data=uni_pdf_data or None,
                        emit=emit,
                        vision_image_cache=vision_image_cache,
                        central_data=central_data,
                        extraction_rules=_ac_ext_rules,
                        seen_pdf_urls=seen_pdf_urls,
                        timeout_seconds=min(
                            _effective_course_timeout,
                            _remaining_budget,
                        ),
                    )
                    if not isinstance(_sw_r, dict) or _sw_r.get("error"):
                        _sw_error = (
                            _sw_r.get("error")
                            if isinstance(_sw_r, dict)
                            else type(_sw_r).__name__
                        )
                        _sw_details = _extraction_failure_details(
                            _sw_error,
                            result=_sw_r if isinstance(_sw_r, dict) else None,
                        )
                        log.info(
                            "[SWEEP] %s still failed after retry: %s (%s)",
                            _sweep_url[:80], _sw_details["reason"], _sw_error,
                        )
                        await emit(
                            "status",
                            f"[SWEEP] unresolved — operator review required: "
                            f"{_sweep_lk.get('name', '?')} "
                            f"({_sw_details['reason']})",
                            phase="sweep",
                            kind="sweep_unresolved",
                            url=_sweep_url,
                            course_name=_sweep_lk.get("name"),
                            reason=_sw_details["reason"],
                            detail=_sw_details["detail"],
                            source_error=_sweep_lk.get("source_error"),
                            retry_error=_sw_error,
                            next_action="operator review",
                        )
                    else:
                        _sw_payload = dict(_sw_r.get("payload") or {})
                        # Recovery/sweep staging must have identical recipe
                        # semantics and provenance to the normal path.
                        _sw_evidence = apply_runtime_recipe(
                            _sw_payload,
                            _recipe_rules_cfg,
                            _sw_r.get("evidence"),
                        )
                        _remaining_stage_budget = _recovery_time_remaining(
                            _sweep_started_at,
                            _sweep_budget_seconds,
                        )
                        if _remaining_stage_budget <= 0:
                            _sweep_budget_exhausted = (
                                len(_sweep_work) - _sweep_index
                            )
                            await emit(
                                "status",
                                f"[SWEEP] time budget reached before staging — "
                                f"{_sweep_budget_exhausted} failure(s) unresolved",
                                phase="sweep",
                                kind="sweep_budget_unresolved",
                                reason="sweep_time_budget",
                                count=_sweep_budget_exhausted,
                                processed=_sweep_attempted,
                                total=_sweep_total_queued,
                                next_action="operator review",
                            )
                            break
                        _sw_effective_url = (_sw_r.get("url") or _sweep_url or "").strip() or _sweep_url
                        _sw_skip_url_block = bool(
                            _gate_detail_pats
                            and any(p.search(_sw_effective_url) for p in _gate_detail_pats)
                        )
                        async with AsyncSessionLocal() as _sw_stage_db:
                            _sw_res = await asyncio.wait_for(
                                stage_course(
                                    _sw_stage_db,
                                    scrape_job_id=runtime_job_id,
                                    university_id=uni_id,
                                    course_name=_resolve_stage_course_name(_sw_r, _sw_payload),
                                    payload=_sw_payload,
                                    evidence=_sw_evidence,
                                    source_url=_sw_effective_url,
                                    skip_url_block=_sw_skip_url_block,
                                    targeted_retry=_targeted_retry,
                                    preserve_existing=_preserve_review,
                                    reuse_pending=not bool(_verification) and (_full_review or _targeted_retry),
                                    fetched_html=_sw_r.get("_fetched_html"),
                                    central_sources=central_data.get("central_sources") if isinstance(central_data, dict) else None,
                                ),
                                timeout=_remaining_stage_budget,
                            )
                        if _targeted_retry:
                            _record_selected_staging_outcome(
                                _selected_staging_failures, _sw_res, source_url=_sw_effective_url,
                            )
                        _reused_pending_ids.update(_sw_res.extra.get("reused_course_ids", []))
                        if _sw_res.saved and (
                            _sw_res.extra.get("reused_pending")
                            or _sw_res.extra.get("promoted_from_hold")
                            or _sw_res.extra.get("preserved_confirmed_pending")
                        ):
                            _sw_ip_ids = _sw_res.extra.get("reused_course_ids") or (
                                [_sw_res.scraped_course_id] if _sw_res.scraped_course_id else []
                            )
                            _in_place_staged_ids.update(int(i) for i in _sw_ip_ids if i)
                        _record_staged_quality_payload(
                            _all_staged_dicts,
                            _sw_payload,
                            _sw_res,
                            source_url=_sweep_url,
                        )
                        if _sw_res.saved:
                            if _discovery_hostname in {"sit.ac.nz", "www.sit.ac.nz"}:
                                _sit_staged_links.append(
                                    {
                                        "url": _sweep_url,
                                        "name": _sw_payload.get("course_name"),
                                    }
                                )
                            summary["staged"] += 1
                            _counter = _sweep_lk.get("counter")
                            if _counter in ("fetch_failed", "errors"):
                                summary[_counter] = max(0, summary[_counter] - 1)
                            _sweep_recovered += 1
                            await emit(
                                "status",
                                f"[SWEEP] recovered: {_sw_r.get('name', '?')}",
                                phase="sweep", kind="sweep_recovered", url=_sweep_url,
                            )
                        else:
                            _record_skip(
                                summary,
                                skip_reasons,
                                _sw_res.reason,
                            )
                            _counter = _sweep_lk.get("counter")
                            if _counter in ("fetch_failed", "errors"):
                                summary[_counter] = max(0, summary[_counter] - 1)
                            _sweep_recovered += 1
                            await emit(
                                "status",
                                f"[SWEEP] skipped (staging gate rejected): {_sw_r.get('name', '?')}",
                                phase="sweep", kind="sweep_skipped", url=_sweep_url,
                            )
                except Exception as _sw_exc:  # noqa: BLE001 — sweep must never abort the job
                    log.warning(
                        "[SWEEP] extraction/stage failed for %s: %s",
                        _sweep_url[:80], _sw_exc,
                    )
                    await emit(
                        "status",
                        f"[SWEEP] unresolved — operator review required: "
                        f"{_sweep_lk.get('name', '?')} (sweep_exception)",
                        phase="sweep",
                        kind="sweep_unresolved",
                        url=_sweep_url,
                        course_name=_sweep_lk.get("name"),
                        reason="sweep_exception",
                        detail="The recovery replay raised an unexpected exception.",
                        source_error=_sweep_lk.get("source_error"),
                        retry_error=str(_sw_exc),
                        next_action="operator review",
                    )
                finally:
                    _sweep_elapsed = time.monotonic() - _sweep_started_at
                    _sweep_remaining = (
                        _sweep_total_queued - _sweep_attempted
                    )
                    _avg_seconds = (
                        _sweep_elapsed / _sweep_attempted
                        if _sweep_attempted
                        else 0.0
                    )
                    await emit(
                        "status",
                        f"[SWEEP] progress {_sweep_attempted}/"
                        f"{_sweep_total_queued}; "
                        f"{_sweep_remaining} remaining",
                        phase="sweep",
                        kind="sweep_progress",
                        processed=_sweep_attempted,
                        total=_sweep_total_queued,
                        remaining=_sweep_remaining,
                        recovered=_sweep_recovered,
                        elapsed_seconds=round(_sweep_elapsed, 1),
                        estimated_remaining_seconds=round(
                            _avg_seconds * _sweep_remaining,
                            1,
                        ),
                    )
            summary.update(
                _recovery_accounting(
                    total=_sweep_total_queued,
                    attempted=_sweep_attempted,
                    recovered=_sweep_recovered,
                )
            )
            log.info(
                "[SWEEP] recovered %d/%d queued transient URL(s); attempted %d; "
                "item-budget overflow=%d; time-budget remainder=%d",
                _sweep_recovered,
                _sweep_total_queued,
                _sweep_attempted,
                len(_sweep_overflow),
                _sweep_budget_exhausted,
            )
            await emit(
                "status",
                f"[SWEEP] recovered {_sweep_recovered}/"
                f"{_sweep_total_queued} transient failure(s); "
                f"attempted {_sweep_attempted}",
                phase="sweep", kind="sweep_done",
                recovered=_sweep_recovered,
                attempted=_sweep_attempted,
                unresolved=summary["recovery_unresolved"],
                total=_sweep_total_queued,
            )

        _ph_marks["sweep_end"] = time.monotonic()  # C4 phase timing

        # ── Write Gemini call log once after all batches ──────────────────────
        if _all_gemini_calls:
            try:
                from sqlalchemy import text as _gcl_text
                async with AsyncSessionLocal() as _gcl_db:
                    for _entry in _all_gemini_calls:
                        await _gcl_db.execute(
                            _gcl_text(
                                """
                                INSERT INTO gemini_call_log
                                    (scrape_run_id, university_id, course_url, call_type,
                                     model, input_tokens, output_tokens, cost_usd,
                                     duration_ms, success, error_message, created_at)
                                VALUES
                                    (:run_id, :uni_id, :url, :call_type,
                                     :model, :in_tok, :out_tok, :cost,
                                     :dur_ms, :ok, :err, NOW())
                                """
                            ),
                            {
                                "run_id": runtime_job_id,
                                "uni_id": uni_id,
                                "url": _entry.get("course_url"),
                                "call_type": _entry.get("call_type", "primary_full"),
                                "model": _entry.get("model", ""),
                                "in_tok": _entry.get("input_tokens", 0),
                                "out_tok": _entry.get("output_tokens", 0),
                                "cost": _entry.get("cost_usd", 0.0),
                                "dur_ms": _entry.get("duration_ms", 0),
                                "ok": _entry.get("success", True),
                                "err": _entry.get("error_message"),
                            },
                        )
                    await _gcl_db.commit()
                log.info(
                    "[GEMINI LOG] wrote %d call entries for job %s",
                    len(_all_gemini_calls), runtime_job_id,
                )
            except Exception as _gcl_exc:
                log.warning("gemini_call_log write failed: %s", _gcl_exc)

        # ── Compute perf savings from accumulated batch counters ──────────────
        # 3 s per avoided HTTP attempt + 4 s per avoided vision OCR pass (empirical)
        # 2 s per avoided Gemini call on empty text (prompt build + API round-trip)
        # 15 s per bailed course (no browser timeout waiting)
        _est_seconds_saved = (
            _http_skipped_count * 3
            + _vision_skipped_count * 4
            + _empty_text_count * 2
            + _skipped_empty_count * 15
            + (_non_degree_prefetch_count + _non_degree_static_count) * 32
        )
        # $0.00015 per Gemini vision call; $0.00020 per avoided primary Gemini call
        _est_cost_saved_usd = round(
            _vision_skipped_count * 0.00015
            + _empty_text_count * 0.00020
            + (_non_degree_prefetch_count + _non_degree_static_count) * 0.00020,
            5,
        )
        _any_savings = (
            _http_skipped_count or _vision_skipped_count or _empty_text_count
            or _browser_retry_empty_count or _skipped_empty_count
            or _cpd_skipped_count or _non_degree_prefetch_count
            or _non_degree_static_count
        )
        _non_degree_total = _non_degree_prefetch_count + _non_degree_static_count
        _perf_savings = {
            "http_fetches_skipped": _http_skipped_count,
            "vision_ocr_skipped": _vision_skipped_count,
            "empty_text_ai_skipped": _empty_text_count,
            "browser_retry_empty_text": _browser_retry_empty_count,
            "skipped_empty_text": _skipped_empty_count,
            "fallback_skipped_empty_text": _fallback_skipped_count,
            "cpd_skipped": _cpd_skipped_count,
            "non_degree_prefetch_skipped": _non_degree_prefetch_count,
            "non_degree_static_skipped": _non_degree_static_count,
            "non_degree_browser_launches_avoided": _non_degree_total,
            "non_degree_ai_calls_avoided": _non_degree_total,
            "estimated_seconds_saved": _est_seconds_saved,
            "estimated_ai_calls_saved": (
                _vision_skipped_count + _empty_text_count + _non_degree_total
            ),
            "estimated_cost_saved_usd": _est_cost_saved_usd,
        } if _any_savings else None


        # ── Data-quality validation ───────────────────────────────────────────
        # Run after the staging loop so every staged payload is inspected.
        # Issues are streamed to the live log via emit and summarised in the
        # server log. Never blocks the scrape — catches errors internally.
        _dq_summary = None
        try:
            from app.services.scraper.data_quality import run_quality_checks
            from app.services.scraper.config.context import get_uni_config as _get_uc_dq

            _staged_dicts = _all_staged_dicts
            try:
                _dq_uni_cfg = _get_uc_dq()
            except Exception:
                _dq_uni_cfg = None
            _dq_report = await run_quality_checks(
                _staged_dicts, emit=emit, uni_config=_dq_uni_cfg
            )
            _dq_critical_issues = [
                issue
                for issue in (_dq_report.get("issues") or [])
                if issue.get("severity") == "critical"
            ]
            _dq_critical_urls = _dq_report.get("critical_urls") or set()
            _dq_summary = {
                "critical_count": int(_dq_report.get("critical") or 0),
                "warning_count": int(_dq_report.get("warning") or 0),
                "total_issues": int(_dq_report.get("total_issues") or 0),
                "affected_course_count": len(_dq_critical_urls),
                "critical_urls": sorted(str(url) for url in _dq_critical_urls)[:50],
                "critical_issues": _dq_critical_issues[:50],
            }

            # Mark courses with critical data-quality issues so operators see
            # DATA QUALITY FAILURE in the Review UI instead of generic review.
            if _dq_critical_urls and _full_review:
                from app.services.scraper.review_policy import annotate_review_quality
                await annotate_review_quality(
                    db, job_id=runtime_job_id, university_id=uni_id,
                    row_ids=[item["scraped_course_id"] for item in _all_staged_dicts
                             if item.get("scraped_course_id")],
                    critical_urls=list(_dq_critical_urls),
                )
                await db.commit()
            if _dq_critical_urls and not _preserve_review:
                from sqlalchemy import update as _dq_upd, text as _dq_txt
                from app.models import ScrapedCourse as _DqSC

                _dq_url_list = list(_dq_critical_urls)
                await db.execute(
                    _dq_upd(_DqSC)
                    .where(_DqSC.scrape_job_id == runtime_job_id)
                    .where(_DqSC.course_website.in_(_dq_url_list))
                    .where(_DqSC.id.not_in(_reused_pending_ids))
                    .where(_DqSC.auto_publish_status.notin_(["auto_published", "rejected"]))
                    .values(auto_publish_status="data_quality_failure")
                )
                await db.commit()
                n_dqf = len(_dq_url_list)
                log.info(
                    "[DATA QUALITY] Marked %d course(s) as data_quality_failure for job %s",
                    n_dqf,
                    runtime_job_id,
                )
                if emit:
                    await emit(
                        "status",
                        f"[DATA QUALITY] {n_dqf} course(s) marked DATA QUALITY FAILURE "
                        f"— critical issues found (bad location, domestic-only fee, "
                        f"campus allowlist violation). These will NOT appear in Publish: Review.",
                        phase="complete",
                        kind="data_quality_failure_count",
                        count=n_dqf,
                        level="error",
                    )
        except Exception as _dq_exc:  # noqa: BLE001
            # Rollback is mandatory: a DB error caught here leaves the session
            # in "pending rollback" state; without an explicit rollback every
            # subsequent db.X() call raises "Can't reconnect until invalid
            # transaction is rolled back" and kills the finalization step.
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            log.warning("data_quality check raised: %s", _dq_exc)

        # ── Phase 6: PDF quality intelligence gate ────────────────────────────
        # After the main loop, measure field fill rates for entry requirements
        # and international fees.  When either is below threshold AND the main
        # PDF pass didn't already supply the data, auto-discover PDFs, extract,
        # and backfill the staged courses — zero human intervention required.
        #
        # Thresholds:  other_requirement < 30 %  |  international_fee < 50 %
        # Caching:     discovered PDFs stored in auto_config["_discovered_pdfs"]
        #              so subsequent runs skip re-discovery.
        try:
            from sqlalchemy import text as _qi_sql
            from app.services.scraper.pending_imports import AUTO_MUTATION_SQL
            _qi_row = None if _preserve_review else (await db.execute(
                _qi_sql("""
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN other_requirement IS NOT NULL
                                  AND other_requirement <> '' THEN 1 ELSE 0 END) AS has_req,
                        SUM(CASE WHEN international_fee IS NOT NULL THEN 1 ELSE 0 END) AS has_fee
                    FROM scraped_courses
                    WHERE scrape_job_id = :jid
                """ + AUTO_MUTATION_SQL),
                {"jid": runtime_job_id},
            )).mappings().first()
            _qi_total = int((_qi_row or {}).get("total") or 0)
            if _qi_total > 0:
                _qi_req_rate = int((_qi_row or {}).get("has_req") or 0) / _qi_total
                _qi_fee_rate = int((_qi_row or {}).get("has_fee") or 0) / _qi_total
                _qi_needs_req = _qi_req_rate < 0.30
                _qi_needs_fee = _qi_fee_rate < 0.50 and not (uni_pdf_data or {}).get("fee")
                if (_qi_needs_req or _qi_needs_fee) and scrape_url:
                    await emit(
                        "status",
                        f"[P6·QI] fill-rate gate: entry_req={_qi_req_rate:.0%}"
                        f" fee={_qi_fee_rate:.0%} — running PDF quality pass",
                        phase="quality",
                        kind="pdf_quality_gate",
                        entry_req_fill=round(_qi_req_rate, 3),
                        fee_fill=round(_qi_fee_rate, 3),
                    )
                    # Use cached PDFs (stored on a previous run) or re-discover
                    _qi_ac = (uni_scrape_config or {}).get("auto_config") or {}
                    _qi_pdfs = list(_qi_ac.get("_discovered_pdfs") or [])
                    if not _qi_pdfs:
                        from app.services.scraper.pdf_link_discoverer import (
                            discover_pdf_links_for_university as _qi_discover,
                        )
                        _qi_raw = await _qi_discover(scrape_url, emit=emit)
                        _qi_pdfs = [lnk.to_dict() for lnk in _qi_raw[:10]]
                    # Inject the highest-scoring discovered PDF URLs into a temp config
                    _qi_cfg = dict(uni_scrape_config or {})
                    _qi_pages = dict(_qi_cfg.get("uniPages") or {})
                    _qi_cfg["uniPages"] = _qi_pages
                    for _qi_item in _qi_pdfs:
                        _qi_cat = (_qi_item.get("best_category") or "").strip()
                        _qi_url = (_qi_item.get("url") or "").strip()
                        if not _qi_url:
                            continue
                        if _qi_cat == "fee_schedule" and not _qi_pages.get("feesPdf"):
                            _qi_pages["feesPdf"] = _qi_url
                        elif _qi_cat == "entry_requirements" and not _qi_pages.get("requirementsPdf"):
                            _qi_pages["requirementsPdf"] = _qi_url
                    _qi_pdf_data = await load_university_pdf_data(_qi_cfg, uni_country, emit=emit)
                    _qi_backfilled = 0
                    _qi_er = {}
                    if _qi_pdf_data:
                        _qi_er = _qi_pdf_data.get("entry_requirements") or {}
                        _qi_fee_data = _qi_pdf_data.get("fee") or {}
                        if _qi_er and _qi_needs_req:
                            from app.services.scraper.entry_req_extractor import (
                                EntryRequirement as _QI_ER,
                            )
                            _qi_summary = _QI_ER.from_dict(_qi_er).to_summary_text()
                            if _qi_summary:
                                from app.services.scraper.approval_guidance import synchronize_updated_guidance
                                _qi_upd = await db.execute(
                                    _qi_sql("""
                                        UPDATE scraped_courses
                                           SET other_requirement = :s
                                         WHERE scrape_job_id = :jid
                                           AND (other_requirement IS NULL
                                                OR other_requirement = '')
                                    """ + AUTO_MUTATION_SQL + " RETURNING id"),
                                    {"s": _qi_summary[:500], "jid": runtime_job_id},
                                )
                                await synchronize_updated_guidance(db, _qi_upd)
                                _qi_backfilled += getattr(_qi_upd, "rowcount", 0) or 0
                        if _qi_fee_data.get("international_fee") and _qi_needs_fee:
                            from app.services.scraper.approval_guidance import synchronize_updated_guidance
                            _qi_upd2 = await db.execute(
                                _qi_sql("""
                                    UPDATE scraped_courses
                                       SET international_fee = :f
                                     WHERE scrape_job_id = :jid
                                       AND international_fee IS NULL
                                """ + AUTO_MUTATION_SQL + " RETURNING id"),
                                {"f": _qi_fee_data["international_fee"], "jid": runtime_job_id},
                            )
                            await synchronize_updated_guidance(db, _qi_upd2)
                            _qi_backfilled += getattr(_qi_upd2, "rowcount", 0) or 0
                        if _qi_backfilled:
                            await db.commit()
                    await emit(
                        "status",
                        f"[P6·QI] PDF quality pass done:"
                        f" {_qi_backfilled} course(s) backfilled"
                        f" (entry_req={'✓' if _qi_er else '✗'}"
                        f" fee={'✓' if (_qi_pdf_data or {}).get('fee') else '✗'})",
                        phase="quality",
                        kind="pdf_quality_gate_result",
                        backfilled=_qi_backfilled,
                    )
        except Exception as _qi_exc:  # noqa: BLE001
            # Rollback is mandatory — see comment in _dq_exc handler above.
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            log.warning("[P6·QI] PDF quality gate failed: %s", _qi_exc)

        # T209: emit a single human-readable TIMING line + a typed DONE
        # event so the React log viewer can render the "══ DONE ══"
        # summary row. ``event="done"`` triggers the dedicated UI branch
        # at scraping.tsx:1630 — the typed payload (totalFound /
        # imported / skipped / errors) is what the row prints. Mirrors
        # Node's emitDone (routes/scrape.ts:14442).
        finished_at = datetime.now(timezone.utc)
        elapsed_sec = max(
            0,
            int((finished_at - (job.started_at or finished_at)).total_seconds()),
        )
        course_count = _attempted_course_count(
            summary,
            _resume_processed_offset,
        )
        avg_per_course = elapsed_sec / max(1, course_count)
        mins, secs = divmod(elapsed_sec, 60)
        # Gemini cost summary — emitted before TIMING so it's visible in the
        # live log right above the timing row.
        if _total_gemini_cost_usd > 0:
            await emit(
                "status",
                f"[GEMINI] Total cost: ${_total_gemini_cost_usd:.4f} USD "
                f"across {course_count} course(s) "
                f"(~${_total_gemini_cost_usd / max(1, course_count):.5f}/course)",
                phase="complete",
                kind="gemini_cost_summary",
                total_cost_usd=_total_gemini_cost_usd,
                course_count=course_count,
                level="info",
            )
        else:
            await emit(
                "status",
                "[GEMINI] No Gemini PRIMARY calls billed this scrape "
                "(key unavailable or budget exhausted)",
                phase="complete",
                kind="gemini_cost_summary",
                total_cost_usd=0.0,
                level="info",
            )

        await emit(
            "status",
            # B9 / parity with B13 fix: do NOT prefix the message with
            # [INFO ] — the React renderer in scraping.tsx already
            # prepends a phase tag. Doubling it produced
            # "[INFO    ] [INFO ] [TIMING] ..." which read as garbled
            # log noise and hid the timing summary the user was looking
            # for.
            f"[TIMING] Total: {mins}m {secs}s | Courses: {course_count} "
            f"| Avg: {avg_per_course:.1f}s/course "
            f"| Concurrency: HTTP={_effective_parallel}/{_MAX_PARALLEL_FETCH} Browser={settings.max_browser_concurrency}",
            phase="complete",
            elapsed_seconds=elapsed_sec,
            avg_seconds_per_course=avg_per_course,
            level="info",
        )
        # ── Task #235: gate skip counters ─────────────────────────────────────
        from app.services.skip_counters import get_skip_counts as _get_skip_counts
        _gate_skips = _get_skip_counts()
        from app.services.scraper.metrics import get_run_event_metrics as _get_run_event_metrics
        _run_event_metrics = _get_run_event_metrics()
        _duplicate_alias_collisions = _run_event_metrics.get("duplicate_alias_collisions", 0)
        if _duplicate_alias_collisions:
            await emit(
                "status",
                (
                    f"[DUPLICATE ALIASES] {_duplicate_alias_collisions} canonical-URL "
                    f"staging collision{'' if _duplicate_alias_collisions == 1 else 's'} "
                    "safely skipped"
                ),
                phase="complete",
                kind="duplicate_alias_collision_summary",
                duplicate_alias_collisions=_duplicate_alias_collisions,
                level="info",
            )
        from app.services.html_compaction_counters import (
            get_html_compaction_stats as _get_html_compaction_stats,
        )
        _html_compaction_stats = _get_html_compaction_stats()
        if _html_compaction_stats.get("attempts"):
            await emit(
                "status",
                (
                    "[HTML COMPACTION] "
                    f"accepted={_html_compaction_stats['accepted']}/"
                    f"{_html_compaction_stats['attempts']} "
                    f"fail_open={_html_compaction_stats['fail_open']} "
                    f"reduction={_html_compaction_stats['reduction_rate']:.1%} "
                    f"elapsed={_html_compaction_stats['elapsed_ms']:.0f}ms"
                ),
                phase="complete",
                kind="html_compaction_summary",
                html_compaction=_html_compaction_stats,
                level="info",
            )
        _nonzero_skips = {k: v for k, v in _gate_skips.items() if v}
        if _nonzero_skips:
            _gs_parts = " ".join(f"{k}={v}" for k, v in sorted(_nonzero_skips.items()))
            await emit(
                "status",
                f"[GATE SKIPS] {_gs_parts}",
                phase="complete",
                kind="gate_skip_summary",
                gate_skips=_nonzero_skips,
                level="info",
            )
        _sit_catalogue_outcomes = None
        if _discovery_hostname in {"sit.ac.nz", "www.sit.ac.nz"}:
            _sit_records_final = (
                central_data.get("fees")
                if isinstance(central_data, dict)
                else None
            ) or []
            if _sit_records_final:
                _sit_catalogue_outcomes = _audit_sit_international_catalogue_rows(
                    _sit_staged_links,
                    _sit_records_final,
                    dict(_uni_cfg.extraction.fees.central_fee_course_aliases or {}),
                    allow_schedule_only_staging=False,
                )
                _sit_schedule_only = [
                    outcome
                    for outcome in _sit_catalogue_outcomes
                    if outcome["outcome"] == "schedule_only_not_staged"
                ]
                summary["sit_catalogue_rows"] = len(_sit_catalogue_outcomes)
                summary["sit_schedule_only_rows"] = len(_sit_schedule_only)
                await emit(
                    "status",
                    (
                        "[COMPLETE] SIT international catalogue audit: "
                        f"{len(_sit_catalogue_outcomes) - len(_sit_schedule_only)} "
                        "row(s) represented by staged verified public pages; "
                        f"{len(_sit_schedule_only)} schedule-only row(s) not staged"
                    ),
                    phase="complete",
                    kind="sit_international_catalogue_audit",
                    outcomes=_sit_catalogue_outcomes,
                    schedule_only=_sit_schedule_only,
                    schedule_only_staging_permitted=False,
                    level="warning" if _sit_schedule_only else "info",
                )
        # Build human-readable skip breakdown for the log line.
        _skip_parts = [f"{k}={v}" for k, v in sorted(skip_reasons.items(), key=lambda x: -x[1])]
        _skip_detail = f" ({', '.join(_skip_parts)})" if _skip_parts else ""
        # ── C1 write-through: persist discovered URLs for 7-day reuse ────────
        # Only a healthy run may (over)write the cache: enough sanitized links
        # for max(5, discovery.expected_min_courses) AND a post-sweep fetch-fail
        # rate under 30%. A degraded run (Scrape.do outage, CF storm) must not
        # poison the cache with a partial URL list.
        # Best-effort: any DB error is logged and ignored.
        _c1_cacheable = locals().get("_c1_links_for_cache") or []
        _c1_course_n = locals().get("_c1_course_link_n") or 0
        _c1_cache_coverage_ok = _discovery_cache_coverage_sufficient(
            course_count=_c1_course_n,
            expected_min_courses=locals().get("_c1_expected_min"),
        )
        if not _preserve_review and _c1_cacheable and _c1_cache_coverage_ok:
            _c1_attempted = max(1, summary.get("discovered", 0))
            _c1_fail_rate = summary.get("fetch_failed", 0) / _c1_attempted
            if _c1_fail_rate < 0.30:
                try:
                    from sqlalchemy.dialects.postgresql import insert as _c1_pg_insert
                    from app.models import DiscoveryUrlCache as _DUC2
                    async with AsyncSessionLocal() as _c1_db:
                        _c1_stmt = _c1_pg_insert(_DUC2).values(
                            university_id=uni_id,
                            links=_c1_cacheable,
                            link_count=len(_c1_cacheable),
                            discovered_at=datetime.now(timezone.utc),
                        ).on_conflict_do_update(
                            index_elements=["university_id"],
                            set_={
                                "links": _c1_cacheable,
                                "link_count": len(_c1_cacheable),
                                "discovered_at": datetime.now(timezone.utc),
                            },
                        )
                        await _c1_db.execute(_c1_stmt)
                        await _c1_db.commit()
                    log.info(
                        "[DISCOVER] cached %d discovered URL(s) for 7-day reuse",
                        len(_c1_cacheable),
                    )
                except Exception as _c1_wexc:  # noqa: BLE001 — cache write is best-effort
                    log.warning(
                        "[DISCOVER] discovery_url_cache write failed (ignored): %s",
                        _c1_wexc,
                    )
            else:
                log.info(
                    "[DISCOVER] not caching discovery URLs — fetch-fail rate "
                    "%.0f%% >= 30%% (degraded run must not poison the cache)",
                    _c1_fail_rate * 100,
                )
        elif _c1_course_n:
            _c1_required = max(
                5,
                int(locals().get("_c1_expected_min") or 0),
            )
            log.warning(
                "[DISCOVER] not caching discovery URLs — coverage %d < %d "
                "(partial discovery must not poison the cache)",
                _c1_course_n,
                _c1_required,
            )
        # QMUL "no traces" bug (2026-07-06): summary["fetch_failed"] (courses
        # whose initial HTTP/Scrape.do fetch came back empty and — because
        # skip_browser_rescue/skip_per_course_browser was set for that uni —
        # had no browser fallback to recover them) was tracked internally but
        # never surfaced in this line nor persisted anywhere, so runs like
        # QMUL's 279/409 vanished courses looked like a clean Errors:0 run.
        # Always show it explicitly (even when 0) so it can never again be
        # silently absorbed into "the numbers didn't add up".
        _fetch_failed_n = summary.get("fetch_failed", 0)
        _total_imported = _cumulative_imported(
            summary,
            _resume_already_staged,
        )
        _catalogue_guard = _catalogue_floor_guard(
            raw_discovered=int(summary.get("discovered_raw", summary.get("discovered", 0)) or 0),
            extractable=int(summary.get("discovered", 0) or 0),
            staged=_total_imported,
            expected_min_courses=getattr(
                getattr(_uni_cfg, "discovery", None),
                "expected_min_courses",
                None,
            ),
            targeted_retry=bool(_targeted_retry),
        )
        _done_msg = (
            f"══ {'FAILED' if _catalogue_guard and _catalogue_guard['status'] == 'failed_degraded' else 'DONE'} ══ "
            f"Found:{summary.get('discovered', 0)} | "
            f"Staged:{_total_imported} | "
            f"Skipped:{summary.get('skipped', 0)}{_skip_detail} | "
            f"FetchFailed:{_fetch_failed_n} | "
            f"Errors:{summary.get('errors', 0)}"
        )
        if _targeted_retry_filter_diagnostic:
            _done_msg = _done_msg.replace("══ DONE ══", "══ FAILED ══", 1)
        if _catalogue_guard:
            _done_msg += (
                f" | CatalogueFloor:{_catalogue_guard['expected_min_courses']} "
                f"| Raw:{_catalogue_guard['raw_discovered']}"
            )
        if _ss_filter_stats.get("searchstax_title_excluded", 0):
            _done_msg += (
                f" | SearchStax title-filter excluded:{_ss_filter_stats['searchstax_title_excluded']}"
                f" queued:{_ss_filter_stats.get('searchstax_queued', '?')}"
            )
        # C4 (fetch-layer brief): per-phase timing so the 30-min budget can be
        # managed. Discovery ≤5min cold / ~0 cached · Extraction ≤20min ·
        # Sweep+Staging ≤5min.  "Staging" here = post-sweep finalization
        # (Gemini call log, auto-publish gate, DB writes) — per-course staging
        # itself is interleaved with extraction.
        _ph_now = time.monotonic()
        _ph_t0 = _ph_marks.get("disc_start", _ph_now)
        _ph_disc_s = max(0.0, _ph_marks.get("disc_end", _ph_t0) - _ph_t0)
        _ph_extract_s = max(
            0.0,
            _ph_marks.get("sweep_start", _ph_now)
            - _ph_marks.get("disc_end", _ph_marks.get("sweep_start", _ph_now)),
        )
        _ph_sweep_s = max(
            0.0,
            _ph_marks.get("sweep_end", _ph_now)
            - _ph_marks.get("sweep_start", _ph_marks.get("sweep_end", _ph_now)),
        )
        _ph_staging_s = max(0.0, _ph_now - _ph_marks.get("sweep_end", _ph_now))
        _phase_timings = {
            "discovery_s": round(_ph_disc_s, 1),
            "extraction_s": round(_ph_extract_s, 1),
            "sweep_s": round(_ph_sweep_s, 1),
            "staging_s": round(_ph_staging_s, 1),
        }
        _done_msg += (
            f" | Discovery:{_ph_disc_s:.0f}s | Extraction:{_ph_extract_s:.0f}s"
            f" | Sweep:{_ph_sweep_s:.0f}s | Staging:{_ph_staging_s:.0f}s"
        )
        # `imported` in the SSE event must match `job.imported` in the DB
        # after row-count reconciliation so the "Review N Courses"
        # button in the UI shows the TOTAL courses available for review, not just
        # the new ones staged this run.  Without this, a resume-checkpoint run
        # (e.g. 25 new + 105 already-pending = 130 total) shows "Review 25 Courses"
        # but the review panel loads 130.
        # PR-1.5: post-run sanity check on the imported counter.
        # Prod regression on job_440a0e26c6df reported imported=9 against a
        # DB COUNT(*)=0. Root cause was the over-aggressive _clear_stale_dedup
        # (fixed above), but a divergence between the in-memory counter and
        # the actual row count is a debugging-hell-class symptom — it makes
        # operators chase phantom rows that never landed. Re-read the truth
        # from the DB and use that as the authoritative number; warn loudly
        # in the live log AND server log on any drift so future regressions
        # surface immediately instead of silently lying. Best-effort: a
        # transient SELECT failure must never block the job from finalizing.
        from sqlalchemy import text as _row_count_text
        actual_in_place = 0
        try:
            actual_staged = (await db.execute(
                _row_count_text(
                    "SELECT COUNT(*) FROM scraped_courses "
                    "WHERE scrape_job_id = :rid"
                ),
                {"rid": runtime_job_id},
            )).scalar() or 0
            if _in_place_staged_ids:
                actual_in_place = (await db.execute(
                    _row_count_text(
                        "SELECT COUNT(*) FROM scraped_courses "
                        "WHERE id = ANY(:ids) AND scrape_job_id != :rid "
                        "AND status IN ('pending', 'review', 'review_ready')"
                    ),
                    {"ids": sorted(_in_place_staged_ids), "rid": runtime_job_id},
                )).scalar() or 0
        except Exception as exc:  # noqa: BLE001
            # Rollback is mandatory — see comment in _dq_exc handler above.
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            log.warning(
                "post-run row-count check failed for %s: %s — "
                "leaving counter as-is", runtime_job_id, exc,
            )
            actual_staged = None
        # This is the authoritative replacement for the old
        # ``summary["staged"] = actual_staged`` assignment. Keeping the
        # invocation-local staged counter intact matters for verification
        # metadata, while the reconciled total below drives every terminal
        # user-visible and persisted count.
        _reconciled_total_imported = _reconciled_imported(
            summary,
            _resume_already_staged,
            actual_same_job_rows=actual_staged,
            same_job_resumed_staged=_same_job_resume_staged,
            in_place_staged=actual_in_place,
        )
        if (
            actual_staged is not None
            and _reconciled_total_imported != _total_imported
        ):
            log.warning(
                "imported total (%d) != reconciled rows (%d) for job %s "
                "(same-job rows=%d, cross-job resumed=%d) — using reconciled count",
                _total_imported, _reconciled_total_imported, runtime_job_id,
                actual_staged,
                max(0, _resume_already_staged - _same_job_resume_staged),
            )
            await emit(
                "status",
                f"[STAGE] counter reconciled: in-memory total={_total_imported} "
                f"vs reviewable rows={_reconciled_total_imported} — using reconciled count "
                f"(prevents counter-vs-rows mismatch debugging hell)",
                phase="stage",
                kind="counter_reconciled",
                in_memory=summary["staged"],
                db_rows=actual_staged,
                reconciled_total=_reconciled_total_imported,
                level="warn",
            )
        if _reconciled_total_imported != _total_imported:
            _done_msg = _done_msg.replace(
                f"Staged:{_total_imported}",
                f"Staged:{_reconciled_total_imported}",
                1,
            )
            _total_imported = _reconciled_total_imported
        _reconciled_catalogue_guard = _catalogue_floor_guard(
            raw_discovered=int(summary.get("discovered_raw", summary.get("discovered", 0)) or 0),
            extractable=int(summary.get("discovered", 0) or 0),
            staged=_total_imported,
            expected_min_courses=getattr(
                getattr(_uni_cfg, "discovery", None),
                "expected_min_courses",
                None,
            ),
            targeted_retry=bool(_targeted_retry),
        )
        if _reconciled_catalogue_guard and not _catalogue_guard:
            _done_msg += (
                f" | CatalogueFloor:{_reconciled_catalogue_guard['expected_min_courses']} "
                f"| Raw:{_reconciled_catalogue_guard['raw_discovered']}"
            )
        if (
            _reconciled_catalogue_guard
            and _reconciled_catalogue_guard["status"] == "failed_degraded"
        ):
            _done_msg = _done_msg.replace("══ DONE ══", "══ FAILED ══", 1)
        _catalogue_guard = _reconciled_catalogue_guard
        # Emit the terminal row only after the database count is authoritative.
        # Otherwise an in-memory staged count can produce a false success event
        # immediately before reconciliation proves that zero rows exist.
        if _catalogue_inventory:
            from app.services.scraper.application_inventory import finalize_inventory
            _application_coverage = await finalize_inventory(
                db, uni_id, runtime_job_id, _catalogue_inventory, _catalogue_outcomes,
            )
            await db.commit()
        # Automatic in-run normalization, deduplication & auto-verification pass:
        # runs inside every scrape so staff never need to trigger manual post-scrape
        # cleanup or dedupe actions.
        try:
            from app.services.scraper.review_normalizer import normalize_university_review
            _in_run_norm = await normalize_university_review(
                db, uni_id, actor="system:in_run_pipeline",
                audit_action="in_run_normalize_review",
            )
            await db.commit()
            _norm_parts = [f"{k}:{v}" for k, v in _in_run_norm.items() if v]
            if _norm_parts:
                _done_msg += f" | In-run normalise: {', '.join(_norm_parts)}"
            if _application_coverage is not None:
                from app.models import ScrapedCourse as _SC
                from sqlalchemy import func as _sa_func
                _b_rows = (await db.execute(
                    select(_SC.status, _sa_func.count(_SC.id))
                    .where(
                        _SC.university_id == uni_id,
                        _SC.status.in_(("pending", "review", "review_ready", "needs_confirmation", "held", "excluded")),
                    )
                    .group_by(_SC.status)
                )).all()
                _b_map = {st: int(cnt) for st, cnt in _b_rows}
                _application_coverage["buckets"] = {
                    "staged": _b_map.get("pending", 0) + _b_map.get("review", 0) + _b_map.get("review_ready", 0),
                    "held": _b_map.get("needs_confirmation", 0) + _b_map.get("held", 0),
                    "excluded": _b_map.get("excluded", 0),
                }
        except Exception as _norm_exc:
            log.warning("[FINALIZE] in-run review normalization failed (non-fatal): %s", _norm_exc)
        _coverage_report = None
        try:
            from app.services.scraper.coverage_report import (
                build_university_coverage_report,
                format_coverage_line,
            )
            _coverage_report = await build_university_coverage_report(
                db, uni_id, scrape_job_id=runtime_job_id,
            )
            _dc_cov = dict(job.discovered_config or {})
            _dc_cov["coverage_report"] = _coverage_report
            job.discovered_config = _dc_cov
            await db.commit()
            _done_msg += f" | {format_coverage_line(_coverage_report)}"
        except Exception as _cov_exc:
            log.warning("[FINALIZE] coverage report failed (non-fatal): %s", _cov_exc)
        if _application_coverage is not None:
            counts = _application_coverage["buckets"]
            _done_msg += (f" | Application buckets: staged {counts['staged']}, held {counts['held']}, "
                          f"excluded {counts['excluded']}, unaccounted {_application_coverage['unaccounted']}")
        await emit(
            "done",
            _done_msg,
            application_coverage=_application_coverage,
            coverage_report=_coverage_report,
            phase="complete",
            totalFound=summary.get("discovered", 0),
            imported=_total_imported,
            skipped=summary.get("skipped", 0),
            errors=summary.get("errors", 0),
            fetchFailed=_fetch_failed_n,
            skip_reasons=skip_reasons,
            skip_reason_samples=skip_reason_samples,
            searchstax_filter=_ss_filter_stats or None,
            performance_savings=_perf_savings,
            html_compaction=_html_compaction_stats or None,
            phase_timings=_phase_timings,
            catalogue_guard=_catalogue_guard,
            pipeline_stats=_dc.get("pipeline_stats"),
            targeted_retry_diagnostic=_targeted_retry_filter_diagnostic,
            sit_catalogue_outcomes=_sit_catalogue_outcomes,
            level=(
                "error"
                if _targeted_retry_filter_diagnostic
                else "success" if not _catalogue_guard else _catalogue_guard["level"]
            ),
        )
        await emit(
            "status",
            f"Staged {_total_imported} courses, {summary['skipped']} skipped, "
            f"{summary['fetch_failed']} fetch errors",
            phase="complete",
            **{**summary, "staged": _total_imported},
        )
        # ── T05: Fetch-failure rate guard ─────────────────────────────────────
        # When > threshold % of discovered courses failed the fetch step (e.g.
        # Scrape.do account exhausted mid-run) mark the job 'failed_degraded' so
        # the approval / bulk-approve scripts know NOT to replace live published
        # data with a near-empty result set.  10–threshold % →
        # 'completed_with_warnings'.  Evaluated AFTER the T04 sweep so recovered
        # courses reduce the rate.
        #
        # The threshold defaults to 30 % but is configurable per university via
        # discovery.failure_guard_threshold in the YAML config.  Raise it for
        # universities whose URL-rewrite strategy legitimately produces a high
        # proportion of 404s (e.g. CQU ?audience=INTERNATIONAL → ~48 % domestic
        # combined-degree courses 404 → threshold raised to 0.65 in cqu.yaml).
        _discovered_n = summary.get("discovered", 0)
        _fetch_fail_n = summary.get("fetch_failed", 0)
        _fetch_failure_rate = _fetch_fail_n / max(1, _discovered_n)
        _fg_threshold = (
            _uni_cfg.discovery.failure_guard_threshold
            if _uni_cfg is not None
            else 0.30
        )
        _fg_warn_threshold = min(0.10, _fg_threshold / 3)
        _forced_status: str | None = (
            "failed" if _targeted_retry_filter_diagnostic else None
        )
        _preparation_guard = _preparation_failure_guard(summary)
        if _preparation_guard and _forced_status is None:
            _forced_status = _preparation_guard["status"]
        if _discovered_n > 0 and _fetch_failure_rate > _fg_threshold:
            _forced_status = "failed_degraded"
            log.warning(
                "[FAILURE GUARD] fetch_failure_rate=%.1f%% (%d/%d) > %.0f%% — "
                "marking job failed_degraded",
                _fetch_failure_rate * 100, _fetch_fail_n, _discovered_n,
                _fg_threshold * 100,
            )
            await emit(
                "status",
                f"[FAILURE GUARD] {_fetch_fail_n}/{_discovered_n} courses failed fetch "
                f"({_fetch_failure_rate * 100:.0f}%) — job marked failed_degraded "
                "(existing published data protected)",
                phase="complete", kind="failure_guard",
                fetch_failed=_fetch_fail_n, discovered=_discovered_n,
                rate=round(_fetch_failure_rate, 3),
                level="error",
            )
        elif _discovered_n > 0 and _fetch_failure_rate > _fg_warn_threshold:
            _forced_status = "completed_with_warnings"
            log.warning(
                "[FAILURE GUARD] fetch_failure_rate=%.1f%% (%d/%d) > %.0f%% — "
                "marking completed_with_warnings",
                _fetch_failure_rate * 100, _fetch_fail_n, _discovered_n,
                _fg_warn_threshold * 100,
            )
            await emit(
                "status",
                f"[FAILURE GUARD] {_fetch_fail_n}/{_discovered_n} courses failed fetch "
                f"({_fetch_failure_rate * 100:.0f}%) — completed_with_warnings",
                phase="complete", kind="failure_guard_warn",
                fetch_failed=_fetch_fail_n, discovered=_discovered_n,
                rate=round(_fetch_failure_rate, 3),
                level="warn",
            )
        _catalogue_guard = _catalogue_floor_guard(
            raw_discovered=int(summary.get("discovered_raw", _discovered_n) or 0),
            extractable=int(_discovered_n or 0),
            staged=_total_imported,
            expected_min_courses=getattr(
                getattr(_uni_cfg, "discovery", None),
                "expected_min_courses",
                None,
            ),
            targeted_retry=bool(_targeted_retry),
        )
        if _catalogue_guard:
            # A full discovery/filter collapse is more severe than a warning
            # selected by another guard. A partial catalogue remains reviewable
            # but must not be labelled as an ordinary successful completion.
            if (
                _catalogue_guard["status"] == "failed_degraded"
                or _forced_status is None
            ):
                _forced_status = _catalogue_guard["status"]
            log.error(
                "[CATALOGUE FLOOR] %s",
                _catalogue_guard["message"],
            )
            await emit(
                "status",
                f"[CATALOGUE FLOOR] {_catalogue_guard['message']}",
                phase="complete",
                **{
                    key: value
                    for key, value in _catalogue_guard.items()
                    if key != "message"
                },
            )
        finished_cleanly = summary["errors"] == 0 or (
            summary["staged"] + summary["skipped"] > 0
        )
        # B15 terminal-status guard: if another writer (the /active
        # reaper, /force-cancel-all, or a /stop call) already moved
        # this job to a terminal status, do NOT clobber it. Otherwise
        # a worker that crawls back out of a long extract would
        # silently flip a hard-stopped row back to 'completed' and
        # the user's Stop click would have been pointless.
        # Re-read straight from the DB — the in-memory ``job`` is
        # stale w.r.t. concurrent commits from /active reaper etc.
        await db.refresh(job, ["status"])
        if job.status in {"stopped", "failed", "completed", "failed_degraded", "failed_provider", "completed_with_warnings"}:
            log.info(
                "Scrape %s already terminal (%s) — skipping finalize",
                runtime_job_id, job.status,
            )
            return {"ok": False, "reason": f"already_{job.status}", **summary}
        if _forced_status is not None:
            job.status = _forced_status
        else:
            job.status = "completed" if finished_cleanly else "failed"
        if not _preserve_review and job.status == "completed" and _bypassed_resume_course_ids:
            _discarded_resume_rows = await _discard_bypassed_resume_rows(
                db, [i for i in _bypassed_resume_course_ids if i not in _reused_pending_ids]
            )
            log.info(
                "[RESUME] discarded %d superseded pending checkpoint row(s) "
                "after clean required-fee replacement",
                _discarded_resume_rows,
            )
            await emit(
                "status",
                f"[RESUME] removed {_discarded_resume_rows} superseded review "
                "row(s) after fee verification completed",
                phase="complete",
                kind="resume_checkpoint_rows_discarded",
                discarded_rows=_discarded_resume_rows,
            )
        # Imported uses reconciled same-job rows plus genuine cross-job
        # checkpoints, never settled URL acknowledgements. Progress retains
        # the full discovery count; earlier filtered outcomes need not be in
        # this invocation's skipped/errors totals. See resumed_report_counts.md.
        job.total_found = summary["discovered"]
        job.current = summary["discovered"]
        job.imported = _total_imported
        job.skipped = summary["skipped"]
        job.errors = summary["errors"]
        # Gemini cost tracking (Component 3 & 4)
        job.total_gemini_cost_usd = round(_total_gemini_cost_usd, 8)
        job.cost_ceiling_hit = _cost_monitor.aborted
        # Scrape.do call counters (per-job ContextVar dict)
        job.scrape_do_render_calls = _sd_job_ctrs["render"]
        job.scrape_do_static_calls = _sd_job_ctrs["static"]
        job.gate_skip_counts = _gate_skips if _nonzero_skips else None
        if skip_reasons:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts["staging_rejections"] = {
                "reasons": {
                    str(reason): int(count)
                    for reason, count in skip_reasons.items()
                    if int(count) > 0
                },
                "samples": {
                    str(reason): list(samples[:10])
                    for reason, samples in skip_reason_samples.items()
                    if samples
                },
            }
        if _catalogue_inventory:
            coverage = _application_coverage
            if (not coverage["complete"] or not coverage["verification_complete"]) and job.status == "completed":
                job.status = "completed_with_warnings"
            job.discovered_config = {**(job.discovered_config or {}), "catalogue_coverage": coverage}
            job.gate_skip_counts = {**(job.gate_skip_counts or {}), "catalogue_coverage": coverage["counts"]}
            for entry in coverage["urls"]:
                await emit("status",
                    f"Catalogue URL: {entry['outcome']} — {entry.get('reason') or entry['outcome']}"
                    + ("; year-suffixed page still advertised by the official catalogue"
                       if entry.get("warnings") else ""),
                    kind="catalogue_url_outcome", url=entry["url"],
                    outcome=entry["outcome"], reason=entry.get("reason"), warnings=entry.get("warnings", []))
        if _dq_summary:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts["data_quality"] = _dq_summary
        if _catalogue_guard:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts["catalogue_guard"] = _catalogue_guard
        if _run_event_metrics:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts.update(_run_event_metrics)
        if _html_compaction_stats:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts["html_compaction"] = _html_compaction_stats
        _challenge_rejections = {
            str(transport): int(count)
            for transport, count in _challenge_job_ctrs["rejections"].items()
            if int(count) > 0
        }
        _unresolved_challenges = {
            str(transport): int(count)
            for transport, count in _challenge_job_ctrs["unresolved"].items()
            if int(count) > 0
        }
        if _challenge_rejections:
            job.gate_skip_counts = dict(job.gate_skip_counts or {})
            job.gate_skip_counts["anti_bot_challenges"] = {
                "rejections": _challenge_rejections,
                "unresolved": _unresolved_challenges,
                "rejection_total": sum(_challenge_rejections.values()),
                "unresolved_total": sum(_unresolved_challenges.values()),
            }
        if _unresolved_challenges:
            _challenge_total = sum(_unresolved_challenges.values())
            _challenge_transports = ", ".join(sorted(_unresolved_challenges))
            _challenge_warning = (
                f"Anti-bot pages blocked {_challenge_total} fetch"
                f"{'' if _challenge_total == 1 else 'es'} after all fallbacks "
                f"(transport: {_challenge_transports})."
            )
            log.warning("[ANTI-BOT] run=%s %s", runtime_job_id, _challenge_warning)
            await emit(
                "status",
                _challenge_warning,
                phase="complete",
                kind="anti_bot_challenge_unresolved",
                level="warn",
                count=_challenge_total,
                transports=_unresolved_challenges,
            )
        if _sd_job_ctrs["render"] or _sd_job_ctrs["static"]:
            log.info(
                "[SCRAPE_DO] run=%s render_calls=%d static_calls=%d cost_est=$%.4f",
                runtime_job_id,
                _sd_job_ctrs["render"],
                _sd_job_ctrs["static"],
                _sd_job_ctrs["render"] * 0.006 + _sd_job_ctrs["static"] * 0.0005,
            )
        # ── Phase 9: Confidence Trend — store per-job avg confidence ──────────
        # Query the mean avg_verification_confidence of all courses staged in
        # this run. Stored on the job row so the trend API can look back over
        # the last N jobs without scanning scraped_courses each time.
        try:
            from sqlalchemy import func as _sa_func
            from app.models import ScrapedCourse as _ConfSC
            _conf_q = await db.execute(
                select(_sa_func.avg(_ConfSC.avg_verification_confidence))
                .where(
                    _ConfSC.scrape_job_id == runtime_job_id,
                    _ConfSC.avg_verification_confidence.is_not(None),
                )
            )
            _conf_avg = _conf_q.scalar_one_or_none()
            if _conf_avg is not None:
                job.avg_verification_confidence = round(float(_conf_avg), 2)
                log.info(
                    "[CONF_TREND] run=%s avg_conf=%.1f",
                    runtime_job_id, job.avg_verification_confidence,
                )
        except Exception as _conf_exc:  # noqa: BLE001
            # Rollback is mandatory — see comment in _dq_exc handler above.
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            log.warning("[CONF_TREND] failed for run %s: %s", runtime_job_id, _conf_exc)
        if _targeted_retry_filter_diagnostic:
            # Preserve the actionable terminal diagnostic written before
            # extraction. The generic zero-work finalizer must not replace it
            # with "all workers errored".
            job.error_message = _targeted_retry_filter_diagnostic["message"][:1000]
        elif _catalogue_guard:
            job.error_message = _catalogue_guard["message"][:1000]
        elif _preparation_guard:
            job.error_message = _preparation_guard["message"][:1000]
        elif finished_cleanly:
            job.error_message = None  # clear any stale message
        else:
            job.error_message = (
                f"all {summary['errors']} workers errored "
                f"(discovered={summary['discovered']})"
            )[:1000]
        job.completed_at = datetime.now(timezone.utc)
        await db.commit()
        log.info("Scrape %s %s: %s", runtime_job_id, job.status, summary)

        await _alert_failed_selected_course_recovery(
            db, job=job, uni_id=uni_id, uni_name=uni_name,
            scrape_url=scrape_url, summary=summary,
            staging_failures=_selected_staging_failures,
        )

        # Selected recovery owns only its explicit URL set. Never dispatch
        # catalogue-wide learning/repair/publication hooks after it settles,
        # but DO reconcile the parent job's remaining error count/status.
        if (job.request_payload or {}).get("selectiveRetry"):
            try:
                from app.services.selective_retry import reconcile_parent_after_retry
                await reconcile_parent_after_retry(db, job)
            except Exception as _reconcile_exc:  # noqa: BLE001
                log.warning("[SELECTIVE_RETRY] parent reconcile failed for %s: %s", runtime_job_id, _reconcile_exc)
            return {"ok": job.status == "completed", **summary}

        if _full_review:
            persist_review_policy(
                job, outcome=job.status, counters=dict(summary),
                skip_reasons=dict(skip_reasons),
            )
            await db.commit()
            return {"ok": job.status == "completed", **summary}

        if _verification:
            # Stop before ALL mutation/dispatch hooks: conflict repair,
            # certification, CASCADE, P7 quality actions, and recovery.
            _report_completed = {}
            if (job.request_payload or {}).get("courseReport"):
                metadata = (job.discovered_config or {}).get("autonomousVerification") or {}
                _report_completed = {
                    # Normal exhaustion also acknowledges requested URLs that
                    # the eligibility gates excluded before extraction. This
                    # block is never reached by timeout/cancellation.
                    "completed_urls": list(dict.fromkeys([
                        *metadata.get("completed_urls", []),
                        *(job.request_payload.get("course_urls") or []),
                    ])),
                    "completed_scope": "settled attempts and eligibility exclusions; not successful recovery",
                }
            persist_verification_metadata(
                job, _verification, outcome=job.status,
                staged_courses=summary["staged"], errors=summary["errors"],
                **_report_completed,
            )
            await db.commit()
            return {"ok": job.status == "completed", **summary}

        # When a non-retry, non-verification run finishes with failed pages,
        # automatically queue one bounded polite retry so failed pages do not
        # sit unretried.
        if job.status in {"completed_with_warnings", "completed_with_errors"} and (job.errors or 0) > 0:
            try:
                from app.services.selective_retry import queue_auto_retry_if_needed
                _auto_child = await queue_auto_retry_if_needed(db, job)
                if _auto_child:
                    log.info("[AUTO_RETRY] queued %s for parent %s (%d errors)", _auto_child.runtime_job_id, runtime_job_id, job.errors or 0)
            except Exception as _auto_exc:  # noqa: BLE001
                log.warning("[AUTO_RETRY] queue failed for %s: %s", runtime_job_id, _auto_exc)

        # ── Priority 5: metrics + alerts ──────────────────────────────────
        # Run only when the job completed cleanly and the university is known.
        # Both calls are fire-and-forget from the orchestrator's perspective;
        # errors are logged but never bubble up to fail the job.
        if finished_cleanly and uni_id is not None:
            try:
                from app.services.scraper.metrics import compute_run_metrics
                await compute_run_metrics(db, runtime_job_id, uni_id)
            except Exception as _metrics_exc:  # noqa: BLE001
                log.warning("[METRICS] failed for run %s: %s", runtime_job_id, _metrics_exc)

            # Week 2 P1 — wide one-row-per-run summary for the dashboard
            # and alerting layer. Independent of compute_run_metrics; safe
            # to fail without affecting the job result.
            try:
                from app.services.scraper.run_summary import compute_run_summary
                await compute_run_summary(
                    db, runtime_job_id, uni_id,
                    summary=summary, skip_reasons=skip_reasons,
                )
            except Exception as _summary_exc:  # noqa: BLE001
                log.warning("[RUN_SUMMARY] failed for run %s: %s", runtime_job_id, _summary_exc)

            try:
                from app.services.scraper.alerts import evaluate_run_alerts
                from app.services.scraper.alert_delivery import deliver_alerts
                _alerts = await evaluate_run_alerts(
                    db,
                    runtime_job_id,
                    uni_id,
                    expected_min_courses=getattr(
                        getattr(_uni_cfg, "discovery", None),
                        "expected_min_courses",
                        None,
                    ),
                    current_extractable=int(summary.get("discovered", 0) or 0),
                    targeted_retry=bool(_targeted_retry),
                )
                await deliver_alerts(_alerts)
            except Exception as _alert_exc:  # noqa: BLE001
                log.warning("[ALERTS] failed for run %s: %s", runtime_job_id, _alert_exc)

            # ── Phase 9: Conflict Repair Loop hook ────────────────────────
            # If any staged courses have verification conflicts, queue the
            # async repair task.  It runs evidence-only (no HTTP re-fetches)
            # and is idempotent — won't re-repair already-logged fields.
            try:
                from app.models.field_verification import (
                    FieldVerificationResult as _FVR,
                )
                from app.models import ScrapedCourse as _RepSC
                from sqlalchemy import select as _r_sel, func as _r_func
                _n_conflicts_q = await db.execute(
                    _r_sel(_r_func.count(_FVR.id))
                    .where(
                        _FVR.scraped_course_id.in_(
                            _r_sel(_RepSC.id).where(
                                _RepSC.scrape_job_id == runtime_job_id,
                                _RepSC.id.not_in(_reused_pending_ids),
                            )
                        ),
                        _FVR.status == "conflict",
                    )
                )
                _n_conflicts = int(_n_conflicts_q.scalar_one_or_none() or 0)
                if _n_conflicts > 0:
                    from app.tasks.scrape_tasks import repair_conflicts as _rc_task
                    _rc_task.delay(job_id=runtime_job_id, triggered_by="orchestrator")
                    log.info(
                        "[CONFLICT_REPAIR] queued: %d conflict fields in run=%s",
                        _n_conflicts, runtime_job_id,
                    )
                else:
                    log.info(
                        "[CONFLICT_REPAIR] no conflicts in run=%s — skip", runtime_job_id
                    )
            except Exception as _cr_exc:  # noqa: BLE001
                log.warning(
                    "[CONFLICT_REPAIR] hook failed for run %s: %s",
                    runtime_job_id, _cr_exc,
                )

            # ── P3: Auto-Recertification Watchdog ─────────────────────────
            # If the university is currently "certified" and its health score
            # has dropped >15 pts below the recorded certification score,
            # automatically downgrade to "needs_review".  Soft-fail: any
            # exception is logged and never propagates to the job result.
            try:
                from app.services.scraper.cert_watchdog import (
                    maybe_downgrade_certification as _cert_watchdog,
                )
                await _cert_watchdog(db, uni_id, runtime_job_id)
            except Exception as _cw_exc:  # noqa: BLE001
                log.warning(
                    "[CERT_WATCHDOG] hook failed for run %s uni %s: %s",
                    runtime_job_id, uni_id, _cw_exc,
                )

            # ── Phase 10: Change Detection — snapshot then diff ───────────
            # Snapshot the staged courses for this run, then compare against
            # the previous snapshot for the same university to emit
            # course_change_events rows. Both calls are soft-fail.
            try:
                from app.services.scraper.change_snapshot import take_snapshot as _take_snap
                from app.services.scraper.change_detector import detect_changes as _detect_chg
                _n_snaps = await _take_snap(uni_id, runtime_job_id, db)
                log.info("[CHANGE_DETECT] uni=%s run=%s: %d snapshots taken", uni_id, runtime_job_id, _n_snaps)
                if _n_snaps > 0:
                    _n_events = await _detect_chg(uni_id, runtime_job_id, db)
                    log.info("[CHANGE_DETECT] uni=%s run=%s: %d change events", uni_id, runtime_job_id, _n_events)
            except Exception as _cd_exc:  # noqa: BLE001
                log.warning("[CHANGE_DETECT] hook failed for run %s: %s", runtime_job_id, _cd_exc)

            # ── Phase 12: Country Intelligence — learning loop ─────────────
            # After each successful scrape, update country_patterns with the
            # rolling avg completeness and confidence so the system gets
            # smarter per country over time. Completely soft-fail.
            try:
                from sqlalchemy import select as _p12sel, func as _p12func
                from app.models import ScrapedCourse as _P12SC, FieldVerificationResult as _P12FVR
                _p12_avg_row = (await db.execute(
                    _p12sel(_p12func.avg(_P12SC.completeness)).where(
                        _P12SC.scrape_job_id == runtime_job_id,
                        _P12SC.completeness.isnot(None),
                    )
                )).scalar()
                _p12_avg_conf_row = (await db.execute(
                    _p12sel(_p12func.avg(_P12FVR.confidence))
                    .join(_P12SC, _P12FVR.scraped_course_id == _P12SC.id)
                    .where(_P12SC.scrape_job_id == runtime_job_id)
                )).scalar()
                if _p12_avg_row is not None:
                    from app.services.country_intelligence import update_country_stats
                    await update_country_stats(
                        country=uni_country or "Unknown",
                        completeness=float(_p12_avg_row),
                        confidence=float(_p12_avg_conf_row) if _p12_avg_conf_row is not None else None,
                        db=db,
                    )
            except Exception as _p12_exc:  # noqa: BLE001
                log.warning("[COUNTRY_INTEL] learning loop failed for run %s: %s", runtime_job_id, _p12_exc)

            # ── Phase 4B: promote XHR-discovered API field mapping ─────────
            # If this job used an auto-discovered REST/ES/GraphQL API type
            # (stored as _api_type in auto_config), and the job staged enough
            # courses, record the field mapping in scraper_patterns so future
            # universities on the same API platform reuse it without re-probing.
            try:
                _ac = (uni_scrape_config or {}).get("auto_config") or {}
                _api_type_p4b = _ac.get("_api_type") or ""
                _field_mapping_p4b = _ac.get("_field_mapping") or {}
                if _api_type_p4b and _field_mapping_p4b:
                    _staged = summary.get("staged", 0)
                    _discovered = max(1, summary.get("discovered", 1))
                    _stage_rate = _staged / _discovered
                    # Synthesise per-field fill_rates from the job's stage rate.
                    # Real per-field rates would need a second SQL query; using
                    # stage_rate is a conservative but practical approximation.
                    _synthetic_fill = {
                        field: _stage_rate for field in _field_mapping_p4b
                    }
                    from app.services.scraper.pattern_store import promote_api_mapping
                    _promoted = await promote_api_mapping(
                        _api_type_p4b, _field_mapping_p4b, _synthetic_fill, db,
                    )
                    if _promoted:
                        log.info(
                            "[P4B] API mapping promoted: type=%r fields=%d stage_rate=%.2f run=%s",
                            _api_type_p4b, len(_field_mapping_p4b),
                            _stage_rate, runtime_job_id,
                        )
            except Exception as _p4b_exc:  # noqa: BLE001
                log.warning("[P4B] promote_api_mapping failed: %s", _p4b_exc)

            # ── YAML cascade auto-trigger ──────────────────────────────────
            # Fire when a NEW university (no per-uni YAML on disk) produced
            # poor results. Defined as <5 staged courses OR avg completeness
            # below 50%. The cascade picks the best-fit existing YAML, clones
            # it to unis/<slug>.yaml, and the user's NEXT scrape benefits.
            # Strict safety: the cascade itself refuses to overwrite any
            # existing per-uni YAML, so the 43 hand-tuned files are untouched.
            try:
                from pathlib import Path as _P
                _slug = (_uni_cfg.slug or "").lower() if _uni_cfg else ""
                _yaml_root = _P(__file__).resolve().parents[3] / "scraper_config" / "unis"
                _has_yaml = _has_per_university_yaml(_yaml_root, _slug)
                _staged_n = int(summary.get("staged") or 0)
                # avg completeness across this job's staged rows
                from sqlalchemy import select as _sel, func as _func
                from app.models import ScrapedCourse as _SC
                _avg_row = (await db.execute(
                    _sel(_func.avg(_SC.completeness)).where(
                        _SC.scrape_job_id == runtime_job_id,
                        _SC.completeness.isnot(None),
                    )
                )).scalar()
                _avg = float(_avg_row) if _avg_row is not None else 0.0
                # Threshold: 70 % aligns with "good enough to improve on"
                # while leaving headroom below the 85 % auto-publish bar.
                # Previously 50 % — too permissive; a 65 % result would never
                # cascade even though it falls well short of the publish gate.
                # ── Phase 2: smart CASCADE routing ─────────────────────────
                # Two distinct failure modes need different repairs:
                #
                # [discovery_failure] staged < 5
                #   Scraper didn't find enough course pages.
                #   Fix: re-probe with a different discovery strategy.
                #
                # [extraction_failure] staged ≥ 5 but avg < 70%
                #   Discovery worked; extraction rules produced incomplete data.
                #   Fix: repair_extractor — regenerate CSS/XPath/regex rules and
                #   queue a retry scrape (Phase 2 autonomous extraction).
                #
                # Per-uni YAML always wins — never overwrite hand-tuned files.

                if _has_yaml:
                    log.info(
                        "[CASCADE] per-uni YAML exists — skipping self-heal; "
                        "uni_id=%s slug=%r staged=%d avg=%.1f",
                        uni_id, _slug, _staged_n, _avg,
                    )
                elif _staged_n < 5:
                    # ── [CASCADE:discovery_failure] ────────────────────────────
                    log.info(
                        "[CASCADE:discovery_failure] uni_id=%s slug=%r "
                        "staged=%d (<5) — dispatching auto-probe "
                        "(exclude_strategy=%r)",
                        uni_id, _slug, _staged_n, _ac_strategy,
                    )
                    try:
                        from app.tasks.scrape_tasks import probe_and_configure as _probe_task
                        _probe_task.delay(
                            uni_id,
                            triggered_by="cascade",
                            exclude_strategies=[_ac_strategy] if _ac_strategy != "unknown" else [],
                        )
                        log.info(
                            "[CASCADE:discovery_failure] probe_and_configure "
                            "dispatched for uni_id=%s", uni_id
                        )
                    except Exception as _dispatch_exc:
                        log.warning(
                            "[CASCADE:discovery_failure] probe dispatch failed "
                            "for uni_id=%s: %s", uni_id, _dispatch_exc,
                        )
                elif _avg < 70.0:
                    # ── [CASCADE:extraction_failure] ───────────────────────────
                    # Discovery was fine — repair the extraction rules.
                    log.info(
                        "[CASCADE:extraction_failure] uni_id=%s slug=%r "
                        "staged=%d avg=%.1f (<70%%) — dispatching extractor repair",
                        uni_id, _slug, _staged_n, _avg,
                    )
                    try:
                        from app.tasks.scrape_tasks import repair_extractor as _repair_task
                        _repair_task.delay(
                            uni_id,
                            scrape_run_id=runtime_job_id,
                            triggered_by="cascade",
                        )
                        log.info(
                            "[CASCADE:extraction_failure] repair_extractor "
                            "dispatched for uni_id=%s run=%s", uni_id, runtime_job_id,
                        )
                    except Exception as _repair_exc:
                        log.warning(
                            "[CASCADE:extraction_failure] repair dispatch failed "
                            "for uni_id=%s: %s", uni_id, _repair_exc,
                        )
                else:
                    log.debug(
                        "[CASCADE] result acceptable for uni_id=%s "
                        "(staged=%d avg=%.1f) — no self-heal needed",
                        uni_id, _slug, _staged_n, _avg,
                    )
            except Exception as _cascade_exc:  # noqa: BLE001
                log.warning(
                    "[CASCADE] auto-trigger failed for run %s: %s",
                    runtime_job_id, _cascade_exc,
                )

            # ── Phase 7: Autonomous Quality Action Dispatcher ──────────────
            # Fires in the 70–84 % completeness gap — above CASCADE's repair
            # floor (_avg < 70 %) but below the 85 % auto-publish gate.
            # Dispatches run_quality_actions which runs inline PDF extraction
            # and queues repair_extractor / browser_retry as needed.
            #
            # Safety: never fires when CASCADE dispatched repair_extractor
            # (extraction_failure: _avg < 70 %).  Guarded by its own
            # try/except so any failure is logged but never kills the job.
            try:
                from sqlalchemy import select as _p7sel, func as _p7func
                from app.models import ScrapedCourse as _P7SC
                _p7_avg_row = (await db.execute(
                    _p7sel(_p7func.avg(_P7SC.completeness)).where(
                        _P7SC.scrape_job_id == runtime_job_id,
                        _P7SC.completeness.isnot(None),
                    )
                )).scalar()
                # scraped_courses.completeness stores 0-100 integers; divide
                # by 100 to get 0-1 fraction for comparison against _ACT_THRESHOLD.
                _p7_avg = (float(_p7_avg_row) / 100.0) if _p7_avg_row is not None else 0.0
                _p7_staged = int(summary.get("staged") or 0)
                # cascade_repair_fired = True when extraction_failure path ran
                # (_avg < 70 % in the CASCADE block above).  We recompute from
                # _p7_avg to avoid depending on a variable set deep in the try.
                _p7_cascade_repair = bool(_p7_staged >= 5 and _p7_avg < 0.70)

                if 0.70 <= _p7_avg < 0.85 and _p7_staged >= 5:
                    from app.tasks.scrape_tasks import run_quality_actions as _p7_task
                    _p7_task.delay(
                        university_id=uni_id,
                        job_id=runtime_job_id,
                        triggered_by="orchestrator:post_scrape",
                        cascade_repair_fired=_p7_cascade_repair,
                    )
                    log.info(
                        "[P7] quality actions queued uni_id=%s job=%s avg=%.1f%%",
                        uni_id, runtime_job_id, _p7_avg * 100,
                    )
                    await emit(
                        "status",
                        f"[P7] Quality action dispatcher queued "
                        f"(avg={_p7_avg:.0%} → target ≥85 %)",
                        phase="quality",
                        kind="quality_action_queued",
                        avg_completeness=round(_p7_avg, 3),
                    )
                else:
                    log.debug(
                        "[P7] skip uni_id=%s avg=%.1f%% staged=%d — not in 70-84 %% gap",
                        uni_id, _p7_avg * 100, _p7_staged,
                    )
            except Exception as _p7_exc:  # noqa: BLE001
                log.warning(
                    "[P7] quality action dispatch failed for run %s: %s",
                    runtime_job_id, _p7_exc,
                )

            # ── Phase 8: record performance metrics ────────────────────────
            # Always fires after P7 (regardless of completeness level) so
            # every completed job gets a ledger row for the dashboard.
            try:
                from app.tasks.scrape_tasks import record_job_performance as _p8_task
                _p8_task.apply_async(
                    kwargs={"university_id": uni_id, "job_id": runtime_job_id},
                    countdown=30,  # wait 30 s so P7 inline changes are committed
                )
            except Exception as _p8_exc:  # noqa: BLE001
                log.warning(
                    "[P8] performance record dispatch failed for run %s: %s",
                    runtime_job_id, _p8_exc,
                )

        # ── Agent Recovery pass ─────────────────────────────────────────────
        # Runs after Phase 8, never allowed to fail the scrape job.
        try:
            from app.services.scraper.recovery.run_recovery import run_recovery_pass as _recovery
            _recovery_summary = await _recovery(runtime_job_id, db, emit=emit)
            log.info(
                "[RECOVERY] post-pass finished for run %s: %s",
                runtime_job_id, _recovery_summary,
            )
        except Exception as _rec_exc:  # noqa: BLE001
            log.warning(
                "[RECOVERY] post-pass raised an exception for run %s (non-fatal): %s",
                runtime_job_id, _rec_exc,
            )

        # ── Proactive Scrape Assistant self-check ───────────────────────────
        # Non-fatal: opens repair proposals automatically if defects are found.
        try:
            from app.services.code_repair.proactive import run_post_scrape_self_check
            _proactive_summary = await run_post_scrape_self_check(
                db,
                university_id=uni_id,
                job_id=runtime_job_id,
                total_found=int(summary.get("total_found") or 0),
                catalogue_report=summary.get("catalogue_coverage"),
            )
            if _proactive_summary.get("proposals"):
                log.info(
                    "[PROACTIVE] opened %d repair proposal(s) for run %s: %s",
                    len(_proactive_summary["proposals"]), runtime_job_id, _proactive_summary["proposals"],
                )
        except Exception as _pro_exc:  # noqa: BLE001
            log.warning(
                "[PROACTIVE] post-scrape self-check failed for run %s (non-fatal): %s",
                runtime_job_id, _pro_exc,
            )

        return {"ok": finished_cleanly, "status": job.status, **summary}
    except VerificationBudgetExceeded:
        # The bounded wrapper records failed_degraded AFTER our finally block
        # releases locks and background tasks. Never run recovery on exhaustion.
        raise
    except Exception as exc:
        log.exception("Scrape job %s failed: %s", runtime_job_id, exc)
        # Same terminal-status guard for the exception path. If a
        # /stop or reaper already finalized us, the exception was
        # likely caused by the cooperative cancel itself — don't
        # overwrite the user-facing 'stopped' with 'failed'.
        #
        # Rollback first: any DB error raised in the finalization
        # phase (DQ check, PDF gate, row-count sanity, confidence
        # trend) leaves the session in "pending rollback" state.
        # Without an explicit rollback here, the subsequent
        # db.refresh() and db.commit() calls raise
        # "Can't reconnect until invalid transaction is rolled back"
        # and the commit never lands — leaving completed_at = NULL.
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            await db.refresh(job, ["status"])
        except Exception:  # noqa: BLE001
            pass
        if job.status in {"stopped", "failed", "completed"}:
            return {"ok": False, "reason": f"already_{job.status}", **summary}
        job.status = "failed"
        job.completed_at = datetime.now(timezone.utc)
        job.error_message = (str(exc).strip() or type(exc).__name__)[:1000]
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            # Best-effort — if even this fails (e.g. DB unreachable),
            # the Celery task wrapper's _mark_failed() fallback will
            # write status=failed via a fresh session.
            log.warning(
                "Scrape job %s: final commit in exception handler failed "
                "(status will be written by _mark_failed fallback)",
                runtime_job_id,
            )
        await _alert_failed_selected_course_recovery(
            db, job=job, uni_id=uni_id, uni_name=uni_name,
            scrape_url=scrape_url, summary=summary,
            staging_failures=_selected_staging_failures,
        )
        return {"ok": False, "reason": job.error_message, **summary}
    finally:
        if "_application_gate_token" in locals():
            verification_gate.reset(_application_gate_token)
        if "_batch_stream" in locals():
            await _batch_stream.aclose()
        if "runtime_control_task" in locals():
            runtime_control_task.cancel()
            await asyncio.gather(runtime_control_task, return_exceptions=True)
        # ── Release the per-university Redis distributed lock ────────────────
        # Only release if we actually hold it (lock value must still match our
        # job_id to guard against an expired TTL being re-acquired by a newer
        # job before our finally block runs). Autonomous cleanup also compares
        # the generation in the same Lua command, so delayed old cleanup cannot
        # delete a successor's lock even though its job ID is identical.
        if _uni_lock_redis is not None:
            try:
                if _uni_lock_acquired and _uni_lock_key:
                    if _worker_owner:
                        await fenced_redis_locks.release_university_lock(
                            _uni_lock_redis, _uni_lock_key, runtime_job_id, _worker_owner.generation,
                        )
                    else:
                        await fenced_redis_locks.release_legacy_university_lock(
                            _uni_lock_redis, _uni_lock_key, runtime_job_id,
                        )
            except Exception as _rel_err:  # noqa: BLE001
                log.warning(
                    "Failed to release uni lock %s: %s", _uni_lock_key, _rel_err
                )
            try:
                await _uni_lock_redis.aclose()
            except Exception:  # noqa: BLE001
                pass

        # ── Task #229: release the global concurrency slot ──────────────────
        if _global_slot_redis is not None:
            try:
                if _global_slot_acquired:
                    if _worker_owner:
                        await fenced_redis_locks.release_global_slot(
                            _global_slot_redis, _GLOBAL_SLOT_KEY, runtime_job_id, _worker_owner.generation,
                        )
                    else:
                        await fenced_redis_locks.release_legacy_global_slot(
                            _global_slot_redis, _GLOBAL_SLOT_KEY, runtime_job_id,
                        )
            except Exception as _slot_rel_err:  # noqa: BLE001
                log.warning(
                    "Failed to release global scrape slot for %s: %s",
                    runtime_job_id, _slot_rel_err,
                )
            try:
                await _global_slot_redis.aclose()
            except Exception:  # noqa: BLE001
                pass

        # Always tear the background tasks down — each holds its own
        # AsyncSession and would keep ticking past the worker process
        # otherwise. Setting the flag first lets each `await
        # asyncio.sleep` exit cleanly on the next tick; cancel() is the
        # safety net for the in-flight DB roundtrip case. We cancel
        # both tasks first so they tear down concurrently, then await
        # each in turn — sequential await would mean waiting up to
        # two full sleep intervals end-to-end.
        #
        # Emit flush task: signal stop, cancel, then do a final drain so
        # no buffered log rows are silently dropped when the job ends.
        try:
            _emit_flush_stop.set()
            _emit_flush_task.cancel()
            try:
                await _emit_flush_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            await _flush_emit_buf()  # drain any rows buffered after last tick
        except Exception:  # noqa: BLE001
            pass

        stop_flag[0] = True
        stop_poll_task.cancel()
        heartbeat_task.cancel()
        for _bg_task in (stop_poll_task, heartbeat_task):
            try:
                await _bg_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        # Clear the per-job Wayback timestamp cache populated by
        # wayback_discover() so stale timestamps don't bleed into the
        # next job on the same worker process.
        try:
            from app.services.scraper.http_fetcher import clear_wayback_timestamps
            clear_wayback_timestamps()
        except Exception:  # noqa: BLE001
            pass

        # Reset snapshot context ContextVars so they don't bleed into the
        # next job on the same worker process.
        try:
            _snap_uid_cv.reset(_snap_uid_token)
            _snap_jid_cv.reset(_snap_jid_token)
        except Exception:  # noqa: BLE001
            pass
