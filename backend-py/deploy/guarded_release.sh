#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "Usage: $0 <predecessor-full-sha> <target-full-sha> <expected-disposable-account-id>" >&2
  exit 2
fi
predecessor="$1"
target="$2"
expected_disposable_account="$3"
if [[ ! "$expected_disposable_account" =~ ^[0-9]{12}$ ]]; then
  echo "Expected disposable account ID must be exactly 12 digits" >&2
  exit 2
fi

release_test_mode="${GUARDED_RELEASE_TEST_MODE:-0}"
if [ "$release_test_mode" != 1 ]; then
  # Recovery and ordinary releases must never mutate the checkout concurrently.
  # /run is root-owned; do not put this root-written lock in a shared temp dir.
  exec 9>/run/university-portal-release.lock
  flock -n 9 || { echo "Another release or recovery is running." >&2; exit 1; }
fi
repo_root="${GUARDED_RELEASE_REPO_ROOT:-/opt/university-portal}"
backend_root="$repo_root/backend-py"
python_bin="${GUARDED_RELEASE_PYTHON:-$backend_root/.venv/bin/python}"
revision_fence="${GUARDED_RELEASE_REVISION_FENCE:-$backend_root/deploy/release_revision_fence.sh}"
resume_marker="${GUARDED_RELEASE_RESUME_MARKER:-}"
release_manifest=""
manifest_helper=""

initialize_release_evidence() {
  release_manifest="$("$python_bin" -B "$manifest_helper" init \
    --directory "${GUARDED_RELEASE_MANIFEST_DIRECTORY:-/var/lib/university-portal/release-manifests}" \
    --predecessor "$predecessor" --target "$target")"
  echo "RELEASE_MANIFEST=$release_manifest"
}

retain_release_evidence() {
  if [ -n "$release_manifest" ]; then
    "$python_bin" -B "$manifest_helper" fail --manifest "$release_manifest"
  fi
}

release_sample() {
  local phase="$1"
  shift
  "$python_bin" -B "$manifest_helper" sample \
    --manifest "$release_manifest" --phase "$phase" -- "$@"
}

complete_release_evidence() {
  "$python_bin" -B "$manifest_helper" complete --manifest "$release_manifest"
}

run_release_user() {
  if [ "$release_test_mode" = 1 ]; then
    "$@"
  else
    sudo -u ubuntu "$@"
  fi
}

verify_target_worker_schema() {
  # Run the reviewed target's read-only checker with the deployed connection,
  # before checkout, consumer cancellation, smoke writes, or service restarts.
  # Older targets without autonomous fencing have no such prerequisite.
  if run_release_user git -C "$repo_root" cat-file -e \
      "$target:backend-py/app/services/worker_fencing.py" 2>/dev/null; then
    local checker="backend-py/app/services/worker_fencing_schema.py"
    if ! run_release_user git -C "$repo_root" cat-file -e "$target:$checker" 2>/dev/null; then
      echo "Release refused: fencing target lacks a read-only schema prerequisite checker; review its migration requirements before release." >&2
      return 1
    fi
    run_release_user git -C "$repo_root" show "$target:$checker" |
      "$python_bin" -B -
  fi
}

verify_target_reporting_schema() {
  # Legacy targets without reporting do not require the reporting migrations.
  # Read the exact target checker before checkout, samples or service changes.
  if run_release_user git -C "$repo_root" cat-file -e \
      "$target:backend-py/app/routers/course_error_reports.py" 2>/dev/null; then
    local checker="backend-py/app/services/reporting_schema.py" source
    if ! source="$(run_release_user git -C "$repo_root" show "$target:$checker" 2>/dev/null)"; then
      echo "Release refused: reporting target lacks a read-only schema prerequisite checker; review reporting migrations before release." >&2
      return 1
    fi
    printf '%s\n' "$source" | "$python_bin" -B -
  fi
}

