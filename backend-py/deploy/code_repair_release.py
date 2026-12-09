"""Publish one owner-approved, sandbox-validated Scrape Assistant scraper fix.

Runs on the production host (as the release operator / systemd oneshot), never
inside the API or worker processes. For the oldest ``release_approved`` repair
(or ``--repair-id``) it:

1. verifies the owner's signed approval, that the approver is still an active
   owner, and that the live checkout is still the exact revision the fix was
   validated against;
2. recreates the change in a detached Git worktree, proves it is byte-for-byte
   the validated change (same edits, same base files), and re-runs the touched
   extractor's regression suites in the network-isolated sandbox;
3. commits it and pushes to ``origin main`` without force (a moved ``main``
   fails closed: the fix must be re-validated against the new code);
4. runs ``deploy/guarded_release.sh <validated base> <new commit> <account>``,
   which owns signed rehearsal proof, unchanged data fingerprints, restart and
   smoke checks;
5. on success records the release and queues re-extraction of the affected
   pending rows (pending only, value-fenced; nothing approved or published).

Every failure is recorded on the repair and printed; nothing is retried
silently. The disposable account ID comes from operator configuration
(``CODE_REPAIR_DISPOSABLE_ACCOUNT_ID`` or ``--expected-disposable-account``),
never from the database request.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

LOCK_PATH = os.environ.get("CODE_REPAIR_RELEASE_LOCK", "/run/university-portal-code-repair.lock")
LOG_DIR = Path(os.environ.get("CODE_REPAIR_RELEASE_LOG_DIR", "/var/lib/university-portal/code-repairs"))
AUTHOR = ("Scrape Assistant", "scrape-assistant@university-portal.invalid")


class ReleaseError(RuntimeError):
    pass


def repository_owner(repo: Path) -> str | None:
    """The account that owns the checkout's Git metadata (``ubuntu`` in production)."""
    import pwd
    uid = (repo / ".git").stat().st_uid
    return pwd.getpwuid(uid).pw_name if uid != 0 else None


def as_owner(command: list[str], repo: Path) -> list[str]:
    """Git must run as the repository owner, never root: guarded_release.sh
    verifies Git metadata is writable by that owner, and root-created refs or
    object directories would break it after the commit reached main."""
    owner = repository_owner(repo)
    if os.geteuid() == 0 and owner:
        return ["sudo", "-n", "-H", "-u", owner, "--", *command]
    return command


REPO: Path | None = None


def git(*args: str, cwd: Path, check: bool = True) -> str:
    result = subprocess.run(as_owner(["git", *args], REPO or cwd), cwd=cwd, capture_output=True,
                            text=True, timeout=300)
    if check and result.returncode != 0:
        raise ReleaseError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout)[-800:]}")
    return result.stdout.strip()


async def _record(repair_id: str, **values) -> None:
    from app.database import AsyncSessionLocal
    from app.models.code_repair import AssistantCodeRepair
    from app.services.code_repair.workflow import now
    async with AsyncSessionLocal() as db:
        repair = await db.get(AssistantCodeRepair, repair_id, with_for_update=True)
        for key, value in values.items():
            setattr(repair, key, value)
        repair.updated_at = now()
        await db.commit()


