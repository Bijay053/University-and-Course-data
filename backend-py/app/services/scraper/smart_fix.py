"""Bounded, issue-aware adapter around the existing staged recovery pipeline."""
import asyncio
import time


SUPPORTED_TARGETS = frozenset({
    "ielts_overall", "international_fee", "course_location", "study_mode",
    "duration", "intake_months", "academic_level", "other_requirement",
    "academic_score", "english_requirements", "course_name",
})
from app.services.assistant_short_requests import EXTRA_FIELDS
SUPPORTED_TARGETS |= EXTRA_FIELDS


def central_recovery_config(config, targets):
    """Only already-configured official central sources, never guessed URLs."""
    keys = set()
    if "international_fee" in targets:
        keys.update({"feePage", "feesPdf"})
    if "english_requirements" in targets or any(f.startswith("ielts_") for f in targets):
        keys.update({"entryPage", "requirementsPage", "entryPageUG", "entryPagePG"})
    pages = {
        key: value for key, value in (config.get("uniPages") or {}).items()
        if key in keys and value
    }
    return {**config, "uniPages": pages} if pages else None


async def refresh_central_recovery(config, targets, previous, timeout):
    """One fresh read can bypass a stale cache; identical evidence is not retried."""
    from app.services.scraper.central_pages import prefetch_central_pages
    from app.services.scraper_config_ai import _is_safe_public_url

    narrowed = central_recovery_config(config, targets)
    if narrowed is None or timeout <= 0:
        return None
    deadline = time.monotonic() + min(timeout, 45)
    # Reuse the existing public-address guard before the fresh cache-bypass read.
    # These are exact configured URLs, including explicitly configured external
    # document hosts; this is not permission to discover or follow new sources.
    for url in set(narrowed["uniPages"].values()):
        safe, _ = await asyncio.wait_for(
            asyncio.to_thread(_is_safe_public_url, url),
            timeout=min(5, max(0.01, deadline - time.monotonic())),
        )
        if not safe:
            raise ValueError("Configured central recovery source is not a public HTTP URL")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    fresh = await asyncio.wait_for(
        prefetch_central_pages(narrowed, university_id=None), timeout=remaining,
    )
    # Compare only categories this recovery requested: absent unrelated categories
    # must not turn a narrowed result into apparent new evidence.
    relevant_keys = (
        {"fees", "fee_page_url"} if "international_fee" in targets else set()
    )
    if any(k in narrowed["uniPages"] for k in (
        "entryPage", "requirementsPage", "entryPageUG", "entryPagePG",
    )):
        relevant_keys.update({"english", "english_by_level", "english_by_program",
                              "english_page_url"})
    changed = {
        key: value for key, value in fresh.items()
        if key in relevant_keys and value and value != (previous or {}).get(key)
    }
    return {**(previous or {}), **changed} if changed else None


def smart_retry_fields(targeted_fields, row, payload):
    """A new central profile cannot replace improvements from the first pass."""
    from app.services.scraper.extractors.ulaw_fees import validated_fee_variants
    owned_fee = validated_fee_variants({
        "course_website": getattr(row, "course_website", None), **payload,
    })
    return {
        field for field in targeted_fields
        if not payload.get(field) or payload.get(field) == getattr(row, field, None)
        if not (field in {"international_fee", "fee_year", "fee_term", "currency"} and owned_fee)
    }


def plan_targets(issues, requested, forced=()):
    """Only analyzer-recognized identities may be automatically targeted."""
    unresolved = {
        item["field"] for item in issues
        if item.get("missing", 0) > 0 and item.get("field") in SUPPORTED_TARGETS
    }
    selected = unresolved & set(requested) if requested else unresolved
    return sorted(selected | set(forced))


async def include_requested_ielts_bands(analysis, requested, db, course_id):
    """An explicit IELTS repair targets the complete five-score bundle.

    Overall-only completeness must not suppress missing component recovery.
    This detects missing data, not evidence that a source publishes a score.
    The normal extractor must still establish each value's applicability.
    """
    if "ielts_overall" not in requested or not analysis.get("total") or not hasattr(db, "get"):
        return analysis
    from app.models import ScrapedCourse
    row = await db.get(ScrapedCourse, course_id)
    if row is None:
        return analysis
    fields = ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
    missing = [field for field in fields if getattr(row, field, None) is None]
    unverified = False
    if hasattr(row, "requirement_status"):
        from app.services.scraper.requirement_status import effective_requirement_status
        unverified = effective_requirement_status(row)["englishComponents"]["state"] not in ("verified", "overall_only")
    if not missing and not unverified:
        return analysis
    return {**analysis, "issues": [
        *(issue for issue in analysis["issues"] if issue.get("field") != "ielts_overall"),
        {"field": "ielts_overall", "missing": 1, "missing_fields": missing,
         "verification_required": unverified,
         "label": "IELTS overall and individual bands"},
    ]}


