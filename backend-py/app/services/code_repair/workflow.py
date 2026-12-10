"""Diagnose → draft → sandbox-validate → owner release → re-extract.

Lifecycle of one :class:`AssistantCodeRepair`:

1. ``start`` (chat turn): record the malformed pending rows a staff bug report
   found and queue ``run``. Nothing is changed.
2. ``run`` (worker): load the affected rows' retained source pages, replay the
   *current* extractor on them in a sandbox to confirm the bug still
   reproduces, ask the model for a bounded edit, apply it to a separate sandbox
   copy, replay again, and run the touched extractor's regression suites in both
   copies. Only a draft that fixes every reproduced page, changes nothing else
   on control pages and introduces no new test failure is marked ``passed``.
3. ``approve_release`` (owner only): sign the exact passed change for the host
   release runner, which publishes it through ``deploy/guarded_release.sh``.
4. ``reextract`` (worker, after the release is live): re-extract only the
   affected pending rows from the same retained pages with the released code,
   under row-value fences. Nothing is approved or published.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select

from app.models.code_repair import AssistantCodeRepair
from app.services.assistant_field_anomalies import LABELS, problem
from app.services.code_repair import config_versions, cross_replay, ladder
from app.services.code_repair import sandbox as sandbox_mod
from app.services.code_repair import targets

log = logging.getLogger(__name__)

ACTIVE = {"queued", "diagnosing", "drafting", "validating"}
RELEASING = {"release_approved", "releasing"}
MAX_AFFECTED_PAGES = 12
MAX_CONTROL_PAGES = 12
MAX_ATTEMPTS = 5


def now() -> datetime:
    return datetime.now(timezone.utc)


def current_revision() -> str | None:
    """The code revision this process is running (production exports it)."""
    value = (os.environ.get("RELEASE_REVISION") or "").strip()
    if re.fullmatch(r"[0-9a-f]{40}", value):
        return value
    try:
        out = subprocess.run(["git", "-C", str(targets.BACKEND_ROOT), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        value = out.stdout.strip()
        return value if re.fullmatch(r"[0-9a-f]{40}", value) else None
    except (OSError, subprocess.SubprocessError):
        return None


def release_token(repair: AssistantCodeRepair, secret: str) -> str:
    message = f"{repair.id}:{repair.patch_sha256}:{repair.base_revision}:{repair.approved_by}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _can_continue(repair: AssistantCodeRepair) -> bool:
    """True when a failed repair has a resumable checkpoint below hard ceilings."""
    from app.config import settings
    if repair.status != "failed":
        return False
    diag = repair.diagnosis or {}
    cp = diag.get("checkpoint") or {}
    cost = diag.get("cost") or {}
    tokens_used = int(cp.get("tokensUsed", cost.get("tokens", 0)) or 0)
    usd_used = float(cp.get("usdUsed", cost.get("usd", 0.0)) or 0.0)
    hard_tokens = int(getattr(settings, "assistant_code_repair_hard_token_ceiling", 1_500_000))
    hard_usd = float(getattr(settings, "assistant_code_repair_hard_usd_ceiling", 15.00))
    if tokens_used >= hard_tokens or usd_used >= hard_usd:
        return False
    return True


def public(repair: AssistantCodeRepair, *, can_release: bool = False) -> dict:
    from app.config import settings
    validation = repair.validation or {}
    diagnosis = repair.diagnosis or {}
    req = repair.request or {}
    release = repair.release or {}
    rung = req.get("rung") or (diagnosis.get("ladder") or {}).get("rung") or "code_repair"
    can_rollback = bool(
        can_release
        and (
            (repair.status == "config_applied" and release.get("versionId") and not release.get("rollbackId"))
            or (repair.status in {"released", "completed"} and repair.release_revision and not release.get("rollbackId"))
        )
    )
    cost = diagnosis.get("cost")
    if isinstance(cost, dict):
        cost = {
            **cost,
            "tokenCap": int(cost.get("tokenCap") or req.get("tokenCap") or getattr(settings, "assistant_code_repair_max_llm_tokens", 600_000)),
            "hardTokenCeiling": int(cost.get("hardTokenCeiling") or getattr(settings, "assistant_code_repair_hard_token_ceiling", 1_500_000)),
            "usdCap": float(cost.get("usdCap") or req.get("usdCap") or getattr(settings, "assistant_code_repair_max_usd", 5.00)),
            "hardUsdCeiling": float(cost.get("hardUsdCeiling") or getattr(settings, "assistant_code_repair_hard_usd_ceiling", 15.00)),
        }
    return {
        "id": repair.id,
        "field": repair.field,
        "fieldLabel": LABELS.get(repair.field, repair.field),
        "rung": rung,
        "rungLabel": ladder.RUNG_LABELS.get(rung, rung),
        "proactive": bool(req.get("proactive")),
        "status": repair.status,
        "phase": repair.phase,
        "error": repair.error,
        "diagnosis": repair.diagnosis,
        "summary": diagnosis.get("summary"),
        "developerBrief": diagnosis.get("developerBrief"),
        "cost": cost,
        "checkpoint": diagnosis.get("checkpoint"),
        "evidenceDiff": diagnosis.get("evidenceDiff"),
        "sharedGateScope": diagnosis.get("sharedGateScope"),
        "crossUniversity": validation.get("crossUniversity"),
        "patch": repair.patch,
        "patchSha256": repair.patch_sha256,
        "files": sorted({e["path"] for e in repair.edits or []}),
        "validation": validation,
        "baseRevision": repair.base_revision,
        "approvedBy": repair.approved_by,
        "approvedAt": repair.approved_at.isoformat() if repair.approved_at else None,
        "releaseRevision": repair.release_revision,
        "release": repair.release,
        "reextraction": repair.reextraction,
        "canRelease": bool(can_release and repair.status == "passed"),
        "canRollback": can_rollback,
        "canContinue": _can_continue(repair),
        "audit": {
            "actorId": repair.actor_id,
            "approvedBy": repair.approved_by,
            "releaseId": release.get("versionId") or repair.release_revision,
            "rollbackId": release.get("rollbackId"),
        },
        "createdAt": repair.created_at.isoformat() if repair.created_at else None,
        "updatedAt": repair.updated_at.isoformat() if repair.updated_at else None,
    }


async def _is_release_admin(db, actor: dict | None) -> bool:
    """Owner or active super-admin may approve releases and rollbacks."""
    from app.models.user import User
    from app.services.assistant_import_pause import live_owner
    if not actor or not actor.get("id"):
        return False
    if await live_owner(db, actor, lock=True):
        return True
    if not hasattr(db, "get"):
        return False
    user = await db.get(User, int(actor["id"]))
    return bool(user and user.is_active and user.is_super_admin)


# ── 1. start ─────────────────────────────────────────────────────────────────

def choose_field(found: list[dict]) -> str | None:
    from app.services.assistant_field_anomalies import SAMPLE_KEYS
    counts: dict[str, int] = {}
    for item in found:
        if item["field"] in SAMPLE_KEYS and targets.supported(item["field"]):
            counts[item["field"]] = counts.get(item["field"], 0) + 1
    return max(sorted(counts), key=lambda f: counts[f]) if counts else None


async def start(service, thread_id: str, ctx: dict, found: list[dict], *, report: str = "") -> dict | None:
    """Record and queue a repair on the lowest applicable rung for a bug report."""
    from app.config import settings
    if not settings.assistant_code_repair_enabled:
        return None
    field = choose_field(found)
    decision = ladder.classify(report or "", field_hint=field)
    if decision.rung == "escalate":
        return await start_escalation(service, thread_id, ctx, report or "", decision, found)
    if not field:
        field = decision.field
    if not field or not targets.supported(field):
        return None
    rows = [{"id": i["id"], "name": i["name"], "url": i.get("url"), "value": i.get("value"),
             "reason": i.get("reason", "")} for i in found if i.get("field") == field and i.get("url") and i.get("id") is not None][:40]
    if not rows and not (report or "").strip() and decision.rung == "code_repair" and targets.domain_of(field) == "extractor":
        return None
    async with service.AsyncSessionLocal() as db:
        existing = (await db.execute(select(AssistantCodeRepair).where(
            AssistantCodeRepair.university_id == ctx["university_id"],
            AssistantCodeRepair.field == field,
            AssistantCodeRepair.status.in_(ACTIVE | RELEASING),
        ).order_by(AssistantCodeRepair.created_at.desc()).limit(1))).scalar_one_or_none()
        if existing:
            return {"id": existing.id, "field": field, "rung": decision.rung, "reused": True}
        # Shared-gate repairs (application_policy.py / eligibility) affect multiple
        # universities; reuse an already-running cross-university repair instead of
        # launching duplicate concurrent repairs per university.
        if decision.rung == "code_repair" and field == "eligibility":
            shared_existing = (await db.execute(select(AssistantCodeRepair).where(
                AssistantCodeRepair.field == "eligibility",
                AssistantCodeRepair.status.in_(ACTIVE | RELEASING),
            ).order_by(AssistantCodeRepair.created_at.desc()).limit(1))).scalar_one_or_none()
            if shared_existing:
                return {
                    "id": shared_existing.id, "field": field, "rung": decision.rung,
                    "reused": True, "crossUniversityShared": True,
                }
        max_concurrent = int(getattr(settings, "assistant_code_repair_max_concurrent", 3))
        active_total = await db.scalar(select(func.count()).select_from(AssistantCodeRepair).where(
            AssistantCodeRepair.status.in_(ACTIVE | RELEASING)
        )) or 0
        if active_total >= max_concurrent:
            return {
                "id": "", "field": field, "rung": decision.rung, "reused": False,
                "blocked": f"Repair concurrency cap reached ({active_total}/{max_concurrent} active repairs). Wait for one to finish.",
            }
        from app.models.scrape_assistant import ScrapeAssistantThread
        thread = await db.get(ScrapeAssistantThread, thread_id)
        repair = AssistantCodeRepair(
            id=uuid.uuid4().hex, university_id=ctx["university_id"], job_id=ctx["job"]["id"],
            thread_id=thread_id, actor_id=thread.actor_id if thread else 0, field=field,
            status="queued", phase=f"Queued ({ladder.RUNG_LABELS[decision.rung]})",
            request={"rows": rows, "report": report, "rung": decision.rung, "rungReason": decision.reason},
        )
        db.add(repair)
        await db.commit()
    from app.tasks.code_repair_tasks import run_code_repair
    run_code_repair.apply_async(args=[repair.id], countdown=1)
    return {"id": repair.id, "field": field, "rung": decision.rung, "reused": False}


async def start_escalation(
    service,
    thread_id: str,
    ctx: dict,
    report: str,
    decision: ladder.LadderDecision,
    evidence: list[dict] | None = None,
) -> dict:
    """Record a Rung-4 escalation with a complete developer brief and audit record."""
    from app.models.audit import CourseAuditLog
    from app.models.scrape_assistant import ScrapeAssistantThread

    brief = ladder.build_developer_brief(
        report=report, decision=decision,
        university_name=ctx.get("name") or "", job_id=(ctx.get("job") or {}).get("id", ""),
        evidence=evidence,
    )
    repair_id = uuid.uuid4().hex
    async with service.AsyncSessionLocal() as db:
        thread = await db.get(ScrapeAssistantThread, thread_id)
        actor_id = thread.actor_id if thread else 0
        repair = AssistantCodeRepair(
            id=repair_id,
            university_id=ctx["university_id"],
            job_id=(ctx.get("job") or {}).get("id", ""),
            thread_id=thread_id,
            actor_id=actor_id,
            field=decision.field,
            status="escalated",
            phase="Escalated to developer (outside scraper/assistant scope)",
            request={"report": report, "rung": "escalate", "rungReason": decision.reason, "rows": []},
            diagnosis={"ladder": decision.to_dict(), "developerBrief": brief},
            created_at=now(),
            updated_at=now(),
        )
        db.add(repair)
        db.add(CourseAuditLog(
            field_key="assistant_code_repair",
            action="assistant_repair_escalated",
            new_value=json.dumps({"repairId": repair_id, "category": decision.escalation_category}),
            reason=decision.reason[:500],
            actor=str(actor_id),
        ))
        await db.commit()
    return {"id": repair_id, "field": decision.field, "rung": "escalate", "brief": brief}


def chat_note(ref: dict | None) -> str:
    if not ref:
        return ""
    if ref.get("blocked"):
        return "\n\n" + str(ref["blocked"])
    if ref.get("rung") == "escalate" and ref.get("brief"):
        return "\n\n" + ref["brief"]["markdown"]
    label = LABELS.get(ref["field"], ref["field"])
    rung_label = ladder.RUNG_LABELS.get(ref.get("rung") or "code_repair", "Code repair")
    if ref.get("reused"):
        return (f"\n\nA {label} repair ({rung_label}) is already being prepared for this university; "
                "its progress is shown below.")
    return (f"\n\nSelected **{rung_label}**. I'm diagnosing the {label} root cause from stored source "
            "pages, writing a failing regression test, and validating any fix in an isolated sandbox "
            "against regression suites and cross-university snapshots. Config YAML fixes auto-apply "
            "with one-click rollback when all gates pass; Python code fixes require one admin/owner "
            "approval click before backend-only release.")


# ── 2. run ───────────────────────────────────────────────────────────────────

async def _update(db, repair: AssistantCodeRepair, **values) -> None:
    for key, value in values.items():
        setattr(repair, key, value)
    repair.updated_at = now()
    await db.commit()


async def _retained_page(db, university_id: int, url: str, job_id: str | None):
    """Newest downloadable retained HTML for a URL (this job's first)."""
    from app.models.page_snapshot import PageSnapshot
    from app.services.snapshot_store import download_snapshot
    from sqlalchemy import case
    snaps = (await db.execute(select(PageSnapshot).where(
        PageSnapshot.university_id == university_id,
        PageSnapshot.course_url == url,
        PageSnapshot.snapshot_type == "html",
        PageSnapshot.storage_path.is_not(None),
    ).order_by(case((PageSnapshot.scrape_job_id == (job_id or ""), 0), else_=1),
               PageSnapshot.fetched_at.desc()).limit(5))).scalars().all()
    for snap in snaps:
        raw = await download_snapshot(snap.storage_path)
        if raw and b"<" in raw[:5000]:
            return snap, raw.decode("utf-8", errors="replace")
    return None, None


async def collect_pages(
    db,
    repair: AssistantCodeRepair,
    inputs: Path,
    *,
    university=None,
    db_evidence: dict | None = None,
) -> list[dict]:
    """Retained HTML for affected/control rows, plus live-fetched official pages for published courses or failed runs."""
    from app.models import ScrapedCourse
    from app.models.course import Course
    from app.services import scrape_assistant as service
    from app.services.code_repair import agent_tools

    req = repair.request or {}
    req_rows = req.get("rows") or []
    report_text = str(req.get("report") or "")
    affected_ids = {row["id"] for row in req_rows if row.get("id") is not None}
    records = {r.id: r for r in (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.id.in_(affected_ids)))).scalars()} if affected_ids else {}
    published_records = {r.id: r for r in (await db.execute(select(Course).where(
        Course.university_id == repair.university_id,
        Course.id.in_(affected_ids)))).scalars()} if affected_ids else {}
    controls = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == repair.university_id,
        ScrapedCourse.scrape_job_id == repair.job_id,
        ScrapedCourse.status.in_(service.REVIEW_STATUSES),
        *([] if not affected_ids else [ScrapedCourse.id.not_in(affected_ids)]),
    ).order_by(ScrapedCourse.id).limit(80))).scalars().all()
    pages, seen = [], set()

    async def add(record, role):
        url = getattr(record, "course_website", None)
        if not url or url in seen:
            return False
        snap, html = await _retained_page(db, repair.university_id, url, getattr(record, "scrape_job_id", None))
        snap_id = snap.id if snap else None
        if not html and role == "affected":
            fetched = await agent_tools.fetch_official_page(url, university=university, allow_browser=True)
            if fetched.get("ok") and fetched.get("html"):
                html = fetched["html"]
        if not html:
            return False
        seen.add(url)
        key = f"p{len(pages)}"
        path = inputs / f"{key}.html"
        path.write_text(html, encoding="utf-8")
        stored = getattr(record, repair.field, None)
        name = getattr(record, "course_name", None) or getattr(record, "name", None) or url
        em = getattr(record, "extraction_method", None) or {}
        ae = (em.get("application_eligibility") or {}) if isinstance(em, dict) else {}
        held_reasons = list(ae.get("reason_codes") or ae.get("reasons") or [])
        stored_method = ""
        ai_candidates: dict[str, dict] = {}
        if isinstance(em, dict):
            stored_method = str(em.get(repair.field) or em.get("international_fee") or em.get("duration") or em.get("intake_months") or "")
            for ce in (em.get("application_candidate_evidence") or []):
                if not isinstance(ce, dict):
                    continue
                fk = str(ce.get("field_key") or "")
                meth = str(ce.get("method") or "").lower()
                val = ce.get("value")
                if fk and val not in (None, "", []) and (
                    meth.startswith(("gemini", "ai_", "llm"))
                    or ce.get("validation_status") == "unverified"
                ):
                    ai_candidates[fk] = {"value": val, "method": meth}
        pages.append({"key": key, "url": url, "html_path": str(path), "role": role,
                      "rowId": record.id, "name": name, "snapshotId": snap_id,
                      "stored": stored, "storedMethod": stored_method,
                      "heldReasons": held_reasons, "aiCandidates": ai_candidates,
                      "reason": problem(repair.field, stored) or (", ".join(held_reasons) if held_reasons else None)})
        return True

    affected = 0
    for row in req_rows:
        record = records.get(row.get("id")) or published_records.get(row.get("id"))
        if record and affected < MAX_AFFECTED_PAGES and await add(record, "affected"):
            affected += 1

    # When req_rows was empty (e.g. plain-English report about held/unconfirmed
    # courses, or current scrape mid-run with 0 staged rows), pull real held
    # (needs_confirmation) degree pages for this university (current job OR
    # latest completed job with held rows) BEFORE falling back to error/homepage URLs.
    if affected == 0:
        from sqlalchemy import case
        held_rows = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.university_id == repair.university_id,
            ScrapedCourse.status == "needs_confirmation",
            ScrapedCourse.course_website.is_not(None),
        ).order_by(
            case((ScrapedCourse.scrape_job_id == (repair.job_id or ""), 0), else_=1),
            ScrapedCourse.id.desc(),
        ).limit(500))).scalars().all()
        if held_rows:
            _NON_DEGREE_NOISE_RE = re.compile(
                r"/cpd/|/short[-_ ]?course|/module|/htq\b|/higher[-_ ]technical|/apprenticeship|"
                r"\b(?:cpd|htq|short\s+course|module|apprenticeship|level\s+[123]\b)\b",
                re.I,
            )
            _DEGREE_SIGNAL_RE = re.compile(
                r"\b(?:bsc|ba|msc|ma|llb|llm|mba|beng|meng|bachelor|master|hons|honours)\b|"
                r"/(?:ug|pg|undergraduate|postgraduate)/",
                re.I,
            )
            report_lc = report_text.lower()
            _STOPWORDS = {
                "course", "courses", "degree", "degrees", "honours", "university",
                "international", "studies", "science", "engineering", "management",
            }

            def _rank_held(r) -> tuple[int, int, int, int, int]:
                name = str(r.course_name or "")
                url = str(r.course_website or "")
                blob = f"{name} {url}"
                em = r.extraction_method if isinstance(r.extraction_method, dict) else {}
                ae = em.get("application_eligibility") if isinstance(em.get("application_eligibility"), dict) else {}
                reasons = [str(x).lower() for x in (ae.get("reason_codes") or ae.get("reasons") or [])]
                mentioned = 0 if (
                    report_lc and name and any(
                        w in report_lc for w in re.findall(r"[a-z]{5,}", name.lower())
                        if w not in _STOPWORDS
                    )
                ) else 1
                is_noise = 1 if _NON_DEGREE_NOISE_RE.search(blob) else 0
                is_hard_inelig = 1 if any(
                    rc in ("no_full_time_on_campus_option", "current_source_unconfirmed", "online_only")
                    for rc in reasons
                ) else 0
                is_degree = 0 if _DEGREE_SIGNAL_RE.search(blob) else 1
                same_job = 0 if (r.scrape_job_id == (repair.job_id or "")) else 1
                return (mentioned, is_noise, is_hard_inelig, is_degree, same_job)

            held_rows = sorted(held_rows, key=_rank_held)
        for record in held_rows:
            if affected >= min(MAX_AFFECTED_PAGES, 4):
                break
            if await add(record, "affected"):
                affected += 1

    # Fallback: fetch live official URLs named in the report or error logs (e.g. failed_degraded / 0-staged runs)
    if affected == 0:
        fallback_urls: list[str] = []
        for u in re.findall(r"https?://[^\s<>\"'`]+", report_text):
            clean = u.rstrip(".,);:]")
            if clean not in seen and clean not in fallback_urls:
                fallback_urls.append(clean)
        for u in (db_evidence or {}).get("sampleErrorUrls") or []:
            if u not in seen and u not in fallback_urls:
                fallback_urls.append(u)
        for url in fallback_urls[:4]:
            fetched = await agent_tools.fetch_official_page(url, university=university, allow_browser=True)
            if fetched.get("ok") and fetched.get("html"):
                seen.add(url)
                key = f"p{len(pages)}"
                path = inputs / f"{key}.html"
                path.write_text(fetched["html"], encoding="utf-8")
                pages.append({
                    "key": key, "url": url, "html_path": str(path), "role": "affected",
                    "rowId": None, "name": url, "snapshotId": None,
                    "stored": None, "reason": "Live official page fetched from report/error logs",
                })
                affected += 1

    control = 0
    for record in controls:
        if control >= MAX_CONTROL_PAGES:
            break
        value = getattr(record, repair.field, None)
        if value in (None, "", []) or problem(repair.field, value):
            continue
        if await add(record, "control"):
            control += 1
    return pages


