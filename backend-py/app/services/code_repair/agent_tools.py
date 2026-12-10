"""Read-only Replit-agent-style investigation tools for the Scrape Assistant repair loop.

Every tool is strictly bounded and read-only:
  - ``search_repo``: ripgrep/regex search across allowed backend-py/scraper files (never secrets or .env)
  - ``read_repo_file``: bounded line-range read inside backend-py/
  - ``resolve_symbol_context``: finds model/helper definitions referenced by a staff report
  - ``read_db_evidence``: read-only fetch of recent job logs, staged rows, and retained snapshots
  - ``fetch_official_page``: fetches a live official university URL (static + browser render fallback)
"""
from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any

from app.services.code_repair import targets

_DENIED_PATTERNS = re.compile(r"(?:\.env|secret|credential|private_key|\.pem|id_rsa)", re.I)
_ALLOWED_READ_PREFIXES = ("app/", "scraper_config/", "tests/")


def _safe_backend_path(root: Path, rel_path: str) -> Path | None:
    clean = rel_path.lstrip("/").replace("\\", "/")
    if ".." in clean or _DENIED_PATTERNS.search(clean):
        return None
    if not any(clean.startswith(p) for p in _ALLOWED_READ_PREFIXES):
        return None
    full = (root / clean).resolve()
    try:
        full.relative_to(root.resolve())
    except ValueError:
        return None
    return full if full.is_file() else None


def read_repo_file(root: Path, rel_path: str, *, start_line: int = 1, max_lines: int = 120) -> str:
    """Read a bounded slice of a backend file (never secrets or out-of-tree paths)."""
    path = _safe_backend_path(root, rel_path)
    if path is None:
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    s = max(0, start_line - 1)
    e = min(len(lines), s + max(1, min(max_lines, 200)))
    return "\n".join(f"{i + 1}: {lines[i]}" for i in range(s, e))


def search_repo(root: Path, pattern: str, *, subdirs: tuple[str, ...] = ("app/services", "app/models", "app/tasks"), max_hits: int = 20) -> list[dict]:
    """Bounded regex search across allowed backend directories."""
    if not pattern or len(pattern) > 120:
        return []
    try:
        rx = re.compile(pattern, re.I)
    except re.error:
        return []
    hits: list[dict] = []
    for sub in subdirs:
        base = root / sub
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if _DENIED_PATTERNS.search(rel):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": rel, "line": idx, "text": line.strip()[:180]})
                    if len(hits) >= max_hits:
                        return hits
    return hits


def resolve_symbol_context(root: Path, report: str, editable_paths: list[str], *, max_chars: int = 6000) -> str:
    """Locate definitions of CamelCase / snake_case symbols named in a staff report outside editable files."""
    symbols = sorted({
        m for m in re.findall(r"\b(?:[A-Z][A-Za-z0-9]{4,}|_[a-z][a-z0-9_]{4,})\b", report or "")
        if m not in {"IELTS", "TOEFL", "PGCE", "Scrape", "Assistant", "Worcester", "University"}
    })[:6]
    if not symbols:
        return ""
    editable_set = set(editable_paths)
    chunks: list[str] = []
    budget = 0
    for sym in symbols:
        pat = rf"^\s*(?:class|def|async\s+def)\s+{re.escape(sym)}\b"
        for hit in search_repo(root, pat, max_hits=2):
            if hit["path"] in editable_set:
                continue
            snippet = read_repo_file(root, hit["path"], start_line=max(1, hit["line"] - 2), max_lines=40)
            block = f"===== READ-ONLY REFERENCE {hit['path']} (around line {hit['line']}) =====\n{snippet}\n"
            if budget + len(block) > max_chars:
                continue
            chunks.append(block)
            budget += len(block)
    return "\n".join(chunks)


def read_git_history(root: Path, paths: list[str] | None = None, *, limit: int = 10) -> str:
    """Bounded read-only git log for allowed backend paths."""
    safe_paths: list[str] = []
    for p in (paths or [])[:12]:
        clean = str(p).lstrip("/").replace("\\", "/")
        if ".." in clean or _DENIED_PATTERNS.search(clean):
            continue
        if any(clean.startswith(pref) for pref in _ALLOWED_READ_PREFIXES):
            safe_paths.append(clean)
    cmd = ["git", "-C", str(root), "log", "--oneline", f"-n{max(1, min(limit, 20))}"]
    if safe_paths:
        cmd.extend(["--", *safe_paths])
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()[:4000]
        # Fallback to repo-wide recent commits if path-filtered log was empty
        if safe_paths:
            out2 = subprocess.run(
                ["git", "-C", str(root), "log", "--oneline", f"-n{max(1, min(limit, 10))}"],
                capture_output=True, text=True, timeout=10,
            )
            if out2.returncode == 0:
                return out2.stdout.strip()[:3000]
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