async def _resolve_smart_fix_concurrency(body, db) -> int:
    """Choose a safe per-university parallelism cap (2..8) for Smart Fix batches."""
    default_cap = 8
    try:
        from urllib.parse import urlparse
        from app.models import University
        from app.services.scraper.config.loader import get_config_for_host

        uni = await db.get(University, body.university_id) if hasattr(db, "get") else None
        scrape_url = (getattr(uni, "scrape_url", None) or getattr(uni, "website", None) or "") if uni else ""
        host = urlparse(scrape_url).netloc if scrape_url else ""
        if host:
            cfg = get_config_for_host(
                hostname=host,
                name=getattr(uni, "name", "") or "",
                scrape_url=scrape_url,
                university_id=body.university_id,
            )
            uc_max = getattr(getattr(cfg, "extraction", None), "max_parallel_fetch", None)
            if uc_max:
                return max(2, min(int(uc_max), 8))
    except Exception:
        pass
    return default_cap


async def _run_smart_course(
    course_id: int, body, db, deadline: float, *, per_course_timeout: float | None = None, remaining_count: int = 1
) -> dict:
    from app.routers.scrape import ReExtractBody, analyze_staged, re_extract_staged

    scope = ReExtractBody(ids=[course_id], universityId=body.university_id)
    try:
        before = await include_requested_ielts_bands(
            await analyze_staged(scope, db), body.target_fields, db, course_id)
    except Exception:
        await db.rollback()
        return {
            "id": course_id, "ok": False, "attempted": False,
            "made_progress": False, "resolved_fields": [],
            "unresolved_fields": sorted(set(body.target_fields) | set(body.force_fields)),
            "reason_code": "initial_analysis_failed",
            "error": "Could not check the current course issues. Reload and retry.",
        }
    missing_only = set(getattr(body, "missing_only_fields", []))
    if missing_only and hasattr(db, "get"):
        from app.models import ScrapedCourse
        from app.routers.scrape import _targeted_reextract_fields
        current = await db.get(ScrapedCourse, course_id)
        if current is not None:
            missing = {
                field for field in missing_only
                if any(hasattr(current, key) and getattr(current, key) in (None, "", [])
                       for key in (_targeted_reextract_fields([field]) or ()))
            }
            before = {**before, "issues": [*before["issues"], *(
                {"field": field, "missing": 1} for field in missing
            )]}
    # Never treat AI-populated fields (gemini_primary / ai_fallback / openai_primary)
    # as "already_resolved" when a reviewer explicitly asks to re-check them:
    # force a live-page grounding check so ungrounded AI values can be cleared to TBC.
    if body.target_fields and hasattr(db, "get"):
        from app.models import ScrapedCourse
        _cur_ai_row = await db.get(ScrapedCourse, course_id)
        if _cur_ai_row is not None and isinstance(getattr(_cur_ai_row, "extraction_method", None), dict):
            _em = _cur_ai_row.extraction_method
            _ai_methods = {"gemini_primary", "ai_fallback", "openai_primary"}
            _ai_recheck = [
                f for f in body.target_fields
                if str(_em.get(f) or "").lower() in _ai_methods
            ]
            if _ai_recheck:
                before = {**before, "issues": [*before["issues"], *(
                    {"field": f, "missing": 1} for f in _ai_recheck
                )]}
    targets = plan_targets(before["issues"], body.target_fields, body.force_fields)
    reviewed_duration = False
    if "duration" in targets and "duration" not in body.force_fields and hasattr(db, "get"):
        from app.models import ScrapedCourse
        from app.services.scraper.duration_review import public_duration_review_status
        row = await db.get(ScrapedCourse, course_id)
        reviewed_duration = row is not None and bool(public_duration_review_status(row))
        if reviewed_duration:
            targets.remove("duration")
    suppressed = {"duration"} if reviewed_duration else set()
    unsupported = sorted(set(body.target_fields) - SUPPORTED_TARGETS)
    base = {
        "id": course_id, "target_fields": targets, "attempted": False,
        "unsupported_fields": unsupported,
    }
    if not before["total"]:
        return {
            **base, "ok": False, "error": "Selected staged course no longer exists",
            "reason_code": "course_not_found",
        }
    if not targets:
        return {
            **base, "ok": True, "made_progress": False,
            "resolved_fields": [],
            "unresolved_fields": sorted(suppressed),
            "reason_code": (
                "confirmed_unpublished" if reviewed_duration
                else "unsupported_targets" if unsupported else "already_resolved"
            ),
            "reason": (
                "A cited course-owned source was reviewed; total duration is not published. Force a retry when the source changes."
                if reviewed_duration else
                "Some selected fields have no supported automatic issue check."
                if unsupported else "No unresolved issues remain in the selected scope."
            ),
        }
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {
            **base, "ok": False, "error": "Smart Fix batch budget exhausted",
            "reason_code": "budget_exhausted", "source_unchecked": True,
            "unresolved_fields": sorted(set(targets) | suppressed),
        }
    if not before["courses_with_url"]:
        return {
            **base, "ok": True, "made_progress": False,
            "reason_code": "missing_official_url",
            "reason": "No course source URL is saved. Submit the exact official course URL.",
            "unresolved_fields": sorted(set(targets) | suppressed), "resolved_fields": [],
            "next_action": "report_official_url",
        }
    try:
        part = await asyncio.wait_for(re_extract_staged(
            ReExtractBody(
                ids=[course_id], universityId=body.university_id,
                targetFields=targets, forceFields=body.force_fields,
                forceReasons=body.force_reasons, smart=True,
                missingOnlyFields=sorted(set(getattr(body, "missing_only_fields", [])) & set(targets)),
            ), db,
        ), timeout=(min(remaining, per_course_timeout) if per_course_timeout is not None else remaining / max(1, remaining_count)))
    except TimeoutError:
        await db.rollback()
        return {
            **base, "attempted": True, "ok": False,
            "error": "This course exhausted its allocated recovery time; remaining courses will still be attempted.",
            "reason_code": "budget_exhausted", "source_unchecked": True,
            "unresolved_fields": sorted(set(targets) | suppressed),
        }
    except Exception:
        await db.rollback()
        return {
            **base, "attempted": True, "ok": False,
            "error": "Official-source recovery failed; retry or report the official URL.",
            "reason_code": "source_recovery_failed",
            "unresolved_fields": sorted(set(targets) | suppressed),
            "next_action": "report_official_url",
        }
    item = next(
        (dict(result) for result in part.get("results") or []
         if result.get("id") == course_id),
        {"id": course_id, "ok": False, "error": "Recovery returned no matching result"},
    )
    item.update({
        **base, "attempted": True, "made_progress": False,
        "resolved_fields": [], "unresolved_fields": sorted(set(targets) | suppressed),
    })
    if not item.get("ok"):
        # Keep a source timeout distinct: the course is unchecked, not failed.
        item["reason_code"] = (
            "source_timeout" if item.get("source_unchecked") else "source_recovery_failed")
        return item
    try:
        after = await include_requested_ielts_bands(
            await analyze_staged(scope, db), targets, db, course_id)
        if after.get("total") != 1:
            item.update({
                "ok": False, "reason_code": "course_changed_during_fix",
                "error": "The selected course disappeared or changed scope during Fix. Reload the review.",
            })
            return item
        unresolved = set(plan_targets(after["issues"], targets))
    except Exception:
        await db.rollback()
        item.update({
            "ok": False, "reason_code": "post_analysis_failed",
            "error": "Recovery ran, but its issue resolution could not be verified. Reload and re-check.",
        })
        return item
    # Force corrections can change values without resolving an analyzer issue.
    before_issues = set(plan_targets(before["issues"], targets))
    authoritative_corrections = set()
    if (
        "international_fee" in body.force_fields
        and "international_fee" in item.get("progress_fields", [])
        and "international_fee" not in unresolved
    ):
        from app.models import ScrapedCourse
        from app.services.scraper.extractors.ulaw_fees import validated_fee_variants
        corrected_row = await db.get(ScrapedCourse, course_id)
        if corrected_row is not None and validated_fee_variants(corrected_row):
            authoritative_corrections.add("international_fee")
    resolved = sorted((before_issues - unresolved) | authoritative_corrections)
    resolved = [field for field in resolved if field not in suppressed]
    unresolved |= suppressed
    item.update({
        **base, "attempted": True,
        "resolved_fields": resolved, "unresolved_fields": sorted(unresolved | suppressed),
        "made_progress": bool(resolved),
    })
    if not item.get("ok"):
        item["reason_code"] = (
            "source_timeout" if item.get("source_unchecked") else "source_recovery_failed")
    elif unresolved:
        from app.models import ScrapedCourse
        from app.services.scraper.duration_review import public_duration_review_status
        reviewed = (
            "duration" in unresolved and hasattr(db, "get")
            and public_duration_review_status(await db.get(ScrapedCourse, course_id))
        )
        item["reason_code"] = (
            "confirmed_unpublished" if reviewed and unresolved == {"duration"}
            else "unresolved_after_official_recovery"
        )
        item["reason"] = (
            "The cited course-owned source describes content but does not publish total duration."
            if reviewed and unresolved == {"duration"} else
            "Official-source recovery did not resolve all selected issues. "
            "Submit an exact official URL supporting the unresolved fields."
        )
        if not reviewed or unresolved != {"duration"}:
            item["next_action"] = "report_official_url"
    elif resolved:
        item["reason_code"] = "issues_resolved"
    elif set(item.get("updated_fields") or []) & set(targets):
        item["reason_code"] = "requested_values_updated"
        item["reason"] = (
            "Requested field values were saved. This is a value correction, "
            "not the resolution of a previously detected missing-field issue."
        )
    else:
        item["reason_code"] = "correction_requires_review"
        item["reason"] = "Correction attempted; review the selected source before accepting it."
    return item


