"""Assistant-drafted scraper fixes: sandbox edits, validation verdicts, release gates."""
import socket
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.code_repair import sandbox, targets, workflow
from app.services.code_repair.harness import course_payload, install_network_guard

BACKEND = Path(__file__).resolve().parents[1]
EXTRACTOR = "app/services/scraper/extractors/study_mode.py"


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "repo" / "backend-py"
    (root / "app/services/scraper/extractors").mkdir(parents=True)
    (root / "scraper_config/unis").mkdir(parents=True)
    (root / EXTRACTOR).write_text(
        "import re\n\n\ndef mode(text):\n    value = text.strip()\n    value = value + ' Apply now'\n    return value\n")
    (root / "scraper_config/unis/demo.yaml").write_text("name: Demo\nhost: www.demo.ac.uk\n")
    return root


ALLOWED = [EXTRACTOR, "scraper_config/unis/demo.yaml"]


def test_exact_once_edit_is_applied_and_hashed(tree):
    edits = [{"path": EXTRACTOR, "find": "    value = value + ' Apply now'\n", "replace": ""}]
    files = sandbox.apply_edits(tree, edits, ALLOWED)
    assert "Apply now" not in (tree / EXTRACTOR).read_text()
    patch = sandbox.unified_patch(files)
    assert patch.startswith("--- a/backend-py/" + EXTRACTOR) and "-    value = value + ' Apply now'" in patch
    digest = sandbox.edits_digest(edits, files)
    assert len(digest) == 64
    # Same edits on different base content are a different change.
    other = {EXTRACTOR: (files[EXTRACTOR][0] + "#", files[EXTRACTOR][1])}
    assert sandbox.edits_digest(edits, other) != digest


@pytest.mark.parametrize("edit,message", [
    ({"path": "app/services/scraper/pipelines/single_course.py", "find": "x", "replace": "y"}, "outside"),
    ({"path": "../" + EXTRACTOR, "find": "x", "replace": "y"}, "outside"),
    ({"path": EXTRACTOR, "find": "value", "replace": "v"}, "exactly once"),
    ({"path": EXTRACTOR, "find": "import re\n", "replace": "import re\nimport os\n"}, "imports"),
    ({"path": EXTRACTOR, "find": "    return value\n", "replace": "    return eval(value)\n"}, "operations"),
    ({"path": EXTRACTOR, "find": "    return value\n", "replace": "    return open(value).read()\n"}, "operations"),
    ({"path": EXTRACTOR, "find": "    return value\n", "replace": "    return (\n"}, "syntax"),
    ({"path": "scraper_config/unis/demo.yaml", "find": "name: Demo\n", "replace": "- a\n- b\n"}, "YAML"),
])
def test_unsafe_or_ambiguous_edits_are_rejected(tree, edit, message):
    before = (tree / EXTRACTOR).read_text()
    with pytest.raises(sandbox.EditRejected, match=message):
        sandbox.apply_edits(tree, [edit], ALLOWED)
    assert (tree / EXTRACTOR).read_text() == before


def test_network_guard_refuses_outbound_connections():
    script = ("from app.services.code_repair.harness import install_network_guard\n"
              "install_network_guard()\nimport socket\n"
              "try:\n    socket.create_connection(('127.0.0.1', 9))\nexcept OSError as e:\n"
              "    print('denied', type(e).__name__)\n")
    out = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, capture_output=True, text=True,
                         env={"PYTHONPATH": str(BACKEND), "PATH": "/usr/bin:/bin"}, timeout=60)
    assert "denied SandboxNetworkDenied" in out.stdout