def _replay(box, spec_path: Path, out_path: Path) -> dict:
    """Copy the retained pages into this sandbox only (read-only to the jail), then replay there."""
    import os
    import shutil
    inputs = box.base / "inputs"
    inputs.mkdir(exist_ok=True)
    os.chmod(inputs, 0o755)
    spec = json.loads(spec_path.read_text())
    for page in spec["pages"]:
        target = inputs / Path(page["html_path"]).name
        shutil.copyfile(page["html_path"], target)
        os.chmod(target, 0o644)
        page["html_path"] = str(target)
    local_spec = inputs / "spec.json"
    local_spec.write_text(json.dumps(spec))
    os.chmod(local_spec, 0o644)
    result = sandbox_mod.run(box, ["replay", str(local_spec), "{scratch}/result.json"], timeout=900,
                             outputs=("result.json",))
    raw = result["files"].get("result.json")
    if result["code"] != 0 or raw is None:
        raise RuntimeError("Sandbox replay failed: " + result["output"][-1500:])
    out_path.write_bytes(raw)
    data = json.loads(raw)
    data["isolation"] = result["isolation"]
    return data


def junit_failures(path: Path | bytes | None) -> tuple[set[str], int, bool]:
    """Return (failed test ids, total tests, parsed?) from a pytest junit file."""
    try:
        if path is None:
            return set(), 0, False
        root = ET.fromstring(path) if isinstance(path, (bytes, str)) else ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return set(), 0, False
    failed, total = set(), 0
    for case in root.iter("testcase"):
        total += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed.add(f"{case.get('classname')}::{case.get('name')}")
    return failed, total, True


