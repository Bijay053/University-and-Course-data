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
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.models.code_repair import AssistantCodeRepair
from app.services.assistant_field_anomalies import LABELS, problem
from app.services.code_repair import sandbox as sandbox_mod
from app.services.code_repair import targets

log = logging.getLogger(__name__)

ACTIVE = {"queued", "diagnosing", "drafting", "validating"}
RELEASING = {"release_approved", "releasing"}
MAX_AFFECTED_PAGES = 12
MAX_CONTROL_PAGES = 12
MAX_ATTEMPTS = 2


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


def public(repair: AssistantCodeRepair, *, can_release: bool = False) -> dict:
    validation = repair.validation or {}
    return {
        "id": repair.id,
        "field": repair.field,
        "fieldLabel": LABELS.get(repair.field, repair.field),
        "status": repair.status,
        "phase": repair.phase,
        "error": repair.error,
        "diagnosis": repair.diagnosis,
        "patch": repair.patch,
        "patchSha256": repair.patch_sha256,
        "files": sorted({e["path"] for e in repair.edits or []}),
        "validation": validation,
        "baseRevision": repair.base_revision,
        "approvedAt": repair.approved_at.isoformat() if repair.approved_at else None,
        "releaseRevision": repair.release_revision,
        "release": repair.release,
        "reextraction": repair.reextraction,
        "canRelease": bool(can_release and repair.status == "passed"),
        "createdAt": repair.created_at.isoformat() if repair.created_at else None,
        "updatedAt": repair.updated_at.isoformat() if repair.updated_at else None,
    }


# ── 1. start ─────────────────────────────────────────────────────────────────

def choose_field(found: list[dict]) -> str | None:
    counts: dict[str, int] = {}
    for item in found:
        if targets.supported(item["field"]):
            counts[item["field"]] = counts.get(item["field"], 0) + 1
    return max(sorted(counts), key=lambda f: counts[f]) if counts else None


async def start(service, thread_id: str, ctx: dict, found: list[dict]) -> dict | None:
    """Record and queue a code repair for a review-wide bug report."""
    from app.config import settings
    if not settings.assistant_code_repair_enabled:
        return None
    field = choose_field(found)
    if not field:
        return None
    rows = [{"id": i["id"], "name": i["name"], "url": i.get("url"), "value": i["value"],
             "reason": i["reason"]} for i in found if i["field"] == field and i.get("url")][:40]
    if not rows:
        return None
    async with service.AsyncSessionLocal() as db:
        existing = (await db.execute(select(AssistantCodeRepair).where(
            AssistantCodeRepair.university_id == ctx["university_id"],
            AssistantCodeRepair.field == field,
            AssistantCodeRepair.status.in_(ACTIVE | RELEASING),
        ).order_by(AssistantCodeRepair.created_at.desc()).limit(1))).scalar_one_or_none()
        if existing:
            return {"id": existing.id, "field": field, "reused": True}
        from app.models.scrape_assistant import ScrapeAssistantThread
        thread = await db.get(ScrapeAssistantThread, thread_id)
        repair = AssistantCodeRepair(
            id=uuid.uuid4().hex, university_id=ctx["university_id"], job_id=ctx["job"]["id"],
            thread_id=thread_id, actor_id=thread.actor_id if thread else 0, field=field,
            status="queued", phase="Queued: diagnosing the extractor from stored pages",
            request={"rows": rows},
        )
        db.add(repair)
        await db.commit()
    from app.tasks.code_repair_tasks import run_code_repair
    run_code_repair.apply_async(args=[repair.id], countdown=1)
    return {"id": repair.id, "field": field, "reused": False}


def chat_note(ref: dict | None) -> str:
    if not ref:
        return ""
    label = LABELS.get(ref["field"], ref["field"])
    if ref.get("reused"):
        return (f"\n\nA {label} extractor repair is already being prepared for this university; "
                "its progress is shown below.")
    return (f"\n\nI'm also diagnosing the {label} extractor from the stored source pages, so the same "
            "bug stops recurring on future scrapes. A drafted fix is tested in an isolated sandbox "
            "against this university's retained pages and the extractor's regression suites. "
            "Only a passing fix can be released, and only after the owner confirms it.")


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