verify_target_source_access_schema() {
  if run_release_user git -C "$repo_root" cat-file -e \
      "$target:backend-py/app/models/source_access.py" 2>/dev/null; then
    local source
    if ! source="$(run_release_user git -C "$repo_root" show \
        "$target:backend-py/app/services/source_access_schema.py" 2>/dev/null)"; then
      echo "Release refused: target source registry lacks a schema prerequisite checker." >&2
      return 1
    fi
    printf '%s\n' "$source" | "$python_bin" -B -
  fi
}

verify_target_runtime() {
  # Bootstrap from immutable target bytes, without changing installed source.
  # Legacy targets have no helper; this entrypoint's checker can still read
  # their declared policies. No samples or consumer changes precede this gate.
  local checker="backend-py/deploy/release_runtime_prerequisites.py"
  if run_release_user git -C "$repo_root" cat-file -e "$target:$checker" 2>/dev/null; then
    run_release_user git -C "$repo_root" show "$target:$checker" |
      "$python_bin" -B - --repo "$repo_root" --target "$target"
  else
    "$python_bin" -B "$repo_root/$checker" --repo "$repo_root" --target "$target"
  fi
}

verify_target_git_metadata() {
  local checker="backend-py/deploy/git_metadata_preflight.py" source
  if [[ ! "$predecessor" =~ ^[0-9a-f]{40}$ || ! "$target" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Release refused: Git preflight requires exact full revision IDs." >&2
    return 1
  fi
  # Never lazily fetch a missing object, execute replacement objects, or inspect
  # a moving ref. The caller must provision reviewed target objects beforehand.
  local_git() {
    run_release_user env GIT_NO_REPLACE_OBJECTS=1 GIT_NO_LAZY_FETCH=1 \
      GIT_ALLOW_PROTOCOL= git -C "$repo_root" "$@"
  }
  if ! local_git cat-file -e "$predecessor^{commit}" ||
     ! local_git cat-file -e "$target^{commit}" ||
     [ "$(local_git rev-parse HEAD)" != "$predecessor" ] ||
     ! local_git merge-base --is-ancestor "$predecessor" "$target"; then
    echo "Release refused: locally available target/predecessor could not be verified; provision reviewed objects before release." >&2
    return 1
  fi
  # Materialize in memory only, and require git show to finish successfully
  # before executing any byte. A missing target checker is a refusal.
  if ! source="$(local_git show "$target:$checker")"; then
    echo "Release refused: reviewed target lacks the Git metadata checker." >&2
    return 1
  fi
  (cd "$repo_root" && printf '%s\n' "$source" | run_release_user "$python_bin" -B -)
}

resume_consumers() {
  if [ "$release_test_mode" = 1 ]; then
    printf 'resume-attempted\n' >> "$resume_marker"
  else
    "$backend_root/.venv/bin/celery" -A app.tasks.celery_app control add_consumer scrape >/dev/null 2>&1 || true
  fi
}

if [ "$release_test_mode" != 1 ]; then
  verify_target_git_metadata
  cd "$backend_root"
  set -a
  source .env
  source .release.env
  source /etc/university-portal/database.env
  set +a
  export PYTHONPATH=.
  run_release_user "$revision_fence" verify "$repo_root" "$predecessor" "$target"
  verify_target_runtime
  verify_target_worker_schema
  verify_target_reporting_schema
  verify_target_source_access_schema
  # Use the reviewed target's sample lifecycle rules before checkout, without
  # modifying installed code. Keep the helper beside its pinned proof assets.
  smoke_helper="$(mktemp "$backend_root/deploy/.release-smoke.XXXXXX.py")"
  manifest_helper="$(mktemp)"
  trap 'retain_release_evidence; rm -f "$smoke_helper" "${smoke_helper%.py}.receipt.py" "${smoke_helper%.py}.managed.py" "$manifest_helper"' EXIT
  run_release_user git -C "$repo_root" show \
    "$target:backend-py/deploy/release_manifest.py" > "$manifest_helper"
  initialize_release_evidence
  run_release_user git -C "$repo_root" show \
    "$target:backend-py/deploy/safe_restart_smoke.py" > "$smoke_helper"
  run_release_user git -C "$repo_root" show \
    "$target:backend-py/deploy/smoke_receipt.py" > "${smoke_helper%.py}.receipt.py"
  run_release_user git -C "$repo_root" show \
    "$target:backend-py/app/managed_database_environment.py" > "${smoke_helper%.py}.managed.py"
  release_sample preflight "$python_bin" -B "$smoke_helper" \
    --expected-rehearsal-account-id "$expected_disposable_account"
  rm -f "$smoke_helper" "${smoke_helper%.py}.receipt.py" "${smoke_helper%.py}.managed.py"
  trap - EXIT
fi

# Pause consumption, then inspect every task state before changing code.
reconciler=""
reconciler_is_temporary=0
reconciliation_manifest=""
reconciliation_committed=0
tracked_recipe_manifest=""
overlay_audit_evidence=""
frontend_dist="$repo_root/artifacts/university-portal/dist/public"
frontend_stage=""
frontend_previous=""
frontend_publish_started=0
frontend_previous_moved=0
frontend_published=0
release_succeeded=0
cleanup_frontend_release() {
  if [ "$frontend_publish_started" = 1 ] && [ "$release_succeeded" != 1 ]; then
    if [ "$frontend_published" = 1 ]; then
      rm -rf "$frontend_dist"
    fi
    if [ "$frontend_previous_moved" = 1 ] &&
       [ -n "$frontend_previous" ] && [ -d "$frontend_previous" ]; then
      mkdir -p "$(dirname "$frontend_dist")"
      mv "$frontend_previous" "$frontend_dist"
    fi
    if [ "$release_test_mode" != 1 ]; then
      # Clear Nginx's cached file metadata after restoring the previous inode.
      nginx -t >/dev/null 2>&1 && systemctl reload nginx.service || true
    fi
  fi
  rm -rf "$frontend_stage"
  if [ "$release_succeeded" = 1 ]; then
    rm -rf "$frontend_previous"
  fi
}
cleanup_release() {
  local exit_status=$?
  if [ "$exit_status" != 0 ]; then
    release_succeeded=0
  fi
  cd "$repo_root"
  rollback_failed=0
  # Record an aborted attempt before rollback. Never delete manifest/receipts;
  # rollback may restore frontend/config files without reverting backend HEAD.
  evidence_failed=0
  if [ "$release_succeeded" != 1 ]; then
    retain_release_evidence || evidence_failed=1
  fi
  cleanup_frontend_release
  if [ "$reconciliation_committed" != 1 ] && [ -n "$reconciler" ] && [ -s "$reconciliation_manifest" ]; then
    if ! run_release_user "$python_bin" -B "$reconciler" rollback \
      --manifest "$reconciliation_manifest"; then
      rollback_failed=1
    fi
  fi
  if [ -n "$reconciler" ] && [ -s "$tracked_recipe_manifest" ]; then
    if ! run_release_user "$python_bin" -B "$reconciler" restore-tracked \
      --manifest "$tracked_recipe_manifest" ||
      ! run_release_user "$python_bin" -B "$reconciler" finalize-tracked \
      --manifest "$tracked_recipe_manifest"; then
      rollback_failed=1
    fi
  fi
  if [ "$rollback_failed" = 1 ]; then
    retain_release_evidence || true
    echo "Release config rollback failed; consumers remain paused and manifests are retained" >&2
    cd "$backend_root"
    if [ "$release_test_mode" = 1 ]; then
      return 1
    fi
    if ! .venv/bin/python -B - <<'PY'
from app.tasks.celery_app import celery_app
reply = celery_app.control.cancel_consumer("scrape", reply=True, timeout=10)
assert reply and all(
    "ok" in value for item in reply for value in item.values()
), "Cannot confirm scrape consumer cancellation"
queues = celery_app.control.inspect(timeout=10).active_queues()
assert queues and all(
    all(queue.get("name") != "scrape" for queue in worker_queues)
    for worker_queues in queues.values()
), "Scrape consumer is still active"
PY
    then
      systemctl stop uni-celery.service || true
      test "$(systemctl is-active uni-celery.service || true)" != "active"
    fi
    return 1
  fi
  if [ "$reconciler_is_temporary" = 1 ]; then
    rm -f "$reconciler"
  fi
  rm -f "$overlay_audit_evidence"
  rm -f "$reconciliation_manifest"
  rm -f "$tracked_recipe_manifest"
  cd "$backend_root"
  resume_consumers
  if [ "$release_succeeded" = 1 ]; then
    if complete_release_evidence; then
      echo "DEPLOYED_RELEASE=$target"
    else
      retain_release_evidence || true
      evidence_failed=1
    fi
  fi
  if [ "$release_test_mode" != 1 ]; then
    rm -f "$manifest_helper"
  fi
  return "$evidence_failed"
}
trap cleanup_release EXIT

if [ "$release_test_mode" = 1 ]; then
  test -n "$resume_marker"
  reconciler="${GUARDED_RELEASE_RECONCILER:?GUARDED_RELEASE_RECONCILER is required in test mode}"
  reconciliation_manifest="${GUARDED_RELEASE_RECONCILIATION_MANIFEST:-$(mktemp)}"
  tracked_recipe_manifest="${GUARDED_RELEASE_TRACKED_MANIFEST:-$(mktemp)}"
  : > "$reconciliation_manifest"
  : > "$tracked_recipe_manifest"
  run_release_user "$revision_fence" verify "$repo_root" "$predecessor" "$target"
  verify_target_worker_schema
  verify_target_reporting_schema
  verify_target_source_access_schema
  # Optional hermetic lifecycle seam. Injected helpers are borrowed; the
  # ordinary reconciliation-only tests retain their existing behavior.
  if [ -n "${GUARDED_RELEASE_TEST_SMOKE:-}" ]; then
    manifest_helper="${GUARDED_RELEASE_TEST_MANIFEST_HELPER:?}"
    initialize_release_evidence
    release_sample preflight "$python_bin" -B "$GUARDED_RELEASE_TEST_SMOKE"
  fi
  run_release_user "$python_bin" -B "$reconciler" prepare-tracked \
    --repo-root "$repo_root" --target "$target" \
    --manifest "$tracked_recipe_manifest"
  run_release_user "$python_bin" -B "$reconciler" prepare \
    --repo-root "$repo_root" --target "$target" \
    --manifest "$reconciliation_manifest"
  if [ -n "${GUARDED_RELEASE_BEFORE_CHECKOUT_HOOK:-}" ]; then
    "$GUARDED_RELEASE_BEFORE_CHECKOUT_HOOK"
  fi
  run_release_user "$revision_fence" checkout "$repo_root" "$predecessor" "$target"
  if [ -n "${GUARDED_RELEASE_TEST_SMOKE:-}" ]; then
    if [ -n "${GUARDED_RELEASE_TEST_RESTART_HOOK:-}" ]; then
      "$GUARDED_RELEASE_TEST_RESTART_HOOK"
    fi
    release_sample post_restart "$python_bin" -B "$GUARDED_RELEASE_TEST_SMOKE"
    if [ -n "${GUARDED_RELEASE_TEST_FINALIZE_HOOK:-}" ]; then
      "$GUARDED_RELEASE_TEST_FINALIZE_HOOK"
    fi
    release_succeeded=1
  fi
  exit 0
fi

.venv/bin/python -B - <<'PY'
import asyncio
from app.tasks.celery_app import celery_app
from app.database import AsyncSessionLocal, engine
from sqlalchemy import text
reply = celery_app.control.cancel_consumer("scrape", reply=True, timeout=10)
assert reply and all("ok" in value for item in reply for value in item.values()), "Cannot pause consumers"
inspect = celery_app.control.inspect(timeout=10)
import time
for attempt in range(3):
    states = {state:getattr(inspect,state)() for state in ("reserved","scheduled","active")}
    if all(replies and all(not tasks for tasks in replies.values()) for replies in states.values()):
        break
    if attempt == 2:
        raise RuntimeError("Workers did not become idle; release left unchanged")
    time.sleep(5)
async def check():
    try:
        async with AsyncSessionLocal() as db:
            count = (await db.execute(text(
                "SELECT count(*) FROM scrape_runtime_jobs WHERE status IN ('queued','running','awaiting_approval')"
            ))).scalar_one()
            assert count == 0, "A scrape started during deployment preflight"
    finally:
        await engine.dispose()
asyncio.run(check())
print("Consumers paused; all workers and jobs idle")
PY
cd /opt/university-portal
sudo -u ubuntu git diff --cached --quiet
reconciler="$(mktemp)"
reconciler_is_temporary=1
reconciliation_manifest="$(mktemp)"
tracked_recipe_manifest="$(mktemp)"
sudo -u ubuntu git show "$target":backend-py/deploy/reconcile_generated_configs.py > "$reconciler"
chmod 0644 "$reconciler"
chown ubuntu:ubuntu "$reconciliation_manifest"
chown ubuntu:ubuntu "$tracked_recipe_manifest"
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" prepare-tracked \
  --repo-root /opt/university-portal --target "$target" \
  --manifest "$tracked_recipe_manifest"
sudo -u ubuntu git diff --quiet
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" prepare \
  --repo-root /opt/university-portal --target "$target" \
  --manifest "$reconciliation_manifest"
run_release_user "$revision_fence" \
  checkout "$repo_root" "$predecessor" "$target"
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" restore-tracked \
  --manifest "$tracked_recipe_manifest"
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" verify-tracked \
  --manifest "$tracked_recipe_manifest"

# Report verified runtime overlays that the checked-out tracked recipes now
# fully supersede. The helper contains ordinary audit/report failures and uses
# exit 42 only when Git output positively identifies repository corruption.
overlay_audit_status=0
overlay_audit_evidence="$(mktemp)"
chown ubuntu:ubuntu "$overlay_audit_evidence"
sudo -u ubuntu backend-py/.venv/bin/python -B \
  backend-py/deploy/post_checkout_overlay_audit.py \
  --repo-root /opt/university-portal \
  --evidence-path "$overlay_audit_evidence" || overlay_audit_status=$?
if [ "$overlay_audit_status" = 42 ]; then
  echo "Repository corruption detected after redundant-overlay audit failure; services were not restarted" >&2
  exit 1
elif [ "$overlay_audit_status" != 0 ]; then
  echo "REDUNDANT_CONFIG_OVERLAY_AUDIT_WARNING=failed_non_blocking" >&2
fi

frontend_stage="$(mktemp -d "$repo_root/artifacts/university-portal/dist.release.XXXXXX")"
chown ubuntu:ubuntu "$frontend_stage"
run_release_user env \
  VITE_RELEASE_MARKER="UNIVERSITY_PORTAL_RELEASE:$target" \
  pnpm --filter @workspace/university-portal run build \
    --outDir "$frontend_stage"
run_release_user "$python_bin" -B backend-py/deploy/verify_frontend_release.py \
  --dist "$frontend_stage" --target "$target"
# mktemp creates the staging directory as 0700. Nginx serves the published
# directory as a different user, so make only the built static tree readable
# and traversable before the atomic move into place.
chmod -R a+rX "$frontend_stage"
frontend_publish_started=1
if [ -e "$frontend_dist" ]; then
  frontend_previous="$(mktemp -d "$repo_root/artifacts/university-portal/dist.previous.XXXXXX")"
  rmdir "$frontend_previous"
  mv "$frontend_dist" "$frontend_previous"
  frontend_previous_moved=1
fi
mkdir -p "$(dirname "$frontend_dist")"
frontend_published=1
mv "$frontend_stage" "$frontend_dist"
frontend_stage=""
if [ "$release_test_mode" != 1 ]; then
  nginx -t
  systemctl reload nginx.service
fi

ensure_repair_test_venv() {
  # Provision the dedicated isolated test venv (.venv-repair-test) used ONLY by
  # the Scrape Assistant's code_repair harness, keeping test deps out of .venv.
  local req_file="$backend_root/requirements-test.txt"
  local test_venv="$backend_root/.venv-repair-test"
  if [ ! -f "$req_file" ]; then
    echo "Release refused: missing $req_file for repair sandbox test venv." >&2
    return 1
  fi
  if [ ! -x "$test_venv/bin/python" ]; then
    run_release_user "$python_bin" -m venv "$test_venv"
  fi
  # Share read-only runtime site-packages from .venv without duplicating heavy runtime deps.
  local runtime_sp test_sp
  runtime_sp="$("$python_bin" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  test_sp="$("$test_venv/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  printf '%s\n' "$runtime_sp" | run_release_user tee "$test_sp/runtime_venv.pth" >/dev/null
  run_release_user "$test_venv/bin/pip" install --quiet --disable-pip-version-check -r "$req_file"
  # Release preflight assertion: repair harness MUST be able to import pytest and pytest_asyncio.
  run_release_user env PYTHONPATH="$backend_root" "$test_venv/bin/python" -B -c \
    "import pytest, pytest_asyncio; from app.services.code_repair import harness; print('REPAIR_HARNESS_PYTEST_OK=' + pytest.__version__)"
}

release_env="$(mktemp backend-py/.release.env.XXXXXX)"
ensure_repair_test_venv
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" verify-tracked \
  --manifest "$tracked_recipe_manifest"
printf 'RELEASE_REVISION=%s\n' "$target" > "$release_env"
chmod 0644 "$release_env"
mv -f "$release_env" backend-py/.release.env
cd backend-py
export RELEASE_REVISION="$target"
smoke_since="$(date --iso-8601=seconds)"
systemctl restart uni-api-py.service uni-celery.service
# Restart readiness is not task idleness. Wait only for known brief maintenance,
# and still refuse business work, unknown activity, or incomplete inspection.
.venv/bin/python -B - <<'PY'
import asyncio
from deploy.safe_restart_smoke import _wait_for_worker_idle
asyncio.run(_wait_for_worker_idle(120, wait_for_startup=True))
PY
.venv/bin/python -B deploy/safe_restart_smoke.py \
  --release-identity-only --journal-since "$smoke_since" \
  --release-identity-timeout-seconds 30 \
  --overlay-audit-evidence-path "$overlay_audit_evidence"
curl --fail --silent http://127.0.0.1:8000/api/health
systemctl is-active uni-api-py uni-celery
public_url="$(.venv/bin/python -B - <<'PY'
import re,subprocess
nginx = subprocess.check_output(["nginx","-T"],stderr=subprocess.DEVNULL,text=True)
hosts = re.findall(r"^\s*server_name\s+([^;]+);",nginx,re.M)
host = next(h for entry in hosts for h in entry.split() if "." in h and h not in {"localhost","_"} and not h.startswith("*"))
print("https://"+host+"/")
PY
)"
.venv/bin/python -B deploy/verify_frontend_release.py \
  --dist "$frontend_dist" --target "$target" --public-url "$public_url"
release_sample post_restart "$python_bin" -B deploy/safe_restart_smoke.py \
  --expected-rehearsal-account-id "$expected_disposable_account"
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" finalize \
  --manifest "$reconciliation_manifest"
sudo -u ubuntu /opt/university-portal/backend-py/.venv/bin/python -B "$reconciler" finalize-tracked \
  --manifest "$tracked_recipe_manifest"
reconciliation_committed=1
release_succeeded=1