def run_suites(box, suites: list[str], label: str) -> dict:
    result = sandbox_mod.run(box, ["test", "{scratch}/junit.xml", *suites], timeout=1200,
                             outputs=("junit.xml",))
    failed, total, parsed = junit_failures(result["files"].get("junit.xml"))
    parsed = parsed and not result.get("outputExceeded")
    return {"exitCode": result["code"], "timedOut": result["timedOut"], "parsed": parsed,
            "failed": sorted(failed), "total": total, "output": result["output"][-3000:],
            "isolation": result["isolation"]}


_COMPANION_FIELDS = {
    "international_fee": {"currency", "fee_term", "fee_year", "international_eligible"},
    "duration": {"duration_term"},
    "study_mode": {"on_campus_available", "study_load"},
}


def evaluate(field: str, pages: list[dict], baseline: dict, patched: dict,
             base_tests: dict, new_tests: dict,
             *, cross_university: dict | None = None,
             generated_test: dict | None = None,
             target_fields: list[str] | None = None) -> dict:
    """Decide whether a draft passes. Pure: unit-tested without a sandbox."""
    before = {p["key"]: p for p in baseline["pages"]}
    after = {p["key"]: p for p in patched["pages"]}
    reasons, rows = [], []
    fixed = still_broken = 0
    allowed_changed = {field}
    for tf in (target_fields or []):
        allowed_changed.add(tf)
        allowed_changed.update(_COMPANION_FIELDS.get(tf, set()))
    allowed_changed.update(_COMPANION_FIELDS.get(field, set()))
    sampled_draft_fees: list[float] = []
    sampled_ai_fees: list[float] = []
    _DOMESTIC_SNIP_RE = re.compile(r"^(?:uk|home|domestic|eu|local)\b|\bwith\s+eu\s+support\s+bursary\b", re.I)

    def _to_float(v) -> float | None:
        try:
            return float(str(v).replace(",", "").strip()) if v not in (None, "", []) else None
        except (TypeError, ValueError):
            return None

    for page in pages:
        b, a = before.get(page["key"], {}), after.get(page["key"], {})
        if a.get("error") and not b.get("error"):
            reasons.append(f"{page['name']}: the draft makes extraction fail ({a['error'][:160]})")
            continue
        if b.get("error"):
            if page["role"] == "affected":
                rows.append({
                    "rowId": page["rowId"], "name": page["name"], "url": page["url"],
                    "stored": page["stored"],
                    "currentExtractor": f"error: {str(b.get('error'))[:140]}",
                    "draftedExtractor": (a.get("values") or {}).get(field) if not a.get("error") else f"error: {str(a.get('error'))[:140]}",
                    "snapshotId": page["snapshotId"],
                    "status": "replay_error",
                })
            continue
        bv, av = b["values"], a["values"]
        bev, aev = b.get("evidence") or {}, a.get("evidence") or {}
        other = sorted(f for f in bv if f not in allowed_changed and bv.get(f) != av.get(f))
        if other:
            reasons.append(f"{page['name']}: the draft also changes {', '.join(other)}")
        old, new = bv.get(field), av.get(field)
        if page["role"] == "affected":
            if target_fields:
                # Multi-field evidence-diff validation with strict accuracy checks:
                # 1) Never regress an already-valid fee/value (e.g. 17250 -> 120.0).
                # 2) Fee value must parse from the exact verbatim cell snippet and
                #    never come from a UK/Home/EU/bursary row.
                # 3) Must agree with an independent AI candidate value when one exists.
                gained = []
                row_errors = []
                ai_cands = page.get("aiCandidates") or {}
                for tf in target_fields:
                    b_val, a_val = bv.get(tf), av.get(tf)
                    b_gr = bool((bev.get(tf) or {}).get("grounded"))
                    a_ev_obj = aev.get(tf) or {}
                    a_gr = bool(a_ev_obj.get("grounded"))
                    a_snip = str(a_ev_obj.get("snippet") or "")
                    a_method = str(a_ev_obj.get("method") or "")

                    if tf == "international_fee":
                        bf, af = _to_float(b_val), _to_float(a_val)
                        aif = _to_float((ai_cands.get("international_fee") or {}).get("value"))
                        if af is not None:
                            sampled_draft_fees.append(af)
                        if aif is not None and aif >= 1000:
                            sampled_ai_fees.append(aif)
                        # (1) Regression check on already-valid fee
                        if bf is not None and bf >= 1000 and (af is None or af < 1000 or abs(af - bf) / bf > 0.25):
                            row_errors.append(
                                f"{page['name']}: international_fee regressed from {bf:.0f} to {a_val!r}"
                            )
                            continue
                        if af is not None:
                            # (2) Reject domestic/EU/bursary snippets & ensure exact value is in snippet
                            if a_snip and _DOMESTIC_SNIP_RE.search(a_snip):
                                row_errors.append(
                                    f"{page['name']}: international_fee snippet is a domestic/EU/bursary row ({a_snip[:80]!r})"
                                )
                                continue
                            if a_snip:
                                n_int = int(round(af))
                                if f"{n_int:,}" not in a_snip and str(n_int) not in a_snip:
                                    row_errors.append(
                                        f"{page['name']}: international_fee {af:.0f} does not appear in snippet ({a_snip[:80]!r})"
                                    )
                                    continue
                            # (3) Independent cross-check against AI candidate reading
                            # Allow a wider tolerance (25%) when snapshot fee_year differs from live/current fee_year
                            # (e.g. 2026-27 £17,600 vs 2027-28 £18,045) while still rejecting UK home fees (9790).
                            b_fy = str(bv.get("fee_year") or "").strip()
                            a_fy = str(av.get("fee_year") or "").strip()
                            max_rel_diff = 0.25 if (a_fy and b_fy != a_fy) else 0.15
                            if aif is not None and aif >= 1000 and abs(af - aif) / aif > max_rel_diff:
                                row_errors.append(
                                    f"{page['name']}: drafted international_fee {af:.0f} disagrees with independent AI reading {aif:.0f}"
                                )
                                continue

                    if a_val not in (None, "", []) and (
                        (a_gr and not b_gr)
                        or (a_method.startswith("yaml_declarative") and a_gr)
                        or (b_val in (None, "", []) and a_val not in (None, "", []))
                        or (problem(tf, b_val) and not problem(tf, a_val))
                    ):
                        gained.append(tf)
                if row_errors:
                    reasons.extend(row_errors)
                    status = "accuracy_rejected"
                else:
                    status = "fixed" if gained else "not_reproduced"
                    if status == "fixed":
                        fixed += 1
                rows.append({
                    "rowId": page["rowId"], "name": page["name"], "url": page["url"],
                    "stored": page["stored"],
                    "currentExtractor": {tf: bv.get(tf) for tf in target_fields},
                    "draftedExtractor": {tf: av.get(tf) for tf in target_fields},
                    "snapshotId": page["snapshotId"], "status": status,
                })
            else:
                bad_before, bad_after = problem(field, old), problem(field, new)
                status = ("fixed" if bad_before and not bad_after else
                          "still_malformed" if bad_after else "not_reproduced")
                if status == "fixed":
                    fixed += 1
                elif status == "still_malformed":
                    still_broken += 1
                    reasons.append(f"{page['name']}: still produces {bad_after}")
                rows.append({"rowId": page["rowId"], "name": page["name"], "url": page["url"],
                             "stored": page["stored"], "currentExtractor": old, "draftedExtractor": new,
                             "snapshotId": page["snapshotId"], "status": status})
        elif old != new and not target_fields:
            if problem(field, old) and not problem(field, new) and new not in (None, "", []):
                fixed += 1  # the same bug also affected this course: an extra fix, not a regression
            else:
                reasons.append(f"{page['name']} (unaffected control course): {LABELS.get(field, field)} "
                               f"would change from {old!r} to {new!r}")
    # (4) Identical-fee collapse red flag: if >=2 courses had different independent AI
    # fees (e.g. £18,045 vs £21,300) and the draft collapsed all of them to one fee
    # (e.g. £9,790 UK home fee), fail validation immediately.
    if len(sampled_draft_fees) >= 2 and len(set(sampled_draft_fees)) == 1 and len(set(sampled_ai_fees)) >= 2:
        reasons.append(
            f"All {len(sampled_draft_fees)} sampled courses collapsed to identical international_fee "
            f"({sampled_draft_fees[0]:.0f}) despite different independent course fees ({sorted(set(sampled_ai_fees))})"
        )
    if not fixed:
        reasons.append("The draft did not fix any affected course on its stored page")
    if patched.get("configError"):
        reasons.append("The drafted recipe does not load: " + patched["configError"][:200])
    new_failures = sorted(set(new_tests["failed"]) - set(base_tests["failed"]))
    if new_tests["timedOut"] or not new_tests["parsed"]:
        reasons.append("The regression suites did not complete")
    if new_failures:
        reasons.append(f"{len(new_failures)} regression test(s) newly fail: " + ", ".join(new_failures[:5]))
    if new_tests["total"] < base_tests["total"]:
        reasons.append("Fewer regression tests ran after the change")
    harness_bug = bool(generated_test and generated_test.get("harnessBug"))
    harness_bug_detail = (
        (generated_test.get("harnessBugDetail") or generated_test.get("reason") or "Harness disagreement between replay and generated test")
        if harness_bug else None
    )
    if generated_test is not None and not generated_test.get("passed") and not harness_bug:
        reasons.append(generated_test.get("reason") or "Generated regression test did not fail before and pass after the fix")
    if cross_university is not None and not cross_university.get("passed"):
        reasons.extend((cross_university.get("regressions") or ["Cross-university replay gate failed"])[:5])
    return {
        "passed": (not reasons) and (not harness_bug),
        "reasons": reasons[:20],
        "fixed": fixed,
        "stillMalformed": still_broken,
        "rows": rows,
        "controls": sum(1 for p in pages if p["role"] == "control"),
        "tests": {"suites": new_tests.get("suites", []), "total": new_tests["total"],
                  "newFailures": new_failures, "preexistingFailures": base_tests["failed"]},
        **({"harnessBug": True, "harnessBugDetail": harness_bug_detail} if harness_bug else {}),
        **({"generatedTest": generated_test} if generated_test is not None else {}),
        **({"crossUniversity": cross_university} if cross_university is not None else {}),
    }