async def run_smart_batch(body, db):
    from sqlalchemy.ext.asyncio import AsyncSession

    deadline = time.monotonic() + 240
    ids = list(body.ids)
    # Run courses in parallel using isolated per-course AsyncSessions when
    # executing against the real database; fall back to sequential execution
    # when given a single course or a mocked test DB double.
    if len(ids) > 1 and isinstance(db, AsyncSession):
        from app.database import AsyncSessionLocal

        cap = await _resolve_smart_fix_concurrency(body, db)
        sem = asyncio.Semaphore(cap)

        async def _worker(cid: int) -> dict:
            async with sem:
                async with AsyncSessionLocal() as worker_db:
                    return await _run_smart_course(cid, body, worker_db, deadline, per_course_timeout=90.0)

        results = list(await asyncio.gather(*(_worker(cid) for cid in ids)))
        return {"results": results}

    results = []
    for position, course_id in enumerate(ids):
        results.append(await _run_smart_course(course_id, body, db, deadline, remaining_count=len(ids) - position))
    return {"results": results}


async def run_reextract_batch(body, db):
    """Run non-smart bulk field-repair batches in parallel like the main scraper."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.routers.scrape import ReExtractBody, re_extract_staged

    ids = list(body.ids)
    if len(ids) <= 1 or not isinstance(db, AsyncSession):
        return await re_extract_staged(body, db)

    from app.database import AsyncSessionLocal
    from app.services.source_timeout import COURSE_TIMEOUT_MESSAGE

    deadline = time.monotonic() + 240.0
    cap = await _resolve_smart_fix_concurrency(body, db)
    sem = asyncio.Semaphore(cap)

    async def _worker(cid: int) -> dict:
        async with sem:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "id": cid,
                    "ok": False,
                    "error": "repair batch exceeded its 240 second deadline; this course was not checked "
                             "and its saved values were left unchanged",
                    "source_unchecked": True,
                    "reason_code": "budget_exhausted",
                }
            async with AsyncSessionLocal() as worker_db:
                try:
                    part = await asyncio.wait_for(
                        re_extract_staged(
                            ReExtractBody(
                                ids=[cid],
                                universityId=body.university_id,
                                targetFields=list(body.target_fields),
                                forceFields=list(body.force_fields),
                                forceReasons=dict(body.force_reasons),
                                missingOnlyFields=list(getattr(body, "missing_only_fields", []) or []),
                                smart=bool(getattr(body, "smart", False)),
                            ),
                            worker_db,
                        ),
                        timeout=min(remaining, 120.0),
                    )
                    res_list = part.get("results") or []
                    for item in res_list:
                        if item.get("id") == cid:
                            return item
                    return res_list[0] if res_list else {
                        "id": cid, "ok": False, "error": "Recovery returned no matching result",
                    }
                except TimeoutError:
                    await worker_db.rollback()
                    return {
                        "id": cid,
                        "ok": False,
                        "error": COURSE_TIMEOUT_MESSAGE,
                        "source_unchecked": True,
                        "reason_code": "source_timeout",
                        "recovery_reason_code": "source_timeout",
                    }
                except Exception as exc:  # noqa: BLE001
                    await worker_db.rollback()
                    return {"id": cid, "ok": False, "error": str(exc)}

    results = list(await asyncio.gather(*(_worker(cid) for cid in ids)))
    return {"results": results}