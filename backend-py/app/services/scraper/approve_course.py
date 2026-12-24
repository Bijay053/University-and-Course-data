"""Promote a staged course into the live ``courses`` table.

Bug #1 fix: case-insensitive duplicate detection via ``func.lower()``.
The Node version did a literal equality check, so 'Bachelor of Arts' and
'bachelor of arts' would both get inserted, polluting the public search.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AcademicRequirement,
    AcademicLevelOption,
    Course,
    CourseIdAlias,
    EnglishRequirement,
    Fee,
    Intake,
    ScrapedCourse,
)
from app.services.auto_publish import should_auto_publish
from app.services.scraper.category import infer_course_taxonomy
from app.services.scraper.taxonomy import canonical_parent
from app.services.sub_category_matcher import resolve_sub_category

import re


_PART_TIME = re.compile(r"\bpart[\s_-]*time\b", re.I)
_FULL_TIME = re.compile(r"\bfull[\s_-]*time\b", re.I)
_ONLY_PART_TIME = re.compile(
    r"\b(?:part[\s_-]*time\s+only|only\s+(?:available|offered|delivered|studied)\s+"
    r"(?:as\s+|on\s+a\s+)?part[\s_-]*time|available\s+only\s+"
    r"(?:as\s+|on\s+a\s+)?part[\s_-]*time)\b", re.I,
)
PART_TIME_APPROVAL_MESSAGE = (
    "Cannot approve: this course is offered part-time only. "
    "Verify a full-time route on the official course page and update the staged study mode/load before retrying."
)


def is_part_time_only_course(sc, evidence=()) -> bool:
    """Final catalogue boundary; unknown delivery is not proof of part-time study.

    Only selected, course-specific structured mode/duration evidence is considered.
    Generic page prose (including 'some programs are only available part time')
    must not override an actual full-time offering.
    """
    mode = str(getattr(sc, "study_mode", None) or "")
    load = str(getattr(sc, "study_load", None) or "")
    values = (mode, load)
    bounded = []
    for item in evidence:
        if item.field_key not in {"study_mode", "study_load", "duration"} or not item.selected:
            continue
        if item.page_type not in {"course", "course_page", None}:
            continue
        candidate = str(item.normalized_value or item.candidate_value or "")
        if candidate:
            bounded.append(candidate)
        snippet = str(item.snippet or "")
        if not snippet and item.raw_text and len(item.raw_text) <= 250:
            snippet = item.raw_text
        if snippet and not re.search(r"\bsome\s+(?:programs?|courses?)\b", snippet, re.I):
            bounded.append(snippet)

    if any(_ONLY_PART_TIME.search(value) for value in (*values, *bounded)):
        return True
    # A legacy study_mode="Part-time" is more specific than a defaulted
    # study_load="Full Time". Both and genuinely mixed modes remain eligible.
    def full_time_route(value):
        return bool(_FULL_TIME.search(value) and not re.search(
            r"\b(?:equivalent\s+full[\s_-]*time|full[\s_-]*time\s+equivalent)\b", value, re.I,
        ))

    if mode.strip().casefold() == "both" or full_time_route(mode):
        return False
    if any(full_time_route(value) for value in bounded):
        return False
    if _PART_TIME.search(mode):
        return True
    if full_time_route(load):
        return False
    return any(_PART_TIME.search(value) for value in (*values, *bounded))


class ApprovalValidationError(ValueError):
    """Intentional approval rejection whose message is safe for reviewers."""

    def __init__(self, message, *, reason_code=None):
        from app.services.scraper.ulaw_qualifications import APPROVAL_REASONS
        self.reason_code = reason_code if reason_code in APPROVAL_REASONS else None
        super().__init__(APPROVAL_REASONS[self.reason_code] if self.reason_code else
                         "Course approval failed. Please retry." if reason_code is not None else message)


_ACADEMIC_MAPPING_BY_DEGREE = {
    "master": "bachelors_equivalent",
    "master's": "bachelors_equivalent",
    "graduate certificate & diploma": "bachelors_equivalent",
    "graduate certificate": "bachelors_equivalent",
    "graduate diploma": "bachelors_equivalent",
    "doctor/doctorate": "masters_equivalent",
    "doctorate": "masters_equivalent",
    "doctor": "masters_equivalent",
    "phd": "masters_equivalent",
    "doctorate/phd": "masters_equivalent",
    "doctorate / phd": "masters_equivalent",
    "associate degree or equivalent": "grade_12_equivalent",
    "associate degree": "grade_12_equivalent",
    "certificate & diploma": "grade_12_equivalent",
    "certificate": "grade_12_equivalent",
    "diploma": "grade_12_equivalent",
    "advanced diploma": "grade_12_equivalent",
    "bachelor": "grade_12_equivalent",
    "bachelor's": "grade_12_equivalent",
}


def _academic_mapping_key(degree: str | None) -> str | None:
    if not degree:
        return None
    return _ACADEMIC_MAPPING_BY_DEGREE.get(degree.strip().lower())


async def _academic_option_for_degree(db: AsyncSession, degree: str | None):
    key = _academic_mapping_key(degree)
    if not key:
        return None
    option = (await db.execute(
        select(AcademicLevelOption).where(AcademicLevelOption.mapping_key == key)
    )).scalar_one_or_none()
    if option is None:
        raise RuntimeError(
            f"Settings > Academic Levels is missing the required mapping {key!r}"
        )
    return option


async def _academic_option_for_staged_course(
    db: AsyncSession,
    sc: ScrapedCourse,
    degree: str | None,
) -> AcademicLevelOption | None:
    mapped = await _academic_option_for_degree(db, degree)
    if mapped is not None:
        return mapped
    if sc.academic_level_option_id is not None:
        option = await db.get(AcademicLevelOption, sc.academic_level_option_id)
        if option is None:
            raise RuntimeError("Staged academic level setting no longer exists")
        return option
    if sc.academic_level:
        return (await db.execute(
            select(AcademicLevelOption).where(
                AcademicLevelOption.name == sc.academic_level
            )
        )).scalar_one_or_none()
    return None

# A sub_category that is just the degree-level echo ("Doctor of Philosophy",
# "Master of Education", "Bachelor of Arts" …). These are degrees, not fields.
_DEGREE_NAME_RE = re.compile(
    r"^\s*(doctor|master|bachelor|graduate (certificate|diploma)|associate degree|"
    r"diploma|certificate( i+v?)?|phd|mphil|dphil)\b.*$",
    re.IGNORECASE,
)


_ENGLISH_TESTS = (
    ("ielts", "ielts_overall", "ielts_listening", "ielts_speaking", "ielts_writing", "ielts_reading"),
    ("pte", "pte_overall", "pte_listening", "pte_speaking", "pte_writing", "pte_reading"),
    ("toefl", "toefl_overall", "toefl_listening", "toefl_speaking", "toefl_writing", "toefl_reading"),
    ("cambridge", "cambridge_overall", None, None, None, None),
    ("duolingo", "duolingo_overall", None, None, None, None),
)


async def approve_scraped_course(
    db: AsyncSession, sc: ScrapedCourse, *, actor: str = "system", commit: bool = True,
    offering_cohort: list[ScrapedCourse] | None = None,
    qualification_proof_context=None,
    allow_intake_schedules: bool = False,
    staff_explicit_approval: bool = False,
) -> dict:
    """Idempotent: if a course with the same (university_id, name CI) exists,
    the row is updated rather than duplicated.

    Raises ``ApprovalValidationError`` if ``sc.course_name`` is None or empty — historically
    this crashed at the case-insensitive lookup with a confusing AttributeError
    on ``None.lower()``, which then poisoned the SQLAlchemy session and made
    every subsequent row in a batch fail (Week 5: Charles Sturt promotion gap).
    """
    from app.services.scraper.fee_selection import fee_selection, unresolved_fee_selection
    from app.services.scraper.ulaw_qualifications import QUALIFICATION_SCOPE, AWARDS, URL
    if not sc.course_name or not sc.course_name.strip():
        raise ApprovalValidationError(
            f"scraped_course id={sc.id} has empty course_name; cannot promote"
        )
    from app.services.eligibility_policy_settings import use_active_policy
    from app.services.scraper.application_policy import publication_block
    async with use_active_policy(db):
        blocked_reason = publication_block(sc, staff_explicit_approval=staff_explicit_approval)
    if blocked_reason:
        raise ApprovalValidationError(
            "Publication blocked: " + blocked_reason
        )
    if sc.status == "rejected" and sc.rejection_reason == "online_only":
        raise ApprovalValidationError(
            "Online-only course was rejected on re-extraction; re-stage from current campus evidence before approval"
        )
    from app.models import ScrapedFieldEvidence
    evidence = ()
    if isinstance(sc, ScrapedCourse):
        evidence = (await db.execute(
            select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id == sc.id,
                ScrapedFieldEvidence.selected.is_(True),
                ScrapedFieldEvidence.field_key.in_(("study_mode", "study_load", "duration")),
            )
        )).scalars().all()
    if is_part_time_only_course(sc, evidence):
        raise ApprovalValidationError(PART_TIME_APPROVAL_MESSAGE)
    # Fee selection may be committing concurrently. For variant-backed rows,
    # decide only after taking the row lock and refreshing the staged values.
    if unresolved_fee_selection(sc) and not (
        isinstance(getattr(sc, "extraction_method", None), dict)
        and sc.extraction_method.get("fee_variants")
    ):
        raise ApprovalValidationError("Select a current published fee option before approval")
    from app.services.scraper.replay_extraction import review_restore_lock_scope
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:scope))"),
        {"scope": review_restore_lock_scope(sc.university_id)},
    )
    # Match consolidation/undo's provider-then-row lock order and refresh after
    # waiting. Otherwise approval could publish stale, pre-merge scalar fees.
    if isinstance(sc, ScrapedCourse):
        sc = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id == sc.id,
        ).with_for_update().execution_options(populate_existing=True))).scalar_one()
        from app.services.published_intake_fees import approval_manifest
        try:
            intake_schedule = await approval_manifest(
                db, sc, confirmed=allow_intake_schedules)
        except ValueError as exc:
            raise ApprovalValidationError(str(exc)) from exc
    elif (getattr(sc, "extraction_method", None) or {}).get("intake_fee_schedules"):
        from app.services.assistant_intake_fees import HOLD
        raise ApprovalValidationError(HOLD)
    else:
        intake_schedule = None
    # Every approval route reaches this service. A single reviewer-selected
    # fee on a joint source does not turn that source into a single award.
    if (getattr(sc, "course_website", None) or "").rstrip("/") == URL.rstrip("/") and not (
        (sc.extraction_method or {}).get(QUALIFICATION_SCOPE)
    ):
        raise ApprovalValidationError("Joint Legal Technology awards require a verified qualification split before approval")
    if sc.status == "approved" and sc.course_id:
        # Do not let the idempotent fast path report success for a preserved
        # legacy ID after reviewed reconciliation. The normal lookup below
        # also blocks aliases, but it is intentionally bypassed here.
        if await db.get(CourseIdAlias, sc.course_id):
            raise ApprovalValidationError(
                "This published course ID is an alias; review its canonical course instead."
            )
        return {"ok": True, "course_id": sc.course_id, "scraped_course_id": sc.id,
                "auto_publish": False, "reason": "Already approved"}
    if isinstance(getattr(sc, "extraction_method", None), dict) and sc.extraction_method.get("fee_variants"):
        sc = (await db.execute(
            select(ScrapedCourse).where(ScrapedCourse.id == sc.id)
            .with_for_update().execution_options(populate_existing=True)
        )).scalar_one()
        if sc.status == "approved" and sc.course_id:
            if await db.get(CourseIdAlias, sc.course_id):
                raise ApprovalValidationError(
                    "This published course ID is an alias; review its canonical course instead."
                )
            return {"ok": True, "course_id": sc.course_id, "scraped_course_id": sc.id,
                    "auto_publish": False, "reason": "Already approved"}
    if unresolved_fee_selection(sc):
        raise ApprovalValidationError("Select a current published fee option before approval")
    if not sc.course_name or not sc.course_name.strip():
        raise ApprovalValidationError(
            f"scraped_course id={sc.id} has empty course_name; cannot promote"
        )
    from app.services.scraper.extractors.ulaw_fees import validated_fee_variants
    from app.services.scraper.campus_fee_split import SCOPE
    fee_metadata = sc.extraction_method or {}
    fee_authority = fee_metadata.get("fee_variants")
    qualification = fee_metadata.get(QUALIFICATION_SCOPE)
    if qualification:
        from app.services.scraper.ulaw_qualifications import qualification_source_reason
        reason = await qualification_source_reason(sc, proof_context=qualification_proof_context, db=db)
        if reason:
            raise ApprovalValidationError("Official qualification source requires review.", reason_code=reason)
    # A reviewer may choose a source-owned alternative outside the extractor's
    # original uniform tuple (or resolve a range). Validate its fingerprint and
    # entire current tuple, not merely the presence of selection metadata.
    selected_fee = fee_selection(sc) if fee_authority else None
    if fee_authority and not (selected_fee and selected_fee["selectedOptionId"]) and (
        fee_authority.get("status") != "uniform" or not validated_fee_variants(sc)
    ):
        raise ApprovalValidationError("Resolve the published fee options before approving this course")
    scope = fee_metadata.get(SCOPE)
    if scope and intake_schedule:
        raise ApprovalValidationError("Combined campus and intake fee schedules require a scoped review; neither may be flattened.")
    if scope:
        expected_locations = ", ".join(scope["locations"])
        expected_name = f"{scope['original_name']} — {expected_locations}"
        if (sc.course_location != expected_locations or sc.course_name != expected_name
                or sc.fee_scope_key != scope["key"] or scope.get("source_url") != sc.course_website):
            raise ApprovalValidationError("Campus fee scope no longer matches the course; review required")
        if actor == "system":
            raise ApprovalValidationError("Campus fee groups require explicit reviewer approval")
    from app.services.scraper.review_policy import blocks_automatic_followup
    # Automated callers use the default system actor; authenticated review
    # routes pass the operator identity (not necessarily the literal "human").
    if actor == "system" and await blocks_automatic_followup(db, getattr(sc, "scrape_job_id", None)):
        raise ApprovalValidationError("Review-only source job forbids automatic promotion")
    if actor == "system" and getattr(sc, "auto_publish_status", None) == "data_quality_failure":
        raise ApprovalValidationError("Critical data-quality failure forbids automatic promotion")

    # Synchronize promotion with offline review-row restoration.  Otherwise a
    # restore could check for approved/published rows immediately before this
    # transaction creates one, leaving a duplicate pending row behind.
    from app.services.scraper.extractors.uel_variants import (
        is_uel_course_url, uel_source_url, uel_variant_key,
    )
    from app.services.scraper.url_identity import canonical_course_url_key

    _uel_variant = is_uel_course_url(sc.course_website or "") and bool(
        uel_variant_key(sc.course_website or "")
    )
    if scope:
        from app.services.scraper.published_offerings import offering_identity
        identity = offering_identity(sc, scope)
        # The university advisory lock above serializes approvals across jobs;
        # a unique persisted identity is the final database-level backstop.
        candidates = (
            await db.execute(
                select(Course).where(
                    Course.university_id == sc.university_id,
                )
            )
        ).scalars().all()
        exact = [candidate for candidate in candidates if candidate.offering_identity == identity]
        legacy = [candidate for candidate in candidates
                  if candidate.offering_identity is None
                  and candidate.course_website == sc.course_website
                  and (candidate.name.casefold() == scope["original_name"].casefold()
                       or candidate.name.casefold().startswith(scope["original_name"].casefold() + " — "))]
        if legacy:
            # Reconciliation preserves historical course IDs as aliases. They
            # remain in courses but cannot block a future scoped approval of
            # the canonical course. Unmapped duplicates still require review.
            alias_ids = set((await db.execute(
                select(CourseIdAlias.alias_course_id).where(
                    CourseIdAlias.alias_course_id.in_([candidate.id for candidate in legacy])
                )
            )).scalars().all())
            legacy = [candidate for candidate in legacy if candidate.id not in alias_ids]
        if legacy:
            raise ApprovalValidationError(
                "Existing published campus records require reviewed reconciliation; no live IDs were merged."
            )
        existing = exact[0] if exact else None
    elif _uel_variant:
        # Award names can change independently of route identity. Never merge a
        # selected route into its sibling (or a legacy undifferentiated parent)
        # merely because the two display names happen to match.
        candidates = (
            await db.execute(
                select(Course).where(Course.university_id == sc.university_id)
            )
        ).scalars().all()
        identity = canonical_course_url_key(sc.course_website)
        exact = [
            candidate for candidate in candidates
            if canonical_course_url_key(candidate.course_website) == identity
        ]
        if len(exact) > 1:
            raise ApprovalValidationError("Ambiguous UEL variant identity; manual review required")
        existing = exact[0] if exact else None
        if existing is None:
            # Adopt a legacy parent only when BOTH the exact canonical source
            # and normalized display name match. This preserves a standard
            # award's live ID without folding placement/MFA siblings into it.
            source_identity = canonical_course_url_key(uel_source_url(sc.course_website))
            normalized_name = " ".join(sc.course_name.split()).casefold()
            legacy = [
                candidate for candidate in candidates
                if canonical_course_url_key(candidate.course_website) == source_identity
                and not uel_variant_key(candidate.course_website or "")
                and " ".join(candidate.name.split()).casefold() == normalized_name
            ]
            if len(legacy) > 1:
                raise ApprovalValidationError("Ambiguous legacy UEL course identity; manual review required")
            existing = legacy[0] if legacy else None
    else:
        existing = (
            await db.execute(
                select(Course).where(
                    Course.university_id == sc.university_id,
                    func.lower(Course.name) == sc.course_name.lower(),  # Bug #1
                )
            )
        ).scalar_one_or_none()

    # Never reactivate or overwrite the preserved legacy row through a later
    # scrape approval. Historical resource routes and foreign keys continue to
    # refer to that original ID; reviewers must explicitly review the canonical
    # course rather than silently republishing the alias as a second result.
    if existing and await db.get(CourseIdAlias, existing.id):
        raise ApprovalValidationError(
            "This published course ID is an alias; review its canonical course instead."
        )
    if existing is None and sc.course_website:
        aliased_sources = (
            await db.execute(
                select(Course)
                .join(
                    CourseIdAlias,
                    CourseIdAlias.alias_course_id == Course.id,
                )
                .where(Course.university_id == sc.university_id)
            )
        ).scalars().all()
        source_identity = canonical_course_url_key(sc.course_website)
        if source_identity and any(
            canonical_course_url_key(candidate.course_website) == source_identity
            for candidate in aliased_sources
        ):
            raise ApprovalValidationError(
                "This source belongs to a preserved legacy course alias; review its canonical course instead."
            )

    async with use_active_policy(db):
        decision = should_auto_publish(sc)
    if existing and existing.offering_identity and not scope:
        raise ApprovalValidationError("Verified campus offerings require scoped evidence; review required")

    if existing:
        course = existing
        # Serialize legacy resource edits with schedule-aware replacement.
        await db.refresh(course, with_for_update=True)
        if intake_schedule is None:
            from app.services.published_intake_fees import protect_course
            try:
                await protect_course(db, course.id)
            except ValueError as exc:
                raise ApprovalValidationError(str(exc)) from exc
        if _uel_variant:
            course.name = sc.course_name
        course.last_edited_at = datetime.now(timezone.utc)
        course.last_edited_by = actor
    else:
        course = Course(
            university_id=sc.university_id,
            name=scope["original_name"] if scope else sc.course_name,
            offering_identity=identity if scope else None,
            status="active",
            approval_status="approved",
            approval_score=decision.score,
            approved_at=datetime.now(timezone.utc),
            last_edited_at=datetime.now(timezone.utc),
            last_edited_by=actor,
        )
        db.add(course)
        await db.flush()

    # Latest-term-only policy: an older entry-term offering (lower fee_year) must
    # never overwrite a newer published term on the same course; treat it as superseded.
    if course.id is not None and not intake_schedule and not scope:
        existing_fees = (await db.execute(select(Fee).where(Fee.course_id == course.id))).scalars().all()
        existing_max_year = max((int(f.fee_year) for f in existing_fees if f.fee_year is not None), default=None)
        incoming_year = int(sc.fee_year) if getattr(sc, "fee_year", None) is not None else None
        if existing_max_year is not None and (incoming_year is None or incoming_year < existing_max_year):
            from app.models.audit import CourseAuditLog
            sc.status = "superseded"
            sc.auto_publish_status = "superseded"
            sc.reviewed_at = datetime.now(timezone.utc)
            sc.course_id = course.id
            sc.rejection_reason = f"superseded_by_newer_fee_year:{existing_max_year}"
            db.add(CourseAuditLog(
                course_id=course.id,
                scraped_course_id=sc.id,
                field_key="fee_year",
                action="superseded_older_term_offering",
                old_value=str(existing_max_year),
                new_value=str(incoming_year),
                reason=f"Retained published fee_year {existing_max_year}; older term offering ({incoming_year}) marked superseded.",
                actor=actor,
            ))
            if commit:
                await db.commit()
            else:
                await db.flush()
            return {
                "ok": True,
                "course_id": course.id,
                "superseded": True,
                "existing_fee_year": existing_max_year,
                "incoming_fee_year": incoming_year,
            }

    previous_intake_tuition = None
    if intake_schedule:
        from app.services.published_intake_fees import schedules_by_course
        previous_intake_tuition = (await schedules_by_course(db, [course.id])).get(course.id)
        if previous_intake_tuition is None:
            previous_intake_tuition = {"legacyFees": [
                {"amount": f.international_fee, "feeYear": f.fee_year,
                 "currency": f.currency, "basis": f.fee_term}
                for f in (await db.execute(select(Fee).where(Fee.course_id == course.id))).scalars()
            ]}

    # A course excluded by one scrape may legitimately return in a later run.
    # Promotion is authoritative for the current catalogue, so reactivate it.
    course.status = "active"

    # Normalise degree_level and category to the canonical frontend values so
    # the edit-form dropdowns always show a selected option.
    _dl = getattr(sc, "degree_level", None)
    if _dl:
        _DL_MAP = {
            "bachelor's": "Bachelor", "bachelor": "Bachelor",
            "master's": "Master", "master": "Master",
            "diploma": "Certificate & Diploma",
            "graduate certificate": "Graduate Certificate & Diploma",
            "graduate diploma": "Graduate Certificate & Diploma",
            "doctorate": "Doctor/Doctorate", "doctor of philosophy": "Doctor/Doctorate",
            "phd": "Doctor/Doctorate",
            "associate degree": "Associate Degree or Equivalent",
        }
        course.degree_level = _DL_MAP.get(_dl.strip().lower(), _dl)
        if qualification:
            # A joint source is two different awards; the generic UI grouping
            # must not erase their published qualification levels.
            course.degree_level = AWARDS[qualification["award"]][1]
    else:
        course.degree_level = None

    # Drop degree-name echoes before taxonomy inference. The shared helper
    # supplies a neutral General child when no genuine discipline is present.
    _raw_sub = getattr(sc, "sub_category", None)
    if _raw_sub and _DEGREE_NAME_RE.match(_raw_sub.strip()):
        # The AI sometimes echoes the degree name into sub_category — drop it
        # since "Doctor of Philosophy" is a degree, not a research field.
        _raw_sub = None
    _cat = getattr(sc, "category", None)
    course.category = canonical_parent(_cat) if _cat else None

    # Approval is the final consistency boundary before the public catalogue.
    # Direct/imported staged rows can predate the staging safety net, so infer
    # missing taxonomy fields here as well.
    _inferred = infer_course_taxonomy(
        sc.course_name,
        category=course.category,
        sub_category=_raw_sub,
    )
    course.category = _inferred["category"]
    _raw_sub = _inferred["sub_category"]

    # Resolve sub_category via fuzzy matcher — tries to match an existing
    # option for this category; inserts a new row if no match is found so the
    # value is available for future search / course-matching queries.
    _resolved_cat = getattr(course, "category", None)

    if _raw_sub and _resolved_cat:
        course.sub_category = await resolve_sub_category(db, _resolved_cat, _raw_sub)
    else:
        course.sub_category = _raw_sub  # None or blank — keep as-is

    # Copy direct fields — always overwrite so approved scraped data fully
    # replaces any previously-stored values (including clearing stale data
    # that is now null in the scraped record).
    for fld in (
        "course_website",
        # NOTE: sub_category is handled above via resolve_sub_category (fuzzy match + auto-add)
        "duration",
        "duration_term",
        "study_mode",
        "study_load",
        "language",
        "description",
        "other_requirement",
        "course_location",
        "student_market",
        "delivery_mode",
        "international_eligible",
        "on_campus_available",
        "eligibility_status",
        "eligibility_reason",
        "eligibility_confidence",
    ):
        val = getattr(sc, fld, None)
        if fld == "course_location" and val:
            from app.services.scraper.extractors.location import normalize_campus_location
            val = normalize_campus_location(val) or val
        setattr(course, fld, val)

    # Replace satellite rows wholesale (simpler than diffing, matches Node behaviour).
    await db.execute(EnglishRequirement.__table__.delete().where(
        EnglishRequirement.course_id == course.id
    ))
    for test_type, overall, lst, spk, wrt, rd in _ENGLISH_TESTS:
        v = getattr(sc, overall, None)
        if v is None:
            continue
        db.add(
            EnglishRequirement(
                course_id=course.id,
                test_type=test_type,
                overall=v,
                listening=getattr(sc, lst, None) if lst else None,
                speaking=getattr(sc, spk, None) if spk else None,
                writing=getattr(sc, wrt, None) if wrt else None,
                reading=getattr(sc, rd, None) if rd else None,
            )
        )

    if _uel_variant or sc.intake_months:
        await db.execute(Intake.__table__.delete().where(Intake.course_id == course.id))
    if sc.intake_months:
        for m in sc.intake_months or []:
            db.add(
                Intake(
                    course_id=course.id,
                    intake_month=str(m),
                    intake_day=sc.intake_days,
                    intake_year=intake_schedule["entryYear"] if intake_schedule else None,
                )
            )

    _is_tbc_fee = (
        sc.international_fee is None
        and (getattr(sc, "fee_term", None) or "").strip().lower() == "tbc by university"
    )
    if scope or _uel_variant or sc.international_fee is not None or _is_tbc_fee:
        await db.execute(Fee.__table__.delete().where(Fee.course_id == course.id))
    if intake_schedule:
        import json
        from app.models.audit import CourseAuditLog
        from app.services.published_intake_fees import persist
        await persist(db, course.id, intake_schedule)
        db.add(CourseAuditLog(
            course_id=course.id, scraped_course_id=sc.id,
            field_key="intake_fee_schedules", action="manual_approve_intake_fee_schedules",
            old_value=json.dumps(previous_intake_tuition, sort_keys=True),
            new_value=json.dumps(intake_schedule, sort_keys=True),
            reason="Explicit reviewer approval retained every tuition year and its entry-year/month applicability.",
            actor=actor,
        ))
    elif scope:
        from app.services.scraper.published_offerings import persist_offerings
        await persist_offerings(db, course, sc, scope, cohort=offering_cohort)
    elif sc.international_fee is not None or _is_tbc_fee:
        db.add(
            Fee(
                course_id=course.id,
                international_fee=sc.international_fee,
                fee_term="TBC by university" if _is_tbc_fee else sc.fee_term,
                fee_year=sc.fee_year,
                currency=sc.currency,
            )
        )

    academic_option = await _academic_option_for_staged_course(
        db, sc, course.degree_level
    )
    if _uel_variant or sc.academic_level or sc.academic_score is not None or academic_option is not None:
        await db.execute(
            AcademicRequirement.__table__.delete().where(
                AcademicRequirement.course_id == course.id
            )
        )
    if sc.academic_level or sc.academic_score is not None or academic_option is not None:
        db.add(
            AcademicRequirement(
                course_id=course.id,
                academic_level=None,
                academic_level_option_id=academic_option.id if academic_option else None,
                academic_score=sc.academic_score,
                score_type=sc.score_type,
                academic_country=sc.academic_country,
            )
        )

    sc.status = "approved"
    sc.auto_publish_status = "approved" if decision.auto_publish else "manual_approved"
    sc.reviewed_at = datetime.now(timezone.utc)
    sc.course_id = course.id

    # Selected approval owns the whole parent/sibling transaction. Existing
    # callers retain the historical commit behavior.
    if commit:
        await db.commit()
        await db.refresh(course)
    else:
        await db.flush()
    return {
        "ok": True,
        "course_id": course.id,
        "scraped_course_id": sc.id,
        "auto_publish": decision.auto_publish,
        "reason": decision.reason,
    }