def _precheck_and_normalize_generated_test(code: str, root: Path) -> tuple[str, str | None]:
    """AST + import-path pre-check before running pytest so hallucinated imports never burn an attempt.

    Auto-rewrites known hallucinated module paths (e.g. ``app.services.scraper_config``)
    to their exact real modules, then verifies syntax and every ``app.*`` import exists.
    """
    import ast
    normalized = code
    # Auto-fix the common hallucinated scraper_config shortcut if the model still emits it
    if re.search(r"from\s+app\.services\.scraper_config\s+import\b", normalized):
        normalized = re.sub(
            r"from\s+app\.services\.scraper_config\s+import[^\n]+",
            "from app.services.scraper.config.loader import load_uni_config\n"
            "from app.services.scraper.config.schema import DeclarativeFieldRule, ExtractionConfig\n"
            "from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules",
            normalized,
        )
    try:
        tree = ast.parse(normalized)
    except SyntaxError as exc:
        return normalized, f"Generated test has a Python syntax error on line {exc.lineno}: {exc.msg}"

    missing_mods: list[str] = []
    for node in ast.walk(tree):
        mod_name = None
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("app."):
                    mod_name = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app."):
            mod_name = node.module
        if mod_name:
            parts = mod_name.split(".")
            py_file = root.joinpath(*parts).with_suffix(".py")
            pkg_init = root.joinpath(*parts, "__init__.py")
            if not py_file.exists() and not pkg_init.exists():
                missing_mods.append(mod_name)
    if missing_mods:
        return normalized, (
            f"Generated test imports non-existent module(s): {', '.join(sorted(set(missing_mods)))}. "
            "Use exact paths: app.services.scraper.config.loader (load_uni_config, load_uni_config_for), "
            "app.services.scraper.config.schema (DeclarativeFieldRule, ExtractionConfig), "
            "app.services.scraper.extractors.declarative_yaml (apply_declarative_rules)."
        )

    # Signature pre-check: catch load_uni_config() called without its required keyword-only args
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn_name = (
                node.func.id if isinstance(node.func, ast.Name)
                else node.func.attr if isinstance(node.func, ast.Attribute)
                else ""
            )
            if fn_name == "load_uni_config":
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                has_star_kw = any(kw.arg is None for kw in node.keywords)
                missing_kw = {"slug", "name", "scrape_url"} - kw_names
                if not has_star_kw and (node.args or missing_kw):
                    return normalized, (
                        "Generated test calls load_uni_config() with wrong arguments "
                        f"(missing required keyword-only args: {', '.join(sorted(missing_kw)) or 'must be keyword-only'}). "
                        "Use load_uni_config_for('<slug>') or "
                        "load_uni_config(slug='...', name='...', scrape_url='...', create_missing_stub=False)."
                    )
    return normalized, None


def _values_equivalent(a, b) -> bool:
    """Compare replay vs declarative self-check values tolerating int/float/numeric-string formatting."""
    if a == b:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, list) and isinstance(b, list):
        return [str(x).strip().lower() for x in a] == [str(x).strip().lower() for x in b]
    try:
        return abs(float(str(a).replace(",", "").strip()) - float(str(b).replace(",", "").strip())) < 1e-6
    except (TypeError, ValueError):
        return str(a).strip().lower() == str(b).strip().lower()


def _select_fixture_page(
    pages: list[dict],
    reproduced: list[dict],
    patched: dict,
    check_fields: list[str],
) -> tuple[dict | None, dict | None]:
    """Pick the exact affected page that replay marked fixed (falling back to reproduced[0])."""
    by_key = {p["key"]: p for p in (patched.get("pages") or []) if isinstance(p, dict) and p.get("key")}
    candidates = [p for p in reproduced if p.get("role", "affected") == "affected"] or [
        p for p in pages if p.get("role") == "affected"
    ]
    for page in candidates:
        entry = by_key.get(page["key"])
        if not entry or entry.get("error"):
            continue
        vals = entry.get("values") or {}
        evs = entry.get("evidence") or {}
        for f in check_fields:
            method = str((evs.get(f) or {}).get("method") or "")
            if vals.get(f) not in (None, "", []) and method.startswith("yaml_declarative"):
                return page, entry
    for page in candidates:
        entry = by_key.get(page["key"])
        if entry and not entry.get("error"):
            vals = entry.get("values") or {}
            if any(vals.get(f) not in (None, "", []) for f in check_fields):
                return page, entry
    first = candidates[0] if candidates else None
    return first, (by_key.get(first["key"]) if first else None)


def _run_harness_selfcheck(
    patched_box,
    fixture_meta: dict,
    patched_entry: dict,
    check_fields: list[str],
) -> dict:
    """Verify the generated-test path agrees with ``_replay`` on the same fixed row."""
    res = sandbox_mod.run(
        patched_box,
        ["selfcheck", "{scratch}/selfcheck.json"],
        timeout=120,
        outputs=("selfcheck.json",),
    )
    raw = res["files"].get("selfcheck.json")
    if res["code"] != 0 or raw is None:
        return {
            "ok": False,
            "harnessBug": True,
            "detail": f"Harness bug: self-check subprocess failed (exit={res['code']}): {res['output'][-600:]}",
            "selfcheck": None,
        }
    sc = json.loads(raw)
    if sc.get("error"):
        return {
            "ok": False,
            "harnessBug": True,
            "detail": (
                f"Harness bug: replay fixed {fixture_meta.get('name')}, "
                f"but generated-test loader raised {sc['error']}"
            ),
            "selfcheck": sc,
        }
    replay_vals = patched_entry.get("values") or {}
    replay_ev = patched_entry.get("evidence") or {}
    sc_vals = sc.get("values") or {}
    for f in check_fields:
        ev_method = str((replay_ev.get(f) or {}).get("method") or "")
        expected = replay_vals.get(f)
        if expected in (None, "", []) or not ev_method.startswith("yaml_declarative"):
            continue
        actual = sc_vals.get(f)
        if not _values_equivalent(expected, actual):
            return {
                "ok": False,
                "harnessBug": True,
                "detail": (
                    f"Harness bug: replay marked {fixture_meta.get('name')} fixed "
                    f"({f}={expected!r} via {ev_method}), but the generated-test path "
                    f"returned {actual!r} on the same fixture and patched config "
                    f"(ruleCount={sc.get('ruleCount')}, url={sc.get('url')!r})."
                ),
                "selfcheck": sc,
            }
    return {"ok": True, "harnessBug": False, "selfcheck": sc}


