"""Stage a discovered course as a ``scraped_courses`` row.

Bug #2 fix: this returns a ``StageResult`` dataclass with explicit
``saved`` + ``reason`` so the caller can log what happened. The Node API
returned bare ``True`` on success and bare ``False`` on every failure, which
made debugging staging issues impossible.

Bug #7 fix: the rejection-block window is read from ``settings.rejection_block_days``
(default 7), not 30 like the Node hardcode.

Bug C/D fix: this is also where we (a) compute completeness + auto-publish
+ eligibility status so the Review table's Score / Level / Mode / Category
columns and the "Publish blocked" reasoning are populated, and (b) persist
the per-field evidence rows so the Evidence Review modal renders content
instead of a blank body.
"""
from __future__ import annotations

import logging
import math
import re
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import ScrapedCourse, ScrapedFieldEvidence
from app.models.scraped_course import (
    REVIEW_URL_IDENTITY_CONSTRAINT,
    integrity_constraint_name,
)
from app.services.auto_publish import should_auto_publish
from app.services.scraper.category import infer_course_taxonomy
from app.services.scraper.completeness import compute_completeness, decide_eligibility
from app.services.scraper.guards import (
    enforce_source_evidence,
    is_blocked_page,
    is_generic_course_category_name,
    should_stage_course,
)
from app.services.scraper.field_normalizers import sanitize_intake_months_payload
from app.study_modes import sanitize_study_mode_payload
from app.services.scraper.payload_contract import (
    GUARD_ONLY_PIPELINE_PAYLOAD_FIELDS,
    PERSISTABLE_STAGING_PAYLOAD_FIELDS,
    validate_payload_keys,
)
from app.services.scraper.url_identity import canonical_course_url_key

log = logging.getLogger(__name__)


@dataclass
class StageResult:
    saved: bool
    reason: str
    scraped_course_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:  # so existing `if result:` patterns still work
        return self.saved


def _reported_gate_reason(
    gate_reason: str,
    *,
    source_url: str | None,
    evidence: list[dict[str, Any]] | None,
) -> str:
    """Make an authoritative catalogue-policy exclusion explicit in reports."""
    host = (urlsplit(source_url).hostname or "").casefold() if source_url else ""
    is_sit = host == "sit.ac.nz" or host.endswith(".sit.ac.nz")
    is_schedule_listed = any(
        item.get("method") == "central_page:fees:exact"
        for item in (evidence or [])
        if isinstance(item, dict)
    )
    if gate_reason == "online_only" and is_sit and is_schedule_listed:
        return "listed_but_ineligible_online_only"
    return gate_reason


async def quarantine_reextracted_online_course(
    db: AsyncSession,
    row: ScrapedCourse,
    *,
    source_url: str,
    domestic_only: bool = False,
) -> bool:
    """Preserve stored values and quarantine restricted re-extraction attempts."""
    from app.models import CourseAuditLog, University
    from .application_policy import HOLD, EXCLUDED, REVIEW, assess, apply_policy
    from .application_persistence import verify_row
    if row.status not in REVIEW | {HOLD, EXCLUDED}:
        db.add(CourseAuditLog(
            scraped_course_id=row.id, field_key="application_eligibility",
            action="published_application_reconciliation_required",
            reason="Restricted re-extraction did not change the published course",
            actor="system:reextract", new_value=source_url))
        return False
    methods = dict(row.extraction_method or {})
    methods["application_reextract_restriction"] = {
        "reason_code": "domestic_only" if domestic_only else "online_only",
        "source_url": source_url, "state": "requires_current_verification",
    }
    row.extraction_method, row.status = methods, HOLD
    uni = await db.get(University, row.university_id)
    from app.services.eligibility_policy_settings import use_active_policy
    await verify_row(db, row, uni.scrape_url if uni else "", actor="system:reextract")
    async with use_active_policy(db):
        if assess(row)["bucket"] == "staged":
            # The new restriction and current verification disagree. Never silently
            # reopen review or erase the original staff values/evidence.
            row.extraction_method = {**row.extraction_method,
                                    "application_pending_reason_codes": ["conflicting_sources"]}
            apply_policy(row)
    return True


_BOOLEAN_MODEL_FIELDS: frozenset[str] = frozenset({
    "international_eligible",
    "on_campus_available",
    "duolingo_accepted",
    "cambridge_accepted",
    "pte_accepted",
    "toefl_accepted",
    "has_central_fee_page",
})
_FLOAT_MODEL_FIELDS: frozenset[str] = frozenset({
    "duration", "international_fee",
    "ielts_overall", "ielts_listening", "ielts_speaking", "ielts_writing", "ielts_reading",
    "pte_overall", "pte_listening", "pte_speaking", "pte_writing", "pte_reading",
    "toefl_overall", "toefl_listening", "toefl_speaking", "toefl_writing", "toefl_reading",
    "cambridge_overall", "duolingo_overall",
    "academic_score", "eligibility_confidence", "decision_score",
    "avg_verification_confidence", "pub_score",
})
_INT_MODEL_FIELDS: frozenset[str] = frozenset({
    "intake_days", "completeness", "academic_level_option_id", "course_id",
})


def _clean_model_value(field_name: str, value: Any) -> Any:
    """Normalize extractor values to the strict types required by ScrapedCourse
    so a single malformed field never aborts the whole row INSERT."""
    if isinstance(value, float) and not math.isfinite(value):
        return None

    if field_name in _BOOLEAN_MODEL_FIELDS:
        from app.services.scraper.application_policy import coerce_bool
        return coerce_bool(value)

    if field_name == "fee_year":
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 1900 <= value <= 2200 else None
        if isinstance(value, float):
            return int(value) if value.is_integer() and 1900 <= value <= 2200 else None
        if isinstance(value, str):
            stripped = value.strip()
            m_year = re.fullmatch(r"(\d{4})(?:\s*[-/]\s*(?:20)?\d{2})?", stripped)
            if m_year:
                year = int(m_year.group(1))
                return year if 1900 <= year <= 2200 else None
            return None
        return None

    if field_name in _FLOAT_MODEL_FIELDS:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            fval = float(value)
            return fval if math.isfinite(fval) else None
        if isinstance(value, str):
            s = value.strip().replace(",", "")
            if not s:
                return None
            try:
                fval = float(s)
                return fval if math.isfinite(fval) else None
            except ValueError:
                return None
        return None

    if field_name in _INT_MODEL_FIELDS:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if value.is_integer() else None
        if isinstance(value, str):
            s = value.strip()
            if not s:
                return None
            try:
                return int(float(s))
            except ValueError:
                return None
        return None

    return value


