"""Fail-closed application eligibility shared by staging, repairs and approval."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone

from app.config import settings

VERSION = 1
HOLD = "needs_confirmation"
EXCLUDED = "excluded"
REVIEW = {"pending", "review", "review_ready", "pending_review"}
PROTECTED = (
    "course_name", "course_location", "intake_months", "international_fee",
    "currency", "fee_term", "fee_year", "duration", "duration_term", "ielts_overall",
    "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking",
    "study_mode", "study_load", "international_eligible", "on_campus_available",
    "pte_overall", "toefl_overall", "cambridge_overall", "duolingo_overall",
)
_NUMERIC_PROTECTED = frozenset({
    "international_fee", "fee_year", "duration", "ielts_overall",
    "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking",
    "pte_overall", "toefl_overall", "cambridge_overall", "duolingo_overall",
})
_BOOL_PROTECTED = frozenset({
    "international_eligible", "on_campus_available",
})

_TRUTHY_BOOL_STRINGS = frozenset({
    "true", "1", "yes", "y", "available", "eligible", "open", "accepted",
    "international", "international students", "international applicants",
    "overseas", "overseas students", "home and international",
    "home and international students", "uk and international",
    "domestic and international", "all students",
    "on campus", "on-campus", "in person", "in-person", "campus",
})
_FALSY_BOOL_STRINGS = frozenset({
    "false", "0", "no", "n", "unavailable", "ineligible", "not available",
    "not eligible", "not accepted", "closed", "domestic", "domestic only",
    "domestic students", "domestic students only", "uk only", "uk students",
    "uk students only", "home only", "home students", "home students only",
    "online only", "distance only",
})


def coerce_bool(value):
    """Coerce extractor labels ('International Students', 'Yes', 'Available', etc.)
    into strict Python bool or None so PostgreSQL BOOLEAN inserts never crash."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        norm = " ".join(value.strip().lower().split())
        if not norm:
            return None
        if norm in _TRUTHY_BOOL_STRINGS:
            return True
        if norm in _FALSY_BOOL_STRINGS:
            return False
        if "international" in norm and not any(x in norm for x in ("not ", "no ", "ineligible", "unavailable", "domestic only", "uk only")):
            return True
        if any(x in norm for x in ("domestic only", "uk only", "home only", "not available", "ineligible", "online only")):
            return False
        return None
    return None


def values_of(row):
    def clean(value, *, numeric: bool = False, boolean: bool = False):
        if boolean:
            return coerce_bool(value)
        if isinstance(value, (list, tuple)):
            return [clean(x) for x in value]
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            if numeric:
                stripped = value.strip()
                if stripped:
                    try:
                        return float(stripped)
                    except ValueError:
                        return None
                return None
            return value
        return float(value)
    return {key: clean(row.get(key) if isinstance(row, dict) else getattr(row, key, None),
                       numeric=key in _NUMERIC_PROTECTED,
                       boolean=key in _BOOL_PROTECTED)
            for key in PROTECTED}


def offering_metadata(row):
    methods = row.get("extraction_method") if isinstance(row, dict) else getattr(row, "extraction_method", None)
    methods = methods if isinstance(methods, dict) else {}
    return {key: methods[key] for key in (
        "fee_variants", "campus_fee_scope", "intake_fee_schedules", "fee_selection",
    ) if methods.get(key)}