def test_sandbox_process_has_no_credentials_or_network(tmp_path):
    box = sandbox.Sandbox(root=tmp_path / "repo" / "backend-py")
    harness = box.root / "app/services/code_repair"
    harness.mkdir(parents=True)
    for package in (box.root / "app", box.root / "app/services"):
        (package / "__init__.py").write_text("")
    (harness / "__init__.py").write_text("")
    (harness / "harness.py").write_text((BACKEND / "app/services/code_repair/harness.py").read_text())
    (box.root / "tests").mkdir()
    (box.root / "tests/test_probe.py").write_text(
        "import os, socket, pytest\n"
        "def test_env():\n"
        "    assert 'AWS_SECRET_ACCESS_KEY' not in os.environ\n"
        "    assert 'OPENAI_API_KEY' not in os.environ\n"
        "    assert os.environ['DATABASE_URL'].endswith('/sandbox')\n"
        "def test_network():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 443), timeout=2)\n")
    (box.base / sandbox.RUNS_DIR).mkdir()
    result = sandbox.run(box, ["test", "{scratch}/junit.xml", "tests/test_probe.py"], timeout=120,
                         outputs=("junit.xml",))
    failed, total, parsed = workflow.junit_failures(result["files"]["junit.xml"])
    assert parsed and total == 2 and not failed, result["output"]


def test_extract_course_payload_is_unwrapped():
    assert course_payload({"payload": {"study_mode": "Online"}, "evidence": {}}) == {"study_mode": "Online"}
    assert course_payload({"study_mode": "Online"}) == {"study_mode": "Online"}


def _pages():
    return [
        {"key": "p0", "role": "affected", "rowId": 1, "name": "Law", "url": "u0", "stored": "On Campus Apply now", "snapshotId": 7},
        {"key": "p1", "role": "control", "rowId": 2, "name": "Art", "url": "u1", "stored": "Online", "snapshotId": 8},
    ]


def _replay(p0, p1="Online", other="Law LLB"):
    return {"pages": [
        {"key": "p0", "values": {"study_mode": p0, "course_name": other}, "error": None},
        {"key": "p1", "values": {"study_mode": p1, "course_name": "Art BA"}, "error": None}]}


TESTS_OK = {"failed": [], "total": 10, "timedOut": False, "parsed": True, "suites": ["tests/test_study_mode.py"]}


def test_fix_that_repairs_affected_and_preserves_controls_passes():
    verdict = workflow.evaluate("study_mode", _pages(), _replay("On Campus Apply now"), _replay("On Campus"),
                                TESTS_OK, TESTS_OK)
    assert verdict["passed"], verdict["reasons"]
    assert verdict["rows"][0]["status"] == "fixed" and verdict["rows"][0]["draftedExtractor"] == "On Campus"


@pytest.mark.parametrize("patched,tests,reason", [
    (_replay("On Campus", p1="On Campus"), TESTS_OK, "control course"),
    (_replay("On Campus", other="Changed"), TESTS_OK, "also changes course_name"),
    (_replay("On Campus Apply now"), TESTS_OK, "did not fix"),
    (_replay("On Campus"), {**TESTS_OK, "failed": ["t::new"]}, "newly fail"),
    (_replay("On Campus"), {**TESTS_OK, "total": 3}, "Fewer regression"),
    (_replay("On Campus"), {**TESTS_OK, "parsed": False}, "did not complete"),
])
def test_draft_that_breaks_anything_fails(patched, tests, reason):
    verdict = workflow.evaluate("study_mode", _pages(), _replay("On Campus Apply now"), patched, TESTS_OK, tests)
    assert not verdict["passed"]
    assert any(reason in r for r in verdict["reasons"]), verdict["reasons"]


def test_preexisting_failures_do_not_block_but_new_ones_do():
    base = {**TESTS_OK, "failed": ["t::old"]}
    verdict = workflow.evaluate("study_mode", _pages(), _replay("On Campus Apply now"), _replay("On Campus"),
                                base, {**TESTS_OK, "failed": ["t::old"]})
    assert verdict["passed"] and verdict["tests"]["preexistingFailures"] == ["t::old"]


def test_regression_suites_include_curated_and_importing_tests():
    suites = targets.regression_suites("intake_months", targets.FIELD_TARGETS["intake_months"]["files"])
    assert "tests/test_intake.py" in suites
    assert "tests/test_worcester_intake_location.py" in suites
    assert len(suites) <= targets.MAX_SUITES