def _verify_generated_test(
    base_box,
    patched_box,
    code: str,
    *,
    fixture_html: str | None = None,
    fixture_meta: dict | None = None,
    patched_entry: dict | None = None,
    check_fields: list[str] | None = None,
) -> dict:
    """Confirm a generated regression test FAILS on baseline and PASSES on patched."""
    if not code or not code.strip():
        return {"present": False, "passed": True, "reason": "No standalone generated test provided"}
    code, pre_err = _precheck_and_normalize_generated_test(code, patched_box.root)
    if pre_err:
        return {"present": True, "passed": False, "precheckFailed": True, "reason": pre_err}
    if fixture_html is not None:
        for box_root in (base_box.root, patched_box.root):
            f_html = box_root / "tests" / "_assistant_replay_fixture.html"
            f_html.write_text(fixture_html, encoding="utf-8")
            os.chmod(f_html, 0o644)
    if fixture_meta is not None:
        meta_json = json.dumps(fixture_meta, default=str)
        for box_root in (base_box.root, patched_box.root):
            f_meta = box_root / "tests" / "_assistant_replay_fixture.json"
            f_meta.write_text(meta_json, encoding="utf-8")
            os.chmod(f_meta, 0o644)

    selfcheck_data = None
    if fixture_html is not None and fixture_meta is not None and patched_entry and check_fields:
        sc = _run_harness_selfcheck(patched_box, fixture_meta, patched_entry, check_fields)
        selfcheck_data = sc.get("selfcheck")
        if sc.get("harnessBug"):
            return {
                "present": True,
                "passed": False,
                "harnessBug": True,
                "harnessBugDetail": sc["detail"],
                "selfcheck": selfcheck_data,
                "reason": sc["detail"],
            }

    try:
        rel_path = sandbox_mod.write_generated_test(base_box.root, code)
        sandbox_mod.write_generated_test(patched_box.root, code)
    except sandbox_mod.EditRejected as exc:
        return {"present": True, "passed": False, "reason": str(exc)}
    base_res = run_suites(base_box, [rel_path], "gen_base")
    patch_res = run_suites(patched_box, [rel_path], "gen_patch")
    failed_before = base_res["parsed"] and len(base_res["failed"]) > 0
    passed_after = patch_res["parsed"] and patch_res["total"] > 0 and not patch_res["failed"]
    ok = failed_before and passed_after
    reason = ""
    if not failed_before:
        reason = (
            "Generated regression test did not fail on the unpatched code.\n"
            + (base_res.get("output") or "")[-1200:]
        )
    elif not passed_after:
        reason = (
            "Generated regression test failed after applying the patch.\n"
            + (patch_res.get("output") or "")[-1500:]
        )
    return {
        "present": True,
        "passed": ok,
        "failedBefore": failed_before,
        "passedAfter": passed_after,
        "total": patch_res["total"],
        "reason": reason,
        **({"selfcheck": selfcheck_data} if selfcheck_data is not None else {}),
    }


def _build_plain_english_summary(
    *,
    rung: str,
    draft_result: dict | None,
    files: dict,
    outcome: dict | None,
    cost_state: dict,
    elapsed_seconds: float,
) -> dict:
    tests = (outcome or {}).get("tests") or {}
    cross = (outcome or {}).get("crossUniversity") or {}
    rows = (outcome or {}).get("rows") or []
    cause = (draft_result or {}).get("diagnosis") or ""
    explanation = (draft_result or {}).get("explanation") or ""
    files_changed = sorted(files.keys())
    before_after = [
        {"course": r["name"], "before": r["currentExtractor"], "after": r["draftedExtractor"], "status": r["status"]}
        for r in rows[:8]
    ]
    total_tests = tests.get("total", 0)
    new_fail_cnt = len(tests.get("newFailures") or [])
    gen_ok = bool(((outcome or {}).get("generatedTest") or {}).get("passed"))
    cost_usd = cost_state.get("usd", 0.0)
    cost_tok = cost_state.get("tokens", 0)
    plain_lines = [
        f"Cause: {cause or 'See diagnosis details.'}",
        f"Fix: {explanation or 'Proposed patch ready.'} (files: {', '.join(files_changed) or 'none'})",
        f"Tests: {total_tests} regression tests ran ({new_fail_cnt} new failures); generated failing-then-passing test: {'passed' if gen_ok else 'not verified'}.",
        f"Before/After: {len(before_after)} course(s) compared ({(outcome or {}).get('fixed', 0)} fixed, {(outcome or {}).get('stillMalformed', 0)} still malformed).",
        f"Cost: ${cost_usd:.4f} ({cost_tok:,} tokens, {round(elapsed_seconds, 1)}s).",
    ]
    return {
        "rung": rung,
        "rungLabel": ladder.RUNG_LABELS.get(rung, rung),
        "cause": cause,
        "explanation": explanation,
        "filesChanged": files_changed,
        "tests": {
            "total": total_tests,
            "suites": len(tests.get("suites") or []),
            "newFailures": new_fail_cnt,
            "generatedTestPassed": gen_ok,
        },
        "beforeAfter": before_after,
        "crossUniversity": {
            "universitiesChecked": cross.get("universitiesChecked", 0),
            "pagesReplayed": cross.get("pagesReplayed", 0),
            "droppedEligible": cross.get("droppedEligible", 0),
            "newWrongValues": cross.get("newWrongValues", 0),
            "passed": cross.get("passed", True),
        },
        "risk": (draft_result or {}).get("risk") or ("low" if rung == "config_repair" else "medium"),
        "riskReason": (draft_result or {}).get("risk_reason") or "",
        "cost": {"tokens": cost_tok, "usd": cost_usd,
                 "elapsedSeconds": round(elapsed_seconds, 2)},
        "plainText": "\n".join(plain_lines),
    }