def _signature(proof):
    raw = json.dumps({k: v for k, v in proof.items() if k != "signature"},
                     sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(settings.session_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()


def sign_proof(proof):
    return {**proof, "signature": _signature(proof)}


def archived_url(url):
    from urllib.parse import urlsplit
    path = urlsplit(url or "").path.lower()
    return bool(re.search(r"/(?:archive|archived)/", path))


_COURSE_AWARD_TOKEN_RE = re.compile(
    r"\b(?:BA|BSc|BEng|BEd|BBA|BMus|BDes|BFA|BCom|BTech|BArch|BNurs|BMid|LLB|MBBS|MBChB|BMBS|"
    r"FdA|FdSc|FdEng|HNC|HND|CertHE|DipHE|"
    r"MA|MSc|MBA|MRes|MEng|LLM|MSci|MMus|MArch|MFA|MPH|MPA|MPP|MPharm|MNurse|MPhil|MFin|MCom|MSW|MDes|MEd|MLitt|MSt|MDiv|MTh|"
    r"PGCE|PGDip|PGCert|GradDip|GradCert|PhD|DPhil|DBA|EdD|DClin\w*|EngD|DProf|DrPH|PsyD|"
    r"Bachelor|Master|Doctor(?:ate)?|Foundation\s+Degree|Associate\s+Degree|Graduate\s+(?:Diploma|Certificate)|Postgraduate\s+(?:Diploma|Certificate))\b",
    re.I,
)
_INFO_PAGE_PATH_RE = re.compile(
    r"/(?:help[- ]?funding|funding[- ]bursaries[- ]and[- ]scholarships|tuition[- ]fees|"
    r"(?:undergraduate|postgraduate|international)[- ]tuition[- ]fees|fees[- ]and[- ]funding|"
    r"prospectus|open[- ]days?(?:[- ]and[- ]visiting[- ]us)?|visiting[- ]us|whats[- ]on|"
    r"how[- ]to[- ]apply|scholarships[- ]and[- ]bursaries|student[- ]finance|"
    r"accommodation|campus[- ]tours?|virtual[- ]tours?)(?:/|$)"
    r"|^/study(?:/(?:undergraduate|postgraduate|international|courses?))?/?$",
    re.I,
)
_INFO_PAGE_TITLE_RE = re.compile(
    r"^\s*(?:undergraduate|postgraduate|international|study|courses?|prospectus|"
    r"(?:undergraduate|postgraduate)\s+prospectus|"
    r"(?:your\s+|undergraduate\s+|postgraduate\s+|international\s+)?tuition\s+fees|"
    r"help\s+with\s+(?:undergraduate|postgraduate|student)\s+funding|"
    r"(?:book\s+your\s+place\s+at\s+(?:a|an)\s+)?(?:undergraduate\s+|postgraduate\s+)?open\s+days?(?:\s+or\s+campus\s+tour)?|"
    r".*\bopen\s+day\b.*|.*\bcampus\s+tour\b.*|.*\bprospectus\b.*|how\s+to\s+apply)\s*$",
    re.I,
)


def non_course_info_page(url: str | None, course_name: str | None = None) -> bool:
    """Return True for obvious university information / hub pages (tuition fees,
    open days, prospectus, funding help, bare /study/undergraduate hubs) that
    are not individual courses. Never matches a row whose title carries a degree
    or qualification award token."""
    name = (course_name or "").strip()
    if name and _COURSE_AWARD_TOKEN_RE.search(name):
        return False
    from urllib.parse import urlsplit
    path = (urlsplit(url or "").path or "").rstrip("/").lower() or "/"
    if path != "/" and _INFO_PAGE_PATH_RE.search(path):
        return True
    if name and _INFO_PAGE_TITLE_RE.match(name):
        return True
    return False


def dated_source(url):
    from urllib.parse import urlsplit
    year = re.search(r"-(20\d{2})/?$", urlsplit(url or "").path)
    return bool(year and int(year[1]) < datetime.now(timezone.utc).year)


def assess(row):
    methods = getattr(row, "extraction_method", None) or {}
    proof = methods.get("application_verification") if isinstance(methods, dict) else None
    result = {"version": VERSION, "bucket": "held", "reason_codes": [
        "current_source_unconfirmed", "eligibility_unconfirmed", "course_name_unconfirmed",
        "campus_unconfirmed", "intake_unconfirmed", "fee_unconfirmed", "english_unconfirmed",
    ],
              "evidence": {}, "source_url": getattr(row, "course_website", None)}
    if isinstance(methods, dict) and methods.get("application_pending_reason_codes"):
        result["reason_codes"] = list(dict.fromkeys([
            *methods["application_pending_reason_codes"], *result["reason_codes"],
        ]))
    if archived_url(result["source_url"]):
        return {**result, "bucket": "excluded", "reason_codes": ["archived_page"]}
    if non_course_info_page(result["source_url"], getattr(row, "course_name", None)):
        return {**result, "bucket": "excluded", "reason_codes": ["non_course_info_page"]}
    verified_target = proof.get("verified_source_url") if isinstance(proof, dict) else None
    dated_verified_current = bool(proof.get("dated_slug_verified_current")) if isinstance(proof, dict) else False
    if dated_source(result["source_url"]) and not dated_verified_current and not (
        verified_target and not dated_source(verified_target) and not archived_url(verified_target)
    ):
        return {**result, "reason_codes": ["current_source_unconfirmed", "year_suffixed_source"]}
    if not isinstance(proof, dict):
        return result
    try:
        valid = hmac.compare_digest(str(proof.get("signature", "")), _signature(proof))
        same_source = proof["source_url"].rstrip("/") == (result["source_url"] or "").rstrip("/")
        checked = datetime.fromisoformat(proof["checked_at"])
        age = (datetime.now(timezone.utc) - checked).total_seconds()
        same_values = (values_of(proof["values"]) == values_of(row)
                       and proof.get("offering_metadata", {}) == offering_metadata(row))
        # Allow up to 14 days between verification and staff approval so
        # multi-day / weekend reviews remain approvable without false 422s.
        if not (valid and same_source and proof["university_id"] == row.university_id
                and proof["version"] == VERSION and -60 <= age <= 14 * 86400):
            return result
        if not same_values:
            return {**result, "reason_codes": ["offering_changed_since_verification"],
                    "evidence": proof.get("evidence", {})}
        bucket = proof.get("bucket")
        if bucket not in {"staged", "held", "excluded"}:
            return result
        verified = {**result, "bucket": bucket, "reason_codes": proof.get("reason_codes") or [],
                "tbc_fields": list(proof.get("tbc_fields") or []),
                "evidence": proof.get("evidence", {}), "checked_at": proof["checked_at"],
                "option_id": proof.get("option_id")}
        from app.services.eligibility_policy_rules import evaluate_policy_rules, policy_outcome
        # Only signed base decisions may be reused; policy edits never renew
        # source age or repair a broken source/value/signature fence.
        base = proof.get("policy_base")
        # A later verifier step (central English, fee, staff repair) amends the
        # proof without rewriting policy_base. Its result is newer and wins:
        # restore the base only while the proof still equals the policy output.
        if isinstance(base, dict) and proof.get("policy_result") == policy_outcome(proof):
            verified.update({k: base[k] for k in ("bucket", "reason_codes", "tbc_fields") if k in base})
        return evaluate_policy_rules(
            verified, {**values_of(row), "source_url": result["source_url"]},
            text=proof.get("policy_text") or "",
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return result


def re_sign_verified_normalization(row) -> bool:
    """Refresh an existing valid HMAC verification receipt after deterministic
    field normalisation (e.g. acronym casing, multi-campus formatting, TBC fee
    term, dual-award duration/degree level) so the ORM before_update policy
    listener never downgrades a previously verified pending row to
    needs_confirmation (`offering_changed_since_verification`).

    Never fabricates a proof for an unverified row.
    """
    methods = getattr(row, "extraction_method", None)
    if not isinstance(methods, dict):
        return False
    proof = methods.get("application_verification")
    if not isinstance(proof, dict):
        return False
    try:
        valid = hmac.compare_digest(str(proof.get("signature", "")), _signature(proof))
        same_source = proof["source_url"].rstrip("/") == (getattr(row, "course_website", None) or "").rstrip("/")
        if not (valid and same_source and proof.get("university_id") == row.university_id and proof.get("version") == VERSION):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    updated_proof = dict(proof)
    updated_proof["values"] = values_of(row)
    updated_proof["offering_metadata"] = offering_metadata(row)
    updated_proof["checked_at"] = datetime.now(timezone.utc).isoformat()
    updated_proof["signature"] = _signature(updated_proof)
    new_methods = dict(methods)
    new_methods["application_verification"] = updated_proof
    row.extraction_method = new_methods
    return True


def apply_policy(row, *, recheck_failed: bool = False):
    """Promote rows whose offering fields all verify against the official page
    to `pending` automatically; hold with `staff_confirmation_required` only
    when explicit judgement-call reason codes (`application_pending_reason_codes`)
    are present.

    A failed or blocked re-fetch (`recheck_failed=True`) must NEVER demote an
    already-pending row or strip its prior verified values: keep the existing
    status and record `recheck_deferred`.
    """
    if getattr(row, "status", None) in {"approved", "published"}:
        return assess(row)
    _em_in = getattr(row, "extraction_method", None)
    if (
        getattr(row, "status", None) == HOLD
        and isinstance(_em_in, dict)
        and isinstance(_em_in.get("staff_hold"), dict)
        and _em_in["staff_hold"].get("active")
    ):
        _sh_reason = str(_em_in["staff_hold"].get("reason") or getattr(row, "rejection_reason", None) or "staff_requested_hold")
        return {"bucket": "held", "reason_codes": ["staff_requested_hold"], "evidence": {"staff_hold": _sh_reason}}
    if recheck_failed and getattr(row, "status", None) in REVIEW:
        methods = dict(getattr(row, "extraction_method", None) or {})
        methods["recheck_deferred"] = {
            "deferred": True,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "reason": "recheck_deferred",
        }
        row.extraction_method = methods
        return {"bucket": "staged", "reason_codes": ["recheck_deferred"], "evidence": {}}
    decision = assess(row)
    methods = dict(getattr(row, "extraction_method", None) or {})
    extra = list(methods.get("application_pending_reason_codes") or [])
    if decision["bucket"] == "staged":
        if extra:
            decision = {**decision, "bucket": "held", "reason_codes": list(dict.fromkeys([
                "staff_confirmation_required", *extra,
            ]))}
        elif getattr(row, "status", None) in {HOLD, EXCLUDED}:
            row.status = "pending"
            row.auto_publish_status = "review"
            row.pub_decision = "needs_review"
            row.eligibility_status = "eligible"
            row.eligibility_reason = None
            row.pub_decision_reason = None
            row.rejection_reason = None
    methods["application_eligibility"] = decision
    row.extraction_method = methods
    if decision["bucket"] != "staged":
        row.status = HOLD if decision["bucket"] == "held" else EXCLUDED
        row.auto_publish_status = "hold"
        row.pub_decision = "hold"
        row.decision_score = None
        row.eligibility_status = "needs_confirmation" if decision["bucket"] == "held" else "ineligible"
        row.eligibility_reason = ", ".join(decision["reason_codes"])
        row.pub_decision_reason = row.eligibility_reason
        row.rejection_reason = row.eligibility_reason
    return decision


def publication_block(row, *, staff_explicit_approval: bool = False):
    if getattr(row, "status", None) in {HOLD, EXCLUDED}:
        return getattr(row, "eligibility_reason", None) or "Application eligibility needs confirmation"
    decision = assess(row)
    if decision["bucket"] == "excluded":
        return ", ".join(decision["reason_codes"]) or "excluded"
    if not staff_explicit_approval and decision["bucket"] != "staged":
        return ", ".join(decision["reason_codes"])
    missing = []
    if hasattr(row, "degree_level") and not (getattr(row, "degree_level", None) or "").strip():
        missing.append("degree_level_unconfirmed")
    return ", ".join(missing) if missing else None