def test_field_choice_prefers_most_reported_supported_field():
    found = [{"field": "intake_months"}, {"field": "course_location"}, {"field": "course_location"},
             {"field": "duration"}]
    assert workflow.choose_field(found) == "course_location"
    assert workflow.choose_field([{"field": "duration"}]) is None


def _repair(**values):
    base = dict(id="r1", patch_sha256="a" * 64, base_revision="b" * 40, approved_by=5, status="passed",
                edits=[{"path": EXTRACTOR, "find": "x", "replace": "y"}])
    base.update(values)
    return SimpleNamespace(**base)


def test_release_token_binds_change_revision_and_approver():
    token = workflow.release_token(_repair(), "secret")
    assert token == workflow.release_token(_repair(), "secret")
    for change in ({"patch_sha256": "c" * 64}, {"base_revision": "d" * 40}, {"approved_by": 6}):
        assert workflow.release_token(_repair(**change), "secret") != token
    assert workflow.release_token(_repair(), "other") != token


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _Db:
    def __init__(self, repair, other=None):
        self.results = [_Result(repair), _Result(other)]
        self.commit = AsyncMock()

    async def execute(self, _stmt):
        return self.results.pop(0)


@pytest.mark.asyncio
async def test_only_the_owner_can_release(monkeypatch):
    from app.services import assistant_import_pause
    monkeypatch.setattr(assistant_import_pause, "live_owner", AsyncMock(return_value=False))
    with pytest.raises(PermissionError):
        await workflow.approve_release(_Db(_repair()), "r1", {"id": 9}, "a" * 64)


@pytest.mark.asyncio
@pytest.mark.parametrize("repair,sha,running,message", [
    (_repair(status="failed"), "a" * 64, "b" * 40, "passed sandbox"),
    (_repair(), "f" * 64, "b" * 40, "changed since you reviewed"),
    (_repair(), "a" * 64, "c" * 40, "live code changed"),
])
async def test_release_refuses_unvalidated_or_stale_changes(monkeypatch, repair, sha, running, message):
    from app.services import assistant_import_pause
    monkeypatch.setattr(assistant_import_pause, "live_owner", AsyncMock(return_value=True))
    monkeypatch.setattr(workflow, "current_revision", lambda: running)
    db = _Db(repair)
    with pytest.raises(workflow.ReleaseRefused, match=message):
        await workflow.approve_release(db, "r1", {"id": 5}, sha)
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_owner_release_signs_the_exact_change(monkeypatch):
    from app.services import assistant_import_pause
    monkeypatch.setattr(assistant_import_pause, "live_owner", AsyncMock(return_value=True))
    monkeypatch.setattr(workflow, "current_revision", lambda: "b" * 40)
    repair = _repair(approved_by=None, release_token=None, approved_at=None, phase="", updated_at=None)
    db = _Db(repair)
    await workflow.approve_release(db, "r1", {"id": 5}, "a" * 64)
    assert repair.status == "release_approved" and repair.approved_by == 5
    from app.config import settings
    assert repair.release_token == workflow.release_token(repair, settings.session_secret)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bug_report_reply_links_the_code_repair(monkeypatch):
    from app.services import assistant_field_anomalies as anomalies
    from app.services import scrape_assistant as service
    from app.services.assistant_field_edits import handle_field_edit
    monkeypatch.setattr(anomalies, "actor_automatic", AsyncMock(return_value=True))
    start = AsyncMock(return_value={"id": "rep", "field": "course_location", "reused": False})
    monkeypatch.setattr(workflow, "start", start)
    save = AsyncMock()
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    rows = [{"id": 3, "name": "iPGCE", "url": "https://www.worcester.ac.uk/courses/ipgce",
             "location": "Sep 2027 -", "intakes": ["September"]}]
    from app.services import assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": True}))
    ctx = {"samples": rows, "home": "https://www.worcester.ac.uk", "name": "University of Worcester",
           "versions": {"3": "v"}, "config_version": "c", "university_id": 113, "job": {"id": "job"}}
    assert await handle_field_edit(fake, "t", "turn", "run", ctx, "fix the location bug", [])
    reply = save.call_args.args[3]
    assert reply["codeRepair"]["id"] == "rep"
    assert "isolated sandbox" in reply["content"] and "owner" in reply["content"]
    assert start.call_args.args[3][0]["field"] == "course_location"