async def claim(repair_id: str | None) -> dict | None:
    """Verify and move one approved repair to ``releasing``; return a snapshot."""
    from sqlalchemy import select
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.code_repair import AssistantCodeRepair
    from app.services.assistant_import_pause import live_owner
    from app.services.code_repair.workflow import now, release_token
    async with AsyncSessionLocal() as db:
        stmt = select(AssistantCodeRepair).where(AssistantCodeRepair.status == "release_approved")
        if repair_id:
            stmt = stmt.where(AssistantCodeRepair.id == repair_id)
        repair = (await db.execute(stmt.order_by(AssistantCodeRepair.approved_at).limit(1)
                                   .with_for_update(skip_locked=True))).scalar_one_or_none()
        if repair is None:
            return None
        from app.services.code_repair.workflow import _is_release_admin, now, release_token
        problem = None
        if not repair.release_token or not hmac.compare_digest(
                repair.release_token, release_token(repair, settings.session_secret)):
            problem = "The admin's release approval signature does not match this fix."
        elif not repair.approved_by or not await _is_release_admin(db, {"id": repair.approved_by}):
            problem = "The approving admin/owner is no longer an active admin."
        if problem:
            repair.status, repair.phase, repair.error = "release_failed", "Release refused", problem
            repair.updated_at = now()
            await db.commit()
            raise ReleaseError(problem)
        repair.status, repair.phase, repair.updated_at = "releasing", "Preparing the guarded release", now()
        from app.models import University
        university = await db.get(University, repair.university_id)
        snapshot = {"id": repair.id, "field": repair.field, "university_id": repair.university_id,
                    "scrape_url": (university.scrape_url or university.website or "") if university else "",
                    "edits": repair.edits, "patch_sha256": repair.patch_sha256,
                    "base_revision": repair.base_revision, "validation": repair.validation or {}}
        await db.commit()
        return snapshot


def prepare_commit(repo: Path, repair: dict, work: Path) -> tuple[Path, str, list[str]]:
    """Recreate the validated change on the validated base; return (worktree, commit, suites)."""
    from app.services.code_repair import sandbox, targets
    base = repair["base_revision"]
    if not base or not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ReleaseError("The fix has no exact validated base revision.")
    head = git("rev-parse", "HEAD", cwd=repo)
    if head != base:
        raise ReleaseError("Production is no longer on the revision this fix was validated against. "
                           "Ask the assistant to fix the bug again.")
    worktree = work / "worktree"
    owner = repository_owner(repo)
    if os.geteuid() == 0 and owner:
        import pwd
        entry = pwd.getpwnam(owner)
        os.chown(work, entry.pw_uid, entry.pw_gid)
    git("worktree", "add", "--detach", str(worktree), base, cwd=repo)
    backend = worktree / "backend-py"
    # The allowlist is recomputed here; a tampered request cannot widen it.
    if not targets.supported(repair["field"]):
        raise ReleaseError("This field has no editable extractor allowlist.")
    allowed = targets.editable_files(
        repair["field"], targets.university_yaml(repair["university_id"], repair["scrape_url"], backend))
    files = sandbox.apply_edits(backend, repair["edits"], allowed)
    if sandbox.edits_digest(repair["edits"], files) != repair["patch_sha256"]:
        raise ReleaseError("The change to release is not byte-identical to the validated change.")
    tests = (repair["validation"].get("tests") or {})
    suites = [s for s in tests.get("suites", []) if re.fullmatch(r"tests/[A-Za-z0-9_./-]+\.py", s)]
    if not suites:
        raise ReleaseError("The validated fix has no recorded regression suites.")
    box = sandbox.create(backend)
    try:
        from app.services.code_repair.workflow import run_suites
        result = run_suites(box, suites, "release")
    finally:
        box.cleanup()
    new_failures = sorted(set(result["failed"]) - set(tests.get("preexistingFailures", [])))
    if result["timedOut"] or not result["parsed"] or new_failures or result["total"] < tests.get("total", 0):
        raise ReleaseError("Regression suites did not pass on the release commit: "
                           + (", ".join(new_failures[:5]) or result["output"][-400:]))
    paths = [f"backend-py/{p}" for p in sorted(files)]
    git("add", "--", *paths, cwd=worktree)
    message = (f"Scrape Assistant scraper fix ({repair['field']}) — repair {repair['id']}\n\n"
               f"Validated in the isolated sandbox against retained pages; patch sha256 "
               f"{repair['patch_sha256']}. Released through deploy/guarded_release.sh.")
    git("-c", f"user.name={AUTHOR[0]}", "-c", f"user.email={AUTHOR[1]}",
        "commit", "--no-verify", "-m", message, cwd=worktree)
    return worktree, git("rev-parse", "HEAD", cwd=worktree), suites