async def read_db_evidence(db, university_id: int, job_id: str | None = None, *, limit_logs: int = 30) -> dict:
    """Read-only summary of runtime job state, gate skip counts, logs, staged/held rows, and live courses."""
    from sqlalchemy import func, select
    from app.models import ScrapedCourse
    from app.models.course import Course
    from app.models.scrape_runtime import ScrapeRuntimeJob, ScrapeRuntimeLog

    counts = dict((await db.execute(
        select(ScrapedCourse.status, func.count()).where(
            ScrapedCourse.university_id == university_id,
            *([] if not job_id else [ScrapedCourse.scrape_job_id == job_id]),
        ).group_by(ScrapedCourse.status)
    )).all())
    live_count = int((await db.execute(
        select(func.count()).select_from(Course).where(
            Course.university_id == university_id,
            Course.status == "active",
        )
    )).scalar() or 0)
    job_info: dict[str, Any] = {}
    logs_out: list[dict] = []
    sample_error_urls: list[str] = []
    if job_id:
        job = (await db.execute(
            select(ScrapeRuntimeJob).where(ScrapeRuntimeJob.runtime_job_id == job_id)
        )).scalar_one_or_none()
        if job:
            job_info = {
                "status": job.status,
                "totalFound": job.total_found,
                "processed": job.current,
                "staged": job.imported,
                "skipped": job.skipped,
                "errors": job.errors,
                "gateSkipCounts": dict(getattr(job, "gate_skip_counts", None) or {}),
            }
            rows = (await db.execute(
                select(ScrapeRuntimeLog)
                .where(ScrapeRuntimeLog.runtime_job_id == job.runtime_job_id)
                .order_by(ScrapeRuntimeLog.sequence.desc())
                .limit(limit_logs)
            )).scalars().all()
            seen_urls: set[str] = set()
            for r in reversed(rows):
                msg = str((r.payload or {}).get("message") or "")[:300]
                logs_out.append({"seq": r.sequence, "event": r.event, "message": msg})
                for u in re.findall(r"https?://[^\s<>\"'`]+", msg):
                    clean_u = u.rstrip(".,);:]")
                    if clean_u not in seen_urls and len(sample_error_urls) < 6:
                        seen_urls.add(clean_u)
                        sample_error_urls.append(clean_u)
    return {
        "universityId": university_id,
        "jobId": job_id,
        "job": job_info,
        "statusCounts": counts,
        "liveCourseCount": live_count,
        "recentLogs": logs_out,
        "sampleErrorUrls": sample_error_urls,
    }


async def fetch_official_page(
    url: str,
    *,
    university=None,
    allow_browser: bool = True,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Fetch a live official university URL with UniConfig (Cloudflare/Scrape.do) and browser fallback."""
    from urllib.parse import urlparse
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "url": url, "error": "Invalid URL scheme"}
    try:
        from app.services.scraper.config.context import set_uni_config
        from app.services.scraper.config.loader import load_uni_config
        cfg = load_uni_config(
            slug=getattr(university, "slug", "") or "",
            name=getattr(university, "name", "") or parsed.netloc,
            university_id=getattr(university, "id", None),
            scrape_url=getattr(university, "scrape_url", None) or url,
            db_scrape_config=(getattr(university, "scrape_config", None) or {}),
            create_missing_stub=False,
        )
        set_uni_config(cfg)
    except Exception:
        pass
    try:
        from app.services.scraper.http_fetcher import fetch_html
        html = await asyncio.wait_for(fetch_html(url), timeout=timeout)
        if html and len(html) > 500:
            return {"ok": True, "url": url, "method": "http", "bytes": len(html), "html": html[:120_000]}
    except Exception as exc:
        last_err = str(exc)
    else:
        last_err = "empty static response"
    if allow_browser:
        try:
            from app.services.scraper.browser_fetcher import fetch_rendered_html
            html = await asyncio.wait_for(fetch_rendered_html(url), timeout=timeout + 15.0)
            if html and len(html) > 500:
                return {"ok": True, "url": url, "method": "browser", "bytes": len(html), "html": html[:120_000]}
        except Exception as exc:
            last_err = f"{last_err}; browser: {exc}"
    return {"ok": False, "url": url, "error": last_err[:300]}