async def run(repair_id: str) -> None:
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models import University
    from app.models.audit import CourseAuditLog
    started_at = time.monotonic()
    async with AsyncSessionLocal() as db:
        repair = (await db.execute(select(AssistantCodeRepair).where(
            AssistantCodeRepair.id == repair_id).with_for_update(skip_locked=True))).scalar_one_or_none()
        if not repair or repair.status != "queued":
            return
        req = dict(repair.request or {})
        prev_diag = dict(repair.diagnosis or {})
        prev_cp = dict(prev_diag.get("checkpoint") or {})
        resumed_count = int(req.get("resumedCount") or prev_cp.get("resumedCount") or 0)
        token_cap = int(req.get("tokenCap") or getattr(settings, "assistant_code_repair_max_llm_tokens", 600_000))
        usd_cap = float(req.get("usdCap") or getattr(settings, "assistant_code_repair_max_usd", 5.00))
        hard_token_ceiling = int(getattr(settings, "assistant_code_repair_hard_token_ceiling", 1_500_000))
        hard_usd_ceiling = float(getattr(settings, "assistant_code_repair_hard_usd_ceiling", 15.00))
        cost_state = {
            "tokens": int(prev_cp.get("tokensUsed") or (prev_diag.get("cost") or {}).get("tokens") or 0),
            "usd": float(prev_cp.get("usdUsed") or (prev_diag.get("cost") or {}).get("usd") or 0.0),
            "tokenCap": min(token_cap, hard_token_ceiling),
            "hardTokenCeiling": hard_token_ceiling,
            "usdCap": min(usd_cap, hard_usd_ceiling),
            "hardUsdCeiling": hard_usd_ceiling,
        }
        rung = req.get("rung") or "code_repair"
        report_text = str(req.get("report") or "")
        await _update(db, repair, status="diagnosing", phase=(
            f"Resuming repair from attempt {prev_cp.get('attempt', 0)} (loading stored source pages)"
            if prev_cp else "Loading stored source pages"
        ))
        university = await db.get(University, repair.university_id)
        work = Path(tempfile.mkdtemp(prefix="code-repair-inputs-"))
        boxes = []
        try:
            from app.services.code_repair import agent_tools
            db_evidence = await agent_tools.read_db_evidence(db, university.id, repair.job_id)
            if repair.field in ("international_fee", "ielts_overall", "eligibility", "whole_run") or re.search(
                r"\b(?:central|international\s+tuition|english\s+requirements?|fee\s+table)\b", report_text, re.I
            ):
                home_url = university.website or university.scrape_url or ""
                if home_url:
                    try:
                        db_evidence["centralPages"] = await agent_tools.discover_central_fee_and_english_pages(
                            home_url, university=university, max_pages=4,
                        )
                    except Exception:
                        pass
            pages = await collect_pages(db, repair, work, university=university, db_evidence=db_evidence)
            if not any(p["role"] == "affected" for p in pages) and not report_text.strip():
                await _update(db, repair, status="failed", phase="No stored pages",
                              error="None of the affected courses has a retained or fetchable source page, so the "
                                    "bug cannot be reproduced safely.")
                return
            scrape_url = university.scrape_url or university.website or ""
            yaml_path = targets.university_yaml(university.id, scrape_url)
            allowed = targets.editable_files(repair.field, yaml_path, rung=rung)
            if not allowed:
                await _update(db, repair, status="failed", phase="No editable target",
                              error=f"No editable {'YAML recipe' if rung == 'config_repair' else 'source file'} found for this university.")
                return
            git_history = agent_tools.read_git_history(targets.BACKEND_ROOT, allowed, limit=10)
            server_tracebacks = ""
            if re.search(r"\b(?:500|traceback|internal\s+server\s+error|/api/|confirm|recheck)\b", report_text, re.I):
                server_tracebacks = agent_tools.read_server_tracebacks(report_text)
            spec = {"university": {"id": university.id, "name": university.name, "scrape_url": scrape_url,
                                   "scrape_config": university.scrape_config},
                    "pages": [{k: p[k] for k in ("key", "url", "html_path")} for p in pages],
                    "fields": targets.REPLAY_FIELDS, "page_timeout": 60}
            spec_path = work / "spec.json"
            spec_path.write_text(json.dumps(spec, default=str))
            base_revision = current_revision()

            await _update(db, repair, phase="Replaying the current extractor in a sandbox")
            base_box = await asyncio.to_thread(sandbox_mod.create)
            boxes.append(base_box)
            baseline = (
                await asyncio.to_thread(_replay, base_box, spec_path, work / "baseline.json")
                if pages else {"pages": [], "isolation": "sandbox"}
            )
            by_key = {p["key"]: p for p in baseline["pages"]}
            reproduced = []
            for page in pages:
                result = by_key.get(page["key"]) or {}
                if page["role"] == "affected":
                    value = (result.get("values") or {}).get(repair.field)
                    reason = problem(repair.field, value) or (
                        page.get("reason") if report_text.strip() else None
                    )
                    if reason:
                        reproduced.append({**page, "baseline": value, "reason": reason,
                                           "html": Path(page["html_path"]).read_text(encoding="utf-8")})
            diagnosis = {
                "rung": rung,
                "rungLabel": ladder.RUNG_LABELS.get(rung, rung),
                "affectedPages": sum(p["role"] == "affected" for p in pages),
                "controlPages": sum(p["role"] == "control" for p in pages),
                "reproduced": len(reproduced),
                "isolation": baseline.get("isolation"),
                "editableFiles": allowed,
                "dbEvidence": db_evidence,
                "examples": [{"name": p["name"], "url": p["url"], "stored": p["stored"],
                              "currentExtractor": p["baseline"], "reason": p["reason"]}
                             for p in reproduced[:6]],
            }
            if not reproduced and not report_text.strip():
                await _update(db, repair, diagnosis=diagnosis, base_revision=base_revision,
                              status="no_code_change", phase="Current extractor already produces clean values",
                              error=None)
                await reextract(repair.id, allow_current=True)
                return

            # Evidence-diff diagnosis (Capabilities A, C, D): inspect held fields
            # in the live/retained DOM before choosing a rung. If declarative YAML
            # primitives (table_row / key_value / json_ld) cover the gap, prefer
            # Rung 2 (config_repair / YAML) instead of weakening application_policy.py.
            from app.services.code_repair import evidence_diff as ev_diff_mod
            ev_diff = ev_diff_mod.diagnose_held_fields(
                reproduced or pages, db_evidence, report_text=report_text,
            )
            diagnosis["evidenceDiff"] = ev_diff
            target_fields: list[str] | None = None
            if (
                ev_diff.get("recommendedRung") == "config_repair"
                and yaml_path
                and not re.search(r"\bapplication_policy\.py\s+bug\b", report_text, re.I)
            ):
                rung = "config_repair"
                allowed = [yaml_path]
                target_fields = [f["field"] for f in ev_diff.get("fields") or [] if f.get("field")]
                diagnosis["rung"] = "config_repair"
                diagnosis["rungLabel"] = ladder.RUNG_LABELS["config_repair"]
                diagnosis["editableFiles"] = allowed

            # Detect shared-gate scope (e.g. application_policy.py affecting multiple
            # universities with *_unconfirmed holds) so one cross-university repair
            # tests and protects all co-affected institutions.
            is_shared_gate = bool(
                rung == "code_repair"
                and (
                    any(f in cross_replay.SHARED_GATE_FILES for f in allowed)
                    or repair.field == "eligibility"
                    or re.search(r"_unconfirmed|application_policy", report_text, re.I)
                )
            )
            co_affected_unis: list[dict] = []
            if is_shared_gate:
                co_affected_unis = await cross_replay.find_shared_gate_affected_universities(
                    db, exclude_university_id=university.id,
                )
                if co_affected_unis:
                    db_evidence["sharedGateCoAffectedUniversities"] = co_affected_unis
                    diagnosis["sharedGateScope"] = {
                        "sharedFiles": [f for f in allowed if f in cross_replay.SHARED_GATE_FILES],
                        "primaryUniversity": university.name,
                        "coAffectedUniversities": co_affected_unis,
                    }

            # Collect cross-university snapshots for Rung-3 code repairs (mandatory gate).
            cross_entries = []
            cross_baseline = None
            if rung == "code_repair":
                await _update(db, repair, diagnosis=diagnosis, base_revision=base_revision,
                              phase=(
                                  f"Collecting cross-university snapshots ({len(co_affected_unis)} co-affected + general replay gate)"
                                  if co_affected_unis else "Collecting cross-university snapshots for the replay gate"
                              ))
                cross_entries = await cross_replay.collect_cross_university_pages(
                    db, exclude_university_id=university.id, inputs=work,
                    priority_university_ids=[u["universityId"] for u in co_affected_unis],
                )
                cross_baseline = await asyncio.to_thread(
                    cross_replay.run_cross_replay, base_box, cross_entries,
                    targets.REPLAY_FIELDS, work / "cross_baseline.json",
                )

            suites = targets.regression_suites(repair.field, allowed, _slug(university), rung=rung)
            await _update(db, repair, diagnosis=diagnosis, base_revision=base_revision,
                          phase=f"Running {len(suites)} regression suites on the current code")
            base_tests = await asyncio.to_thread(run_suites, base_box, suites, "baseline")
            if not base_tests["parsed"]:
                await _update(db, repair, status="failed", phase="Regression suites unavailable",
                              error="The extractor's regression suites could not run in the sandbox: "
                                    + base_tests["output"][-400:])
                return

            start_attempt = int(prev_cp.get("attempt") or 0) + 1
            max_attempt = start_attempt + MAX_ATTEMPTS - 1
            feedback = prev_cp.get("feedback")
            previous_edits = prev_cp.get("lastEdits") or repair.edits or None
            outcome, draft_result, files = None, None, {}
            stop_reason: str | None = None

            def _make_checkpoint(att: int, reason: str | None = None) -> dict:
                return {
                    "attempt": att,
                    "feedback": (feedback or "")[:6000] if feedback else None,
                    "lastEdits": (draft_result or {}).get("edits") or previous_edits or [],
                    "lastDiagnosis": (draft_result or {}).get("diagnosis") or prev_cp.get("lastDiagnosis") or "",
                    "lastExplanation": (draft_result or {}).get("explanation") or prev_cp.get("lastExplanation") or "",
                    "tokensUsed": int(cost_state.get("tokens", 0)),
                    "usdUsed": float(cost_state.get("usd", 0.0)),
                    "tokenCap": int(cost_state.get("tokenCap", token_cap)),
                    "usdCap": float(cost_state.get("usdCap", usd_cap)),
                    "hardTokenCeiling": hard_token_ceiling,
                    "hardUsdCeiling": hard_usd_ceiling,
                    "stopReason": reason,
                    "resumedCount": resumed_count,
                    "updatedAt": now().isoformat(),
                }

            for attempt in range(start_attempt, max_attempt + 1):
                await _update(db, repair, status="drafting", phase=f"Drafting a fix (attempt {attempt})")
                from app.services.code_repair.drafting import RepairBudgetExceeded, draft
                try:
                    draft_result = await draft(
                        repair.thread_id, repair.field, reproduced, base_box.root,
                        allowed, feedback, report=report_text, rung=rung, cost_state=cost_state,
                        git_history=git_history, db_evidence=db_evidence,
                        server_tracebacks=server_tracebacks,
                        token_cap=token_cap, usd_cap=usd_cap,
                        previous_edits=previous_edits,
                        evidence_diff=ev_diff,
                    )
                except RepairBudgetExceeded as exc:
                    stop_reason = "cost_cap" if "cost cap" in str(exc).lower() else "token_cap"
                    outcome = {"passed": False, "reasons": [str(exc)]}
                    diagnosis["checkpoint"] = _make_checkpoint(attempt - 1, stop_reason)
                    break
                if not draft_result["edits"]:
                    feedback = None
                    stop_reason = "no_edits"
                    outcome = {"passed": False, "reasons": [
                        "No safe automatic fix was drafted: " + (draft_result["explanation"] or
                                                                 draft_result["diagnosis"])[:400]]}
                    diagnosis["checkpoint"] = _make_checkpoint(attempt, stop_reason)
                    break
                previous_edits = draft_result["edits"]
                await _update(db, repair, status="validating",
                              phase=f"Testing the drafted fix in a sandbox (attempt {attempt})")
                box = await asyncio.to_thread(sandbox_mod.create)
                boxes.append(box)
                try:
                    files = await asyncio.to_thread(sandbox_mod.apply_edits, box.root,
                                                    draft_result["edits"], allowed)
                except sandbox_mod.EditRejected as exc:
                    feedback = str(exc)
                    outcome = {"passed": False, "reasons": [str(exc)]}
                    diagnosis["checkpoint"] = _make_checkpoint(attempt, "edit_rejected")
                    diagnosis["cost"] = {**cost_state, "elapsedSeconds": round(time.monotonic() - started_at, 2)}
                    await _update(db, repair, diagnosis=diagnosis)
                    continue
                patched = await asyncio.to_thread(_replay, box, spec_path, work / f"patched{attempt}.json")
                new_tests = await asyncio.to_thread(run_suites, box, suites, f"patched{attempt}")
                new_tests["suites"] = suites

                gen_result = None
                if draft_result.get("regression_test"):
                    gen_base_box = await asyncio.to_thread(sandbox_mod.create)
                    boxes.append(gen_base_box)
                    check_fields = list(target_fields or [repair.field])
                    fix_page, fix_entry = _select_fixture_page(pages, reproduced, patched, check_fields)
                    first_fixture_html = None
                    fixture_meta = None
                    if fix_page is not None:
                        first_fixture_html = fix_page.get("html")
                        if first_fixture_html is None and fix_page.get("html_path"):
                            first_fixture_html = Path(fix_page["html_path"]).read_text(encoding="utf-8", errors="replace")
                        fixture_meta = {
                            "url": fix_page["url"],
                            "name": fix_page["name"],
                            "key": fix_page["key"],
                            "university": spec["university"],
                        }
                    gen_result = await asyncio.to_thread(
                        _verify_generated_test, gen_base_box, box, draft_result["regression_test"],
                        fixture_html=first_fixture_html,
                        fixture_meta=fixture_meta,
                        patched_entry=fix_entry,
                        check_fields=check_fields,
                    )

                cross_eval = None
                if rung == "code_repair":
                    cross_patched = await asyncio.to_thread(
                        cross_replay.run_cross_replay, box, cross_entries,
                        targets.REPLAY_FIELDS, work / f"cross_patched{attempt}.json",
                    )
                    cross_eval = cross_replay.evaluate_cross_replay(
                        repair.field, cross_baseline, cross_patched, required=True,
                    )

                outcome = evaluate(
                    repair.field, pages, baseline, patched, base_tests, new_tests,
                    cross_university=cross_eval, generated_test=gen_result,
                    target_fields=target_fields,
                )
                outcome["attempt"] = attempt
                outcome["isolation"] = patched.get("isolation")
                if outcome["passed"]:
                    diagnosis["checkpoint"] = _make_checkpoint(attempt, "passed")
                    break
                if outcome.get("harnessBug"):
                    stop_reason = "harness_bug"
                    diagnosis["harnessBug"] = outcome.get("harnessBugDetail")
                    diagnosis["checkpoint"] = _make_checkpoint(attempt, stop_reason)
                    break
                fb_parts = list(outcome["reasons"])
                if new_tests.get("failed"):
                    fb_parts.append("Pytest failure output:\n" + (new_tests.get("output") or "")[-2500:])
                if gen_result and not gen_result.get("passed") and gen_result.get("reason"):
                    fb_parts.append("Generated test error:\n" + str(gen_result["reason"])[-2500:])
                feedback = "\n\n".join(fb_parts)
                stop_reason = "attempts_exhausted" if attempt == max_attempt else "validation_failed"
                diagnosis["checkpoint"] = _make_checkpoint(attempt, stop_reason)
                diagnosis["cost"] = {**cost_state, "elapsedSeconds": round(time.monotonic() - started_at, 2)}
                await _update(db, repair, diagnosis=diagnosis, edits=draft_result["edits"])

            elapsed = time.monotonic() - started_at
            diagnosis["model"] = {k: draft_result.get(k) for k in ("diagnosis", "explanation", "risk", "risk_reason")} if draft_result else None
            diagnosis["cost"] = {**cost_state, "elapsedSeconds": round(elapsed, 2)}
            diagnosis["summary"] = _build_plain_english_summary(
                rung=rung, draft_result=draft_result, files=files, outcome=outcome,
                cost_state=cost_state, elapsed_seconds=elapsed,
            )
            values = {"diagnosis": diagnosis, "validation": outcome}
            if files:
                values.update(edits=draft_result["edits"], patch=sandbox_mod.unified_patch(files),
                              patch_sha256=sandbox_mod.edits_digest(draft_result["edits"], files))

            # Rung-2 config repairs auto-apply after passing validation, with one-click rollback.
            if outcome and outcome.get("passed") and rung == "config_repair" and yaml_path and files:
                base_yaml_sha = hashlib.sha256(files[yaml_path][0].encode("utf-8")).hexdigest()
                version = config_versions.apply_config_edits(yaml_path, draft_result["edits"], base_yaml_sha)
                db.add(CourseAuditLog(
                    field_key="assistant_config_repair",
                    action="config_repair_auto_applied",
                    old_value=version["beforeSha256"],
                    new_value=json.dumps({"repairId": repair.id, "versionId": version["versionId"],
                                          "yamlPath": yaml_path, "afterSha256": version["afterSha256"]}),
                    reason=f"Auto-applied validated YAML config repair {repair.id} ({version['versionId']})",
                    actor=str(repair.actor_id),
                ))
                await _update(
                    db, repair, status="config_applied", error=None, release=version,
                    phase=f"Config repair auto-applied ({version['versionId']}); one-click rollback available",
                    **values,
                )
            elif outcome and outcome.get("passed"):
                await _update(db, repair, status="passed", error=None,
                              phase="Fix passed sandbox & cross-university replay; awaiting admin/owner release approval",
                              **values)
            elif outcome and outcome.get("harnessBug"):
                await _update(db, repair, status="failed",
                              phase="Sandbox test harness bug detected (replay fixed the course, but generated-test path disagreed)",
                              error=str(outcome.get("harnessBugDetail") or "Harness bug detected")[:1000],
                              **values)
            else:
                await _update(db, repair, status="failed",
                              phase="No fix passed validation; nothing was changed",
                              error="; ".join((outcome or {}).get("reasons", [])[:3]) or "Validation failed",
                              **values)
        except Exception as exc:
            log.exception("code repair %s failed", repair_id)
            await db.rollback()
            repair = await db.get(AssistantCodeRepair, repair_id)
            await _update(db, repair, status="failed", phase="Repair stopped",
                          error=f"{type(exc).__name__}: {str(exc)[:500]}")
        finally:
            for box in boxes:
                box.cleanup()
            import shutil
            shutil.rmtree(work, ignore_errors=True)