def guarded_release(repo: Path, base: str, target: str, account: str, log_path: Path) -> int:
    with open(log_path, "ab") as log:
        process = subprocess.run(["bash", str(repo / "backend-py/deploy/guarded_release.sh"),
                                  base, target, account], cwd=repo, stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, timeout=4 * 3600)
    return process.returncode


def _tail(path: Path, size: int = 4000) -> str:
    try:
        return path.read_bytes()[-size:].decode("utf-8", errors="replace")
    except OSError:
        return ""


async def release(args) -> int:
    account = args.expected_disposable_account or os.environ.get("CODE_REPAIR_DISPOSABLE_ACCOUNT_ID", "")
    if not re.fullmatch(r"[0-9]{12}", account):
        print("Configure CODE_REPAIR_DISPOSABLE_ACCOUNT_ID (exactly 12 digits).", file=sys.stderr)
        return 2
    repair = await claim(args.repair_id)
    if repair is None:
        print("No owner-approved scraper fix is waiting for release.")
        return 0
    global REPO
    repo = REPO = Path(args.repo_root)
    work = Path(tempfile.mkdtemp(prefix="code-repair-release-"))
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{repair['id']}.log"
    pushed = None
    try:
        await _record(repair["id"], phase="Re-testing the exact validated change on the release commit")
        _worktree, target, _suites = await asyncio.to_thread(prepare_commit, repo, repair, work)
        await _record(repair["id"], phase="Publishing the fix to the main branch")
        push = subprocess.run(as_owner(["git", "push", "origin", f"{target}:refs/heads/main"], repo),
                              cwd=repo, capture_output=True, text=True, timeout=300)
        if push.returncode != 0:
            raise ReleaseError("Publishing to main was refused (main may have moved; nothing was forced). "
                               "Ask the assistant to fix the bug again. " + push.stderr[-400:])
        pushed = target
        await _record(repair["id"], phase="Running the guarded production release",
                      release={"commit": target, "log": str(log_path)})
        code = await asyncio.to_thread(guarded_release, repo, repair["base_revision"], target, account, log_path)
        if code != 0:
            raise ReleaseError(f"The guarded release stopped (exit {code}); production keeps the "
                               "previous revision unless the release log says otherwise.")
        await _record(repair["id"], status="released", release_revision=target, error=None,
                      phase="Released; re-extracting affected pending rows",
                      release={"commit": target, "log": str(log_path), "output": _tail(log_path)})
        from app.tasks.celery_app import celery_app
        celery_app.send_task("scrape.code_repair_reextract", args=[repair["id"]], countdown=30)
        print(json.dumps({"repair": repair["id"], "released": target}))
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ReleaseError) else f"{type(exc).__name__}: {exc}"
        if pushed:
            detail += (f" The commit {pushed[:12]} is on main but was not confirmed live; follow the "
                       "partial-release recovery steps in deploy/README.md before any other release.")
        await _record(repair["id"], status="release_failed", phase="Release failed", error=detail[:1500],
                      release={"commit": pushed, "log": str(log_path), "output": _tail(log_path)})
        print(detail, file=sys.stderr)
        return 1
    finally:
        if (work / "worktree").exists():
            subprocess.run(as_owner(["git", "worktree", "remove", "--force", str(work / "worktree")], repo),
                           cwd=repo, capture_output=True, timeout=120)
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repair-id")
    parser.add_argument("--repo-root", default=os.environ.get("GUARDED_RELEASE_REPO_ROOT", "/opt/university-portal"))
    parser.add_argument("--expected-disposable-account")
    args = parser.parse_args()
    Path(LOCK_PATH).parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another scraper-fix release is running.", file=sys.stderr)
            return 1
        return asyncio.run(release(args))


if __name__ == "__main__":
    sys.exit(main())