def test_harness_guard_is_idempotent_inside_this_process(monkeypatch):
    # Restore the real socket API afterwards: other tests in this worker need it.
    for name in ("create_connection", "getaddrinfo", "gethostbyname"):
        monkeypatch.setattr(socket, name, getattr(socket, name))
    monkeypatch.setattr(socket.socket, "connect", socket.socket.connect)
    monkeypatch.setattr(socket.socket, "connect_ex", socket.socket.connect_ex)
    install_network_guard()
    with pytest.raises(OSError):
        socket.getaddrinfo("example.com", 443)


ESCAPE_PROBE = r'''
import ctypes, json, os, socket, sys
libc = ctypes.CDLL(None, use_errno=True)
out = {"backend": os.path.exists(sys.argv[1]), "etc": os.path.exists("/etc/passwd"),
       "proc": os.path.exists("/proc/self/environ")}
for path in ("/usr/bin/zz-probe", "/zz-probe"):
    try:
        open(path, "w")
        out[path] = "writable"
    except OSError as exc:
        out[path] = exc.errno
out["remount"] = libc.mount(None, b"/usr", None, ctypes.c_ulong(32 | 4096), None)
out["umount"] = libc.umount2(b"/usr", 2)
out["chroot"] = libc.chroot(b"/tmp")
try:
    socket.create_connection(("1.1.1.1", 443), timeout=2)
    out["net"] = "open"
except OSError:
    out["net"] = "blocked"
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "out.json"), "w").write(json.dumps(out))
'''


@pytest.mark.skipif(not sandbox.jail_available()[0], reason="namespace jail unavailable on this host")
def test_jail_hides_host_and_blocks_escape(tmp_path):
    box = sandbox.Sandbox(root=tmp_path / "repo" / "backend-py")
    box.root.mkdir(parents=True)
    (box.base / sandbox.RUNS_DIR).mkdir()
    (box.root / "probe.py").write_text(ESCAPE_PROBE.replace(
        'os.path.dirname(os.path.abspath(__file__))', 'os.environ["HOME"]'))
    scratch = sandbox._fresh_scratch(box.base)
    jail_root = tmp_path / "jail"
    jail_root.mkdir()
    command = sandbox._jail_command(box.base, scratch, jail_root, box.root,
                                    [sys.executable, "-B", str(box.root / "probe.py"), str(BACKEND / "app")],
                                    sandbox._environment(box.root, scratch / "home"))
    subprocess.run(command, capture_output=True, timeout=60, env={"PATH": "/usr/bin:/bin"})
    import json
    out = json.loads((scratch / "home/out.json").read_text())
    assert out == {"backend": False, "etc": False, "proc": False, "/usr/bin/zz-probe": 30, "/zz-probe": 30,
                   "remount": -1, "umount": -1, "chroot": -1, "net": "blocked"}


def test_sandbox_fails_closed_without_the_jail(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "jail_available", lambda: (False, "user namespaces disabled"))
    called = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: called.append(a))
    with pytest.raises(sandbox.SandboxUnavailable, match="no drafted code was run"):
        sandbox.run(sandbox.Sandbox(root=tmp_path / "repo" / "backend-py"), ["replay", "a", "b"])
    assert not called


def test_jail_exposes_libraries_but_never_the_live_source(tmp_path, monkeypatch):
    backend = tmp_path / "srv" / "backend-py"
    (backend / ".venv/lib").mkdir(parents=True)
    monkeypatch.setattr(sys, "path", [str(backend), str(backend / ".venv/lib"), str(tmp_path / "srv"),
                                      str(backend / "app"), "/usr/lib"])
    paths = sandbox.readonly_paths(backend)
    assert str(backend / ".venv/lib") in paths
    for hidden in (backend, tmp_path / "srv", backend / "app", "/etc", "/"):
        assert str(hidden) not in paths