async def collect_pages(db, repair: AssistantCodeRepair, inputs: Path) -> list[dict]:
    """Retained HTML for affected rows plus unaffected control rows."""
    from app.models import ScrapedCourse
    from app.services import scrape_assistant as service
    affected_ids = {row["id"] for row in repair.request["rows"]}
    records = {r.id: r for r in (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.id.in_(affected_ids)))).scalars()}
    controls = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == repair.university_id,
        ScrapedCourse.scrape_job_id == repair.job_id,
        ScrapedCourse.status.in_(service.REVIEW_STATUSES),
        ScrapedCourse.id.not_in(affected_ids),
    ).order_by(ScrapedCourse.id).limit(80))).scalars().all()
    pages, seen = [], set()

    async def add(record, role):
        url = record.course_website
        if not url or url in seen:
            return False
        snap, html = await _retained_page(db, repair.university_id, url, record.scrape_job_id)
        if not snap:
            return False
        seen.add(url)
        key = f"p{len(pages)}"
        path = inputs / f"{key}.html"
        path.write_text(html, encoding="utf-8")
        stored = getattr(record, repair.field, None)
        pages.append({"key": key, "url": url, "html_path": str(path), "role": role,
                      "rowId": record.id, "name": record.course_name, "snapshotId": snap.id,
                      "stored": stored, "reason": problem(repair.field, stored)})
        return True

    affected = 0
    for row in repair.request["rows"]:
        record = records.get(row["id"])
        if record and affected < MAX_AFFECTED_PAGES and await add(record, "affected"):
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


def evaluate(field: str, pages: list[dict], baseline: dict, patched: dict,
             base_tests: dict, new_tests: dict) -> dict:
    """Decide whether a draft passes. Pure: unit-tested without a sandbox."""
    before = {p["key"]: p for p in baseline["pages"]}
    after = {p["key"]: p for p in patched["pages"]}
    reasons, rows = [], []
    fixed = still_broken = 0
    for page in pages:
        b, a = before.get(page["key"], {}), after.get(page["key"], {})
        if a.get("error") and not b.get("error"):
            reasons.append(f"{page['name']}: the draft makes extraction fail ({a['error'][:160]})")
            continue
        if b.get("error"):
            continue
        bv, av = b["values"], a["values"]
        other = sorted(f for f in bv if f != field and bv.get(f) != av.get(f))
        if other:
            reasons.append(f"{page['name']}: the draft also changes {', '.join(other)}")
        old, new = bv.get(field), av.get(field)
        if page["role"] == "affected":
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
        elif old != new:
            if problem(field, old) and not problem(field, new) and new not in (None, "", []):
                fixed += 1  # the same bug also affected this course: an extra fix, not a regression
            else:
                reasons.append(f"{page['name']} (unaffected control course): {LABELS.get(field, field)} "
                               f"would change from {old!r} to {new!r}")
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
    return {
        "passed": not reasons,
        "reasons": reasons[:20],
        "fixed": fixed,
        "stillMalformed": still_broken,
        "rows": rows,
        "controls": sum(1 for p in pages if p["role"] == "control"),
        "tests": {"suites": new_tests.get("suites", []), "total": new_tests["total"],
                  "newFailures": new_failures, "preexistingFailures": base_tests["failed"]},
    }


