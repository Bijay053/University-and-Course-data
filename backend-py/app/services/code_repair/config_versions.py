"""Versioned per-university YAML config repair with atomic auto-apply and one-click rollback.

Every Rung-2 config repair records:
- versionId / rollbackId
- exact before/after SHA-256 digests and unified diff
- atomic file write on the tracked university YAML
- fenced one-click rollback that refuses to overwrite newer unrelated edits
"""
from __future__ import annotations

import difflib
import hashlib
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.services.code_repair import sandbox as sandbox_mod
from app.services.code_repair.targets import BACKEND_ROOT


class ConfigRollbackError(ValueError):
    pass


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    # Ensure tracked YAML remains group/world-readable (0644) so guarded_release.sh can back it up.
    mode |= 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def apply_config_edits(
    yaml_path: str,
    edits: list[dict],
    expected_base_sha: str | None = None,
    *,
    root: Path = BACKEND_ROOT,
) -> dict:
    """Validate and atomically apply a YAML-only config repair, returning version metadata."""
    if not yaml_path or not yaml_path.startswith("scraper_config/unis/") or not yaml_path.endswith((".yaml", ".yml")):
        raise ConfigRollbackError(f"Config repair may only edit a tracked university YAML recipe, not {yaml_path!r}.")
    if any(e.get("path") != yaml_path for e in edits):
        raise ConfigRollbackError("Config repair edits must target only the university YAML recipe.")

    target = root / yaml_path
    if not target.exists():
        raise ConfigRollbackError(f"University YAML recipe not found: {yaml_path}")

    before = target.read_text(encoding="utf-8")
    before_sha = _sha256(before)
    if expected_base_sha and before_sha != expected_base_sha:
        raise ConfigRollbackError(
            "The university YAML changed since sandbox validation; re-run validation before applying."
        )

    # Validate edits in memory via sandbox checks (exact-once + YAML mapping check).
    current = before
    for edit in edits:
        find, replace = edit.get("find"), edit.get("replace")
        if not isinstance(find, str) or not find or not isinstance(replace, str) or find == replace:
            raise ConfigRollbackError("Each YAML edit needs distinct non-empty find/replace text.")
        if current.count(find) != 1:
            raise ConfigRollbackError(f"{yaml_path}: edit target must occur exactly once.")
        current = current.replace(find, replace, 1)
    sandbox_mod.check_yaml(yaml_path, current)

    _atomic_write(target, current)
    after_sha = _sha256(current)
    diff = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), current.splitlines(keepends=True),
        fromfile=f"a/backend-py/{yaml_path}", tofile=f"b/backend-py/{yaml_path}",
    ))
    version_id = f"cfg-{uuid.uuid4().hex[:12]}"
    return {
        "versionId": version_id,
        "yamlPath": yaml_path,
        "beforeSha256": before_sha,
        "afterSha256": after_sha,
        "beforeContent": before,
        "afterContent": current,
        "diff": diff,
        "appliedAt": datetime.now(timezone.utc).isoformat(),
    }


def rollback_config_version(version: dict, *, root: Path = BACKEND_ROOT) -> dict:
    """Restore the exact pre-repair YAML content, fenced on current digest."""
    yaml_path = str(version.get("yamlPath") or "")
    if not yaml_path.startswith("scraper_config/unis/"):
        raise ConfigRollbackError("Invalid YAML path in version record.")
    target = root / yaml_path
    if not target.exists():
        raise ConfigRollbackError(f"University YAML recipe missing: {yaml_path}")
    current = target.read_text(encoding="utf-8")
    current_sha = _sha256(current)
    expected_after = version.get("afterSha256")
    if expected_after and current_sha != expected_after:
        raise ConfigRollbackError(
            "The university YAML was modified after this config repair; refusing to overwrite newer changes."
        )
    before_content = version.get("beforeContent")
    if not isinstance(before_content, str):
        raise ConfigRollbackError("No saved previous YAML snapshot available for rollback.")
    sandbox_mod.check_yaml(yaml_path, before_content)
    _atomic_write(target, before_content)
    rollback_id = f"rb-{uuid.uuid4().hex[:12]}"
    return {
        "rollbackId": rollback_id,
        "versionId": version.get("versionId"),
        "yamlPath": yaml_path,
        "restoredSha256": _sha256(before_content),
        "rolledBackAt": datetime.now(timezone.utc).isoformat(),
    }