def _reviewable_evidence(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove guard-only extraction facts before reviewer evidence persistence."""
    return [
        item
        for item in evidence
        if item.get("field_key") not in GUARD_ONLY_PIPELINE_PAYLOAD_FIELDS
    ]


# ---------------------------------------------------------------------------
# Specialisation name augmentation
# ---------------------------------------------------------------------------
# Some universities (VIT) publish separate pages per specialisation that all
# share the same extracted parent degree name.  We derive the specialisation
# label from the URL path so review-table rows are distinguishable.
#
# Pattern:  /{degree_code}/{degree_code}-{spec-slug}
#   e.g.    /bits/bits-artificial-intelligence-analytics
#           → "Bachelor of IT and Systems (Artificial Intelligence Analytics)"
_SPECIALIZATION_AUGMENT_HOSTS: frozenset[str] = frozenset({
    "vit.edu.au", "www.vit.edu.au",
})

def _augment_specialization_name(course_name: str, source_url: str | None) -> str:
    """Return course_name augmented with specialisation label when the URL encodes one.

    VIT URL conventions:
      /<program>/<program>-<spec>   e.g. /bits/bits-artificial-intelligence-analytics
      /<parent>/<abbrev>-<spec>     e.g. /bachelor-of-business/bbus-accounting
      /<program>/<code>             e.g. /mits/gdits  (standalone degree, NOT a spec)
      /vocational/<aqf>-<name>      e.g. /vocational/ict40120-certificate-iv-in-...

    Algorithm: split spec_slug on first hyphen.
      - No hyphen → standalone degree URL (gdits, gcba) → do not augment.
      - First component contains a digit → AQF unit code (ict40120) → do not augment.
      - Otherwise → first component is the program short code; strip it and use the
        rest as the specialisation label.  This covers both the "bits-*" pattern
        (where parent matches short code) and the "bbus-*" pattern (where parent is
        long-form but the slug uses the abbreviation).
    """
    if not source_url:
        return course_name
    try:
        from urllib.parse import urlparse
        parsed = urlparse(source_url)
        if parsed.netloc not in _SPECIALIZATION_AUGMENT_HOSTS:
            return course_name
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 2:
            return course_name
        spec_slug = parts[1]  # e.g. "bits-artificial-intelligence-analytics"

        # Split on the first hyphen only.
        slug_parts = spec_slug.split("-", 1)
        if len(slug_parts) < 2:
            # Single-component slug (e.g. "gdits", "gcba") — standalone degree URL,
            # not a specialisation of the parent.
            return course_name

        first_part, rest = slug_parts
        if not first_part.isalpha():
            # First component contains digits → AQF national unit code (e.g.
            # "ict40120", "sit40521") embedded in a vocational course URL.  The
            # full slug does not represent a parent+spec hierarchy.
            return course_name

        # `rest` is the spec label slug (e.g. "artificial-intelligence-analytics",
        # "accounting", "finance").  Use _smart_case so prepositions ("and",
        # "of", "in", …) stay lowercase inside the spec label.
        try:
            from app.services.scraper.extractors.course_name import _smart_case
            spec_words = _smart_case(rest.replace("-", " "))
        except Exception:  # noqa: BLE001
            spec_words = rest.replace("-", " ").title()
        if spec_words and spec_words.lower() not in course_name.lower():
            return f"{course_name} ({spec_words})"
    except Exception:  # noqa: BLE001
        pass
    return course_name


# Cap evidence rows per course. A pathological page can spam dozens of
# duplicate matches for the same field; keeping the table lean keeps the
# review modal fast and bounded.
_MAX_EVIDENCE_ROWS = 200


def _to_text(val: Any) -> str | None:
    """Best-effort serialization for storing ``candidate_value`` as TEXT."""
    if val is None:
        return None
    if isinstance(val, (str, int, float, bool)):
        return str(val)
    try:
        import json

        return json.dumps(val, default=str)[:1000]
    except Exception:  # noqa: BLE001
        return str(val)[:1000]


async def _persist_evidence(
    db: AsyncSession,
    *,
    scraped_course_id: int,
    evidence: list[dict[str, Any]],
    source_url: str | None,
) -> int:
    if not evidence:
        return 0
    values: list[dict[str, Any]] = []
    for ev in evidence[:_MAX_EVIDENCE_ROWS]:
        if not isinstance(ev, dict):
            continue
        field_key = ev.get("field_key")
        if not field_key:
            continue
        # decision_status comes from the pipeline: "selected" for the winning
        # entry, "superseded" for entries overridden by a higher-priority source
        # (e.g. gemini_primary), or "needs_review" by default.
        _ds = (ev.get("decision_status") or "needs_review")[:50]
        values.append(
            {
                "scraped_course_id": scraped_course_id,
                "field_key": str(field_key)[:200],
                "candidate_value": _to_text(ev.get("value")),
                "normalized_value": _to_text(ev.get("normalized") or ev.get("value")),
                "source_url": (ev.get("source_url") or source_url),
                "page_type": ev.get("page_type"),
                "extraction_method": (ev.get("method") or "unknown")[:200],
                "snippet": (ev.get("snippet") or None) and str(ev["snippet"])[:1000],
                # ULaw's structured authority contains every campus/year tuple.
                # Keep the UI excerpt bounded, but never truncate source proof.
                "raw_text": (
                    str(ev["snippet"]) if ev.get("method") == "fee.ulaw_course_authority"
                    and field_key == "international_fee" and ev.get("snippet") else None
                ),
                "confidence": (
                    (lambda c: None if not math.isfinite(c) else c)(float(ev["confidence"]))
                    if isinstance(ev.get("confidence"), (int, float))
                    else None
                ),
                "validation_status": (ev.get("validation_status") or "pending")[:50],
                "decision_status": _ds,
                "selected": _ds == "selected",
            }
        )
    if not values:
        return 0
    # ON CONFLICT DO NOTHING prevents orphaned duplicate evidence rows (e.g.
    # when a previous scrape left evidence behind after its ScrapedCourse was
    # deleted and the sequence later re-issued the same id) from poisoning the
    # entire session with an IntegrityError.  No named constraint is referenced
    # so this works even before the DB index is fully in place.
    stmt = pg_insert(ScrapedFieldEvidence).values(values).on_conflict_do_nothing()
    await db.execute(stmt)
    return len(values)


def _evidence_provenance(ev: Any) -> tuple[Any, ...]:
    """Fields whose changes make otherwise-equal evidence materially fresher."""
    if isinstance(ev, dict):
        return (
            ev.get("source_url"),
            ev.get("page_type"),
            ev.get("method") or "unknown",
            ev.get("snippet"),
        )
    return (
        ev.source_url,
        ev.page_type,
        ev.extraction_method or "unknown",
        ev.snippet,
    )


async def evidence_fields_with_changed_provenance(
    db: AsyncSession,
    *,
    scraped_course_id: int,
    evidence: list[dict[str, Any]],
    field_keys: set[str],
) -> set[str]:
    """Return unchanged-value fields whose selected provenance has changed."""
    fresh_selected = {
        str(ev.get("field_key")): ev
        for ev in evidence
        if isinstance(ev, dict)
        and ev.get("field_key") in field_keys
        and ev.get("decision_status") == "selected"
    }
    if not fresh_selected:
        return set()

    existing = (
        await db.execute(
            select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id == scraped_course_id,
                ScrapedFieldEvidence.field_key.in_(fresh_selected),
                ScrapedFieldEvidence.selected.is_(True),
            )
        )
    ).scalars().all()
    existing_by_field = {ev.field_key: ev for ev in existing}
    return {
        field_key
        for field_key, fresh in fresh_selected.items()
        if (old := existing_by_field.get(field_key)) is None
        or _evidence_provenance(old) != _evidence_provenance(fresh)
    }


async def refresh_evidence_for_fields(
    db: AsyncSession,
    *,
    scraped_course_id: int,
    evidence: list[dict[str, Any]],
    source_url: str | None,
    field_keys: set[str],
) -> int:
    """Replace stale evidence for fields changed by an in-place re-extraction."""
    if not field_keys:
        return 0

    existing = (
        await db.execute(
            select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id == scraped_course_id,
                ScrapedFieldEvidence.field_key.in_(field_keys),
            )
        )
    ).scalars().all()
    reviewed_by_value = {
        (ev.field_key, ev.normalized_value): ev.validation_status
        for ev in existing
        if ev.validation_status != "pending"
    }

    await db.execute(
        delete(ScrapedFieldEvidence).where(
            ScrapedFieldEvidence.scraped_course_id == scraped_course_id,
            ScrapedFieldEvidence.field_key.in_(field_keys),
        )
    )
    refreshed = [
        {
            **ev,
            # A reviewer validation remains applicable when re-extraction found
            # the same normalized value from fresher provenance. Changed values
            # intentionally fall back to "pending".
            "validation_status": reviewed_by_value.get(
                (
                    str(ev.get("field_key")),
                    _to_text(ev.get("normalized") if ev.get("normalized") is not None else ev.get("value")),
                ),
                ev.get("validation_status") or "pending",
            ),
        }
        for ev in evidence
        if isinstance(ev, dict) and ev.get("field_key") in field_keys
    ]
    return await _persist_evidence(
        db,
        scraped_course_id=scraped_course_id,
        evidence=refreshed,
        source_url=source_url,
    )


async def stage_course(
    db: AsyncSession,
    *,
    scrape_job_id: str,
    university_id: int,
    course_name: str,
    payload: dict[str, Any],
    evidence: list[dict[str, Any]] | None = None,
    source_url: str | None = None,
    skip_url_block: bool = False,
    targeted_retry: bool = False,
    preserve_existing: bool = False,
    reuse_pending: bool = False,
    fetched_html: str | None = None,
    central_sources: list[dict] | None = None,
) -> StageResult:
    validate_payload_keys("stage_course payload", payload.keys())
    name = (course_name or "").strip()
    if len(name) < 3:
        return StageResult(False, "course_name too short")

    # Reject obvious non-course hub/category pages BEFORE check_candidate /
    # persist_quarantine so blocked URLs (e.g. /howtoapply/courses/stem,
    # /howtoapply/courses/foundationyear) and generic category headers never
    # trigger live re-fetches or land as needs_confirmation rows in Review.
    if is_generic_course_category_name(name):
        return StageResult(False, "rejected: generic category page")
    if source_url and not skip_url_block:
        blocked, block_reason = is_blocked_page(source_url, payload.get("page_title") or name)
        if not blocked and payload.get("page_title"):
            blocked, block_reason = is_blocked_page(None, name)
        if blocked:
            log.info("blocked_page rejected %r: %s (%s)", name, block_reason, source_url)
            return StageResult(False, f"rejected: blocked_page:{block_reason}")

    # Verify the complete offering before legacy fallback, preservation or
    # permissive degree/fee guards can admit it to ordinary review. A hold is
    # persisted separately and never reported as an imported course.
    from app.services.scraper.application_persistence import check_candidate, persist_quarantine
    from app.services.scraper.application_policy import HOLD, EXCLUDED
    candidate, application_decision = await check_candidate(
        db,
        university_id,
        name,
        payload,
        source_url,
        evidence=evidence,
        fetched_html=fetched_html,
        central_sources=central_sources,
    )
    if application_decision["bucket"] == "staged" and payload.get("international_fee") is None:
        payload = {**payload, "fee_term": "TBC by university"}
    existing_hold = (await db.execute(select(ScrapedCourse.id).where(
        ScrapedCourse.university_id == university_id,
        ScrapedCourse.canonical_course_url == canonical_course_url_key(source_url),
        ScrapedCourse.status.in_((HOLD, EXCLUDED)),
    ).limit(1))).scalar_one_or_none()
    if application_decision["bucket"] != "staged" or existing_hold is not None:
        row, application_decision = await persist_quarantine(db, candidate, scrape_job_id, evidence)
        if application_decision["bucket"] == "staged" and row.status in ("pending", "review_ready"):
            preserved = bool(application_decision.get("preserved_confirmed_pending"))
            return StageResult(
                True,
                "preserved_confirmed_pending" if preserved else "promoted_from_hold",
                scraped_course_id=row.id,
                extra={
                    "bucket": "staged",
                    "reason_codes": [],
                    "promoted_from_hold": not preserved,
                    "preserved_confirmed_pending": preserved,
                },
            )
        return StageResult(False, application_decision["bucket"], scraped_course_id=row.id, extra={
            "bucket": application_decision["bucket"],
            "reason_codes": application_decision["reason_codes"],
            "quarantined": True,
        })
    from app.services.scraper.application_policy import values_of as _app_values_of
    _cand_vals = _app_values_of(candidate)
    payload = {
        **payload,
        **{k: v for k, v in _cand_vals.items() if k != "course_name" and v is not None},
        "extraction_method": {
            **(payload.get("extraction_method") or {}), **candidate.extraction_method,
        },
    }
    # If verification cleared an unconfirmed/UK-home fee to TBC, NEVER keep the
    # stale extractor international_fee on payload (which `v is not None` would leave behind).
    if _cand_vals.get("fee_term") == "TBC by university" and _cand_vals.get("international_fee") is None:
        payload["international_fee"] = None
        payload["fee_term"] = "TBC by university"
    if getattr(candidate, "degree_level", None):
        payload["degree_level"] = candidate.degree_level

    # ``intake_months`` is a calendar-month column.  Apply the shared
    # persistence guard before any staging gate or approved-row preservation so
    # period labels (Rolling / ROI / Research Term) cannot reach JSONB, while
    # real months in a mixed extractor result remain available.
    payload = sanitize_intake_months_payload(payload)

    # Bugs A / B / C (Torrens T007 sweep): staging gate that rejects category
    # landing pages, domestic-only courses, and online-only courses.  Runs
    # AFTER the generic-name guard (cheaper) but BEFORE any DB work (no point
    # hitting the rejection-block query for a page we'll always reject).
    accept, gate_reason = should_stage_course(name, payload, source_url=source_url)
    if not accept:
        report_reason = _reported_gate_reason(
            gate_reason,
            source_url=source_url,
            evidence=evidence,
        )
        log.info("staging_gate rejected %r: %s", name, report_reason)
        return StageResult(False, f"rejected: {report_reason}")

    # Normalize source_url before any dedup or storage.
    # 1. Strip URL fragment (#section-id) — the same page content is served
    #    regardless of the fragment; differing anchors from sitemap vs BFS
    #    would otherwise produce duplicate staged rows.
    # 2. Strip trailing slash so /course/foo and /course/foo/ are treated as
    #    one URL.  Only strip when the URL has a path beyond the domain root
    #    so we don't mangle bare origins like "https://www.flinders.edu.au/".
    if source_url:
        _frag_pos = source_url.find("#")
        if _frag_pos != -1:
            source_url = source_url[:_frag_pos]
        if source_url.endswith("/") and source_url.count("/") > 3:
            source_url = source_url.rstrip("/")

    # Within-job URL deduplication: prevent the same canonical source URL from
    # being staged twice in one job (can happen if discovery finds transport or
    # tracking aliases, or if a BFS bug re-queues a URL).  The persisted
    # identity retains semantic query parameters, so genuinely distinct course
    # variants remain separate.
    # We intentionally do NOT dedup by course_name alone — universities like
    # VIT publish separate pages per specialisation (e.g. /bits/bits-ai,
    # /bits/bits-app-dev) that all share the same parent degree name but are
    # genuinely distinct enrolment-level programmes.  Deduping by name
    # silently drops those specialisations from the review queue.
    # For VIT we also augment the course name with the specialisation derived
    # from the URL path so reviewers can distinguish the rows.
    name = _augment_specialization_name(name, source_url)
    if reuse_pending:
        from app.services.scraper.pending_imports import lock_url
        await lock_url(db, university_id, payload.get("course_website") or source_url)
    try:
        _source_url_key = canonical_course_url_key(source_url)
        _dup = None
        if _source_url_key and not reuse_pending:
            _dup_q = await db.execute(
                select(ScrapedCourse.id)
                .where(
                    ScrapedCourse.scrape_job_id == scrape_job_id,
                    ScrapedCourse.university_id == university_id,
                    ScrapedCourse.canonical_course_url == _source_url_key,
                )
                .limit(1)
            )
            _dup = _dup_q.scalar_one_or_none()
        if _dup is not None:
            from app.services.scraper.metrics import note_duplicate_alias_collision

            note_duplicate_alias_collision()
            log.info(
                "stage_course: skipping duplicate canonical URL %r from %r "
                "(already staged in job %s)",
                _source_url_key, source_url, scrape_job_id,
            )
            return StageResult(False, "rejected: duplicate_url_in_job")
    except Exception as _dep:  # noqa: BLE001 — never abort on dedup check failure
        log.warning("stage_course: within-job dedup check failed for %r: %s", source_url, _dep)

    # Cross-job dedup: delete stale pending/review_ready rows from prior scrape
    # jobs for the same (university_id, course_website).  Without this guard
    # every re-scrape doubles the row count in scraped_courses — new rows from
    # the fresh job land alongside old rows from the previous job, and admins
    # see every course twice in the review queue.
    #
    # Safety: only delete rows whose status is NOT 'approved' or 'published' —
    # those are operator-confirmed and must never be touched here.  The existing
    # preservation block below (lines ~285+) already copies field values from
    # approved rows into the new staging row so no data is lost.
    #
    # URL-alias dedup uses a persisted, indexed conservative identity.  This
    # catches harmless transport variants without loading and normalising the
    # university's entire review queue in Python. Semantic query parameters and
    # different paths remain distinct.
    # Cross-job reviews are evidence and staff work, not disposable aliases.
    # Preserve them during imports/rechecks; per-job URL uniqueness still
    # prevents duplicate writes without deleting another review's records.

    # Phase A: drop critical fields (fee, english tests, location, study_mode,
    # duration) that lack source proof.  Better to publish "unknown" than
    # publish a guess.  The dropped fields are logged so the operator can
    # see WHY a row landed in review with NULLs.
    # Evidence cleanup may blank delivery prose, but must not remove the
    # conservative restriction that keeps a course out of automatic publication.
    delivery_review_payload = dict(payload)
    payload, dropped_fields = enforce_source_evidence(payload, evidence)
    if dropped_fields:
        log.info(
            "source_evidence dropped fields %s for %r (uni %s) — no source_url+snippet proof",
            dropped_fields, name, university_id,
        )

    # ── Confidence log (informational only — does NOT gate staging) ────────
    # Courses with a low confidence score get a scrape_warning so operators
    # can see at a glance why a row landed in review.  We no longer hard-reject
    # here: the staging gate is (a) degree-qualified name + (b) international_fee
    # via should_stage_course().  Everything that passes that gate is staged;
    # the eligibility / auto_publish_status system then decides review vs ready.
    from app.services.scraper.confidence import (  # noqa: PLC0415
        CONFIDENCE_WARN as _CONF_GATE,
        score_payload as _score_payload,
    )
    _cg = _score_payload(payload)
    if _cg["score"] < _CONF_GATE:
        log.info(
            "stage_course: confidence %d/100 — staging %r with missing fields: %s",
            _cg["score"], name, ", ".join(_cg.get("missing", [])),
        )
        payload.setdefault("scrape_warnings", [])
        if "confidence_low" not in payload["scrape_warnings"]:
            payload["scrape_warnings"].append("confidence_low")

    # ── Preserve existing valid data ──────────────────────────────────────
    # When a re-scrape cannot extract a field that was successfully captured
    # in a previous approved/published row, keep the old value rather than
    # writing NULL.  This prevents a temporary website change or extractor
    # regression from degrading already-reviewed data.
    #
    # domestic_fee is intentionally absent: it is a transient guard input used
    # to detect domestic-only or misclassified international fees, not data
    # persisted for review.
    _PRESERVE_FIELDS = (
        "international_fee", "fee_term",
        "ielts_overall", "pte_overall", "toefl_overall",
        "cambridge_overall", "duolingo_overall",
        "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking",
        "duration", "duration_term",
        "intake_months",
        "study_mode", "course_location",
    )
    _authoritative_fee_omission = "bond_fee_source_empty" in set(
        payload.get("scrape_warnings") or []
    )
    _fee_preserve_fields = {"international_fee", "fee_term"}
    from app.services.scraper.extractors.uel_variants import (
        is_uel_course_url, uel_variant_key,
    )
    _uel_scoped = is_uel_course_url(source_url or "") and bool(
        uel_variant_key(source_url or "")
    )
    try:
        _exist = None
        # Verification measures newly extracted evidence, never approved values.
        if not preserve_existing:
            _exist_q = await db.execute(
                select(ScrapedCourse)
                .where(
                    ScrapedCourse.university_id == university_id,
                    ScrapedCourse.course_name == name,
                    ScrapedCourse.status.in_(["approved", "published"]),
                )
                .order_by(ScrapedCourse.created_at.desc())
                .limit(1)
            )
            _exist = _exist_q.scalar_one_or_none()
        if _exist and not _uel_scoped:
            preserved: list[str] = []
            for _fld in _PRESERVE_FIELDS:
                if _authoritative_fee_omission and _fld in _fee_preserve_fields:
                    continue
                if payload.get(_fld) is None and getattr(_exist, _fld, None) is not None:
                    _val = getattr(_exist, _fld)
                    payload[_fld] = _val
                    preserved.append(_fld)
                    # Emit a traceable evidence entry so the review panel shows
                    # where this value came from — not silently invisible.
                    evidence.append(
                        {
                            "field_key": _fld,
                            "value": _val,
                            "confidence": 0.5,
                            "method": "approved_row:inherited",
                            "snippet": (
                                f"Carried forward from previously approved row "
                                f"(id={_exist.id}, status={_exist.status}): {_fld}={_val}"
                            ),
                            "needs_review": True,
                        }
                    )
            if preserved:
                log.info(
                    "stage_course: preserved %d field(s) from existing approved row for %r: %s",
                    len(preserved), name, preserved,
                )
    except Exception as _pex:  # noqa: BLE001 — never abort staging on preservation failure
        log.warning("stage_course: existing-data preservation query failed for %r: %s", name, _pex)

    # Shared taxonomy safety net. Always run so known legacy/AI parent labels
    # are canonicalized at the staging boundary. Unknown nonblank values remain
    # untouched, preserving manual classifications.
    _category_before = (payload.get("category") or "").strip()
    _sub_before = (payload.get("sub_category") or "").strip()
    try:
        inferred_taxonomy = infer_course_taxonomy(
            name,
            category=_category_before or None,
            sub_category=_sub_before or None,
        )
    except Exception as exc:  # noqa: BLE001 — never let categorisation abort staging
        log.warning("category safety-net failed for %s: %s", name, exc)
        inferred_taxonomy = {}

    for _field in ("category", "sub_category"):
        _old = (payload.get(_field) or "").strip()
        _new = inferred_taxonomy.get(_field)
        if _new and _new != _old:
            payload[_field] = _new
            evidence.append(
                {
                    "field_key": _field,
                    "value": _new,
                    "confidence": 0.9,
                    "method": "category:deterministic_safety_net",
                    "snippet": f"Inferred or canonicalized from course title: {name}",
                    "needs_review": False,
                }
            )

    # ── DB taxonomy canonicalisation ─────────────────────────────────────────
    # Last line of defence: if a sub_category survived to this point with a
    # value that came from Gemini (e.g. "Applied Cyber Security"), match it
    # against the live `course_sub_categories` rows for the same category and
    # snap it to the existing canonical name ("Cyber Security") whenever
    # there is a strong fuzzy match. This prevents Gemini's free-text guesses
    # from fragmenting the taxonomy with near-duplicate auto-added rows.
    #
    # The matcher is conservative — when no existing row passes the 50%
    # token-overlap threshold, the raw value flows through unchanged so a
    # genuinely new discipline is still surfaced for the reviewer.
    _cat_for_match = payload.get("category")
    _sub_for_match = payload.get("sub_category")
    if _cat_for_match and _sub_for_match:
        try:
            from app.services.sub_category_matcher import resolve_sub_category
            # Wrap in a nested transaction (SAVEPOINT) so that any DB error
            # (e.g. "relation course_sub_categories does not exist" on a
            # fresh clone that hasn't run migration 040 yet) rolls back only
            # this lookup — not the outer staging INSERT.  Without the
            # savepoint, a ProgrammingError here poisons the whole asyncpg
            # connection and the subsequent INSERT INTO scraped_courses also
            # fails with "current transaction is aborted".
            #
            # auto_add=False — the staging transaction may still roll back
            # later, so we must not INSERT new taxonomy rows here.
            async with db.begin_nested():
                canonical = await resolve_sub_category(
                    db, _cat_for_match, _sub_for_match, auto_add=False,
                )
            if canonical and canonical != _sub_for_match:
                log.info(
                    "stage_course: snapped sub_category %r → %r for %r (cat=%s)",
                    _sub_for_match, canonical, name, _cat_for_match,
                )
                payload["sub_category"] = canonical
        except Exception as exc:  # noqa: BLE001 — never let canonicalisation abort staging
            log.warning(
                "stage_course: sub_category canonicalisation failed for %r: %s",
                name, exc,
            )

    # All rejection reasons are transient: every re-scrape re-evaluates every
    # course from scratch.  If the extraction code changes or a university
    # updates its page, a previously rejected course gets a fresh chance
    # automatically without any DB cleanup.
    # (No blocking check — fall through to full extraction + guard evaluation.)

    # Canonicalize degree_level to the standard apostrophe-s forms used by
    # the degree_level extractor and the sibling-cache bucket logic.
    # Older scrapes / AI fallbacks sometimes returned bare "Master" or
    # "Bachelor" (without the "'s") producing duplicate variants in the DB
    # that break every level-based query and filter.
    _DEGREE_LEVEL_CANONICAL: dict[str, str] = {
        "bachelor":  "Bachelor's",
        "master":    "Master's",
        "doctorate": "Doctorate",
        "doctor":    "Doctorate",
    }
    _raw_dl = (payload.get("degree_level") or "").strip()
    _canon = _DEGREE_LEVEL_CANONICAL.get(_raw_dl.lower())
    if _canon:
        payload = dict(payload)
        payload["degree_level"] = _canon

    # Non-canonical degree_level guard.
    #
    # Some upstream extractors (Gemini AI, page_lead scan) return the full
    # course title as the degree_level instead of a canonical label.
    # Examples observed in the wild:
    #   "Music Business - BA (Hons)"            (should be "Bachelor's")
    #   "Medical Imaging Technology - MSc"      (should be "Master's")
    #   "Media and Cultural Studies - PhD"      (should be "Doctorate")
    #   "Jewellery and Silversmithing - Higher National Diploma"
    #
    # These pass the blank-check guard below because the field IS non-empty,
    # yet they are not valid canonical values.  The fix: after the
    # apostrophe-normalization above, if the value is still outside the known
    # canonical set, clear it and let the re-inference block below re-derive
    # the correct label from the course name.
    #
    # The classifier already handles suffix-format names
    # ("Course Name - BA (Hons)" → "Bachelor's") so clearing is all we need.
    try:
        from app.services.scraper.extractors.degree_level import (
            CANONICAL_DEGREE_LEVELS as _CANON_DL_SET,
        )
        _dl_now = (payload.get("degree_level") or "").strip()
        if _dl_now and _dl_now not in _CANON_DL_SET:
            payload = dict(payload)
            payload["degree_level"] = None
            log.warning(
                "[DL NONCANON] %s: non-canonical degree_level %r cleared for re-inference",
                name, _dl_now[:80],
            )
    except Exception:  # noqa: BLE001
        pass  # never block staging on guard failure

    # Fallback degree_level inference from course_name.
    #
    # The degree_level extractor in single_course.py uses payload.setdefault()
    # so it can be silently blocked when something upstream set degree_level=None
    # explicitly (e.g. a sibling-cache hit that returned None, or a pre-seed).
    # This staging chokepoint runs AFTER all extractors and acts as a guaranteed
    # last-resort: if degree_level is still blank, re-derive it from course_name
    # using the same classifier.  This catches qualifications like MA, MPH, LLM,
    # LLB, BNurs, BMid, MPharm, HNC, HND, FdA/FdSc that the extractor resolved
    # but whose result was blocked by a prior None assignment.
    if not (payload.get("degree_level") or "").strip():
        _cname_for_dl = (payload.get("course_name") or "").strip()
        if _cname_for_dl:
            try:
                from app.services.scraper.extractors.degree_level import (
                    classify_degree_level as _classify_dl,
                )
                _inferred_dl, _dl_method, _ = _classify_dl(_cname_for_dl)
                if _inferred_dl:
                    payload = dict(payload)
                    payload["degree_level"] = _inferred_dl
                    log.info(
                        "[DL FALLBACK] %s: %r → %r (method=%s)",
                        name, _cname_for_dl[:60], _inferred_dl, _dl_method,
                    )
            except Exception:  # noqa: BLE001
                pass  # never block staging on inference failure

    # Universal "Online" / virtual-mode scrub for course_location.
    #
    # Rationale: the location extractor cascade calls _sanitise_for_display
    # (which strips Online via _REMOVE_VIRTUAL), but Online still leaks into
    # course_location via at least three other paths:
    #   1. AI fallback (gemini_primary / ai_fallback) writes location_text /
    #      course_location values that pass page-text validation because
    #      "Online" appears verbatim on Federation / Mt-Helen-style pages.
    #   2. Direct uni-specific writes (Bond / ECU / CSU) bypass the
    #      cascade entirely and assign payload["course_location"] directly.
    #   3. Central PDF / fee-page extractors that join campus tokens with
    #      ", " around an Online row.
    # Online is a delivery mode, not a campus, so it must never appear in
    # course_location regardless of source.  Scrubbing here is the single
    # chokepoint every staged row passes through.
    _raw_loc = (payload.get("course_location") or "").strip()
    if _raw_loc:
        try:
            from app.services.scraper.extractors.location import _REMOVE_VIRTUAL
            parts = [p.strip() for p in _raw_loc.split(",") if p.strip()]
            kept = [p for p in parts if not _REMOVE_VIRTUAL.search(p)]
            if len(kept) != len(parts):
                payload = dict(payload)
                payload["course_location"] = ", ".join(kept) if kept else None
                log.info(
                    "[LOC SCRUB] %s: %r → %r",
                    name, _raw_loc, payload["course_location"],
                )
        except Exception:  # noqa: BLE001
            pass  # never block staging on scrub failure

    # 2026-05-13: Defensive trailing-country strip for course_location.
    # The structural cascade in extractors/location.py no longer appends
    # ", Australia" / ", New Zealand" (per user preference — every uni in
    # this system is AU/NZ so the country tag is noise), and the cascade's
    # _sanitise_for_display strips bare country tokens.  But other paths
    # (Gemini fallback location_text, label-derived strong-tag captures
    # off VU's "Sydney, Melbourne, Brisbane, Australia" footer-style
    # campus list, central fee-page joins, ECU static extract) can still
    # leak a trailing country word past staging.  This is the single
    # chokepoint every staged row passes through, so strip here too.
    _raw_loc2 = (payload.get("course_location") or "").strip()
    if _raw_loc2:
        _stripped = re.sub(
            r"\s*,\s*(?:Australia|New Zealand|NZ)\s*$",
            "",
            _raw_loc2,
            flags=re.IGNORECASE,
        ).strip(" ,")
        if _stripped != _raw_loc2:
            payload = dict(payload)
            payload["course_location"] = _stripped if _stripped else None
            log.info(
                "[LOC COUNTRY STRIP] %s: %r → %r",
                name, _raw_loc2, payload["course_location"],
            )

    # Strip institutional label prefixes and reject bare delivery-mode labels.
    #
    # Some CMSes (Wolverhampton, etc.) prefix every campus with "University:"
    # and Gemini faithfully copies it into location_text.  The fix in
    # _sanitise_for_display covers new scrapes via the Gemini path, but this
    # staging chokepoint handles ALL paths (structural extractor, AI fallback,
    # uni-specific pre-seeds) and also cleans already-staged rows on re-scrape.
    #
    # Examples cleaned here:
    #   "University: City Campus"  → "City Campus"
    #   "University: City Campus, University: Springfield Campus"
    #                              → "City Campus, Springfield Campus"
    #   "University:"              → None  (bare label → drop)
    #   "Mode"                     → None  (delivery-mode label → drop)
    _raw_loc3 = (payload.get("course_location") or "").strip()
    if _raw_loc3:
        try:
            from app.services.scraper.extractors.location import (
                _INST_LABEL_PREFIX_RE as _ilpre,
                _is_only_delivery_method as _iodm,
            )
            _loc3_parts = [
                _ilpre.sub("", p).strip()
                for p in _raw_loc3.split(",")
            ]
            _loc3_parts = [p for p in _loc3_parts if p and not _iodm(p)]
            _loc3 = ", ".join(_loc3_parts) if _loc3_parts else None
            if _loc3 != _raw_loc3:
                payload = dict(payload)
                payload["course_location"] = _loc3
                log.info(
                    "[LOC PREFIX STRIP] %s: %r → %r",
                    name, _raw_loc3, _loc3,
                )
        except Exception:  # noqa: BLE001
            pass  # never block staging on clean failure

    # Garbage location guard.
    #
    # Some university pages (BCU, ARU, and others with embedded testimonial /
    # event blocks) return random page content as the course_location:
    #   "Worried about Personal Statements?"
    #   "Friday 4 December"
    #   "Ben Stones, Producer, Station Sound, BBC Radio 1, 1Xtra, …"
    #   "Please note"
    #   "Speaker 1"
    #   "Clare Maiden - student"
    #   "one of"
    # None of these are real campus names.  This guard runs after all other
    # location scrubs and clears any value that matches the garbage patterns.
    # Legitimate campus names (City Centre, City South, Margaret Street,
    # Birmingham, Online, Distance Learning) do NOT match any of these.
    _raw_loc4 = (payload.get("course_location") or "").strip()
    if _raw_loc4:
        try:
            # Each part in a comma-separated list is checked independently.
            # A part is dropped if it looks like garbage; the remaining
            # parts are re-joined.
            _LOC_GARBAGE_PERSON_JOB = re.compile(
                r"\b(?:student|graduate|producer|presenter|speaker|professor|"
                r"doctor|director|lecturer|coordinator|researcher|alumni|"
                r"phd\s+student|course\s+leader|bbc|radio\s+\d|programme\s+lead"
                r"|course\s+director)\b",
                re.IGNORECASE,
            )
            # Separate honorific check — cannot use \b at end of alternation
            # because \b fails between [A-Z] and the next word character.
            _LOC_GARBAGE_HONORIFIC = re.compile(
                r"^(?:dr|mr|ms|mrs|prof)\.?\s+[A-Za-z]",
                re.IGNORECASE,
            )
            _LOC_GARBAGE_DATE = re.compile(
                r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
                r"|\b(?:january|february|march|april|may|june|july|august|"
                r"september|october|november|december)\s+\d",
                re.IGNORECASE,
            )
            _LOC_GARBAGE_PHRASES = re.compile(
                r"(?:please\s+note|worried\s+about|course\s+structure|"
                r"eu\s*/\s*international|^\d+\s+credits?\b|\bcredits?\s+of\s+"
                r"|\bdissertation\b|one\s+of\s+(?:our|the)|personal\s+statement"
                r"|sound,|1xtra|radio\s+1)",
                re.IGNORECASE,
            )

            def _is_garbage_loc_part(p: str) -> bool:
                if len(p) > 80:
                    return True
                if _LOC_GARBAGE_DATE.search(p):
                    return True
                if _LOC_GARBAGE_PERSON_JOB.search(p):
                    return True
                if _LOC_GARBAGE_HONORIFIC.match(p):
                    return True
                if _LOC_GARBAGE_PHRASES.search(p):
                    return True
                # "one of" / "some of" bare phrases with no location word
                if re.match(r"^(?:one|some|many|all)\s+of\s*$", p, re.IGNORECASE):
                    return True
                return False

            _loc4_parts = [p.strip() for p in _raw_loc4.split(",") if p.strip()]
            _loc4_clean_parts = [p for p in _loc4_parts if not _is_garbage_loc_part(p)]
            if len(_loc4_clean_parts) != len(_loc4_parts):
                _loc4_result = ", ".join(_loc4_clean_parts) if _loc4_clean_parts else None
                payload = dict(payload)
                payload["course_location"] = _loc4_result
                log.warning(
                    "[LOC GARBAGE] %s: %r → %r",
                    name, _raw_loc4[:100], _loc4_result,
                )
        except Exception:  # noqa: BLE001
            pass  # never block staging on guard failure

    # ── Per-uni global_substring_blocklist + field_overrides (opt-in) ────────
    # Two YAML knobs applied here so they affect EVERY string field on the
    # final payload regardless of which extractor wrote it:
    #   text_cleaning.global_substring_blocklist  → strip boilerplate
    #   text_cleaning.field_overrides             → URL-regex hard overrides
    # Both are no-ops when the lists are empty (default).
    try:
        from app.services.scraper.config.context import get_uni_config
        _cfg = get_uni_config()
    except Exception:  # noqa: BLE001
        _cfg = None
    if _cfg is not None:
        # 1) global substring blocklist (case-insensitive)
        _blk = [s for s in (_cfg.extraction.text_cleaning.global_substring_blocklist or []) if s and s.strip()]
        if _blk:
            payload = dict(payload)
            for _fld, _val in list(payload.items()):
                if not isinstance(_val, str) or not _val:
                    continue
                _new = _val
                for _sub in _blk:
                    if not _sub:
                        continue
                    _new = re.sub(re.escape(_sub), "", _new, flags=re.IGNORECASE)
                _new = re.sub(r"\s{2,}", " ", _new).strip(" ,;:-\t\n")
                if _new != _val:
                    payload[_fld] = _new if _new else None
                    log.info(
                        "[TEXT BLOCKLIST] %s.%s: %r → %r",
                        name, _fld, _val[:80], (_new[:80] if _new else None),
                    )
        # 2) field_overrides (per-URL regex hard sets)
        _fos = list(_cfg.extraction.text_cleaning.field_overrides or [])
        if _fos:
            _course_url = (payload.get("course_website") or payload.get("source_url") or "").strip()
            if _course_url:
                payload = dict(payload)
                for _fo in _fos:
                    try:
                        if re.search(_fo.url_regex, _course_url, re.IGNORECASE):
                            _old = payload.get(_fo.field)
                            _new_val = _fo.value if (_fo.value is not None and _fo.value != "") else None
                            payload[_fo.field] = _new_val
                            log.info(
                                "[FIELD OVERRIDE] %s.%s: %r → %r (url=%s, regex=%s)",
                                name, _fo.field, _old, _new_val, _course_url, _fo.url_regex,
                            )
                    except re.error:
                        log.warning("field_overrides: invalid regex skipped: %s", _fo.url_regex)

    # Approved-row preservation above can reintroduce a legacy period label
    # after the initial guard.  Re-run the guard immediately before model
    # construction so the actual JSONB write is always month-only.
    payload = sanitize_intake_months_payload(payload)
    # Eligibility gates above must see the original delivery/load evidence.
    # Reject prose only at the final write boundary, not before those gates.
    mode_guard = sanitize_study_mode_payload({**payload, "evidence": evidence})
    evidence = mode_guard.pop("evidence")
    payload = mode_guard
    validate_payload_keys("stage_course final payload", payload.keys())

    # Cross-run automatic replacement dedupe (generic):
    # Maintain one unapproved row per (course page + campus + year) by replacing
    # older unapproved/held rows from earlier scrape runs automatically (no
    # manual reject required). Never touches approved or published rows.
    if not reuse_pending and not preserve_existing:
        try:
            from urllib.parse import parse_qsl as _pqsl, urlsplit as _usplit
            from sqlalchemy import delete as _sqldelete

            _new_url = (payload.get("course_website") or source_url or "").strip()
            _new_canon = canonical_course_url_key(_new_url)
            _new_campus = (payload.get("course_location") or "").strip().casefold()
            _new_year = str(payload.get("fee_year") or "").strip().removesuffix(".0")
            _TERM_QKEYS = {"term", "year", "entry", "session", "year-of-entry", "entry-year"}

            def _base_page_key(u: str) -> str:
                if not u:
                    return ""
                p = _usplit(u)
                path = re.sub(r"/20\d{2}(?:[-/]\d{2})?(?=/|$)", "/<term>", p.path.rstrip("/"))
                q = sorted((k, v) for k, v in _pqsl(p.query) if k.lower() not in _TERM_QKEYS)
                return f"{(p.hostname or '').lower()}{path}?{q}"

            _new_base = _base_page_key(_new_url)
            if _new_canon or _new_base:
                _old_rows = (await db.execute(
                    select(
                        ScrapedCourse.id,
                        ScrapedCourse.course_website,
                        ScrapedCourse.canonical_course_url,
                        ScrapedCourse.course_location,
                        ScrapedCourse.fee_year,
                    ).where(
                        ScrapedCourse.university_id == university_id,
                        ScrapedCourse.scrape_job_id != scrape_job_id,
                        ScrapedCourse.status.in_(("pending", "review", "review_ready", "needs_confirmation", "held")),
                    )
                )).all()
                _superseded_ids: list[int] = []
                for _oid, _ourl, _ocanon, _ocampus, _oyear in _old_rows:
                    _same_exact = bool(_new_canon and _ocanon and _ocanon == _new_canon)
                    _same_base = bool(_new_base and _ourl and _base_page_key(_ourl) == _new_base)
                    if not (_same_exact or _same_base):
                        continue
                    _old_campus = (_ocampus or "").strip().casefold()
                    _old_year = str(_oyear or "").strip().removesuffix(".0")
                    _is_recovery = str(scrape_job_id or "").startswith("job_air_")
                    _campus_compatible = (
                        _old_campus == _new_campus
                        or not _old_campus
                        or not _new_campus
                        or (_same_exact and (_is_recovery or _old_campus in _new_campus or _new_campus in _old_campus))
                    )
                    if _campus_compatible and (
                        _old_year == _new_year or not _old_year or not _new_year or _same_base or _is_recovery
                    ):
                        _superseded_ids.append(_oid)
                _preserved_ielts_source = None
                _preserved_ielts_evidence: list[dict] = []
                if _superseded_ids:
                    # Never drop existing verified IELTS bands when recovery finds fewer.
                    _old_full = (await db.execute(
                        select(ScrapedCourse).where(ScrapedCourse.id.in_(_superseded_ids))
                    )).scalars().all()
                    _ielts_cols = ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
                    _new_ielts_cnt = sum(1 for c in _ielts_cols if payload.get(c) is not None)
                    for _orow in _old_full:
                        _old_ielts_cnt = sum(1 for c in _ielts_cols if getattr(_orow, c, None) is not None)
                        if _old_ielts_cnt > _new_ielts_cnt:
                            _preserved_ielts_source = {
                                c: getattr(_orow, c, None) for c in _ielts_cols
                            }
                            _preserved_ielts_source["requirement_status"] = dict(_orow.requirement_status or {})
                            _old_evs = (await db.execute(
                                select(ScrapedFieldEvidence).where(
                                    ScrapedFieldEvidence.scraped_course_id == _orow.id,
                                    ScrapedFieldEvidence.field_key.in_(_ielts_cols),
                                    ScrapedFieldEvidence.selected.is_(True),
                                )
                            )).scalars().all()
                            _preserved_ielts_evidence = [
                                {
                                    "field_key": e.field_key,
                                    "candidate_value": e.candidate_value,
                                    "normalized_value": e.normalized_value,
                                    "source_url": e.source_url,
                                    "page_type": e.page_type,
                                    "extraction_method": e.extraction_method,
                                    "raw_text": e.raw_text,
                                    "snippet": e.snippet,
                                    "confidence": e.confidence,
                                }
                                for e in _old_evs
                            ]
                            for c in _ielts_cols:
                                if payload.get(c) is None and _preserved_ielts_source.get(c) is not None:
                                    payload[c] = _preserved_ielts_source[c]
                            if _preserved_ielts_evidence:
                                evidence = list(evidence or []) + _preserved_ielts_evidence
                            break
                    await db.execute(
                        _sqldelete(ScrapedCourse).where(ScrapedCourse.id.in_(_superseded_ids))
                    )
                    log.info(
                        "stage_course: replaced %d older unapproved row(s) for %r (uni=%s)",
                        len(_superseded_ids), name, university_id,
                    )
        except Exception as _xdedup_exc:  # noqa: BLE001 — never abort staging
            log.warning("stage_course: cross-run dedupe failed for %r: %s", name, _xdedup_exc)

    sc = ScrapedCourse(
        scrape_job_id=scrape_job_id,
        university_id=university_id,
        course_name=name,
        canonical_course_url=canonical_course_url_key(
            payload.get("course_website") or source_url
        ) or None,
        **{
            k: _clean_model_value(k, v)
            for k, v in payload.items()
            if k in PERSISTABLE_STAGING_PAYLOAD_FIELDS
        },
    )
    # Never store a default/guessed duration alongside tbc_fields=["duration"].
    _av_tbc = ((sc.extraction_method or {}).get("application_verification") or {}).get("tbc_fields") or []
    if "duration" in _av_tbc:
        sc.duration = None
        sc.duration_term = None

    # SQLAlchemy's insert default is not populated until flush; all newly
    # staged rows must be pending before eligibility helpers inspect them.
    sc.status = "pending"
    from app.services.scraper.requirement_status import build_requirement_status

    sc.requirement_status = build_requirement_status(
        sc,
        evidence=evidence,
        source_url=source_url,
    )
    if preserve_existing:
        sc.status = "pending"
        sc.auto_publish_status = "review"
    proposed, reused = {}, {}
    if reuse_pending:
        from app.services.scraper.pending_imports import match_pending, record_attempt
        sc.course_website = sc.course_website or source_url
        proposed, reused = await match_pending(db, sc)
        if proposed and len(reused) == len(proposed):
            ids = [row.id for row in reused.values()]
            comparisons = await record_attempt(db, sc, proposed, reused, ids, evidence)
            from app.services.eligibility_policy_settings import use_active_policy
            from .application_policy import apply_policy, publication_block
            reasons = set()
            async with use_active_policy(db):
                for existing in reused.values():
                    existing.extraction_method = {
                        **(existing.extraction_method or {}),
                        "application_verification": (sc.extraction_method or {}).get("application_verification"),
                    }
                    decision = apply_policy(existing)
                    if publication_block(existing):
                        reasons.update(decision["reason_codes"])
            await db.commit()
            return StageResult(not reasons, "held" if reasons else "reused_pending", scraped_course_id=ids[0], extra={
                "staged_course_ids": ids, "reused_pending": True,
                "reused_course_ids": ids,
                "existing_reviews": comparisons,
                "application_bucket": "held" if reasons else "staged",
                "application_reason_codes": sorted(reasons),
            })
    db.add(sc)
    try:
        await db.flush()  # need sc.id for the FK on evidence rows
    except IntegrityError as exc:
        await db.rollback()
        constraint_name = integrity_constraint_name(exc)
        if constraint_name == REVIEW_URL_IDENTITY_CONSTRAINT:
            from app.services.scraper.metrics import note_duplicate_alias_collision

            note_duplicate_alias_collision()
            log.info(
                "stage_course: concurrent duplicate canonical URL %r from %r "
                "(already staged in job %s)",
                sc.canonical_course_url,
                source_url,
                scrape_job_id,
            )
            return StageResult(False, "rejected: duplicate_url_in_job")
        log.warning(
            "stage_course: initial flush failed for %r (uni %s): %s — rolling back",
            name, university_id, exc,
        )
        return StageResult(False, f"flush failed: {exc}")
    except Exception as exc:  # noqa: BLE001
        # Explicit rollback prevents returning a poisoned connection to the
        # pool. Without this, asyncpg leaves the connection in a
        # "transaction aborted" state; every subsequent course on the same
        # pooled connection then fails with InFailedSQLTransactionError
        # even though the root error was something unrelated (e.g. a
        # missing column from an unapplied migration).
        await db.rollback()
        log.warning(
            "stage_course: initial flush failed for %r (uni %s): %s — rolling back",
            name, university_id, exc,
        )
        return StageResult(False, f"flush failed: {exc}")

    # ----- Bug C: completeness + eligibility + auto_publish -----
    # Computed against the in-memory ScrapedCourse before commit so the row
    # lands fully populated in one transaction. Defensive try/except — a
    # scoring failure must never lose the staged row itself.
    try:
        comp = compute_completeness(sc)
        sc.completeness = comp.score
        decision = decide_eligibility(sc, comp)
        sc.eligibility_status = decision.status
        sc.eligibility_reason = decision.reason or None
        from app.services.eligibility_policy_settings import use_active_policy
        async with use_active_policy(db):
            ap = should_auto_publish(sc)
        # Map auto_publish boolean to the three labels the UI renders.
        sc.auto_publish_status = "ready" if ap.auto_publish else "review"
        sc.decision_score = ap.score
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "completeness/auto_publish scoring failed for %s (uni %s): %s",
            name, university_id, exc,
        )
        # Leave defaults; row still gets saved.

    # CRICOS is Australian-only. Absence is uncertainty, never domestic-only
    # evidence; keep the row in review rather than rejecting or auto-publishing.
    from app.models import University
    from app.services.scraper.registration_review import flag_registration_review
    _provider = await db.get(University, university_id)
    if _provider:
        flag_registration_review(sc, _provider.country, payload)

    # ----- Bug D: persist field evidence -----
    # Atomicity contract: evidence rows must commit alongside the parent
    # ScrapedCourse, or neither commits. A partial write (parent row staged,
    # evidence missing) is exactly the Bug D failure mode we're fixing —
    # the review modal would render blank and the operator wouldn't know
    # why. So on persistence failure we roll back the whole transaction
    # and return a failed StageResult.
    evidence_count = 0
    try:
        evidence_count = await _persist_evidence(
            db,
            scraped_course_id=sc.id,
            evidence=_reviewable_evidence(evidence or []),
            source_url=source_url or payload.get("course_website"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "evidence persistence failed for sc %s (uni %s): %s — rolling back",
            sc.id, university_id, exc,
        )
        await db.rollback()
        return StageResult(False, f"evidence persistence failed: {exc}")

    # Diff item I (MIGRATION_AUDIT.md §6): cross-evidence conflict
    # detection. Runs after evidence rows are flushed (so they have IDs
    # the FieldConflict.evidence_a_id/b_id FKs can reference) but before
    # commit, so the conflict rows land in the same transaction. Wrapped
    # in try/except — a detector failure must never block the staging
    # itself, the modal can render without conflicts.
    #
    # IMPORTANT: AsyncSessionLocal is configured with autoflush=False, so
    # `_persist_evidence` only db.add()'d the rows — they don't exist
    # at the database level until we explicitly flush. Without this
    # flush the detector's SELECT returns zero rows and we'd silently
    # produce no conflicts. (Caught by code review on PR-1.)
    conflicts_written = 0
    if evidence_count:
        try:
            await db.flush()
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "evidence flush before conflict detection failed for sc %s: %s",
                sc.id, exc,
            )
        try:
            from app.services.review.conflicts import detect_and_persist_conflicts

            conflicts_written = await detect_and_persist_conflicts(db, sc.id)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "conflict detection failed for sc %s (uni %s): %s",
                sc.id, university_id, exc,
            )

    # ----- Phase 9: field verification engine -----
    # Runs after evidence is flushed; computes cross-source agreement-based
    # confidence and writes to field_verification_results. Also sets
    # avg_verification_confidence on the staged row so the auto-publish gate
    # can use it without an extra join. Wrapped in try/except — never blocks staging.
    if evidence_count:
        try:
            from app.services.scraper.verification_engine import run_field_verification

            v_summary = await run_field_verification(db, sc.id)
            avg_vc = v_summary.get("avg_confidence")
            if avg_vc is not None:
                sc.avg_verification_confidence = avg_vc
                # Re-evaluate auto_publish with the new confidence gate
                from app.services.eligibility_policy_settings import use_active_policy
                async with use_active_policy(db):
                    ap2 = should_auto_publish(sc)
                sc.auto_publish_status = "ready" if ap2.auto_publish else "review"
                log.info(
                    "verification_engine sc=%s avg_confidence=%.1f fields=%d verified=%d conflicts=%d → auto_publish=%s",
                    sc.id, avg_vc,
                    v_summary.get("field_count", 0),
                    v_summary.get("verified_count", 0),
                    v_summary.get("conflict_count", 0),
                    sc.auto_publish_status,
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "verification engine failed for sc %s (uni %s): %s",
                sc.id, university_id, exc,
            )

    if preserve_existing:
        # Override both eligibility scoring passes, including high confidence.
        # Ordinary jobs retain their existing auto-publish readiness behavior.
        sc.status = "pending"
        sc.auto_publish_status = "review"

    try:
        # Durable, post-transform backup of the exact review row.  This is
        # written in the same transaction as ScrapedCourse so an interrupted
        # continuation can reconstruct the row without re-fetching the page.
        from app.services.scraper.snapshot_save import persist_staged_row_backup
        from app.services.scraper.delivery_review import apply_delivery_review
        apply_delivery_review(sc, name, delivery_review_payload, source_url)

        from app.services.scraper.campus_fee_split import split_pending_course
        campus_split = await split_pending_course(db, sc, reused=reused if reuse_pending else None)
        apply_delivery_review(sc, name, delivery_review_payload, source_url)
        await persist_staged_row_backup(db, sc, source_url=source_url)
        if campus_split["status"] == "split":
            for child_id in campus_split["courseIds"][1:]:
                if child_id in {r.id for r in reused.values()}:
                    continue
                child = await db.get(ScrapedCourse, child_id)
                apply_delivery_review(child, name, delivery_review_payload, source_url)
                await persist_staged_row_backup(db, child, source_url=source_url)
        if reuse_pending:
            await record_attempt(db, sc, proposed, reused, campus_split["courseIds"], evidence)
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        log.warning("stage_course commit failed for uni %s: %s", university_id, exc)
        return StageResult(False, f"commit failed: {exc}")

    return StageResult(
        sc.status not in {HOLD, EXCLUDED},
        "staged" if sc.status not in {HOLD, EXCLUDED} else "held" if sc.status == HOLD else "excluded",
        scraped_course_id=sc.id,
        extra={
            "bucket": "held" if sc.status == HOLD else "excluded" if sc.status == EXCLUDED else "staged",
            "reason_codes": (sc.extraction_method or {}).get("application_eligibility", {}).get("reason_codes", []),
            "evidence_rows": evidence_count,
            "completeness": sc.completeness,
            "conflicts": conflicts_written,
            "staged_course_ids": campus_split["courseIds"],
            "campus_fee_split": campus_split["status"] == "split",
            "reused_course_ids": [row.id for row in reused.values()],
        },
    )