async def run(repair_id: str) -> None:
    from app.database import AsyncSessionLocal
    from app.models import University
    async with AsyncSessionLocal() as db:
        repair = (await db.execute(select(AssistantCodeRepair).where(
            AssistantCodeRepair.id == repair_id).with_for_update(skip_locked=True))).scalar_one_or_none()
        if not repair or repair.status != "queued":
            return
        await _update(db, repair, status="diagnosing", phase="Loading stored source pages")
        university = await db.get(University, repair.university_id)
        work = Path(tempfile.mkdtemp(prefix="code-repair-inputs-"))
        boxes = []
        try:
            pages = await collect_pages(db, repair, work)
            if not any(p["role"] == "affected" for p in pages):
                await _update(db, repair, status="failed", phase="No stored pages",
                              error="None of the affected courses has a retained source page, so the "
                                    "bug cannot be reproduced safely. Rescrape the university first.")
                return
            scrape_url = university.scrape_url or university.website or ""
            yaml_path = targets.university_yaml(university.id, scrape_url)
            allowed = targets.editable_files(repair.field, yaml_path)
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
            baseline = await asyncio.to_thread(_replay, base_box, spec_path, work / "baseline.json")
            by_key = {p["key"]: p for p in baseline["pages"]}
            reproduced = []
            for page in pages:
                result = by_key.get(page["key"]) or {}
                if page["role"] == "affected" and result.get("values"):
                    value = result["values"].get(repair.field)
                    reason = problem(repair.field, value)
                    if reason:
                        reproduced.append({**page, "baseline": value, "reason": reason,
                                           "html": Path(page["html_path"]).read_text(encoding="utf-8")})
            diagnosis = {
                "affectedPages": sum(p["role"] == "affected" for p in pages),
                "controlPages": sum(p["role"] == "control" for p in pages),
                "reproduced": len(reproduced),
                "isolation": baseline.get("isolation"),
                "editableFiles": allowed,
                "examples": [{"name": p["name"], "url": p["url"], "stored": p["stored"],
                              "currentExtractor": p["baseline"], "reason": p["reason"]}
                             for p in reproduced[:6]],
            }
            if not reproduced:
                await _update(db, repair, diagnosis=diagnosis, base_revision=base_revision,
                              status="no_code_change", phase="Current extractor already produces clean values",
                              error=None)
                await reextract(repair.id, allow_current=True)
                return

            suites = targets.regression_suites(repair.field, allowed, _slug(university))
            await _update(db, repair, diagnosis=diagnosis, base_revision=base_revision,
                          phase=f"Running {len(suites)} regression suites on the current code")
            base_tests = await asyncio.to_thread(run_suites, base_box, suites, "baseline")
            if not base_tests["parsed"]:
                await _update(db, repair, status="failed", phase="Regression suites unavailable",
                              error="The extractor's regression suites could not run in the sandbox: "
                                    + base_tests["output"][-400:])
                return

            feedback, outcome, draft_result, files = None, None, None, {}
            for attempt in range(1, MAX_ATTEMPTS + 1):
                await _update(db, repair, status="drafting", phase=f"Drafting a fix (attempt {attempt})")
                from app.services.code_repair.drafting import draft
                draft_result = await draft(repair.thread_id, repair.field, reproduced, base_box.root,
                                           allowed, feedback)
                if not draft_result["edits"]:
                    feedback = None
                    outcome = {"passed": False, "reasons": [
                        "No safe automatic fix was drafted: " + (draft_result["explanation"] or
                                                                 draft_result["diagnosis"])[:400]]}
                    break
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
                    continue
                patched = await asyncio.to_thread(_replay, box, spec_path, work / f"patched{attempt}.json")
                new_tests = await asyncio.to_thread(run_suites, box, suites, f"patched{attempt}")
                new_tests["suites"] = suites
                outcome = evaluate(repair.field, pages, baseline, patched, base_tests, new_tests)
                outcome["attempt"] = attempt
                outcome["isolation"] = patched.get("isolation")
                if outcome["passed"]:
                    break
                feedback = "\n".join(outcome["reasons"])

            diagnosis["model"] = {k: draft_result.get(k) for k in ("diagnosis", "explanation")} if draft_result else None
            values = {"diagnosis": diagnosis, "validation": outcome}
            if files:
                values.update(edits=draft_result["edits"], patch=sandbox_mod.unified_patch(files),
                              patch_sha256=sandbox_mod.edits_digest(draft_result["edits"], files))
            if outcome and outcome.get("passed"):
                await _update(db, repair, status="passed", error=None,
                              phase="Fix passed sandbox validation; waiting for the owner to release it", **values)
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


# ── 3. owner release approval ───────────────────────────────────────────────

class ReleaseRefused(ValueError):
    pass


async def approve_release(db, repair_id: str, actor: dict, expected_sha: str) -> AssistantCodeRepair:
    """Owner confirmation for one production release of one passed fix."""
    from app.config import settings
    from app.services.assistant_import_pause import live_owner
    if not await live_owner(db, actor, lock=True):
        raise PermissionError("Only the portal owner can release scraper code changes.")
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
    repair.status, repair.phase = "release_approved", "Owner approved; waiting for the guarded release"
    repair.updated_at = now()
    from sqlalchemy.exc import IntegrityError
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ReleaseRefused("Another scraper fix is already waiting for release.") from exc
    return repair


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
                if not record or record.status not in service.REVIEW_STATUSES:
                    outcome["detail"] = "No longer pending; left unchanged"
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
