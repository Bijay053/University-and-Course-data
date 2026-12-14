"""Authenticated assistant endpoints. Only explicit confirmed, fenced actions mutate data."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.permissions import require_permission
from app.models import ScrapeRuntimeJob, ScrapedCourse, University
from app.models.scrape_assistant import ScrapeAssistantThread
from app.services import scrape_assistant as service
from app.services.assistant_history import LIVE_MESSAGE_LIMIT
from app.services.assistant_fix_outcome import FIX_OUTCOME_VERSION

router = APIRouter()
Database = Annotated[AsyncSession, Depends(get_db)]
Actor = Annotated[dict, Depends(require_permission("scraping.trigger"))]


@router.get("/universities/{university_id}/assistant-job")
async def latest_university_assistant_job(
    university_id: int,
    db: Database,
    _actor: Annotated[dict, Depends(require_permission("staged.view"))],
):
    """Return the latest scrape job ID for a university so staff can open the assistant
    on held/staged rows or completed history without starting a new scrape."""
    row = (await db.execute(
        select(ScrapeRuntimeJob.runtime_job_id, ScrapeRuntimeJob.status)
        .where(ScrapeRuntimeJob.university_id == university_id)
        .order_by(ScrapeRuntimeJob.started_at.desc(), ScrapeRuntimeJob.id.desc())
        .limit(1)
    )).first()
    if row is None:
        return {"jobId": None, "status": None}
    return {"jobId": row[0], "status": row[1]}


@router.get("/jobs/{job_id}/live-diagnostics")
async def live_diagnostics(job_id: str, db: Database,
                           actor: Annotated[dict, Depends(require_permission("scraping.view"))]):
    from app.services.live_scrape_diagnostics import inspect
    try:
        return await inspect(db, job_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


class ResumeImportsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consolidationComplete: StrictBool
    reason: str = Field(min_length=10, max_length=1000)


@router.get("/jobs/{job_id}/assistant/import-status")
async def assistant_import_status(job_id: str, db: Database, actor: Actor):
    from app.services.assistant_import_pause import provider_for_job, status, live_owner
    return status(await provider_for_job(db, job_id), await live_owner(db, actor))


@router.post("/jobs/{job_id}/assistant/resume-imports")
async def resume_assistant_imports(job_id: str, body: ResumeImportsBody, db: Database, actor: Actor):
    from app.models import CourseAuditLog
    from app.services.assistant_import_pause import provider_for_job, status, is_paused, live_owner
    if not await live_owner(db, actor, lock=True):
        raise HTTPException(403, "Only an owner administrator can resume provider imports.")
    if body.consolidationComplete is not True or len(body.reason.strip()) < 10:
        raise HTTPException(422, "Confirm consolidation is complete and record the review outcome.")
    university = await provider_for_job(db, job_id, lock=True)
    if is_paused(university):
        config = dict(university.scrape_config or {})
        config["assistant_imports_paused"] = False
        university.scrape_config = config
        db.add(CourseAuditLog(
            field_key="assistant_imports_paused", action="assistant_imports_resumed",
            old_value="true", new_value="false", actor=str(actor["id"]),
            reason=f"University {university.id}; job {job_id}; consolidation confirmed complete: {body.reason.strip()}",
        ))
    await db.commit()
    return status(university, True)


class PromptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    documentToken: str | None = Field(default=None, max_length=4000)
    documentTokens: list[str] | None = Field(default=None, min_length=1, max_length=5)


class DocumentUploadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=180)
    size: int = Field(gt=0, le=2_000_000)
    contentType: str


@router.post("/jobs/{job_id}/assistant/documents/upload-url")
async def document_upload(job_id: str, body: DocumentUploadBody, db: Database, actor: Actor):
    await owned_thread(job_id, actor, db)
    from app.config import settings
    if not settings.assistant_document_uploads_enabled:
        raise HTTPException(503, "Private storage uploads are not enabled. Link-based checks and staff-provided edits remain available.")
    from app.services.assistant_documents import request_upload
    try:
        return await request_upload(int(actor["id"]), job_id, body.filename, body.size, body.contentType)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/jobs/{job_id}/assistant/documents/content", status_code=201)
async def document_content(job_id: str, request: Request, db: Database, actor: Actor):
    await owned_thread(job_id, actor, db)
    from app.config import settings
    from app.services.assistant_documents import MAX_BYTES, verify, store_uploaded
    if not settings.assistant_document_uploads_enabled:
        raise HTTPException(503, "Private document uploads are not enabled.")
    token = request.headers.get("x-document-token", "")
    if len(token) > 4000:
        raise HTTPException(422, "Invalid document attachment.")
    try:
        data = verify(token, int(actor["id"]), job_id)
        if request.headers.get("content-type", "").split(";")[0].lower() != data.get("contentType", "application/pdf"):
            raise ValueError("Uploaded file type does not match the prepared attachment.")
        length = request.headers.get("content-length")
        if length is not None and int(length) != data["size"]:
            raise ValueError("Uploaded file size does not match the prepared attachment.")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BYTES or size > data["size"]:
                raise HTTPException(413, "PDF exceeds the prepared attachment size.")
            chunks.append(chunk)
        return await store_uploaded(token, int(actor["id"]), job_id, b"".join(chunks))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except HTTPException:
        raise
    except Exception:
        # Never return storage exception text, signed credentials or object keys.
        raise HTTPException(503, "Private document storage could not save this attachment. Prepare a new upload and retry.") from None


from app.services.scrape_agent_v2.access import enabled_for


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool
    courseUrls: list[str] | None = Field(default=None, max_length=20)
    courseIds: list[int] | None = Field(default=None, max_length=1000)


async def owned_thread(job_id: str, actor: dict, db, *, lock=False):
    job = await db.get(ScrapeRuntimeJob, job_id)
    if not job or job.university_id is None:
        raise HTTPException(404, "Scrape job not found.")
    stmt = select(ScrapeAssistantThread).where(
        ScrapeAssistantThread.job_id == job_id,
        ScrapeAssistantThread.actor_id == int(actor["id"]),
    )
    if lock:
        stmt = stmt.with_for_update()
    return job, (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()


async def reconcile_repair_status(job_id, session_id):
    # A historical repair can legitimately roll back its lifecycle transaction.
    # Keep that rollback away from the caller's locked conversation: otherwise
    # SQLAlchemy expires it and the next attribute access performs implicit IO.
    from app.database import AsyncSessionLocal
    from app.services import ai_repair_workflow
    async with AsyncSessionLocal() as repair_db:
        return await ai_repair_workflow.reconcile(job_id, session_id, repair_db)


async def response(thread, db, job_id=None):
    if thread is None:
        from app.services.review_counts import pending_counts
        job=await db.get(ScrapeRuntimeJob,job_id) if job_id else None
        counts=await pending_counts(db,job.university_id,job_id) if job else None
        university=await db.get(University,job.university_id) if job else None
        return {"universityId":job.university_id if job else None,
                "universityName":university.name if university else None,
                "reviewCounts":counts,"threadId": None, "status": "idle", "phase": "", "error": None, "messages": [],
                "activity": [], "queuedAt": None, "startedAt": None, "updatedAt": None}
    # Full durable history is retained; only the recent action window is live.
    prefix = list(thread.messages[:-LIVE_MESSAGE_LIMIT])
    messages = deepcopy(thread.messages[-LIVE_MESSAGE_LIMIT:])
    from app.services.assistant_pending_automation import supersede_changed_merges, supersede_document_previews
    changed = supersede_document_previews(messages, thread.turn_id)
    changed = (await supersede_changed_merges(service, db, messages)) or changed
    for message in messages:
        for action in message.get("actions", []):
            if action["kind"] == "runtime_tuning" and action["state"] == "running":
                from app.services.scrape_runtime_controls import acknowledgement, control
                runtime_job = await db.get(ScrapeRuntimeJob, thread.job_id)
                action["state"], action["resultSummary"] = acknowledgement(
                    runtime_job, action, await control(db, runtime_job))
                if action["state"] == "error":
                    action["error"] = action["resultSummary"]
                changed = True
                continue
            if action["state"] not in {"starting", "running"} and not (
                action["kind"] == "repair_catalogue" and action.get("_sessionId")
                and action["state"] in {"error", "needs_review"}
            ) and not (
                action["kind"] == "fix_fields" and action.get("jobId")
                and action["state"] in {"completed", "error", "needs_review"}
                and action.get("_fixOutcomeVersion") != FIX_OUTCOME_VERSION
            ):
                continue
            target = await db.get(ScrapeRuntimeJob, action.get("jobId")) if action.get("jobId") else None
            if action["kind"] == "fix_fields" and action["state"] in {"completed", "error", "needs_review"} and target is None:
                action["state"] = "needs_review"
                action["resultSummary"] = (
                    "The historical correction results are no longer available. "
                    "The old completion label does not verify a course correction. "
                    "No new operation was run.")
                action["error"] = action["resultSummary"]
                action["_fixOutcomeVersion"] = FIX_OUTCOME_VERSION
                changed = True
                continue
            if action["kind"] == "retry_failed" and target:
                action["progress"] = {"current": target.current or 0, "total": target.total_found or 0, "status": target.status}
                if target.status not in {"queued", "running", "awaiting_approval"}:
                    from app.services.selective_retry import outcomes
                    results = await outcomes(db, target)
                    staged = sum(r["status"] == "staged" for r in results)
                    skipped = sum(r["status"] == "skipped" for r in results)
                    unresolved = len(results) - staged - skipped
                    action.update(courseResults=results,
                        state="completed" if not unresolved and target.status in {"completed", "completed_with_warnings"} else "error",
                        resultSummary=f"{staged} URLs stored pending, {skipped} skipped, {unresolved} unverified. Nothing published.")
                    if unresolved:
                        action["error"] = "Some selected URLs remain unverified; successful work was preserved."
                changed = True
                continue
            if action["kind"] == "repair_catalogue" and action.get("_sessionId"):
                session = await reconcile_repair_status(thread.job_id, action["_sessionId"])
                status = session.get("status", "queued")
                state = session.get("autonomous") or {}
                if state.get("verification_job_id"):
                    action["jobId"] = state["verification_job_id"]
                    target = await db.get(ScrapeRuntimeJob, state["verification_job_id"], populate_existing=True)
                if not session:
                    action["state"] = "error"
                    action["error"] = "The repair audit could not be loaded. Check job progress before retrying."
                elif status == "completed" and state.get("phase") == "verified":
                    action["state"] = "completed"
                elif status == "completed":
                    from app.services.assistant_repair_outcome import partial_recovery
                    outcome = partial_recovery(session)
                    if outcome:
                        action.update(state="needs_review", resultSummary=outcome.pop("summary"),
                                      verificationOutcome=outcome)
                        action.pop("error", None)
                    else:
                        action["state"] = "error"
                        reason = state.get("reason") or session.get("final_verdict") or "Verification still needs human review."
                        action["error"] = str(reason)[:700] + " No approval or publication was performed."
                elif status in {"failed", "error", "blocked", "cancelled", "stopped"}:
                    action["state"] = "error"
                    reason = state.get("reason") or session.get("error") or session.get("final_verdict")
                    probe = session.get("live_probe") or {}
                    if probe.get("accepted") is False and probe.get("course_pages") == 0:
                        reason = "The repair could not verify official course pages."
                        failed = next((sample.get("reason") for sample in probe.get("samples", [])
                                       if sample.get("reason")), None)
                        if failed:
                            reason += " " + failed
                    action["error"] = (str(reason or "Repair stopped before verification.")[:700]
                                       + " No verified recovery was completed.")
                action["progress"] = {"current": session.get("current_attempt", 0), "total": 5, "status": status}
                if state.get("verification_job_id") and target is not None:
                    action["progress"] = {
                        "current": target.current or 0,
                        "total": target.total_found or action.get("courseCount", 0),
                        "status": target.status,
                    }
                changed = True
            elif target is not None:
                action["progress"] = {"current": target.current or 0, "total": target.total_found or action["courseCount"], "status": target.status}
                if action["kind"] in {"review_courses", "recover_catalogue"} and target.status not in {"queued", "running", "awaiting_approval"}:
                    from app.services.assistant_recovery_results import review_course_results, recovery_completion
                    results, complete, summary = await review_course_results(
                        db, target, action.get("_requestedUrls", []), service.REVIEW_STATUSES,
                    )
                    action["state"], summary = recovery_completion(results, complete, summary)
                    action["courseResults"] = results
                    action["resultSummary"] = summary
                    if action["state"] == "completed":
                        action.pop("error", None)
                    else:
                        action["error"] = summary
                elif target.status in {"completed", "completed_with_warnings"} or (
                    action["kind"] == "fix_fields" and target.status == "completed_with_errors"
                ):
                    action["state"] = "completed"
                    if action["kind"] == "fix_fields":
                        from app.services.assistant_fix_outcome import fix_outcome, verified_ielts_ids
                        from app.routers.scrape import _bulk_fix_job_dict
                        outcome_job = _bulk_fix_job_dict(target)
                        verified = await verified_ielts_ids(db, action, outcome_job, target.university_id)
                        action["state"], action["resultSummary"], action["courseResults"] = fix_outcome(
                            action, outcome_job, verified)
                        action["_fixOutcomeVersion"] = FIX_OUTCOME_VERSION
                        if action["state"] == "needs_review":
                            action["error"] = action["resultSummary"]
                        else:
                            action.pop("error", None)
                    elif action["kind"] == "scan_catalogue":
                        action["resultSummary"] = f"Discovery finished: {target.total_found or 0} found, {target.imported or 0} staged, {target.skipped or 0} skipped, {target.errors or 0} errors. Nothing was published."
                        from app.services.scraper.pending_imports import attempt_summary
                        attempts = await attempt_summary(db, target.runtime_job_id, target.university_id)
                        reused = [a for a in attempts.values() if a["existingReviewIds"]]
                        conflicts = sum(bool(a["conflictingFields"]) for a in reused)
                        if reused:
                            action["resultSummary"] += (
                                f" {len(reused)} source page(s) linked existing pending reviews without changing stored values;"
                                f" {conflicts} have differing attempt evidence requiring review."
                            )
                elif target.status not in {"queued", "running", "awaiting_approval"}:
                    action["state"] = "error"
                    action["error"] = "The correction job stopped. Review its results before retrying."
                    if action["kind"] == "fix_fields":
                        action["_fixOutcomeVersion"] = FIX_OUTCOME_VERSION
                changed = True
            elif action["kind"] == "recheck_held":
                live_task = _RECHECK_HELD_BY_ACTION.get(action["id"])
                if live_task is not None and not live_task.done():
                    pass  # actively running in this worker
                elif service.now() - thread.updated_at > timedelta(seconds=45):
                    meta = action.get("_recheckMeta")
                    if isinstance(meta, dict) and meta.get("ids"):
                        action["resultSummary"] = "Resuming verifier recheck after server restart..."
                        action.pop("error", None)
                        thread.updated_at = service.now()
                        _spawn_recheck_held_task(
                            thread.id, action["id"],
                            int(meta["university_id"]),
                            str(meta.get("home_url") or ""),
                            str(meta.get("actor_label") or "assistant"),
                            list(meta["ids"]),
                            dict(meta.get("before_reasons") or {}),
                        )
                        changed = True
                    elif service.now() - thread.updated_at > timedelta(minutes=3):
                        action["state"] = "error"
                        action["error"] = "Verifier recheck was interrupted by a server restart. Click Retry to run it again."
                        changed = True
            elif service.now() - thread.updated_at > timedelta(minutes=3):
                action["state"] = "error"
                action["error"] = "Dispatch could not be confirmed. Check existing jobs before starting another correction."
                changed = True
    from app.services.assistant_action_result import clear_nonfailure_error
    for message in messages:
        for action in message.get("actions", []):
            if clear_nonfailure_error(action):
                changed = True
    if changed:
        thread.messages = prefix + messages
        await db.commit()
    if thread.status == "researching" and service.now() - thread.updated_at > timedelta(seconds=100):
        thread.status, thread.run_id = "queued", None
        thread.phase, thread.error = "Reconnecting interrupted research", None
        items = [dict(item) for item in (thread.activity or [])]
        for item in items:
            if item["status"] == "running":
                item["status"] = "error"
                item["detail"] = "This attempt was interrupted; a fenced new attempt will continue."
        thread.activity = items + [service.event("Reconnecting interrupted research", status="info")]
        thread.updated_at = service.now()
        await db.commit()
    public = deepcopy(messages)
    from app.services.assistant_documents import message_image, public_attachments
    for position, (original, visible) in enumerate(zip(messages, public), start=len(prefix) + 1):
        visible.update(threadId=thread.id, jobId=thread.job_id, position=position)
        image = message_image(original, thread.actor_id, thread.job_id)
        attachments = public_attachments(original, thread.actor_id, thread.job_id)
        if attachments:
            visible["attachments"] = attachments
        if image:
            visible["attachment"] = {"filename": image["filename"], "contentType": image["contentType"]}
    live_phase = thread.phase
    if thread.status == "ready":
        current_start = max((index for index, message in enumerate(messages)
                             if message["role"] == "user"), default=0)
        actions = [action for message in messages[current_start:] for action in message.get("actions", [])
                   if action.get("kind") not in {"undo_exclusion", "undo_staff_location", "undo_intake_merge", "undo_name_cleanup", "undo_import_cleanup"}]
        if any(action["state"] in {"starting", "running"} for action in actions):
            live_phase = "Research complete — work is running. Results are not yet verified."
        elif actions and actions[-1]["state"] == "completed":
            live_phase = actions[-1].get("resultSummary") or "Confirmed job finished. Open its review to inspect the results."
        elif actions and actions[-1]["state"] in {"error", "needs_review"}:
            live_phase = "Confirmed work needs attention. See the action result above."
        elif actions and actions[-1]["state"] == "proposed":
            automatic = (not actions[-1].get("requiresConfirmation")
                         and (actions[-1].get("courseCount", 0) <= 10 or actions[-1].get("automaticPending"))
                         and any(message.get("autoRun") for message in messages[current_start:] if message["role"] == "user"))
            live_phase = ("Preparing automatic execution. No changes applied yet." if automatic
                          else "Action proposed. No changes applied.")
    for message in public:
        for key in list(message):
            if key.startswith("_"):
                del message[key]
        for action in message.get("actions", []):
            for key in list(action):
                if key.startswith("_"):
                    del action[key]
    activity = [{key: value for key, value in item.items() if not key.startswith("_")}
                for item in (thread.activity or [])]
    # Hydrate pre-chat records without rewriting their historical text.
    if public and activity:
        user_index = next((i for i in range(len(public) - 1, -1, -1) if public[i]["role"] == "user"), None)
        if user_index is not None:
            public[user_index].setdefault("turnId", thread.turn_id)
            if thread.status not in service.ACTIVE and public[-1]["role"] == "assistant":
                public[-1].setdefault("turnId", thread.turn_id)
                public[-1].setdefault("activity", activity)
    queued_at = next((item["createdAt"] for item in reversed(public) if item["role"] == "user"), None)
    started_at = next((item["at"] for item in activity if item["id"].startswith("started-")), None)
    related = []
    latest_prompt = next((item["content"] for item in reversed(messages) if item["role"] == "user"), "")
    if latest_prompt:
        source = await db.get(ScrapeRuntimeJob, thread.job_id)
        university = await db.get(University, source.university_id) if source else None
        if university:
            # Navigation keeps recent results discoverable when the next
            # question names a different course. Research/action scope still
            # follows only the current request.
            urls = []
            home = university.scrape_url or university.website or ""
            for message in reversed(messages):
                if message["role"] != "user":
                    continue
                for value in service.requested_course_urls(message["content"], [message], home):
                    if value not in urls:
                        urls.append(value)
                if len(urls) >= 3:
                    break
            urls = urls[:3]
            inventory = await service.inventory_for_urls(university.id, urls)
            seen = {thread.job_id}
            for item in inventory["otherReviews"]:
                if item["status"] in service.REVIEW_STATUSES and item["jobId"] and item["jobId"] not in seen:
                    related.append({"jobId": item["jobId"], "courseName": item["name"], "status": item["status"]})
                    seen.add(item["jobId"])
                if len(related) == 3:
                    break
    from app.services.review_counts import pending_counts
    count_job=await db.get(ScrapeRuntimeJob,thread.job_id)
    counts=await pending_counts(db,count_job.university_id,thread.job_id) if count_job else None
    university=await db.get(University,count_job.university_id) if count_job else None
    return {"universityId":count_job.university_id if count_job else None,
            "universityName":university.name if university else None,
            "reviewCounts":counts,"threadId": thread.id, "turnId": thread.turn_id, "status": thread.status, "phase": live_phase,
            "error": thread.error, "messages": public, "messageCount": len(thread.messages), "activity": activity,
            "queuedAt": queued_at, "startedAt": started_at, "updatedAt": thread.updated_at.isoformat(),
            "relatedReviews": related}


@router.get("/jobs/{job_id}/assistant/history")
async def get_assistant_history(
    job_id: str, db: Database, actor: Actor,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    job = await db.get(ScrapeRuntimeJob, job_id)
    if not job or job.university_id is None:
        raise HTTPException(404, "Scrape job not found.")
    from app.services.assistant_history import university_history
    try:
        result=await university_history(db, job.university_id, int(actor["id"]), cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    university=await db.get(University,job.university_id)
    return {**result,"universityId":job.university_id,
            "universityName":university.name if university else None}


@router.get("/jobs/{job_id}/assistant")
async def get_assistant(job_id: str, db: Database, actor: Actor):
    _, thread = await owned_thread(job_id, actor, db, lock=True)
    result = await response(thread, db, job_id)
    await db.commit()
    if thread and result["status"] == "queued":
        from app.services.scrape_assistant_runner import schedule
        schedule(thread.id, thread.turn_id)
    elif thread and result["status"] == "ready" and thread.messages:
        from app.config import settings
        from app.services.assistant_pending_automation import enabled, schedule
        if enabled(settings, thread.actor_id) and any(
            a.get("automaticPending") and a.get("state") == "proposed"
            for a in thread.messages[-1].get("actions", [])
        ):
            schedule(service, thread.id, thread.turn_id)
    return result


@router.get("/jobs/{job_id}/assistant/messages/{turn_id}/attachments/{attachment_index}")
async def message_attachment_content(job_id: str, turn_id: str, attachment_index: int,
                                     db: Database, actor: Actor):
    from urllib.parse import quote
    from app.services.assistant_documents import message_attachments, read_bytes
    _, thread = await owned_thread(job_id, actor, db)
    message = next((m for m in (thread.messages if thread else [])
                    if m.get("role") == "user" and m.get("turnId") == turn_id), {})
    data = next((data for index, data in message_attachments(message, int(actor["id"]), job_id)
                 if index == attachment_index), None)
    if data is None:
        raise HTTPException(404, "Attachment not found.")
    try:
        raw = await read_bytes(data)
    except Exception:
        raise HTTPException(404, "Attachment is no longer available.") from None
    return Response(raw, media_type=data["contentType"], headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline; filename*=UTF-8''" + quote(data["filename"], safe=""),
    })


@router.get("/jobs/{job_id}/assistant/messages/{turn_id}/image")
async def message_image_content(job_id: str, turn_id: str, db: Database, actor: Actor):
    from app.services.assistant_documents import message_image, read_bytes
    _, thread = await owned_thread(job_id, actor, db)
    message = next((m for m in (thread.messages if thread else [])
                    if m.get("role") == "user" and m.get("turnId") == turn_id), None)
    image = message_image(message or {}, int(actor["id"]), job_id)
    if not image:
        raise HTTPException(404, "Image attachment not found.")
    try:
        raw = await read_bytes(image)
    except Exception:
        raise HTTPException(404, "Image attachment is no longer available.") from None
    return Response(raw, media_type=image["contentType"], headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    })


@router.post("/jobs/{job_id}/assistant", status_code=202)
async def prompt_assistant(job_id: str, body: PromptBody, db: Database, actor: Actor):
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(422, "Describe what you want checked.")
    await owned_thread(job_id, actor, db)
    tokens = body.documentTokens or ([body.documentToken] if body.documentToken else [])
    if body.documentToken and body.documentTokens:
        raise HTTPException(422, "Use one attachment list, not both attachment formats.")
    if tokens:
        from app.services.assistant_documents import validate_tokens
        try:
            validate_tokens(tokens, int(actor["id"]), job_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    await db.execute(insert(ScrapeAssistantThread).values(
        id=uuid.uuid4().hex, job_id=job_id, actor_id=int(actor["id"]),
        turn_id=uuid.uuid4().hex, status="idle", phase="", messages=[], updated_at=service.now(),
    ).on_conflict_do_nothing(index_elements=["job_id", "actor_id"]))
    _, thread = await owned_thread(job_id, actor, db, lock=True)
    if thread.status in service.ACTIVE and service.now() - thread.updated_at < timedelta(minutes=3):
        raise HTTPException(409, "An investigation is already in progress.")
    if any(a["state"] in {"starting", "running"} for m in thread.messages for a in m.get("actions", [])):
        raise HTTPException(409, "Wait for the current correction to finish before starting another investigation.")
    service.archive_activity(thread)
    turn = uuid.uuid4().hex
    thread.turn_id = turn
    thread.status, thread.phase, thread.error = "queued", "Starting the assistant", None
    thread.run_id = None
    thread.activity = [service.event("Request received", status="completed",
                                     detail="Preparing a bounded, official-source investigation.")]
    from app.services.scrape_assistant_autorun import execution_requested
    from app.config import settings
    thread.messages = list(thread.messages) + [{
        "role": "user", "content": prompt, "createdAt": service.now().isoformat(), "turnId": turn, "autoRun": execution_requested(prompt),
        "_engine":"v2" if enabled_for(settings,actor["id"]) else "legacy",
        "_documentToken": tokens[0] if len(tokens) == 1 else None,
        "_documentTokens": tokens if len(tokens) > 1 else None,
    }]
    thread.updated_at = service.now()
    await db.commit()
    try:
        from app.services.scrape_assistant_runner import schedule
        if not schedule(thread.id, turn):
            thread.phase = "Waiting for an assistant research slot"
            await db.commit()
    except Exception:
        thread.status, thread.error = "error", "The assistant could not start. No changes were made; try again."
        await db.commit()
    return await response(thread, db)


@router.post("/jobs/{job_id}/assistant/actions/{action_id}")
async def confirm_action(job_id: str, action_id: str, body: ConfirmBody, db: Database, actor: Actor):
    if body.confirm is not True:
        raise HTTPException(422, "Explicit confirmation is required.")
    job, thread = await owned_thread(job_id, actor, db, lock=True)
    if thread is None:
        raise HTTPException(404, "Assistant conversation not found.")
    messages = deepcopy(thread.messages)
    action = next((a for m in messages[-LIVE_MESSAGE_LIMIT:] for a in m.get("actions", []) if a["id"] == action_id), None)
    if action is None:
        raise HTTPException(404, "Proposed action not found.")
    if action["kind"] == "document_update" and action.get("_turnId") != thread.turn_id:
        raise HTTPException(409, "Document preview belongs to an earlier request.")
    if action["kind"] == "retry_failed":
        if action.get("_turnId") != thread.turn_id or action.get("_sourceId") != job_id:
            raise HTTPException(409, "This retry proposal belongs to an older request.")
        if action["state"] != "proposed":
            return await response(thread, db, job_id)
        if thread.status in service.ACTIVE:
            raise HTTPException(409, "Wait for the investigation to finish.")
        expected_turn = thread.turn_id
        from app.services.selective_retry import queue
        try:
            child = await queue(db, action, int(actor["id"]))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        # Queue commits before broker dispatch. Re-lock after that boundary so
        # a newer prompt/cancellation cannot be overwritten by this receipt.
        current = (await db.execute(select(ScrapeAssistantThread).where(
            ScrapeAssistantThread.id == thread.id,
            ScrapeAssistantThread.turn_id == expected_turn,
        ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if current is None:
            _, latest = await owned_thread(job_id, actor, db)
            return await response(latest, db, job_id)
        thread = current
        messages = deepcopy(thread.messages)
        action = next(a for m in messages for a in m.get("actions", []) if a["id"] == action_id)
        action.update(state="running", jobId=child.runtime_job_id)
        thread.messages = messages
        await db.commit()
        return await response(thread, db, job_id)
    if action["state"] != "proposed":
        return await response(thread, db)  # Idempotent confirmation; never dispatch twice.
    from app.services.assistant_import_pause import IMPORT_KINDS, PAUSE_REASON, provider_for_job, is_paused
    if action["kind"] in IMPORT_KINDS:
        from app.services.assistant_action_scope import action_forbidden, action_request, REASON
        if action_forbidden(action_request(messages, action_id), action["kind"], action):
            raise HTTPException(409, REASON)
        university = await provider_for_job(db, job_id, lock=True)
        if is_paused(university):
            raise HTTPException(409, PAUSE_REASON)
    if thread.status in service.ACTIVE:
        raise HTTPException(409, "Wait for the investigation to finish.")
    if action["kind"] == "update_published_eligibility":
        from app.services.assistant_published_repair import apply as apply_published
        try:
            await apply_published(db, thread, action, job.university_id, actor)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return await response(thread, db, job_id)
    if action["kind"] == "document_update":
        from app.services.assistant_document_review import apply
        try:
            await apply(db, thread, action, job.university_id, actor)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        thread.messages = messages
        await db.commit()
        return await response(thread, db, job_id)
    if action["kind"] == "runtime_tuning":
        if action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "Runtime preview belongs to an older request.")
        from app.services.scrape_runtime_controls import enqueue
        try:
            await enqueue(db, job_id, action, actor["id"])
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        thread.messages = messages
        await db.commit()
        return await response(thread, db)
    if action["kind"] in {"merge_intakes", "undo_intake_merge"}:
        undo = action["kind"] == "undo_intake_merge"
        if not undo and action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "This consolidation preview belongs to an older request")
        from app.services.assistant_intake_consolidation import apply as merge_intakes, undo_proposal
        try:
            await merge_intakes(service, db, action, job.university_id, actor["id"], undo=undo)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(409, str(exc)) from exc
        if not undo:
            message = next(m for m in messages if any(a["id"] == action_id for a in m.get("actions", [])))
            message["actions"].append(undo_proposal(action))
        thread.messages = messages
        await db.commit()
        return await response(thread, db, job_id)
    if action["kind"] in {"cleanup_import_duplicates", "undo_import_cleanup"}:
        from app.services.assistant_import_cleanup import apply as apply_cleanup, undo_proposal
        undo = action["kind"] == "undo_import_cleanup"
        if not undo and action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "This import cleanup belongs to an older request")
        try:
            await apply_cleanup(service, db, action, job.university_id, actor["id"], undo=undo)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(409, str(exc)) from exc
        if not undo:
            message = next(m for m in messages if any(a["id"] == action_id for a in m.get("actions", [])))
            message["actions"].append(undo_proposal(action))
        thread.messages = messages
        await db.commit()
        return await response(thread, db, job_id)
    if action["kind"] in {"cleanup_names", "undo_name_cleanup"}:
        from app.services.assistant_name_cleanup import apply as apply_cleanup, undo_proposal
        undo = action["kind"] == "undo_name_cleanup"
        if not undo and action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "This cleanup belongs to an older request")
        try:
            await apply_cleanup(service, db, action, job.university_id, actor["id"], undo=undo)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(409, str(exc))
        if not undo:
            message = next(m for m in messages if any(a["id"] == action_id for a in m.get("actions", [])))
            message["actions"].append(undo_proposal(action))
        thread.messages = messages
        await db.commit()
        return await response(thread, db, job_id)
    if action["kind"] == "staff_edit":
        if action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "This staff preview belongs to an older request")
        from app.services.assistant_staff_edits import apply as apply_staff_edit
        try:
            if action.get("_englishRestoration"):
                from app.models.user import User
                from app.services.assistant_staff_edits import permissions
                from app.services.assistant_english_restoration import apply as apply_english_restoration
                permissions(await db.get(User, int(actor["id"])))
                await apply_english_restoration(service, db, action, job_id, job.university_id, actor["id"])
            else:
                await apply_staff_edit(service, db, action, job.university_id, actor["id"], confirmed=True)
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(409, str(exc))
        thread.messages = messages
        await db.commit()
        return await response(thread, db)
    if action["kind"] in {"staff_location","undo_staff_location"}:
        if action["kind"]=="staff_location" and action.get("_turnId")!=thread.turn_id:
            raise HTTPException(409,"This location preview belongs to an older request")
        from app.services.assistant_staff_locations import apply as apply_locations
        try:
            await apply_locations(service,db,action,job.university_id,actor["id"],confirmed=True,
                                  undo=action["kind"]=="undo_staff_location")
        except ValueError as exc:
            await db.rollback()
            raise HTTPException(409,str(exc))
        if action["kind"]=="staff_location":
            from app.services.assistant_staff_locations import undo_proposal
            next(m for m in messages if any(a["id"]==action_id for a in m.get("actions",[])))["actions"].append(undo_proposal(action))
        thread.messages=messages
        await db.commit()
        return await response(thread,db)
    if action["kind"] == "approve_course":
        from app.permissions import user_has_permission
        from app.routers.scrape import staged_approve
        if not user_has_permission(actor, "staged.approve"):
            raise HTTPException(403, "Missing permission: staged.approve")
        if action["_turnId"] != thread.turn_id:
            raise HTTPException(409, "Approval belongs to an earlier request.")
        row = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id == action["_ids"][0],
            ScrapedCourse.scrape_job_id == job_id,
            ScrapedCourse.university_id == job.university_id,
        ).with_for_update())).scalar_one_or_none()
        if not row or row.status not in service.REVIEW_STATUSES or service.row_version(row) != action["_versions"].get(str(row.id)):
            raise HTTPException(409, "Course changed. Review it again before publishing.")
        await staged_approve(row.id, db, actor, {})
        action["state"] = "completed"
        action["resultSummary"] = "Approved through the normal publication checks."
        thread.messages = messages
        await db.commit()
        return await response(thread, db)
    if action["kind"] == "undo_exclusion":
        from datetime import datetime
        from app.models import ScrapeFeedback
        records = (await db.execute(select(ScrapedCourse).where(
            # Pending lists span a university's resume chain; ids, university
            # and the exact excluded version fence the restore.
            ScrapedCourse.id.in_([r["id"] for r in action["_undo"]]),
            ScrapedCourse.university_id == job.university_id,
        ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()
        originals = {r["id"]: r for r in action["_undo"]}
        if len(records) != len(originals) or any(
            r.status != "rejected" or service.row_version(r) != originals[r.id]["excludedVersion"]
            or r.rejection_reason != originals[r.id]["excludedReason"]
            or not r.reviewed_at or r.reviewed_at.isoformat() != originals[r.id]["excludedAt"]
            for r in records
        ):
            raise HTTPException(409, "A record changed since exclusion. Nothing was restored.")
        for row in records:
            old = originals[row.id]
            feedback = (await db.execute(select(ScrapeFeedback).where(
                ScrapeFeedback.scraped_course_id == row.id,
                ScrapeFeedback.reason == old["excludedReason"],
                ScrapeFeedback.issue_type == "manual_reject",
            ))).scalars().all()
            for item in feedback:
                item.status = "resolved"
            row.status, row.rejection_reason = old["status"], old["reason"]
            row.reviewed_at = datetime.fromisoformat(old["reviewedAt"]) if old["reviewedAt"] else None
            db.add(ScrapeFeedback(university_id=job.university_id, scraped_course_id=row.id,
                                 course_name=row.course_name, issue_type="assistant_undo",
                                 reason=f"Reviewer {actor['id']} restored assistant exclusion {action_id}",
                                 status="resolved"))
        action["state"] = "completed"
        action["resultSummary"] = f"Restored {len(records)} pending records. Nothing was published."
        thread.messages = messages
        await db.commit()
        return await response(thread, db)
    if action["kind"] in {"exclude_domestic", "exclude_online", "exclude_non_course"}:
        if action.get("_turnId") != thread.turn_id:
            raise HTTPException(409, "This proposal belongs to an older request. Check the current review again.")
        from app.services.assistant_eligibility import persist
        run_id = uuid.uuid4().hex
        action["state"] = "superseded"
        thread.messages = messages
        thread.status, thread.run_id = "researching", run_id
        turn_id, thread_id = thread.turn_id, thread.id
        await db.commit()
        await persist(service, thread_id, turn_id, run_id,
                      action["_ctx"], action["_rows"],
                      {int(k): tuple(v) for k, v in action["_results"].items()},
                      confirmed=True)
        await db.refresh(thread)
        return await response(thread, db)
    uni = (await db.execute(select(University).where(University.id == job.university_id).with_for_update())).scalar_one()
    # Only runtime_tuning mutates university.scrape_config; other actions
    # (recheck_held, confirm_held, fix_fields, normalize_review, etc.) must not
    # fail due to background config/verify churn.
    if (
        action["kind"] == "runtime_tuning"
        and action.get("_configVersion")
        and service.fingerprint(uni.scrape_config or {}) != action.get("_configVersion")
    ):
        raise HTTPException(409, "University settings changed. Ask the assistant to investigate again.")
    if action["kind"] == "review_courses":
        from app.services.assistant_catalogue import is_course_candidate_url
        if any(not is_course_candidate_url(value) for value in action.get("_requestedUrls", [])):
            raise HTTPException(422, "Supply an official course-detail page, not a news or event page.")
    if action["kind"] == "recover_catalogue":
        from app.services.assistant_catalogue import compare_candidates, is_course_candidate_url
        selected = list(dict.fromkeys(body.courseUrls or []))
        if not selected or any(url not in action.get("_requestedUrls", []) or not is_course_candidate_url(url) for url in selected):
            raise HTTPException(422, "Select 1–20 courses from this comparison.")
        candidates = [{"url": url, "title": url} for url in selected]
        current = await compare_candidates(candidates, job.university_id, service.AsyncSessionLocal)
        if any(row["status"] != "missing" for row in current):
            raise HTTPException(409, "A selected course is now recorded. Compare the catalogue again before recovering it.")
        action["_requestedUrls"], action["courseCount"] = selected, len(selected)
    elif body.courseUrls is not None:
        raise HTTPException(422, "Course selection is only supported for catalogue recovery.")
    if action["kind"] == "fix_fields":
        ids = action.get("_ids", [])
        # Context is provider-wide across runs for this university; do not
        # restrict to a single scrape_job_id, and re-validate live reviewable
        # rows so background verify/recheck/dedupe writes never invalidate a
        # bulk re-extraction plan.
        rows = (await db.execute(select(ScrapedCourse).where(
            ScrapedCourse.id.in_(ids),
            ScrapedCourse.university_id == job.university_id,
            ScrapedCourse.status.in_(service.REVIEW_STATUSES),
        ).with_for_update())).scalars().all()
        if not rows:
            raise HTTPException(409, "No matching review records remain. Investigate again before applying this plan.")
        has_literal_targets = any(
            k in action for k in ("_savedIntakeTargets", "_savedLocationTargets", "_savedEnglishTargets")
        )
        if has_literal_targets:
            # Keep only rows whose version still matches for literal value writes.
            versions = action.get("_versions") or {}
            if versions:
                rows = [r for r in rows if service.row_version(r) == versions.get(str(r.id))]
                if not rows:
                    raise HTTPException(409, "Review records changed. Investigate again before applying this plan.")
        action["_ids"] = [r.id for r in rows]
        action["courseCount"] = len(rows)
    action["state"] = "starting"
    # Detach the operation's local tree before flushing the ORM JSON. Later
    # in-place edits must not mutate the ORM's already-flushed baseline.
    thread.messages, thread.updated_at = deepcopy(messages), service.now()
    await db.flush()
    _recheck_bg_args = None
    try:
        if action["kind"] == "fix_fields" and "_savedIntakeTargets" in action:
            from app.services.assistant_saved_intake_apply import apply_saved_intakes
            try:
                await apply_saved_intakes(
                    service, db, thread, action, rows, job.university_id, actor)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        elif action["kind"] == "fix_fields" and "_savedLocationTargets" in action:
            from app.services.assistant_saved_location_apply import apply_saved_locations
            try:
                await apply_saved_locations(
                    service, db, thread, action, rows, job.university_id, actor)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        elif action["kind"] == "fix_fields":
            from app.routers.scrape import StartBulkFixBody, start_bulk_fix_job
            from app.services.assistant_source_gate import require_reachable_sources, repair_probe_urls, SOURCE_CACHE_SECONDS
            from app.services.assistant_source_cache import cached_source
            # Pass the entire already-locked approved cohort. The source gate
            # bounds network sampling; pre-truncating here defeats its fallback.
            sample_rows = sorted(rows, key=lambda row: row.id)
            async def inspect_cached(url,home):
                return await cached_source(service,thread.id,thread.turn_id,thread.run_id,
                    url,home,service.inspect_source,SOURCE_CACHE_SECONDS,
                    html_delivery_schema=1 if "study_mode" in action["fields"] else None)
            try:
                verified_sources = await require_reachable_sources(repair_probe_urls(sample_rows, action),
                    sample_rows[0].course_website if sample_rows else "",inspect_cached,
                    preferred_urls=action.get("_evidenceUrls") or ())
            except ValueError as exc:
                raise HTTPException(status_code=409,detail=str(exc))
            from app.services.assistant_retained_repair import apply_retained_ielts
            try:
                from app.services.assistant_delivery_apply import apply_verified_delivery
                applied = await apply_verified_delivery(
                    service,db,thread,action,sample_rows,verified_sources,job.university_id,actor)
                if not applied:
                    applied = await apply_retained_ielts(
                        service,db,thread,action,sample_rows,verified_sources,job.university_id,actor)
                if applied:
                    for message in messages:
                        if (len(message.get("actions", [])) == 1
                                and message["actions"][0]["id"] == action_id):
                            message["content"] = action["resultSummary"]
            except ValueError as exc:
                raise HTTPException(status_code=409,detail=str(exc))
            if not applied:
                from app.services.assistant_delivery_review import delivery_recheck_options
                from app.services.assistant_field_edits import field_recheck_options, existing_ielts_recheck
                recheck = delivery_recheck_options(action)
                requested_recheck = field_recheck_options(action)
                if requested_recheck:
                    recheck = {
                        "forceFields": sorted(set(recheck.get("forceFields", []))
                                              | set(requested_recheck["forceFields"])),
                        "forceReasons": {**recheck.get("forceReasons", {}),
                                         **requested_recheck["forceReasons"]},
                    }
                result = await start_bulk_fix_job(StartBulkFixBody(
                    ids=action["_ids"], universityId=job.university_id, sourceJobId=job_id,
                    targetFields=action["fields"], smart=not existing_ielts_recheck(action),
                    missingOnlyFields=action.get("_missingOnlyFields", []),
                    **recheck,
                ), db, actor)
                action["jobId"] = result.get("jobId") or result.get("job_id")
                if not action["jobId"]:
                    raise ValueError("No durable correction job returned.")
        elif action["kind"] in {"review_courses", "recover_catalogue"}:
            from app.routers.scrape import start_scrape
            from app.schemas.scrape import StartScrapeBody
            from app.services.scrape_assistant_tools import official_url
            urls = action.get("_requestedUrls") or []
            limit = 20 if action["kind"] == "recover_catalogue" else 3
            if not urls or len(urls) > limit or any(value not in action.get("_evidenceUrls", []) for value in urls):
                raise ValueError("Verified requested course URLs are required.")
            urls = [official_url(value, uni.scrape_url or uni.website) for value in urls]
            result = await start_scrape(StartScrapeBody(
                universityId=job.university_id, courseUrls=urls,
                retrySourceJobId=job_id, fastMode=True,
            ), db)
            action["jobId"] = result.job_id if hasattr(result, "job_id") else result.model_dump(by_alias=True)["jobId"]
            if not action["jobId"]:
                raise ValueError("No durable review job returned.")
        elif action["kind"] == "scan_catalogue":
            from app.routers.scrape import start_scrape
            from app.schemas.scrape import StartScrapeBody
            result = await start_scrape(StartScrapeBody(
                universityId=job.university_id, fullCatalogueReviewOnly=True,
                forceDiscovery=True,
            ), db)
            action["jobId"] = result.job_id
        elif action["kind"] == "normalize_review":
            import re as _re
            from app.models import CourseAuditLog
            from app.services.scraper.application_inventory import retire_superseded_placeholders
            from app.services.scraper.application_policy import re_sign_verified_normalization
            from app.services.scraper.category import classify_category
            from app.services.scraper.course_name_cleaner import normalize_course_name_casing
            from app.services.scraper.extractors.degree_level import classify_degree_level
            from app.services.scraper.field_normalizers import normalize_multi_campus_location

            uni_name_lc = (uni.name or "").strip().lower() if uni else ""
            uni_city_clean = (uni.city or "").strip() if uni and uni.city else ""
            _UNI_OF_RE = _re.compile(r"^(?:the\s+)?university\s+of\s+([A-Z][a-zA-Z\s'-]{1,40})$", _re.I)

            def _normalize_uni_name_location(loc: str) -> str:
                s = _re.sub(r"\s+", " ", (loc or "").strip())
                if not s:
                    return s
                sl = s.lower()
                if uni_name_lc and (sl == uni_name_lc or sl == f"the {uni_name_lc}" or f"the {sl}" == uni_name_lc):
                    if uni_city_clean:
                        return uni_city_clean
                    m_u = _UNI_OF_RE.match(s)
                    if m_u:
                        return m_u.group(1).strip()
                m_u = _UNI_OF_RE.match(s)
                if m_u and uni_city_clean and m_u.group(1).strip().lower() == uni_city_clean.lower():
                    return uni_city_clean
                return s

            retired_dups = await retire_superseded_placeholders(db, job.university_id)
            rev_rows = (await db.execute(
                select(ScrapedCourse).where(
                    ScrapedCourse.university_id == job.university_id,
                    ScrapedCourse.status.in_(service.REVIEW_STATUSES),
                ).order_by(ScrapedCourse.id).with_for_update()
            )).scalars().all()

            # Identify any rows that were previously downgraded from pending -> needs_confirmation
            # ONLY because a prior normalization changed fields without re-signing the proof.
            downgraded_from_pending_ids = set(
                (await db.execute(
                    select(CourseAuditLog.scraped_course_id).where(
                        CourseAuditLog.scraped_course_id.in_([r.id for r in rev_rows]),
                        CourseAuditLog.action == "application_eligibility",
                        CourseAuditLog.old_value == "pending",
                        CourseAuditLog.new_value == "needs_confirmation",
                    )
                )).scalars().all()
            ) if rev_rows else set()

            counts = {
                "superseded_retired": retired_dups,
                "dual_award_fixed": 0,
                "degree_level_fixed": 0,
                "location_normalised": 0,
                "category_fixed": 0,
                "zero_fee_tbc": 0,
                "deposit_or_bursary_fixed": 0,
                "name_cased": 0,
                "pending_restored": 0,
            }
            actor_id_str = str(actor.get("id") or actor.get("email") or "staff")
            _DUAL_RE = _re.compile(
                r"(?:\b(?:b\.?sc|b\.?eng|b\.?a)\b[^/\n]{0,18}/\s*(?:m\.?sci|m\.?eng)\b"
                r"|\b(?:m\.?sci|m\.?eng)\b[^/\n]{0,12}/\s*(?:b\.?sc|b\.?eng)\b)",
                _re.I,
            )
            _NON_TUITION_FEE_RE = _re.compile(
                r"\b(?:deposit|bursary|payment\s+from\s+the\s+government|government\s+payment|"
                r"nhs\s+learning\s+support|grant|stipend|scholarship|minimum\s+payment)\b",
                _re.I,
            )
            _INTL_TUITION_IN_SNIP_RE = _re.compile(
                r"international[^£$€\n]{0,30}[£$€]\s*([\d,]{4,7})",
                _re.I,
            )
            _TBC_SNIP_RE = _re.compile(r"\b(?:tbc|to\s+be\s+confirmed|not\s+yet\s+published)\b", _re.I)

            for r in rev_rows:
                row_changed = False
                # 8. Name casing
                new_name = normalize_course_name_casing(r.course_name)
                if new_name and new_name != r.course_name:
                    db.add(CourseAuditLog(
                        scraped_course_id=r.id, field_key="course_name",
                        action="assistant_normalize_review", old_value=r.course_name,
                        new_value=new_name, reason="Acronym casing normalised", actor=actor_id_str,
                    ))
                    r.course_name = new_name
                    counts["name_cased"] += 1
                    row_changed = True

                # 1 & 5. Degree level (dual-award BSc/MSci -> Bachelor's; MSc/PGCert, MA/PGDip, LLM/PGDip -> Master's)
                inferred_deg, _, _ = classify_degree_level(r.course_name or "")
                is_dual = bool(_DUAL_RE.search(r.course_name or ""))
                if inferred_deg and inferred_deg != r.degree_level:
                    if is_dual or r.degree_level in (None, "", "Graduate Certificate", "Graduate Diploma"):
                        db.add(CourseAuditLog(
                            scraped_course_id=r.id, field_key="degree_level",
                            action="assistant_normalize_review", old_value=r.degree_level,
                            new_value=inferred_deg, reason="Canonical degree level from award title", actor=actor_id_str,
                        ))
                        r.degree_level = inferred_deg
                        counts["degree_level_fixed"] += 1
                        row_changed = True

                # 1. Dual-award corrupted duration (e.g. 26 -> 3 Year from first "N years full-time")
                if is_dual and (r.duration is None or float(r.duration) > 10 or str(r.duration_term or "").lower().startswith("week")):
                    em = r.extraction_method if isinstance(r.extraction_method, dict) else {}
                    av = em.get("application_verification") if isinstance(em.get("application_verification"), dict) else {}
                    dur_ev = ((av.get("evidence") or {}).get("duration") or {}).get("snippet") or ""
                    m_ft = _re.search(r"(\d+(?:\.\d+)?)\s+years?\s+full[- ]?time", dur_ev, _re.I)
                    new_dur = float(m_ft.group(1)) if m_ft and 1 <= float(m_ft.group(1)) <= 6 else 3.0
                    db.add(CourseAuditLog(
                        scraped_course_id=r.id, field_key="duration",
                        action="assistant_normalize_review",
                        old_value=f"{r.duration} {r.duration_term}", new_value=f"{new_dur:g} Year",
                        reason="Dual-award first full-time duration", actor=actor_id_str,
                    ))
                    r.duration = new_dur
                    r.duration_term = "Year"
                    counts["dual_award_fixed"] += 1
                    row_changed = True

                # 3. University-name & multi-campus location normalisation
                if r.course_location:
                    loc_step1 = _normalize_uni_name_location(r.course_location)
                    norm_loc = normalize_multi_campus_location(loc_step1)
                    if norm_loc and norm_loc != r.course_location:
                        db.add(CourseAuditLog(
                            scraped_course_id=r.id, field_key="course_location",
                            action="assistant_normalize_review", old_value=r.course_location,
                            new_value=norm_loc, reason="Location normalised (university name / multi-campus)", actor=actor_id_str,
                        ))
                        r.course_location = norm_loc
                        counts["location_normalised"] += 1
                        row_changed = True

                # 4. Category "Other" -> real taxonomy category
                if not r.category or str(r.category).strip().lower() == "other":
                    new_cat = classify_category(r.course_name or "")
                    if new_cat and new_cat != r.category:
                        db.add(CourseAuditLog(
                            scraped_course_id=r.id, field_key="category",
                            action="assistant_normalize_review", old_value=r.category,
                            new_value=new_cat, reason="Reclassified from Other using course title", actor=actor_id_str,
                        ))
                        r.category = new_cat
                        counts["category_fixed"] += 1
                        row_changed = True

                em = r.extraction_method if isinstance(r.extraction_method, dict) else {}
                av = em.get("application_verification") if isinstance(em.get("application_verification"), dict) else {}
                fee_snip = ((av.get("evidence") or {}).get("international_fee") or {}).get("snippet") or ""

                # 6. Fee == 0 OR (Fee is None with Annual/Per Year/TBC snippet) -> blank + "TBC by university"
                if (
                    (r.international_fee is not None and float(r.international_fee) <= 0)
                    or (
                        r.international_fee is None
                        and (r.fee_term or "").strip() != "TBC by university"
                        and (
                            (r.fee_term or "").strip().lower() in ("annual", "per year", "full course", "per semester")
                            or bool(_TBC_SNIP_RE.search(fee_snip))
                        )
                    )
                ):
                    db.add(CourseAuditLog(
                        scraped_course_id=r.id, field_key="international_fee",
                        action="assistant_normalize_review",
                        old_value=f"{r.international_fee} ({r.fee_term})",
                        new_value="None (TBC by university)",
                        reason="Zero or TBC tuition converted to TBC by university", actor=actor_id_str,
                    ))
                    r.international_fee = None
                    r.fee_term = "TBC by university"
                    counts["zero_fee_tbc"] += 1
                    row_changed = True
                # 7. Deposit / Government bursary figure mistakenly captured as tuition (<= 6000)
                elif r.international_fee is not None and float(r.international_fee) <= 6000 and _NON_TUITION_FEE_RE.search(fee_snip):
                    m_real = _INTL_TUITION_IN_SNIP_RE.search(fee_snip)
                    recovered = float(m_real.group(1).replace(",", "")) if m_real else None
                    if recovered is not None and recovered >= 7000:
                        db.add(CourseAuditLog(
                            scraped_course_id=r.id, field_key="international_fee",
                            action="assistant_normalize_review",
                            old_value=str(r.international_fee),
                            new_value=f"{recovered:g} (Annual)",
                            reason="Replaced bursary/deposit figure with International tuition from verified snippet",
                            actor=actor_id_str,
                        ))
                        r.international_fee = recovered
                        r.fee_term = "Annual"
                    else:
                        db.add(CourseAuditLog(
                            scraped_course_id=r.id, field_key="international_fee",
                            action="assistant_normalize_review",
                            old_value=str(r.international_fee),
                            new_value="None (TBC by university)",
                            reason="Deposit/bursary figure cleared from tuition", actor=actor_id_str,
                        ))
                        r.international_fee = None
                        r.fee_term = "TBC by university"
                    counts["deposit_or_bursary_fixed"] += 1
                    row_changed = True

                # Keep valid HMAC verification receipts in sync with deterministic
                # normalisation so the ORM before_update policy listener NEVER
                # downgrades a verified pending row to needs_confirmation
                # (`offering_changed_since_verification`).
                ae = em.get("application_eligibility") if isinstance(em.get("application_eligibility"), dict) else {}
                was_changed_hold = ae.get("reason_codes") == ["offering_changed_since_verification"]
                if row_changed or was_changed_hold:
                    re_sign_verified_normalization(r)
                # Auto-promote any held row whose offering fields all verify cleanly
                # against the official page with no judgement-call reason codes.
                if r.status in ("needs_confirmation", "held"):
                    from app.services.scraper.application_policy import apply_policy
                    dec_norm = apply_policy(r)
                    if dec_norm["bucket"] == "staged" and r.status == "pending":
                        counts["pending_restored"] += 1

            # Second dedupe pass after location normalisation so rows that converged
            # onto the same (course_page, campus) are also deduplicated cleanly.
            if counts["location_normalised"]:
                await db.flush()
                extra_retired = await retire_superseded_placeholders(db, job.university_id)
                counts["superseded_retired"] += extra_retired

            parts = [f"{k.replace('_', ' ')}: {v}" for k, v in counts.items() if v]
            action["state"] = "completed"
            action["resultSummary"] = (
                f"Normalised review rows ({', '.join(parts) if parts else 'no changes needed'}). Nothing was approved or published."
            )
            for message in messages:
                if len(message.get("actions", [])) == 1 and message["actions"][0]["id"] == action_id:
                    message["content"] = action["resultSummary"]
        elif action["kind"] == "confirm_held":
            from app.models import CourseAuditLog
            from app.services.scraper.application_inventory import base_course_page_key
            from app.services.scraper.application_policy import assess as assess_offering
            allowed_ids = list(action.get("_ids") or [])
            allowed_set = set(allowed_ids)
            req_ids = list(dict.fromkeys(getattr(body, "courseIds", None) or allowed_ids))
            if not req_ids or any(rid not in allowed_set for rid in req_ids):
                raise HTTPException(422, "Select at least one listed course awaiting staff confirmation.")
            pending_urls = (await db.execute(
                select(ScrapedCourse.course_website).where(
                    ScrapedCourse.university_id == job.university_id,
                    ScrapedCourse.status.in_(("pending", "review", "review_ready")),
                    ScrapedCourse.course_website.isnot(None),
                )
            )).scalars().all()
            pending_base_keys = {k for k in (base_course_page_key(u) for u in pending_urls if u) if k}
            rows_to_confirm = (await db.execute(
                select(ScrapedCourse).where(
                    ScrapedCourse.id.in_(req_ids),
                    ScrapedCourse.university_id == job.university_id,
                    ScrapedCourse.status.in_(("needs_confirmation", "held")),
                ).with_for_update()
            )).scalars().all()
            confirmed_n = 0
            skipped_n = 0
            dup_skipped_n = 0
            actor_id_str = str(actor.get("id") or actor.get("email") or "staff")
            for row_obj in rows_to_confirm:
                bkey = base_course_page_key(row_obj.course_website)
                if bkey and bkey in pending_base_keys:
                    dup_skipped_n += 1
                    continue
                decision = assess_offering(row_obj)
                if decision.get("bucket") != "staged":
                    skipped_n += 1
                    continue
                db.add(CourseAuditLog(
                    scraped_course_id=row_obj.id,
                    field_key="status",
                    action="staff_confirmed_eligible_offering",
                    old_value=row_obj.status,
                    new_value="pending",
                    reason="Staff confirmed verified offering via Scrape Assistant; not approved or published",
                    actor=actor_id_str,
                ))
                row_obj.status, row_obj.auto_publish_status = "pending", "review"
                row_obj.pub_decision, row_obj.pub_decision_reason = "needs_review", "Staff confirmed current eligible offering"
                row_obj.eligibility_status, row_obj.eligibility_reason, row_obj.rejection_reason = "eligible", None, None
                row_obj.extraction_method = {**(row_obj.extraction_method or {}), "application_eligibility": decision}
                if bkey:
                    pending_base_keys.add(bkey)
                confirmed_n += 1
            notes = []
            if dup_skipped_n:
                notes.append(f"{dup_skipped_n} skipped — duplicate of course already in pending")
            if skipped_n:
                notes.append(f"{skipped_n} skipped — no longer fully verified")
            action["state"] = "completed"
            action["resultSummary"] = (
                f"Confirmed {confirmed_n} of {len(req_ids)} selected course(s) to pending"
                f"{f' ({'; '.join(notes)})' if notes else ''}. "
                f"Nothing was approved or published."
            )
            for message in messages:
                if len(message.get("actions", [])) == 1 and message["actions"][0]["id"] == action_id:
                    message["content"] = action["resultSummary"]
        elif action["kind"] == "recheck_held":
            ids = list(action.get("_ids") or [])
            home_url = uni.scrape_url or uni.website or ""
            actor_label = str(actor.get("email") or actor.get("id") or "assistant")
            before_reasons = dict(action.get("_beforeReasons") or {})
            action["state"] = "running"
            action["resultSummary"] = f"Rechecking 0 / {len(ids)} held course(s)..."
            action["progress"] = {"current": 0, "total": len(ids)}
            action["_recheckMeta"] = {
                "university_id": job.university_id,
                "home_url": home_url,
                "actor_label": actor_label,
                "ids": ids,
                "before_reasons": before_reasons,
            }
            _recheck_bg_args = (thread.id, action_id, job.university_id, home_url, actor_label, ids, before_reasons)
        elif action["kind"] == "repair_catalogue":
            from app.routers.scrape import start_ai_repair
            evidence_urls = action.get("_evidenceUrls") or []
            result = (await start_ai_repair(job_id, db, actor, evidence_urls)
                      if evidence_urls else await start_ai_repair(job_id, db, actor))
            if not isinstance(result, dict) or not result.get("session_id"):
                raise ValueError("A distinct repair session could not be started.")
            action["_sessionId"], action["jobId"] = result["session_id"], job_id
        else:
            raise ValueError("Unsupported operation.")
        if action["state"] != "completed":
            action["state"] = "running"
        thread.messages = deepcopy(messages)
        await db.commit()
        if _recheck_bg_args is not None:
            _spawn_recheck_held_task(*_recheck_bg_args)
    except Exception as exc:
        dispatch_error = (str(exc.detail) if isinstance(exc, HTTPException) and exc.status_code in {400, 403, 404, 409, 422}
                          else "This correction could not be confirmed. Check existing job progress before retrying.")
        await db.rollback()
        _, thread = await owned_thread(job_id, actor, db, lock=True)
        latest = deepcopy(thread.messages)
        for message in latest:
            for item in message.get("actions", []):
                if item["id"] == action_id:
                    item["state"], item["error"] = "error", dispatch_error
        thread.messages = latest
        await db.commit()
    return await response(thread, db)


_RECHECK_HELD_TASKS: set[asyncio.Task] = set()
_RECHECK_HELD_BY_ACTION: dict[str, asyncio.Task] = {}


def _spawn_recheck_held_task(
    thread_id: str,
    action_id: str,
    university_id: int,
    home_url: str,
    actor_label: str,
    ids: list[int],
    before_reasons: dict[str, int],
) -> asyncio.Task:
    existing = _RECHECK_HELD_BY_ACTION.get(action_id)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(_run_recheck_held_task(
        thread_id, action_id, university_id, home_url, actor_label, ids, before_reasons,
    ))
    _RECHECK_HELD_TASKS.add(task)
    _RECHECK_HELD_BY_ACTION[action_id] = task

    def _cleanup(t: asyncio.Task) -> None:
        _RECHECK_HELD_TASKS.discard(t)
        if _RECHECK_HELD_BY_ACTION.get(action_id) is t:
            _RECHECK_HELD_BY_ACTION.pop(action_id, None)

    task.add_done_callback(_cleanup)
    return task


async def _run_recheck_held_task(
    thread_id: str,
    action_id: str,
    university_id: int,
    home_url: str,
    actor_label: str,
    ids: list[int],
    before_reasons: dict[str, int],
) -> None:
    """Run live verifier recheck across all held rows with bounded concurrency."""
    from collections import Counter
    from app.database import AsyncSessionLocal
    from app.services.scraper.application_persistence import verify_row

    sem = asyncio.Semaphore(10)
    checked = 0
    promoted = 0
    still_held = 0
    errors = 0
    after_reasons: Counter[str] = Counter()

    async def _update_thread(*, state: str, summary: str, final_content: str | None = None) -> None:
        async with AsyncSessionLocal() as tdb:
            th = (await tdb.execute(
                select(ScrapeAssistantThread).where(ScrapeAssistantThread.id == thread_id).with_for_update()
            )).scalar_one_or_none()
            if th is None:
                return
            msgs = deepcopy(th.messages or [])
            for msg in msgs:
                for act in msg.get("actions", []):
                    if act.get("id") == action_id:
                        act["state"] = state
                        act["resultSummary"] = summary
                        if state == "running":
                            act["progress"] = {"current": checked, "total": len(ids)}
                        else:
                            act.pop("progress", None)
                        if final_content is not None and len(msg.get("actions", [])) == 1:
                            msg["content"] = final_content
            th.messages = msgs
            th.updated_at = service.now()
            await tdb.commit()

    async def _check_one(rid: int) -> None:
        nonlocal checked, promoted, still_held, errors
        async with sem:
            try:
                async with AsyncSessionLocal() as rdb:
                    row_obj = await rdb.get(ScrapedCourse, rid)
                    # Never resurrect retired/rejected rows or touch already-pending/approved rows.
                    if (
                        not row_obj
                        or row_obj.university_id != university_id
                        or row_obj.status not in ("needs_confirmation", "held")
                    ):
                        return
                    res = await verify_row(rdb, row_obj, home_url, actor=actor_label)
                    await rdb.commit()
                    if getattr(row_obj, "status", None) == "pending" or (isinstance(res, dict) and res.get("bucket") == "staged"):
                        promoted += 1
                    else:
                        still_held += 1
                        codes = (res.get("reason_codes") if isinstance(res, dict) else None) or []
                        if not codes:
                            em = row_obj.extraction_method if isinstance(row_obj.extraction_method, dict) else {}
                            ae = em.get("application_eligibility") or em.get("application_verification") or {}
                            codes = (ae.get("reason_codes") if isinstance(ae, dict) else None) or ["unverified"]
                        for c in codes:
                            after_reasons[str(c)] += 1
            except Exception:
                errors += 1
                still_held += 1
                after_reasons["recheck_error"] += 1
            finally:
                checked += 1
                if (checked % 10 == 0 or checked == 1) and checked < len(ids):
                    try:
                        await _update_thread(
                            state="running",
                            summary=f"Rechecking held courses: {checked} / {len(ids)} checked...",
                        )
                    except Exception:
                        pass

    try:
        await asyncio.gather(*(_check_one(rid) for rid in ids))
        # Retire any empty placeholders or pending-duplicate held rows so counts stay clean.
        try:
            from app.services.scraper.application_inventory import retire_superseded_placeholders
            async with AsyncSessionLocal() as cdb:
                await retire_superseded_placeholders(cdb, university_id)
                await cdb.commit()
        except Exception:
            pass
        before_str = ", ".join(f"{k}: {v}" for k, v in list(before_reasons.items())[:10]) or "none"
        after_str = ", ".join(f"{k}: {v}" for k, v in after_reasons.most_common(10)) or "none"
        before_lines = "\n".join(f"- `{k}`: **{v}**" for k, v in list(before_reasons.items())[:12]) or "- none"
        after_lines = "\n".join(f"- `{k}`: **{v}**" for k, v in after_reasons.most_common(12)) or "- none"
        summary = (
            f"Rechecked {len(ids)} held course(s): {promoted} promoted to pending, "
            f"{still_held} still held{f', {errors} error(s)' if errors else ''}. "
            f"Before: {before_str}. After: {after_str}. Nothing was published."
        )
        content = (
            f"**Verifier recheck complete ({len(ids)} held course(s)):**\n"
            f"- **Before:** {len(ids)} held\n"
            f"- **Promoted to `pending`:** {promoted}\n"
            f"- **Still held (`needs_confirmation`):** {still_held}"
            f"{f' ({errors} error(s))' if errors else ''}\n\n"
            f"**Hold reasons before:**\n{before_lines}\n\n"
            f"**Hold reasons after:**\n{after_lines}\n\n"
            f"Nothing was approved or published."
        )
        await _update_thread(state="completed", summary=summary, final_content=content)
    except Exception as exc:
        await _update_thread(state="error", summary=f"Verifier recheck failed: {str(exc)[:200]}")


# ── Assistant-drafted scraper code repairs ──────────────────────────────────
STALE_CODE_REPAIR = timedelta(minutes=70)


async def _code_repair(job_id: str, repair_id: str, db, *, lock=False):
    from app.models.code_repair import AssistantCodeRepair
    job = await db.get(ScrapeRuntimeJob, job_id)
    stmt = select(AssistantCodeRepair).where(AssistantCodeRepair.id == repair_id)
    if lock:
        stmt = stmt.with_for_update()
    repair = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
    # A repair is visible from any review of the same university.
    if not job or not repair or repair.university_id != job.university_id:
        raise HTTPException(404, "Code repair not found.")
    return repair


@router.get("/jobs/{job_id}/assistant/code-repairs/{repair_id}")
async def code_repair_status(job_id: str, repair_id: str, db: Database, actor: Actor):
    from app.services.code_repair import workflow
    repair = await _code_repair(job_id, repair_id, db)
    if (repair.status in workflow.ACTIVE | {"reextracting"}
            and repair.updated_at < workflow.now() - STALE_CODE_REPAIR):
        repair = await _code_repair(job_id, repair_id, db, lock=True)
        if repair.status in workflow.ACTIVE | {"reextracting"} and repair.updated_at < workflow.now() - STALE_CODE_REPAIR:
            repair.status, repair.phase = "failed", "Stopped"
            repair.error = "The background worker stopped before this repair finished. Nothing was changed; ask again to retry."
            repair.updated_at = workflow.now()
            await db.commit()
    return workflow.public(repair, can_release=await workflow._is_release_admin(db, actor))


class CodeRepairReleaseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patchSha256: str = Field(min_length=64, max_length=64)
    confirm: StrictBool


class CodeRepairRollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool


@router.post("/jobs/{job_id}/assistant/code-repairs/{repair_id}/continue")
async def code_repair_continue(job_id: str, repair_id: str, db: Database, actor: Actor):
    """Resume a stopped/budget-capped code repair from its last checkpoint."""
    from app.services.code_repair import workflow
    await _code_repair(job_id, repair_id, db)
    await db.rollback()
    try:
        repair = await workflow.continue_repair(db, repair_id, actor)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except workflow.ReleaseRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    return workflow.public(repair, can_release=await workflow._is_release_admin(db, actor))


@router.post("/jobs/{job_id}/assistant/code-repairs/{repair_id}/release")
async def code_repair_release(job_id: str, repair_id: str, body: CodeRepairReleaseBody,
                              db: Database, actor: Actor):
    """Admin/owner confirmation for one guarded production release of one passed fix."""
    from app.services.code_repair import workflow
    if not body.confirm:
        raise HTTPException(400, "Release must be explicitly confirmed.")
    repair = await _code_repair(job_id, repair_id, db)
    if body.patchSha256 != repair.patch_sha256:
        raise HTTPException(409, "This fix changed since you reviewed it. Reload and review it again.")
    await db.rollback()
    try:
        repair = await workflow.approve_release(db, repair_id, actor, body.patchSha256)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except workflow.ReleaseRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    return workflow.public(repair, can_release=True)


@router.post("/jobs/{job_id}/assistant/code-repairs/{repair_id}/rollback")
async def code_repair_rollback(job_id: str, repair_id: str, body: CodeRepairRollbackBody,
                               db: Database, actor: Actor):
    """One-click rollback for an auto-applied config repair or released code repair."""
    from app.services.code_repair import workflow
    if not body.confirm:
        raise HTTPException(400, "Rollback must be explicitly confirmed.")
    await _code_repair(job_id, repair_id, db)
    await db.rollback()
    try:
        repair = await workflow.rollback_repair(db, repair_id, actor)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except workflow.ReleaseRefused as exc:
        raise HTTPException(409, str(exc)) from exc
    return workflow.public(repair, can_release=True)