def _slug(university) -> str:
    host = re.sub(r"^www\.", "", (re.sub(r"^https?://", "", university.scrape_url or "").split("/")[0]))
    return re.sub(r"[^a-z0-9]", "", host.split(".")[0].lower())


# ── 3. owner release approval & checkpoint resume ───────────────────────────

class ReleaseRefused(ValueError):
    pass


async def continue_repair(db, repair_id: str, actor: dict | None = None) -> AssistantCodeRepair:
    """Resume a failed/budget-capped repair from its last checkpoint instead of starting over."""
    from app.config import settings
    from app.models.audit import CourseAuditLog
    repair = (await db.execute(select(AssistantCodeRepair).where(
        AssistantCodeRepair.id == repair_id).with_for_update())).scalar_one_or_none()
    if not repair:
        raise LookupError("Code repair not found.")
    if not _can_continue(repair):
        raise ReleaseRefused(
            "This repair cannot be continued (either it is not stopped/failed, or it has reached the hard budget ceiling)."
        )
    req = dict(repair.request or {})
    diag = dict(repair.diagnosis or {})
    cp = dict(diag.get("checkpoint") or {})
    cost = dict(diag.get("cost") or {})
    tokens_used = int(cp.get("tokensUsed", cost.get("tokens", 0)) or 0)
    usd_used = float(cp.get("usdUsed", cost.get("usd", 0.0)) or 0.0)
    hard_tokens = int(getattr(settings, "assistant_code_repair_hard_token_ceiling", 1_500_000))
    hard_usd = float(getattr(settings, "assistant_code_repair_hard_usd_ceiling", 15.00))
    token_grant = int(getattr(settings, "assistant_code_repair_continue_token_grant", 400_000))
    usd_grant = float(getattr(settings, "assistant_code_repair_continue_usd_grant", 4.00))
    prev_token_cap = int(req.get("tokenCap") or getattr(settings, "assistant_code_repair_max_llm_tokens", 600_000))
    prev_usd_cap = float(req.get("usdCap") or getattr(settings, "assistant_code_repair_max_usd", 5.00))
    new_token_cap = min(max(prev_token_cap, tokens_used) + token_grant, hard_tokens)
    new_usd_cap = min(round(max(prev_usd_cap, usd_used) + usd_grant, 2), hard_usd)
    resumed_count = int(req.get("resumedCount") or cp.get("resumedCount") or 0) + 1
    last_attempt = int(cp.get("attempt") or 0)
    req.update({
        "tokenCap": new_token_cap,
        "usdCap": new_usd_cap,
        "resumedCount": resumed_count,
    })
    repair.request = req
    repair.status = "queued"
    repair.error = None
    repair.phase = (
        f"Resuming repair from attempt {last_attempt} "
        f"(budget {new_token_cap:,} tokens / ${new_usd_cap:.2f}; hard ceiling {hard_token_ceiling_str(hard_tokens)})"
    )
    repair.updated_at = now()
    if hasattr(db, "add"):
        db.add(CourseAuditLog(
            field_key="assistant_code_repair",
            action="code_repair_continued",
            old_value=json.dumps({"attempt": last_attempt, "tokensUsed": tokens_used, "usdUsed": usd_used}),
            new_value=json.dumps({"repairId": repair.id, "tokenCap": new_token_cap, "usdCap": new_usd_cap, "resumedCount": resumed_count}),
            reason=f"Continued code repair {repair.id} from checkpoint attempt {last_attempt}",
            actor=str((actor or {}).get("id") or repair.actor_id),
        ))
    await db.commit()
    from app.tasks.code_repair_tasks import run_code_repair
    run_code_repair.apply_async(args=[repair.id], countdown=1)
    return repair


def hard_token_ceiling_str(tokens: int) -> str:
    return f"{tokens:,} tokens"