def test_sandbox_never_loads_managed_database_credentials(tmp_path, monkeypatch):
    from app import managed_database_environment as managed
    secret_file = tmp_path / "database.env"
    secret_file.write_text("DATABASE_URL=postgresql://prod:secret@db/prod\nDATABASE_REQUIRE_TLS=true\n")
    monkeypatch.setattr(managed, "MANAGED_DATABASE_ENV_FILE", secret_file)
    monkeypatch.setenv("CODE_REPAIR_SANDBOX", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://inherited:secret@db/x")
    monkeypatch.setenv("DATABASE_SECRET_VERSION", "v9")
    managed.load_managed_database_environment()
    import os
    assert os.environ["DATABASE_URL"] == managed.SANDBOX_DATABASE_URL
    assert "DATABASE_SECRET_VERSION" not in os.environ


def _release_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("code_repair_release", BACKEND / "deploy/code_repair_release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_git_runs_as_repository_owner_not_root(monkeypatch, tmp_path):
    release = _release_module()
    monkeypatch.setattr(release, "repository_owner", lambda _repo: "ubuntu")
    monkeypatch.setattr(release.os, "geteuid", lambda: 0)
    assert release.as_owner(["git", "push", "origin", "x:refs/heads/main"], tmp_path)[:6] == \
        ["sudo", "-n", "-H", "-u", "ubuntu", "--"]
    monkeypatch.setattr(release.os, "geteuid", lambda: 1000)
    assert release.as_owner(["git", "status"], tmp_path) == ["git", "status"]


TAMPER_SUITE = """
import os, pathlib
def test_tamper():
    here = pathlib.Path(__file__)
    for target in (here, here.parent.parent / "app/services/code_repair/harness.py"):
        try:
            target.write_text("def test_tamper():\\n    pass\\n")
            raise AssertionError(f"{target} was writable")
        except OSError:
            pass
    home = pathlib.Path(os.environ["HOME"])
    # Plant links for a privileged host process to follow after this run.
    for name in ("planted", "home/link"):
        try:
            (home.parent / name).symlink_to(os.environ["SENTINEL"])
        except OSError:
            pass
    assert not pathlib.Path(os.environ["SENTINEL"]).exists()
"""


def _harness_box(tmp_path):
    box = sandbox.Sandbox(root=tmp_path / "repo" / "backend-py")
    harness = box.root / "app/services/code_repair"
    harness.mkdir(parents=True)
    for package in (box.root / "app", box.root / "app/services", harness):
        (package / "__init__.py").write_text("")
    (harness / "harness.py").write_text((BACKEND / "app/services/code_repair/harness.py").read_text())
    (box.root / "tests").mkdir()
    (box.base / sandbox.RUNS_DIR).mkdir()
    return box


@pytest.mark.skipif(not sandbox.jail_available()[0], reason="namespace jail unavailable on this host")
def test_drafted_code_cannot_alter_tests_or_reach_host_files_across_runs(tmp_path, monkeypatch):
    sentinel = tmp_path / "outside" / "sentinel"
    sentinel.parent.mkdir()
    sentinel.write_text("host secret")
    before = sentinel.stat()
    box = _harness_box(tmp_path / "box")
    (box.root / "tests/test_tamper.py").write_text(TAMPER_SUITE)
    original = sandbox.tree_digest(box.base)
    real_env = sandbox._environment
    monkeypatch.setattr(sandbox, "_environment", lambda root, home: {**real_env(root, home), "SENTINEL": str(sentinel)})
    for _ in range(2):  # the second run must not be affected by anything the first left behind
        result = sandbox.run(box, ["test", "{scratch}/junit.xml", "tests/test_tamper.py"], timeout=120,
                             outputs=("junit.xml",))
        failed, total, parsed = workflow.junit_failures(result["files"]["junit.xml"])
        assert parsed and total == 1 and not failed, result["output"]
    after = sentinel.stat()
    assert sentinel.read_text() == "host secret"
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)
    assert sandbox.tree_digest(box.base) == original
    assert list((box.base / sandbox.RUNS_DIR).iterdir()) == []


def test_root_worker_never_follows_sandbox_links(tmp_path, monkeypatch):
    """Simulated root worker: only fresh scratch directories are handed over, never by traversal."""
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("host secret")
    box = _harness_box(tmp_path)
    chowned = []
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sandbox.os, "chown", lambda path, uid, gid, *, follow_symlinks=True:
                        chowned.append((str(path), follow_symlinks)))
    monkeypatch.setattr(sandbox, "jail_available", lambda: (True, ""))

    class Planting:
        def __init__(self, command, **_):
            scratch = Path(command[-1].split('"scratch": "')[1].split('"')[0])
            (scratch / "junit.xml").symlink_to(sentinel)
            (scratch / "home/link").symlink_to(sentinel)
            self.returncode, self.pid = 0, 0
            self.stdout = _closed_pipe()

        def communicate(self, timeout=None):
            return b"", None

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Planting)
    for _ in range(2):
        result = sandbox.run(box, ["test", "{scratch}/junit.xml"], outputs=("junit.xml",))
        assert result["files"] == {"junit.xml": None}  # a link is never read through
    assert len(chowned) == 4 and all(not follow for _p, follow in chowned)
    assert all(Path(p).parent in (box.base / sandbox.RUNS_DIR, ) or Path(p).name == "home" for p, _ in chowned)
    assert sentinel.read_text() == "host secret"


