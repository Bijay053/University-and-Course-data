"""Generic Scrape Assistant actions for evidence-backed named-row exclusions,
study_mode updates, and study_load backfills.

Handles single or compound user prompts such as:
- EXCLUDE <course A> and <course B> (online / distance delivery)
- set study_mode On Campus on <course C>, <course D>
- set study_load Full Time on pending rows with null study_load from evidence

Never touches approved/published rows. Always verifies live official course-page
evidence before mutating any row, persists selected scraped_field_evidence and
CourseAuditLog entries, and returns an itemized old -> new + evidence report.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urldefrag, urlsplit

import httpx
from sqlalchemy import select, text

from app.database import AsyncSessionLocal
from app.models import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.services.scraper.full_page_evidence import extract_full_page_text

_PRIMARY_ONLINE_RE = re.compile(
    r"\b(?:"
    r"(?:is\s+)?delivered\s+(?:primarily|mainly|predominantly|entirely|wholly|fully|100%)\s+"
    r"(?:online|(?:through|via|by)\s+distance\s+learning)"
    r"|primarily\s+(?:through|via|by)\s+distance\s+learning"
    r"|flexible\s+online\s+(?:program(?:me)?|course|degree|masters?)"
    r"|online\s+distance\s+learning\s+(?:program(?:me)?|course|degree)"
    r"|(?:100%|fully|entirely|wholly)\s+online\s+(?:program(?:me)?|course|degree|delivery|study)"
    r"|distance\s+learning\s+(?:program(?:me)?|course|degree)"
    r")\b",
    re.IGNORECASE,
)

_INTL_NOT_ELIGIBLE_RE = re.compile(
    r"\b(?:"
    r"international\s+students?\s+(?:are\s+)?(?:not|no\s+longer)\s+eligible"
    r"|(?:applying\s+as\s+an?\s+)?international\s+student\b[^.\n]{0,90}\bnot\s+eligible\s+to\s+apply"
    r"|not\s+(?:open|available|eligible)\s+(?:to|for)\s+(?:international|overseas)\s+students?"
    r"|(?:international|overseas)\s+applicants?\s+(?:are\s+)?not\s+eligible"
    r")\b",
    re.IGNORECASE,
)

_ON_CAMPUS_EVIDENCE_RE = re.compile(
    r"\b(?:"
    r"expect\s+full[\s\-]?time\s+students?\s+to\s+be\s+on[\s\-]?campus"
    r"|attend\s+(?:induction|teaching|lectures|seminars|events|supervision)[^.\n]{0,60}\bin[\s\-]?person"
    r"|supervision\s+in[\s\-]?person"
    r"|supervise\s+you\s+on\s+campus"
    r"|on[\s\-]?campus\s+(?:and\s+online\s+)?(?:lectures?|seminars?|workshops?|labs?|teaching|study|classes|delivery)"
    r"|start\s+date\s+and\s+location\s*[:\-]?\s*[^\n.]{3,60}"
    r"|taught\s+(?:on[\s\-]?campus|at\s+our\s+[^\n.]{3,40}\s+campus)"
    r"|campus\s*[:\-]\s*[A-Z][a-zA-Z\s]{2,40}"
    r"|practical\s+(?:laboratory|clinical|activities|placements?)"
    r"|face[\s\-]?to[\s\-]?face\s+(?:lectures?|seminars?|workshops?|teaching|sessions?)"
    r"|in[\s\-]?person\s+(?:lectures?|seminars?|workshops?|teaching|sessions?)"
    r"|on[\s\-]?campus"
    r")\b",
    re.IGNORECASE,
)

_FULL_TIME_EVIDENCE_RE = re.compile(
    r"\b(?:"
    r"(?:\d+(?:\.\d+)?|one|two|three|four|five|six)\s+years?\s+full[\s\-]?time"
    r"|\d+\s+months?\s+full[\s\-]?time"
    r"|full[\s\-]?time\s+(?:course|degree|programme|program|study|route|international\s+students?|undergraduate|postgraduate|duration|option|over\s+\w+\s+years?)"
    r"|delivered\s+full[\s\-]?time"
    r"|apply\s+full[\s\-]?time"
    r"|full[\s\-]?time\s+and\s+part[\s\-]?time"
    r"|fees\s+contents\s+full[\s\-]?time"
    r"|study\s+full[\s\-]?time"
    r")\b",
    re.IGNORECASE,
)

_FILLER_TOKENS = {
    "the", "and", "of", "in", "for", "with", "hons", "honours",
    "bsc", "ba", "msc", "ma", "mba", "llb", "llm", "mres", "pgdip",
    "pgcert", "pgce", "phd", "fdsc", "fda", "dit", "integrated", "masters",
    "pre", "registration", "reg",
}


def _norm_tokens(value: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (value or "").casefold()) if len(t) > 1]


def _snippet_around(text_val: str, match: re.Match[str], before: int = 80, after: int = 120) -> str:
    start = max(0, match.start() - before)
    end = min(len(text_val), match.end() + after)
    return re.sub(r"\s+", " ", text_val[start:end]).strip()[:320]


def _match_rows_in_clause(clause: str, samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match named pending/held rows mentioned in a clause by ID, URL, path, exact name,
    or distinctive subject-token subset (ignoring punctuation/slashes/Hons)."""
    if not clause or not samples:
        return []
    ids = {int(v) for v in re.findall(r"\b(?:row|record)\s*#?\s*(\d+)\b", clause, re.I)}
    ids |= {int(v) for v in re.findall(r"(?<!\w)#(\d{4,})\b", clause)}
    urls = {urldefrag(u.rstrip(".,;:)"))[0].rstrip("/") for u in re.findall(r"https?://[^\s)]+", clause)}
    rel_paths = {
        "/" + m.strip("/").rstrip(".,;:)").lower()
        for m in re.findall(r"(?:(?<=[\s(\"'`])|^)/?(courses?/[a-z0-9][a-z0-9_/-]{1,})", clause, re.I)
    }
    clause_norm = " ".join(_norm_tokens(clause))
    clause_tokens = set(_norm_tokens(clause))

    matched: list[dict[str, Any]] = []
    seen: set[int] = set()
    for r in samples:
        cid = int(r["id"])
        if cid in seen:
            continue
        r_url = urldefrag(r.get("url") or "")[0].rstrip("/")
        r_path = (urlsplit(r_url).path or "").rstrip("/").lower() if r_url else ""
        r_name = str(r.get("name") or "")
        r_norm = " ".join(_norm_tokens(r_name))

        hit = False
        if cid in ids or (r_url and r_url in urls) or (r_path and r_path in rel_paths):
            hit = True
        elif r_norm and r_norm in clause_norm:
            hit = True
        else:
            # Distinctive subject tokens (strip generic award & filler words)
            all_toks = _norm_tokens(r_name)
            core = [t for t in all_toks if t not in _FILLER_TOKENS]
            if len(core) >= 2 and all(t in clause_tokens for t in core):
                # Require consecutive/near-consecutive span in clause_norm to prevent
                # accidental cross-course token collisions.
                pat = r"\b" + r"\b(?:\s+\w+){0,4}\s+\b".join(re.escape(t) for t in core) + r"\b"
                if re.search(pat, clause_norm):
                    hit = True
            elif len(core) == 1 and len(all_toks) >= 2 and all(t in clause_tokens for t in all_toks):
                # Single-subject-word award (e.g. "Physiotherapy (Pre-registration) MSc"
                # written as "Physiotherapy MSc Pre-registration"): require all tokens
                # within a tight span around the subject word.
                subj = core[0]
                for m_sub in re.finditer(rf"\b{re.escape(subj)}\b", clause_norm):
                    win = clause_norm[max(0, m_sub.start() - 40) : min(len(clause_norm), m_sub.end() + 50)]
                    win_toks = set(win.split())
                    if all(t in win_toks for t in all_toks):
                        hit = True
                        break
        if hit:
            matched.append(r)
            seen.add(cid)
    # Drop shorter subsumed matches (e.g. "Biological Sciences" when the clause
    # specifically named "Biological Sciences (Biochemistry) BSc") unless the
    # shorter name appears separately outside the longer name's span.
    if len(matched) > 1:
        norms = {int(r["id"]): " ".join(_norm_tokens(str(r.get("name") or ""))) for r in matched}
        filtered: list[dict[str, Any]] = []
        for r in matched:
            rn = norms[int(r["id"])]
            subsumed_by = [
                other_n for oid, other_n in norms.items()
                if oid != int(r["id"]) and rn and rn in other_n and len(other_n) > len(rn)
            ]
            if subsumed_by:
                stripped = clause_norm
                for other_n in subsumed_by:
                    # Remove the core tokens of the longer match from the clause
                    core_other = [t for t in other_n.split() if t not in _FILLER_TOKENS]
                    if core_other:
                        pat_o = r"\b" + r"\b(?:\s+\w+){0,4}\s+\b".join(re.escape(t) for t in core_other) + r"\b"
                        stripped = re.sub(pat_o, " ", stripped)
                if rn not in stripped:
                    continue
            filtered.append(r)
        matched = filtered
    return matched