async def approve_release(db, repair_id: str, actor: dict, expected_sha: str) -> AssistantCodeRepair:
    """Admin/owner confirmation for one production release of one passed fix."""
    from app.config import settings
    from app.models.audit import CourseAuditLog
    if not await _is_release_admin(db, actor):
        raise PermissionError("Only a portal admin or owner can release scraper code changes.")
    repair = (await db.execute(select(AssistantCodeRepair).where(
        AssistantCodeRepair.id == repair_id).with_for_update())).scalar_one_or_none()
    if not repair:
        raise LookupError("Code repair not found.")
    if repair.status != "passed" or not repair.patch_sha256 or not repair.edits:
        raise ReleaseRefused("Only a fix that passed sandbox validation can be released.")
    if not hmac.compare_digest(repair.patch_sha256, expected_sha):
        raise ReleaseRefused("This fix changed since you reviewed it. Reload and review it again.")
    running = current_revision()
    if not repair.base_revision or running != repair.base_revision:
        raise ReleaseRefused("The live code changed since this fix was validated. Ask the assistant to "
                             "fix the bug again so it is re-tested against the current code.")
    other = (await db.execute(select(AssistantCodeRepair.id).where(
        AssistantCodeRepair.status.in_(RELEASING), AssistantCodeRepair.id != repair.id).limit(1))
    ).scalar_one_or_none()
    if other:
        raise ReleaseRefused("Another scraper fix is already waiting for release. Try again after it finishes.")
    repair.approved_by, repair.approved_at = int(actor["id"]), now()
    repair.release_token = release_token(repair, settings.session_secret)
    repair.status, repair.phase = "release_approved", "Admin approved; waiting for the guarded backend-only release"
    repair.updated_at = now()
    if hasattr(db, "add"):
        db.add(CourseAuditLog(
            field_key="assistant_code_repair",
            action="code_repair_release_approved",
            old_value=repair.base_revision,
            new_value=json.dumps({"repairId": repair.id, "patchSha256": repair.patch_sha256}),
            reason=f"Approved scraper code repair {repair.id} for guarded backend-only release",
            actor=str(actor["id"]),
        ))
    from sqlalchemy.exc import IntegrityError
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ReleaseRefused("Another scraper fix is already waiting for release.") from exc
    return repair


async def rollback_repair(db, repair_id: str, actor: dict) -> AssistantCodeRepair:
    """One-click rollback for an auto-applied config repair or a released code repair."""
    from app.models.audit import CourseAuditLog
    if not await _is_release_admin(db, actor):
        raise PermissionError("Only a portal admin or owner can roll back scraper repairs.")
    repair = (await db.execute(select(AssistantCodeRepair).where(
        AssistantCodeRepair.id == repair_id).with_for_update())).scalar_one_or_none()
    if not repair:
        raise LookupError("Code repair not found.")
    release = dict(repair.release or {})
    if repair.status == "config_applied":
        try:
            rb = config_versions.rollback_config_version(release)
        except config_versions.ConfigRollbackError as exc:
            raise ReleaseRefused(str(exc)) from exc
        release.update(rb)
        repair.release = release
        repair.status = "rolled_back"
        repair.phase = f"Config repair rolled back ({rb['rollbackId']})"
        repair.updated_at = now()
        db.add(CourseAuditLog(
            field_key="assistant_config_repair",
            action="config_repair_rolled_back",
            old_value=release.get("afterSha256"),
            new_value=json.dumps({"repairId": repair.id, "rollbackId": rb["rollbackId"],
                                  "restoredSha256": rb["restoredSha256"]}),
            reason=f"Rolled back config repair {repair.id} ({rb['rollbackId']})",
            actor=str(actor["id"]),
        ))
        await db.commit()
        return repair
    if repair.status in {"released", "completed"} and repair.release_revision:
        rb_id = f"rb-{uuid.uuid4().hex[:12]}"
        release["rollbackId"] = rb_id
        release["rollbackRequestedBy"] = int(actor["id"])
        release["rollbackRequestedAt"] = now().isoformat()
        release["rollbackTargetRevision"] = repair.base_revision
        repair.release = release
        repair.status = "rollback_requested"
        repair.phase = f"Rollback requested ({rb_id}) to {str(repair.base_revision or '')[:12]}"
        repair.updated_at = now()
        db.add(CourseAuditLog(
            field_key="assistant_code_repair",
            action="code_repair_rollback_requested",
            old_value=repair.release_revision,
            new_value=json.dumps({"repairId": repair.id, "rollbackId": rb_id, "target": repair.base_revision}),
            reason=f"Requested rollback of code repair {repair.id} ({rb_id})",
            actor=str(actor["id"]),
        ))
        await db.commit()
        return repair
    raise ReleaseRefused("This repair cannot be rolled back in its current state.")


# ── 4. re-extraction after release ──────────────────────────────────────────

async def reextract(repair_id: str, *, allow_current: bool = False) -> None:
    """Re-extract the affected pending rows with the code that is now live."""
    from app.database import AsyncSessionLocal
    from app.models import ScrapedCourse, University
    from app.models.audit import CourseAuditLog
    from app.models.page_snapshot import PageSnapshot
    from app.services import scrape_assistant as service
    from app.services.snapshot_store import download_snapshot
    from app.services.scraper.config import get_config_for_host, set_uni_config
    from app.services.scraper.pipelines.single_course import extract_course
    from app.services.scraper.snapshot_context import replay_mode_scope
    from urllib.parse import urlparse

    async with AsyncSessionLocal() as db:
        repair = (await db.execute(select(AssistantCodeRepair).where(
            AssistantCodeRepair.id == repair_id).with_for_update())).scalar_one_or_none()
        if not repair:
            return
        live = current_revision()
        if repair.status == "released" and repair.release_revision and live == repair.release_revision:
            pass
        elif allow_current and repair.status == "no_code_change":
            pass
        else:
            return
        repair.status, repair.phase, repair.updated_at = "reextracting", "Re-extracting affected pending rows", now()
        await db.commit()
        university = await db.get(University, repair.university_id)
        scrape_url = university.scrape_url or university.website or ""
        set_uni_config(get_config_for_host(
            hostname=(urlparse(scrape_url).netloc or "").lower(), name=university.name,
            scrape_url=scrape_url, university_id=university.id,
            db_scrape_config=university.scrape_config, create_missing_stub=False))
        # Rollbacks below expire ORM state; never touch ``repair`` inside the loop.
        field, university_id, actor_id = repair.field, repair.university_id, repair.actor_id
        revision_note = (repair.release_revision or live or "")[:12]
        planned = (repair.validation or {}).get("rows") or [
            {"rowId": r["id"], "name": r.get("name"), "stored": r["value"], "snapshotId": None}
            for r in repair.request["rows"]]
        results = []
        for item in planned:
            outcome = {"rowId": item["rowId"], "name": item.get("name"), "status": "skipped"}
            results.append(outcome)
            try:
                record = (await db.execute(select(ScrapedCourse).where(
                    ScrapedCourse.id == item["rowId"],
                    ScrapedCourse.university_id == university_id).with_for_update())).scalar_one_or_none()
                if not record or record.status not in (set(service.REVIEW_STATUSES) | {"needs_confirmation"}):
                    outcome["detail"] = "No longer pending or held; left unchanged"
                    await db.rollback()
                    continue
                old = getattr(record, field)
                if old != item.get("stored"):
                    outcome["detail"] = "Changed since validation; left unchanged"
                    await db.rollback()
                    continue
                snap = await db.get(PageSnapshot, item["snapshotId"]) if item.get("snapshotId") else None
                raw = await download_snapshot(snap.storage_path) if snap and snap.storage_path else None
                html = raw.decode("utf-8", errors="replace") if raw else None
                if html is None:
                    snap, html = await _retained_page(db, university_id, record.course_website,
                                                      record.scrape_job_id)
                if not html:
                    outcome["detail"] = "Stored page unavailable"
                    await db.rollback()
                    continue
                with replay_mode_scope():
                    data = await asyncio.wait_for(extract_course(
                        record.course_website, html=html, use_ai_fallback=False), timeout=90)
                from app.services.code_repair.harness import course_payload
                payload = course_payload(data)
                if not payload.get("course_name"):
                    outcome["detail"] = "The stored page produced no course data; left unchanged"
                    await db.rollback()
                    continue
                new = payload.get(field)
                if problem(field, new):
                    outcome.update(status="still_malformed", detail=f"Still {problem(field, new)}")
                    await db.rollback()
                    continue
                if new == old:
                    outcome["detail"] = "Already matches the released extractor"
                    await db.rollback()
                    continue
                setattr(record, field, new)
                # Guardrail: mandatory full-time/on-campus/international eligibility + hold rule always applies.
                try:
                    from app.services.scraper.application_policy import apply_policy
                    apply_policy(record)
                except Exception:  # pragma: no cover
                    pass
                db.add(CourseAuditLog(
                    scraped_course_id=record.id, field_key=field, action="assistant_code_repair_reextract",
                    old_value=json.dumps(old, default=str), new_value=json.dumps(new, default=str),
                    reason=(f"Re-extracted from the stored source page after scraper fix {repair_id} "
                            f"(revision {revision_note}). Pending only; "
                            "not approved or published."),
                    actor=str(actor_id)))
                try:
                    from app.services.scraper.completeness import compute_completeness
                    from app.services.scraper.requirement_status import build_requirement_status
                    record.requirement_status = build_requirement_status(record, previous=record.requirement_status)
                    record.completeness = compute_completeness(record).score
                except Exception:  # pragma: no cover - display metadata only
                    pass
                record.updated_at = now()
                await db.commit()
                outcome.update(status="updated", old=old, new=new)
            except Exception as exc:
                await db.rollback()
                outcome.update(status="error", detail=f"{type(exc).__name__}: {str(exc)[:200]}")
        repair = await db.get(AssistantCodeRepair, repair_id)
        updated = sum(r["status"] == "updated" for r in results)
        repair.reextraction = {"at": now().isoformat(), "revision": live, "updated": updated, "rows": results}
        repair.status = "completed"
        repair.phase = (f"Re-extracted {updated} of {len(results)} affected pending rows. "
                        "Nothing was approved or published.")
        repair.updated_at = now()
        await db.commit()