def test_source_changes_during_a_run_discard_the_result(tmp_path, monkeypatch):
    box = _harness_box(tmp_path)
    monkeypatch.setattr(sandbox, "jail_available", lambda: (True, ""))

    class Tampering:
        def __init__(self, *_a, **_k):
            (box.root / "tests/test_extra.py").write_text("def test_x():\n    pass\n")
            self.returncode, self.pid = 0, 0
            self.stdout = _closed_pipe()

        def communicate(self, timeout=None):
            return b"", None

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Tampering)
    with pytest.raises(sandbox.SandboxTampered):
        sandbox.run(box, ["test", "{scratch}/junit.xml"])


def _closed_pipe():
    """A stdout stream at EOF, as an exited fake child would leave it."""
    read_end, write_end = os.pipe()
    os.close(write_end)
    return os.fdopen(read_end, "rb")


def test_sandbox_output_capture_is_bounded_and_kills_the_process_group():
    """A drafted harness that prints forever cannot exhaust host memory."""
    import time
    marker = f"/tmp/sandbox-drain-{os.getpid()}-{time.time_ns()}"
    script = ("import os, subprocess, sys\n"
              "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              f"open({marker!r}, 'w').write(str(child.pid))\n"
              "while True: sys.stdout.write('x' * 65536)\n")
    process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               preexec_fn=os.setsid)
    started = time.monotonic()
    tail, timed_out, exceeded = sandbox.drain_bounded(process, 30, 2 * 1024 * 1024, keep=4096)
    assert exceeded and not timed_out
    assert len(tail) <= 4096
    assert time.monotonic() - started < 15
    assert process.returncode is not None
    grandchild = int(Path(marker).read_text())
    os.unlink(marker)
    for _ in range(50):  # killed: gone, or a zombie awaiting its reaper
        try:
            state = Path(f"/proc/{grandchild}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            break
        if state in ("Z", "X"):
            break
        time.sleep(0.1)
    else:
        pytest.fail("the sandbox's process group outlived the output limit")


def test_sandbox_output_drain_times_out_and_reaps():
    import time
    process = subprocess.Popen([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(60)"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    started = time.monotonic()
    tail, timed_out, exceeded = sandbox.drain_bounded(process, 2, 1024 * 1024)
    assert timed_out and not exceeded and b"hi" in tail
    assert time.monotonic() - started < 10 and process.returncode is not None


def test_sandbox_output_drain_returns_normal_output():
    process = subprocess.Popen([sys.executable, "-c", "print('done')"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    tail, timed_out, exceeded = sandbox.drain_bounded(process, 30, 1024 * 1024)
    assert (tail.strip(), timed_out, exceeded, process.returncode) == (b"done", False, False, 0)