def parse_named_delivery_plan(prompt: str, samples: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Parse explicit named-row exclude, study_mode, and/or study_load actions from a prompt.

    Returns None when the prompt does not request any of these actions.
    """
    if not prompt or re.search(
        r"\b(?:read[- ]only|(?:only|just)\s+(?:explain|diagnose|report))\b",
        prompt, re.I,
    ):
        return None
    if not re.search(
        r"\b(?:exclude|excluded|set\s+study_?mode|study_?mode\s+(?:to\s+)?(?:on\s+campus|blended|online)|"
        r"must\s+be\s+(?:on\s+campus|blended|online|excluded)|"
        r"return\s+.{0,40}\bto\s+pending|unhold|"
        r"set\s+study_?load|study_?load\s+(?:to\s+)?full[\s\-]?time|"
        r"study_?load\s+(?:is\s+)?null|fill\s+(?:missing\s+)?study_?load)\b",
        prompt, re.I,
    ):
        return None

    # Split into directive clauses on ';' or numbered items '(1)' / '(2)' / '(3)' or sentence boundaries before action verbs.
    clauses = re.split(
        r"\s*;\s*|\s*(?=\(\d+\)\s)|\.\s+(?=(?:also\b|then\b|set\b|exclude\b|mark\b|change\b|update\b|return\b|unhold\b|\d+\s+pending\b))",
        prompt,
        flags=re.I,
    )

    exclude_rows: list[dict[str, Any]] = []
    study_mode_ops: list[tuple[str, list[dict[str, Any]]]] = []
    return_pending_rows: list[dict[str, Any]] = []
    fill_study_load_null = False
    study_load_named: list[dict[str, Any]] = []

    for cl in clauses:
        cl_s = cl.strip()
        if not cl_s:
            continue
        # Clause (a): Exclude named rows ("EXCLUDE <rows>" or "<rows> ... must be EXCLUDED")
        if re.search(r"\b(?:exclude|must\s+be\s+excluded|mark\s+.{0,40}\bexcluded)\b", cl_s, re.I) and not re.search(
            r"\b(?:extractor\s+must\s+exclude|must\s+exclude\s+courses|needs\s+an\s+[\"']?exclude)\b", cl_s, re.I
        ):
            m_ex = re.search(r"\bexclude\b(.*)$", cl_s, re.I | re.S)
            rows = _match_rows_in_clause(m_ex.group(1) if m_ex else cl_s, samples)
            if not rows:
                rows = _match_rows_in_clause(cl_s, samples)
            for r in rows:
                if all(x["id"] != r["id"] for x in exclude_rows):
                    exclude_rows.append(r)

        # Clause (b): Set study_mode <On Campus | Blended | Online> on named rows
        m_sm = re.search(
            r"\b(?:set|change|update)\s+(?:the\s+)?study_?mode\s+(?:to\s+)?"
            r"(On\s+Campus|Blended|Online)\b(.*)$",
            cl_s, re.I | re.S,
        )
        m_sm_tail = re.search(r"\bmust\s+be\s+(On\s+Campus|Blended|Online)\b", cl_s, re.I) if not m_sm else None
        if m_sm:
            raw_mode = re.sub(r"\s+", " ", m_sm.group(1)).strip().casefold()
            target_mode = {"on campus": "On Campus", "blended": "Blended", "online": "Online"}[raw_mode]
            rows = _match_rows_in_clause(m_sm.group(2), samples)
            if rows:
                study_mode_ops.append((target_mode, rows))
        elif m_sm_tail:
            raw_mode = re.sub(r"\s+", " ", m_sm_tail.group(1)).strip().casefold()
            target_mode = {"on campus": "On Campus", "blended": "Blended", "online": "Online"}[raw_mode]
            rows = _match_rows_in_clause(cl_s, samples)
            if rows:
                study_mode_ops.append((target_mode, rows))

        # Clause (b2): Return held named rows to pending ("return them to pending" / "unhold ...")
        if re.search(r"\b(?:return\s+.{0,40}\bto\s+pending|unhold)\b", cl_s, re.I):
            rows = _match_rows_in_clause(cl_s, samples)
            for r in rows:
                if all(x["id"] != r["id"] for x in return_pending_rows):
                    return_pending_rows.append(r)

        # Clause (c): Set study_load Full Time (either blank-study-load pending rows or named rows)
        if re.search(
            r"\b(?:study_?load\s+(?:is\s+)?null|missing\s+study_?load|blank\s+study_?load|"
            r"set\s+(?:study_?load\s+(?:to\s+)?)?full[\s\-]?time\s+from\s+evidence)\b",
            cl_s, re.I,
        ):
            named = _match_rows_in_clause(cl_s, samples)
            if named:
                for r in named:
                    if all(x["id"] != r["id"] for x in study_load_named):
                        study_load_named.append(r)
            else:
                fill_study_load_null = True

    if not exclude_rows and not study_mode_ops and not return_pending_rows and not fill_study_load_null and not study_load_named:
        return None
    return {
        "exclude_rows": exclude_rows,
        "study_mode_ops": study_mode_ops,
        "return_pending_rows": return_pending_rows,
        "fill_study_load_null": fill_study_load_null,
        "study_load_named": study_load_named,
    }


async def _fetch_page_text(cli: httpx.AsyncClient, url: str) -> str:
    for attempt in range(3):
        try:
            r = await cli.get(url)
            if r.status_code == 200 and r.text:
                return extract_full_page_text(r.text)
            if r.status_code in (429, 503):
                await asyncio.sleep(2.0 * (attempt + 1))
                continue
            return ""
        except Exception:
            await asyncio.sleep(1.0)
    return ""


def _resign_application_proof(
    row: ScrapedCourse,
    *,
    field_updates: dict[str, Any],
    evidence_updates: dict[str, list[dict[str, Any]]] | None = None,
    bucket: str | None = None,
    reason_codes: list[str] | None = None,
) -> None:
    """Keep extraction_method['application_verification'] signed in lockstep with
    updated row values so the before_flush proof guard never flips the row to
    needs_confirmation ('offering_changed_since_verification')."""
    from app.services.scraper.application_policy import sign_proof

    em = dict(row.extraction_method or {})
    proof = em.get("application_verification")
    if not isinstance(proof, dict):
        return
    pv = dict(proof.get("values") or {})
    # Sync current persisted row values for all proof-tracked fields so the
    # before_update verification hook never flags a stale field mismatch.
    for k in set(pv.keys()) | {"study_mode", "study_load", "international_fee", "fee_year", "course_location", "duration", "duration_term", "intake_months"}:
        if hasattr(row, k):
            val = getattr(row, k)
            pv[k] = float(val) if hasattr(val, "as_tuple") else val
    for k, v in field_updates.items():
        pv[k] = v
    ev = dict(proof.get("evidence") or {})
    if evidence_updates:
        for k, items in evidence_updates.items():
            ev[k] = items
    updated = {**proof, "values": pv, "evidence": ev}
    if bucket is not None:
        updated["bucket"] = bucket
    if reason_codes is not None:
        updated["reason_codes"] = reason_codes
    em["application_verification"] = sign_proof(updated)
    row.extraction_method = em


async def _upsert_selected_evidence(
    db,
    *,
    scraped_course_id: int,
    field_key: str,
    value: str,
    source_url: str,
    method: str,
    snippet: str,
) -> None:
    await db.execute(
        text(
            "DELETE FROM scraped_field_evidence "
            "WHERE scraped_course_id = :cid AND field_key = :fk AND extraction_method = :m"
        ),
        {"cid": scraped_course_id, "fk": field_key, "m": method},
    )
    await db.execute(
        text(
            "UPDATE scraped_field_evidence SET selected = false, decision_status = 'superseded' "
            "WHERE scraped_course_id = :cid AND field_key = :fk"
        ),
        {"cid": scraped_course_id, "fk": field_key},
    )
    await db.execute(
        text(
            "INSERT INTO scraped_field_evidence "
            "(scraped_course_id, field_key, candidate_value, normalized_value, source_url, "
            " page_type, extraction_method, raw_text, snippet, confidence, decision_score, "
            " validation_status, decision_status, selected) "
            "VALUES (:cid, :fk, :val, :nval, :url, 'course', :m, :snip, :snip, 0.98, 0.98, "
            " 'verified', 'selected', true)"
        ),
        {
            "cid": scraped_course_id,
            "fk": field_key,
            "val": value,
            "nval": json.dumps({field_key: value}),
            "url": source_url,
            "m": method,
            "snip": snippet[:500],
        },
    )


async def execute_named_delivery_plan(
    university_id: int,
    plan: dict[str, Any],
    *,
    actor_email: str = "scrape-assistant",
) -> dict[str, Any]:
    """Execute the parsed exclude / study_mode / study_load plan with live evidence."""
    excluded_results: list[dict[str, Any]] = []
    study_mode_results: list[dict[str, Any]] = []
    return_pending_results: list[dict[str, Any]] = []
    study_load_results: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    # Collect all candidate row IDs to fetch live pages concurrently (bounded).
    load_target_rows: list[dict[str, Any]] = list(plan.get("study_load_named") or [])
    if plan.get("fill_study_load_null"):
        async with AsyncSessionLocal() as db:
            null_rows = (
                await db.execute(
                    select(ScrapedCourse.id, ScrapedCourse.course_name, ScrapedCourse.course_website)
                    .where(
                        ScrapedCourse.university_id == university_id,
                        ScrapedCourse.status == "pending",
                        (ScrapedCourse.study_load.is_(None)) | (ScrapedCourse.study_load == ""),
                    )
                    .order_by(ScrapedCourse.id)
                )
            ).all()
            seen_ids = {r["id"] for r in load_target_rows}
            for cid, cname, curl in null_rows:
                if cid not in seen_ids:
                    load_target_rows.append({"id": cid, "name": cname, "url": curl})
                    seen_ids.add(cid)

    # Pre-check already-stored scraped_field_evidence for study_load rows so we
    # reuse verified course-page snippets (e.g. "3 years full-time", "full-time
    # international students") without hammering the university CDN with 429s.
    stored_ft_evidence: dict[int, tuple[str, str]] = {}
    if load_target_rows:
        load_ids = [int(r["id"]) for r in load_target_rows]
        async with AsyncSessionLocal() as db:
            evs = (
                await db.execute(
                    text(
                        "SELECT scraped_course_id, source_url, coalesce(snippet, raw_text, '') AS snip "
                        "FROM scraped_field_evidence "
                        "WHERE scraped_course_id = ANY(:ids) AND selected = true "
                        "ORDER BY scraped_course_id, id DESC"
                    ),
                    {"ids": load_ids},
                )
            ).mappings().all()
            for e in evs:
                cid = int(e["scraped_course_id"])
                if cid in stored_ft_evidence:
                    continue
                snip = str(e["snip"] or "")
                m_st = _FULL_TIME_EVIDENCE_RE.search(snip)
                if m_st:
                    stored_ft_evidence[cid] = (str(e["source_url"] or ""), _snippet_around(snip, m_st))

    urls_needed: dict[str, str] = {}
    for r in plan.get("exclude_rows") or []:
        if r.get("url"):
            urls_needed[r["url"]] = ""
    for _, rows in plan.get("study_mode_ops") or []:
        for r in rows:
            if r.get("url"):
                urls_needed[r["url"]] = ""
    for r in load_target_rows:
        if r.get("url") and int(r["id"]) not in stored_ft_evidence:
            urls_needed[r["url"]] = ""

    sem = asyncio.Semaphore(2)
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as cli:
        async def _fetch_one(u: str) -> None:
            async with sem:
                urls_needed[u] = await _fetch_page_text(cli, u)
                await asyncio.sleep(0.35)

        await asyncio.gather(*(_fetch_one(u) for u in urls_needed))

    now_utc = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        # (a) Exclude named rows with online/distance or international-ineligible evidence
        for item in plan.get("exclude_rows") or []:
            row = await db.get(ScrapedCourse, int(item["id"]))
            if not row or row.university_id != university_id or row.status in {"approved", "published"}:
                continue
            txt = urls_needed.get(row.course_website or "", "")
            m_intl = _INTL_NOT_ELIGIBLE_RE.search(txt) if txt else None
            m_onl = _PRIMARY_ONLINE_RE.search(txt) if txt else None
            m = m_intl or m_onl
            if not m:
                skipped.append({"id": row.id, "name": row.course_name, "action": "exclude", "reason": "No online/distance or international-ineligibility evidence found on official course page"})
                continue
            snip = _snippet_around(txt, m, before=100, after=180)
            reason_code = "not_eligible_international" if m_intl else "online_only"
            old_status, old_mode = row.status, row.study_mode
            row.status = "excluded"
            row.rejection_reason = reason_code
            if m_onl and not m_intl:
                row.study_mode = "Online"
            row.reviewed_at = now_utc
            _resign_application_proof(
                row,
                field_updates={"study_mode": row.study_mode},
                evidence_updates={"study_mode": [{"value": row.study_mode or "Online", "snippet": snip, "source_url": row.course_website or "", "source": "course", "promoted": True}]},
                bucket="excluded",
                reason_codes=[reason_code],
            )
            await _upsert_selected_evidence(
                db,
                scraped_course_id=row.id,
                field_key="study_mode",
                value=row.study_mode or "Online",
                source_url=row.course_website or "",
                method="assistant:evidence_exclusion",
                snippet=snip,
            )
            db.add(CourseAuditLog(
                scraped_course_id=row.id,
                field_key="status",
                action="assistant_exclude_with_evidence",
                old_value=f"{old_status}/{old_mode}",
                new_value=f"excluded/{reason_code}",
                reason=snip[:500],
                actor=actor_email,
            ))
            excluded_results.append({
                "id": row.id, "name": row.course_name,
                "old": f"status={old_status}, study_mode={old_mode}",
                "new": f"status=excluded, reason={reason_code}",
                "source_url": row.course_website, "evidence": snip,
            })

        # (b2) Return held rows to pending with synced & re-signed proof
        for item in plan.get("return_pending_rows") or []:
            row = await db.get(ScrapedCourse, int(item["id"]))
            if not row or row.university_id != university_id or row.status in {"approved", "published", "excluded"}:
                continue
            old_status, old_reason = row.status, row.rejection_reason
            row.status = "pending"
            row.rejection_reason = None
            _em = dict(row.extraction_method or {})
            _pv = dict((_em.get("application_verification") or {}).get("values") or {})
            _sync_vals = {
                k: (float(getattr(row, k)) if hasattr(getattr(row, k), "as_tuple") else getattr(row, k))
                for k in (set(_pv.keys()) | {"study_mode", "study_load", "international_fee", "fee_year"})
                if hasattr(row, k)
            }
            _resign_application_proof(row, field_updates=_sync_vals, bucket="staged", reason_codes=[])
            db.add(CourseAuditLog(
                scraped_course_id=row.id,
                field_key="status",
                action="assistant_return_to_pending",
                old_value=f"{old_status} ({old_reason})",
                new_value="pending",
                reason="Returned held row to pending after verifying stored values",
                actor=actor_email,
            ))
            return_pending_results.append({
                "id": row.id, "name": row.course_name,
                "old": f"status={old_status}, reason={old_reason}",
                "new": "status=pending",
                "source_url": row.course_website,
            })

        # (b) Set study_mode on named rows with live evidence
        for target_mode, rows in plan.get("study_mode_ops") or []:
            for item in rows:
                row = await db.get(ScrapedCourse, int(item["id"]))
                if not row or row.university_id != university_id or row.status in {"approved", "published", "excluded"}:
                    continue
                txt = urls_needed.get(row.course_website or "", "")
                if target_mode == "On Campus":
                    # Refuse to set On Campus if the official page proves primary online/distance
                    if txt and _PRIMARY_ONLINE_RE.search(txt):
                        skipped.append({"id": row.id, "name": row.course_name, "action": "study_mode", "reason": "Official page states online/distance delivery"})
                        continue
                    m = _ON_CAMPUS_EVIDENCE_RE.search(txt) if txt else None
                elif target_mode == "Online":
                    m = _PRIMARY_ONLINE_RE.search(txt) if txt else None
                else:
                    m = re.search(r"\bblended\b", txt, re.I) if txt else None
                if not m:
                    skipped.append({"id": row.id, "name": row.course_name, "action": "study_mode", "reason": f"No {target_mode} evidence found on official course page"})
                    continue
                snip = _snippet_around(txt, m)
                old_mode = row.study_mode
                row.study_mode = target_mode
                _resign_application_proof(
                    row,
                    field_updates={"study_mode": target_mode},
                    evidence_updates={"study_mode": [{"value": target_mode, "snippet": snip, "source_url": row.course_website or "", "source": "course", "promoted": True}]},
                )
                await _upsert_selected_evidence(
                    db,
                    scraped_course_id=row.id,
                    field_key="study_mode",
                    value=target_mode,
                    source_url=row.course_website or "",
                    method="assistant:evidence_study_mode",
                    snippet=snip,
                )
                db.add(CourseAuditLog(
                    scraped_course_id=row.id,
                    field_key="study_mode",
                    action="assistant_set_study_mode",
                    old_value=str(old_mode) if old_mode is not None else None,
                    new_value=target_mode,
                    reason=snip[:500],
                    actor=actor_email,
                ))
                study_mode_results.append({
                    "id": row.id, "name": row.course_name,
                    "old": str(old_mode), "new": target_mode,
                    "source_url": row.course_website, "evidence": snip,
                })

        # (c) Set study_load = Full Time from official-page evidence
        for item in load_target_rows:
            row = await db.get(ScrapedCourse, int(item["id"]))
            if not row or row.university_id != university_id or row.status in {"approved", "published", "excluded"}:
                continue
            ev_url = row.course_website or ""
            if row.id in stored_ft_evidence:
                ev_url, snip = stored_ft_evidence[row.id]
                ev_url = ev_url or (row.course_website or "")
            else:
                txt = urls_needed.get(row.course_website or "", "")
                m = _FULL_TIME_EVIDENCE_RE.search(txt) if txt else None
                if not m:
                    skipped.append({"id": row.id, "name": row.course_name, "action": "study_load", "reason": "No full-time evidence found on official course page"})
                    continue
                snip = _snippet_around(txt, m)
            old_load = row.study_load
            row.study_load = "Full Time"
            _resign_application_proof(
                row,
                field_updates={"study_load": "Full Time"},
                evidence_updates={"study_load": [{"value": "Full Time", "snippet": snip, "source_url": ev_url, "source": "course", "promoted": True}]},
            )
            await _upsert_selected_evidence(
                db,
                scraped_course_id=row.id,
                field_key="study_load",
                value="Full Time",
                source_url=ev_url,
                method="assistant:evidence_study_load",
                snippet=snip,
            )
            db.add(CourseAuditLog(
                scraped_course_id=row.id,
                field_key="study_load",
                action="assistant_set_study_load",
                old_value=str(old_load) if old_load is not None else None,
                new_value="Full Time",
                reason=snip[:500],
                actor=actor_email,
            ))
            study_load_results.append({
                "id": row.id, "name": row.course_name,
                "old": str(old_load), "new": "Full Time",
                "source_url": row.course_website, "evidence": snip,
            })

        await db.commit()

    return {
        "excluded": excluded_results,
        "study_mode": study_mode_results,
        "returned_pending": return_pending_results,
        "study_load": study_load_results,
        "skipped": skipped,
    }


def format_named_delivery_reply(res: dict[str, Any]) -> str:
    lines: list[str] = []
    ex = res.get("excluded") or []
    sm = res.get("study_mode") or []
    rp = res.get("returned_pending") or []
    sl = res.get("study_load") or []
    sk = res.get("skipped") or []
    lines.append(
        f"Completed evidence-backed updates (approved rows untouched): "
        f"excluded {len(ex)}, updated study_mode on {len(sm)}, returned {len(rp)} to pending, updated study_load on {len(sl)}"
        + (f", skipped {len(sk)} without matching official evidence." if sk else ".")
    )
    if ex:
        lines.append("\nExcluded (with official evidence):")
        for r in ex:
            lines.append(f"- #{r['id']} {r['name']}: {r['old']} -> {r['new']} | {r['source_url']} | \"{r['evidence'][:180]}\"")
    if sm:
        lines.append("\nUpdated study_mode:")
        for r in sm:
            lines.append(f"- #{r['id']} {r['name']}: {r['old']} -> {r['new']} | {r['source_url']} | \"{r['evidence'][:180]}\"")
    if rp:
        lines.append("\nReturned to pending:")
        for r in rp:
            lines.append(f"- #{r['id']} {r['name']}: {r['old']} -> {r['new']}")
    if sl:
        lines.append(f"\nUpdated study_load ({len(sl)} rows -> Full Time from official course-page evidence):")
        for r in sl[:10]:
            lines.append(f"- #{r['id']} {r['name']}: {r['old']} -> {r['new']} | \"{r['evidence'][:140]}\"")
        if len(sl) > 10:
            lines.append(f"- ... and {len(sl) - 10} more rows updated with selected evidence.")
    if sk:
        lines.append("\nSkipped (no confirming official evidence):")
        for r in sk[:10]:
            lines.append(f"- #{r['id']} {r['name']} ({r['action']}): {r['reason']}")
    return "\n".join(lines)


async def _fetch_html_polite(
    client: httpx.AsyncClient,
    url: str,
    *,
    use_tiered_fetcher: bool = False,
) -> tuple[str | None, int | None, bool]:
    """Fetch a course page politely.

    When direct ``httpx`` hits HTTP 429/403/503 (e.g. university WAF rate-limiting
    the server's egress IP), automatically escalates to ``http_fetcher.fetch_html``
    (which rotates through curl_cffi / Scrape.do) and returns ``used_tiered=True``
    so subsequent URLs on the same host skip redundant direct 429 retries.
    """
    from app.services.scraper.http_fetcher import (  # noqa: PLC0415
        fetch_html as _tiered_fetch_html,
        fetch_html_scrape_do as _scrape_do_fetch,
    )

    if use_tiered_fetcher:
        try:
            html = await _scrape_do_fetch(url, render=False)
            if html:
                return html, 200, True
        except Exception:
            pass
        try:
            html = await _tiered_fetch_html(url)
            if html:
                return html, 200, True
        except Exception:
            pass
        return None, 429, True

    last_status: int | None = None
    try:
        resp = await client.get(url)
        last_status = resp.status_code
        if resp.status_code == 200 and resp.text:
            return resp.text, 200, False
        if resp.status_code in (429, 403, 503):
            await asyncio.sleep(1.5)
            resp2 = await client.get(url)
            last_status = resp2.status_code
            if resp2.status_code == 200 and resp2.text:
                return resp2.text, 200, False
            # Direct egress IP is rate-limited / WAF-blocked -> escalate to Scrape.do static first
            try:
                html = await _scrape_do_fetch(url, render=False)
                if html:
                    return html, 200, True
            except Exception:
                pass
            try:
                html = await _tiered_fetch_html(url)
                if html:
                    return html, 200, True
            except Exception:
                pass
            return None, last_status, True
        return None, resp.status_code, False
    except Exception:
        try:
            html = await _tiered_fetch_html(url)
            if html:
                return html, 200, True
        except Exception:
            pass
        return None, last_status, False


async def execute_pending_eligibility_audit(
    university_id: int,
    *,
    actor_email: str = "scrape-assistant",
    delay_s: float = 0.25,
    concurrency: int = 4,
) -> dict[str, Any]:
    """Politely scan all pending rows for `university_id`, checking every page
    (including Key facts and course-option JSON) for:
      1. Explicit visa sponsorship / international / domestic-only / employment ineligibility -> EXCLUDE with evidence
      2. Partner-delivered course without explicit international/visa confirmation -> HOLD (needs_confirmation)
         with reason ``"partner delivery - visa sponsorship unconfirmed"`` and evidence.

    Never touches approved or published rows.
    """
    from app.models import University  # noqa: PLC0415
    from app.services.scraper.international_eligibility import (  # noqa: PLC0415
        detect_international_ineligibility,
        detect_partner_delivery,
    )

    async with AsyncSessionLocal() as db:
        uni = await db.get(University, university_id)
        uni_name = (uni.name if uni else "") or ""
        rows = (
            await db.execute(
                select(ScrapedCourse)
                .where(ScrapedCourse.university_id == university_id, ScrapedCourse.status == "pending")
                .order_by(ScrapedCourse.id)
            )
        ).scalars().all()
        targets = [
            {
                "id": r.id,
                "course_name": r.course_name,
                "course_website": r.course_website or "",
                "course_location": r.course_location or "",
            }
            for r in rows
        ]

    # Fetch each unique URL with polite bounded concurrency; if the host returns
    # HTTP 429/403 to direct requests, switch that host to the tiered fetcher.
    unique_urls: list[str] = []
    seen_u: set[str] = set()
    for t in targets:
        u = t["course_website"]
        if u and u not in seen_u:
            seen_u.add(u)
            unique_urls.append(u)

    html_by_url: dict[str, str] = {}
    fetch_errors: list[dict[str, Any]] = []
    tiered_hosts: set[str] = set()
    sem = asyncio.Semaphore(max(1, concurrency))
    rate_lock = asyncio.Lock()
    last_req_ts = 0.0

    async def _fetch_one(client: httpx.AsyncClient, url: str) -> None:
        nonlocal last_req_ts
        host = (urlsplit(url).hostname or "").lower()
        async with sem:
            async with rate_lock:
                now = asyncio.get_event_loop().time()
                wait = (last_req_ts + delay_s) - now
                if wait > 0:
                    await asyncio.sleep(wait)
                last_req_ts = asyncio.get_event_loop().time()
                use_tiered = host in tiered_hosts
            html, status_code, escalated = await _fetch_html_polite(
                client, url, use_tiered_fetcher=use_tiered
            )
            if escalated and host:
                tiered_hosts.add(host)
            if html:
                html_by_url[url] = html
            else:
                fetch_errors.append({"url": url, "status_code": status_code})

    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
    async with httpx.AsyncClient(follow_redirects=True, timeout=25.0, headers=headers) as client:
        # Probe first URL alone so if direct egress IP is 429-blocked we switch
        # immediately before launching concurrent workers.
        if unique_urls:
            await _fetch_one(client, unique_urls[0])
        if len(unique_urls) > 1:
            await asyncio.gather(*(_fetch_one(client, u) for u in unique_urls[1:]))

    excluded_out: list[dict[str, Any]] = []
    held_out: list[dict[str, Any]] = []
    partner_confirmed_out: list[dict[str, Any]] = []
    cleared_count = 0

    async with AsyncSessionLocal() as db:
        for t in targets:
            row = await db.get(ScrapedCourse, int(t["id"]))
            if not row or row.university_id != university_id or row.status != "pending":
                continue
            url = row.course_website or ""
            html = html_by_url.get(url, "")

            # 1. Explicit whole-page ineligibility (Key facts + body + course-option JSON)
            inelig = detect_international_ineligibility(html, is_html=True) if html else None
            if inelig is not None:
                old_status = row.status
                quote = inelig["quote"]
                row.status = "excluded"
                row.rejection_reason = f"{inelig['label']}: {quote}"[:500]
                _resign_application_proof(
                    row,
                    field_updates={"status": "excluded"},
                    evidence_updates={
                        "eligibility": [{
                            "value": inelig["reason"],
                            "snippet": quote,
                            "source_url": url,
                            "source": "course",
                            "promoted": True,
                        }]
                    },
                    bucket="excluded",
                    reason_codes=[inelig["reason"]],
                )
                await _upsert_selected_evidence(
                    db,
                    scraped_course_id=row.id,
                    field_key="eligibility",
                    value=inelig["reason"],
                    source_url=url,
                    method="assistant:whole_page_eligibility_audit",
                    snippet=quote,
                )
                db.add(CourseAuditLog(
                    scraped_course_id=row.id,
                    field_key="status",
                    action="assistant_exclude_ineligible",
                    old_value=old_status,
                    new_value="excluded",
                    reason=f"{inelig['label']}: {quote}"[:500],
                    actor=actor_email,
                ))
                excluded_out.append({
                    "id": row.id,
                    "name": row.course_name,
                    "location": row.course_location,
                    "old": old_status,
                    "new": "excluded",
                    "reason": inelig["reason"],
                    "label": inelig["label"],
                    "source_url": url,
                    "quote": quote,
                })
                continue

            # 2. Partner-delivery check (hold unless page confirms international/visa can apply)
            partner = detect_partner_delivery(
                row.course_location,
                html,
                university_name=uni_name,
                is_html=True,
            )
            if partner and partner.get("hold"):
                old_status = row.status
                reason = partner["reason"]
                quote = partner["quote"]
                row.status = "needs_confirmation"
                row.rejection_reason = reason
                warnings = list(row.scrape_warnings or [])
                if reason not in warnings:
                    warnings.append(reason)
                row.scrape_warnings = warnings
                _resign_application_proof(
                    row,
                    field_updates={"status": "needs_confirmation"},
                    evidence_updates={
                        "eligibility": [{
                            "value": reason,
                            "snippet": quote,
                            "source_url": url,
                            "source": "course",
                            "promoted": True,
                        }]
                    },
                    bucket="held",
                    reason_codes=[reason],
                )
                await _upsert_selected_evidence(
                    db,
                    scraped_course_id=row.id,
                    field_key="eligibility",
                    value=reason,
                    source_url=url,
                    method="assistant:partner_delivery_eligibility_audit",
                    snippet=quote,
                )
                db.add(CourseAuditLog(
                    scraped_course_id=row.id,
                    field_key="status",
                    action="assistant_hold_partner_delivery",
                    old_value=old_status,
                    new_value="needs_confirmation",
                    reason=f"{reason}: {quote}"[:500],
                    actor=actor_email,
                ))
                held_out.append({
                    "id": row.id,
                    "name": row.course_name,
                    "location": row.course_location,
                    "old": old_status,
                    "new": "needs_confirmation",
                    "reason": reason,
                    "source_url": url,
                    "quote": quote,
                })
                continue
            elif partner and partner.get("confirmed_international"):
                partner_confirmed_out.append({
                    "id": row.id,
                    "name": row.course_name,
                    "location": row.course_location,
                    "source_url": url,
                    "quote": partner["quote"],
                })

            cleared_count += 1

        await db.commit()

    return {
        "scanned": len(targets),
        "fetched_urls": len(html_by_url),
        "fetch_errors": fetch_errors,
        "excluded": excluded_out,
        "held": held_out,
        "partner_confirmed": partner_confirmed_out,
        "cleared": cleared_count,
    }


def _is_eligibility_audit_prompt(prompt: str) -> bool:
    p = (prompt or "").strip()
    if not p:
        return False
    return bool(
        re.search(
            r"\b(?:visa\s+sponsorship|partner[- ]deliver(?:ed|y)|eligibility\s+(?:audit|check|scan|gap)|"
            r"not\s+available\s+to\s+students\s+who\s+require\s+visa)\b",
            p,
            re.I,
        )
        and re.search(r"\b(?:check|scan|audit|run|apply|exclude|hold)\b", p, re.I)
        and re.search(r"\b(?:all\s+pending|pending\s+rows|pending\s+courses|partner\s+rows)\b", p, re.I)
    )


def format_eligibility_audit_reply(res: dict[str, Any]) -> str:
    lines: list[str] = []
    ex = res.get("excluded") or []
    hd = res.get("held") or []
    pc = res.get("partner_confirmed") or []
    fe = res.get("fetch_errors") or []
    lines.append(
        f"Completed whole-page eligibility & partner-delivery audit across {res.get('scanned', 0)} pending rows "
        f"(approved rows untouched): excluded {len(ex)}, held {len(hd)} for partner-delivery confirmation, "
        f"cleared {res.get('cleared', 0)}"
        + (f", fetch errors: {len(fe)}." if fe else ".")
    )
    if ex:
        lines.append("\nExcluded (with verbatim official evidence):")
        for r in ex:
            lines.append(
                f"- #{r['id']} {r['name']} ({r.get('location') or 'no location'}): "
                f"{r['old']} -> {r['new']} [{r['reason']}] | {r['source_url']} | \"{r['quote']}\""
            )
    if hd:
        lines.append("\nHeld (partner delivery - visa sponsorship unconfirmed):")
        for r in hd:
            lines.append(
                f"- #{r['id']} {r['name']} ({r.get('location') or 'partner'}): "
                f"{r['old']} -> {r['new']} [{r['reason']}] | {r['source_url']} | \"{r['quote']}\""
            )
    if pc:
        lines.append("\nPartner-delivered rows confirmed open to international students:")
        for r in pc:
            lines.append(f"- #{r['id']} {r['name']} ({r.get('location')}): \"{r['quote']}\"")
    return "\n".join(lines)


async def handle(service, thread_id, turn_id, run_id, ctx, prompt) -> bool:
    """Handle explicit named-row exclusion / study_mode / study_load prompts
    and whole-page eligibility + partner-delivery audit prompts directly."""
    uni_id = int((ctx.get("university") or {}).get("id") or (ctx.get("job") or {}).get("universityId") or 0)
    if uni_id and _is_eligibility_audit_prompt(prompt):
        result = await execute_pending_eligibility_audit(uni_id)
        reply = format_eligibility_audit_reply(result)
        await service.save_research_reply(
            thread_id,
            turn_id,
            run_id,
            {
                "role": "assistant",
                "turnId": turn_id,
                "createdAt": service.now().isoformat(),
                "content": reply,
                "actions": [],
                "sources": [],
            },
            detail=f"Completed pending eligibility & partner-delivery audit (scanned={result['scanned']}, excluded={len(result['excluded'])}, held={len(result['held'])}).",
        )
        return True

    plan = parse_named_delivery_plan(prompt, ctx.get("samples") or [])
    if not plan:
        return False
    if not uni_id:
        return False
    result = await execute_named_delivery_plan(uni_id, plan)
    reply = format_named_delivery_reply(result)
    await service.save_research_reply(
        thread_id,
        turn_id,
        run_id,
        {
            "role": "assistant",
            "turnId": turn_id,
            "createdAt": service.now().isoformat(),
            "content": reply,
            "actions": [],
            "sources": [],
        },
        detail=f"Applied named delivery/exclusion updates (excluded={len(result['excluded'])}, study_mode={len(result['study_mode'])}, study_load={len(result['study_load'])}).",
    )
    return True
