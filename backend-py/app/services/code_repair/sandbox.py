"""Isolated sandbox for drafted scraper changes.

A sandbox is a throw-away copy of the backend source in a private temporary
directory. Drafted edits are applied only to that copy; the running
application's files are never modified. Commands run as an argument vector
(never a shell) in a separate process group with:

* a scrubbed environment — no database, Redis, AWS, OpenAI, SMTP or GitHub
  credentials, and an unusable database URL;
* a namespace jail (see ``jail.py``): only interpreter/library paths
  (read-only) and the sandbox directory exist, there is no network, no
  ``/proc`` and no capabilities, and root workers switch to ``nobody``; when
  the jail cannot be created nothing runs (fail closed). An in-process
  connection guard remains as defence in depth;
* CPU, memory, file-size and wall-clock limits.
"""
from __future__ import annotations

import ast
import difflib
import functools
import hashlib
import json
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from app.services.code_repair.targets import BACKEND_ROOT

COPY_DIRS = ("app", "tests", "scraper_config", "spiders")
# Repository-level data the backend reads via relative paths.
SHARED_DIRS = ("shared",)
RUNS_DIR = "runs"  # per-run scratch directories: the only writable host paths in the jail
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
# Bytes of sandbox stdout/stderr the host will read before stopping the run.
MAX_CAPTURED_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_EDIT_CHARS = 20_000
MAX_EDITS = 12
SAFE_NEW_IMPORTS = {"re", "unicodedata", "html", "itertools", "functools", "datetime",
                    "calendar", "string", "collections", "typing", "__future__"}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open", "globals", "locals",
                   "setattr", "delattr", "breakpoint", "input"}
FORBIDDEN_ATTRS = {"system", "popen", "spawn", "fork", "unlink", "rmtree",
                   "connect", "urlopen", "environ", "getenv", "putenv", "chmod", "kill"}


class EditRejected(ValueError):
    pass


@dataclass
class Sandbox:
    root: Path
    edits: list[dict] = field(default_factory=list)

    @property
    def base(self) -> Path:
        return self.root.parent.parent

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


def _ignore(_dir, names):
    return {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".bak"))}


def create(source_root: Path = BACKEND_ROOT) -> Sandbox:
    base = Path(tempfile.mkdtemp(prefix="code-repair-"))
    os.chmod(base, 0o700)
    # Mirror the repository layout: <repo>/backend-py and <repo>/shared.
    root = base / "repo" / "backend-py"
    root.mkdir(parents=True)
    for name in COPY_DIRS:
        if (source_root / name).is_dir():
            shutil.copytree(source_root / name, root / name, ignore=_ignore, symlinks=False)
    for name in SHARED_DIRS:
        if (source_root.parent / name).is_dir():
            shutil.copytree(source_root.parent / name, root.parent / name, ignore=_ignore, symlinks=False)
    (base / RUNS_DIR).mkdir()
    # Trusted copy, before any drafted code has run: make it readable by the
    # unprivileged sandbox user. Nothing under ``base`` is ever walked with
    # privileges again once drafted code has executed.
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames:
            os.chmod(os.path.join(dirpath, name), 0o755, follow_symlinks=False)
        for name in filenames:
            path = os.path.join(dirpath, name)
            os.chmod(path, 0o755 if os.stat(path, follow_symlinks=False).st_mode & 0o100 else 0o644,
                     follow_symlinks=False)
    _share_with_sandbox_user(base)
    return Sandbox(root=root)


def _imports(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
    return names


def _risky_uses(tree: ast.AST) -> dict[str, int]:
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            name = node.func.id
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
            name = "." + node.attr
        elif isinstance(node, ast.Name) and node.id in {"os", "sys", "subprocess", "socket", "importlib", "builtins"}:
            name = node.id
        if name:
            counts[name] = counts.get(name, 0) + 1
    return counts


def check_python(path: str, before: str, after: str) -> None:
    """Syntax, no-new-capabilities, and no per-university quirks in shared code."""
    import re
    try:
        old_tree, new_tree = ast.parse(before), ast.parse(after)
    except SyntaxError as exc:
        raise EditRejected(f"{path}: drafted code has a syntax error ({exc.msg}, line {exc.lineno})") from exc
    added = _imports(new_tree) - _imports(old_tree) - SAFE_NEW_IMPORTS
    if added:
        raise EditRejected(f"{path}: drafted code adds imports that are not allowed: {', '.join(sorted(added))}")
    old_risky, new_risky = _risky_uses(old_tree), _risky_uses(new_tree)
    grown = sorted(k for k, v in new_risky.items() if v > old_risky.get(k, 0))
    if grown:
        raise EditRejected(f"{path}: drafted code adds operations extractors may not perform: {', '.join(grown)}")
    # Guardrail: per-university quirks belong in YAML, never in shared global Python modules.
    if path.startswith("app/"):
        host_re = re.compile(r"\b[a-z0-9-]+\.(?:ac\.uk|edu\.au|ac\.nz|edu\.my|edu\.sg|edu)\b", re.I)
        added_hosts = {m.lower() for m in host_re.findall(after)} - {m.lower() for m in host_re.findall(before)}
        if added_hosts:
            raise EditRejected(
                f"{path}: per-university hostnames ({', '.join(sorted(added_hosts))}) "
                "must go in the university YAML recipe, never in shared Python code"
            )


def check_yaml(path: str, after: str) -> None:
    import yaml
    try:
        data = yaml.safe_load(after)
    except yaml.YAMLError as exc:
        raise EditRejected(f"{path}: drafted YAML does not parse ({exc})") from exc
    if not isinstance(data, dict):
        raise EditRejected(f"{path}: drafted YAML must remain a mapping")


GENERATED_TEST_PATH = "tests/test_assistant_generated_regression.py"


def write_generated_test(root: Path, code: str) -> str:
    """Write a newly generated failing regression test into an isolated test file.

    Never edits or weakens any existing test file.
    """
    if not isinstance(code, str) or not code.strip():
        raise EditRejected("Generated regression test is empty")
    if len(code) > MAX_EDIT_CHARS:
        raise EditRejected("Generated regression test is too large")
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise EditRejected(f"Generated regression test has a syntax error ({exc.msg}, line {exc.lineno})") from exc
    has_test_fn = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
        for n in tree.body
    )
    if not has_test_fn:
        raise EditRejected("Generated regression test must define at least one test_ function")
    target = root / GENERATED_TEST_PATH
    target.write_text(code, encoding="utf-8")
    os.chmod(target, 0o644)
    return GENERATED_TEST_PATH


def apply_edits(root: Path, edits: list[dict], allowed: list[str]) -> dict[str, tuple[str, str]]:
    """Apply exact find/replace edits; return {path: (before, after)}."""
    if not edits:
        raise EditRejected("The draft contains no edits")
    if len(edits) > MAX_EDITS:
        raise EditRejected(f"The draft has {len(edits)} edits; at most {MAX_EDITS} are allowed")
    if sum(len(e.get("replace") or "") + len(e.get("find") or "") for e in edits) > MAX_EDIT_CHARS:
        raise EditRejected("The draft is too large for an automatic repair")
    files: dict[str, tuple[str, str]] = {}
    for edit in edits:
        path = str(edit.get("path") or "")
        # Guardrail: never edit existing tests just to make them pass.
        if path.startswith("tests/"):
            raise EditRejected(f"{path}: existing test files may never be modified by an automatic repair")
        if path not in allowed or ".." in Path(path).parts:
            raise EditRejected(f"{path or 'An edit'} is outside the files this repair may change")
        find, replace = edit.get("find"), edit.get("replace")
        if not isinstance(find, str) or not find or not isinstance(replace, str) or find == replace:
            raise EditRejected(f"{path}: each edit needs distinct non-empty find/replace text")
        if path not in files:
            text = (root / path).read_text(encoding="utf-8")
            files[path] = (text, text)
        before, current = files[path]
        if current.count(find) != 1:
            raise EditRejected(f"{path}: the text to replace must occur exactly once "
                               f"(found {current.count(find)} times)")
        files[path] = (before, current.replace(find, replace, 1))
    for path, (before, after) in files.items():
        if path.endswith(".py"):
            check_python(path, before, after)
        elif path.endswith((".yaml", ".yml")):
            check_yaml(path, after)
        (root / path).write_text(after, encoding="utf-8")
    return files


def unified_patch(files: dict[str, tuple[str, str]]) -> str:
    chunks = []
    for path in sorted(files):
        before, after = files[path]
        chunks.extend(difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"a/backend-py/{path}", tofile=f"b/backend-py/{path}"))
    return "".join(chunks)


def edits_digest(edits: list[dict], files: dict[str, tuple[str, str]]) -> str:
    """Identity of the exact change *and* the exact base content it applies to."""
    payload = {
        "edits": [{"path": e["path"], "find": e["find"], "replace": e["replace"]} for e in edits],
        "base": {p: hashlib.sha256(b.encode()).hexdigest() for p, (b, _a) in sorted(files.items())},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


UNPRIVILEGED_UID = 65534  # "nobody": the jail switches to it when the worker runs as root
JAIL = Path(__file__).with_name("jail.py")
SYSTEM_READONLY = ("/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/nix",
                   "/etc/localtime", "/etc/mime.types")
NEVER_BIND = {"/", "/home", "/etc", "/root", "/var", "/opt", "/srv", "/run", "/tmp", "/proc", "/sys", "/dev", "/mnt"}


class SandboxUnavailable(RuntimeError):
    pass


def _within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


REPAIR_TEST_VENV_NAME = ".venv-repair-test"


def harness_python(backend_root: Path = BACKEND_ROOT) -> str:
    """Return the isolated test-venv Python for the repair harness when present, else sys.executable."""
    override = (os.environ.get("ASSISTANT_REPAIR_PYTHON") or "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    candidate = backend_root / REPAIR_TEST_VENV_NAME / "bin" / "python"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return sys.executable


def readonly_paths(backend_root: Path = BACKEND_ROOT) -> list[str]:
    """Interpreter and library paths visible (read-only) inside the jail.

    The live source tree, its ancestors, ``/etc`` and other host state are
    never included; only virtualenvs inside the backend directory (.venv and
    .venv-repair-test) are.
    """
    backend = str(backend_root.resolve())
    allowed_venvs = (backend + "/.venv", backend + "/" + REPAIR_TEST_VENV_NAME)
    candidates = list(SYSTEM_READONLY)
    for value in (sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(os.path.dirname(sys.executable))):
        candidates.append(value)
    hpy = harness_python(backend_root)
    if hpy != sys.executable:
        candidates.append(os.path.dirname(os.path.dirname(hpy)))
    if os.path.isdir(backend + "/" + REPAIR_TEST_VENV_NAME):
        candidates.append(backend + "/" + REPAIR_TEST_VENV_NAME)
    candidates.extend(p for p in sys.path if p and os.path.isabs(p))
    chosen: list[str] = []
    for raw in candidates:
        path = os.path.normpath(raw)
        if not os.path.lexists(path) or path in NEVER_BIND:
            continue
        if _within(backend, path):  # an ancestor of (or equal to) the live source tree
            continue
        if _within(path, backend) and not any(_within(path, v) for v in allowed_venvs):
            continue
        if any(_within(path, c) for c in chosen):
            continue
        chosen = [c for c in chosen if not _within(c, path)] + [path]
    return chosen


class SandboxTampered(RuntimeError):
    pass


def _share_with_sandbox_user(base: Path) -> None:
    """Root workers: let ``nobody`` traverse (not write) the sandbox base only."""
    if os.geteuid() == 0:
        os.chown(base, 0, UNPRIVILEGED_UID, follow_symlinks=False)
        os.chmod(base, 0o750, follow_symlinks=False)


def _fresh_scratch(base: Path) -> Path:
    """A new, empty directory per run, created here and handed over without traversal."""
    scratch = base / RUNS_DIR / uuid.uuid4().hex
    scratch.mkdir(mode=0o700)
    (scratch / "home").mkdir(mode=0o700)
    if os.geteuid() == 0:
        for path in (scratch, scratch / "home"):
            os.chown(path, UNPRIVILEGED_UID, UNPRIVILEGED_UID, follow_symlinks=False)
    return scratch


def read_output(scratch: Path, name: str, limit: int = MAX_OUTPUT_BYTES) -> bytes | None:
    """Read a file the sandboxed code wrote, refusing links, devices, FIFOs and oversize files."""
    if "/" in name or name in (".", ".."):
        raise ValueError(name)
    try:
        directory = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError:
        return None
    finally:
        os.close(directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
        return None if len(data) > limit else data
    finally:
        os.close(fd)


def tree_digest(base: Path) -> str:
    """Content identity of the sandbox source, tests and inputs (scratch excluded)."""
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(base):
        rel = os.path.relpath(dirpath, base)
        if rel == ".":
            dirnames[:] = [d for d in dirnames if d != RUNS_DIR]
        dirnames.sort()
        for name in sorted(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            path = os.path.join(dirpath, name)
            info = os.lstat(path)
            digest.update(f"{rel}/{name}\0{info.st_mode:o}\0".encode())
            if stat.S_ISLNK(info.st_mode):
                digest.update(os.readlink(path).encode())
            elif stat.S_ISREG(info.st_mode):
                with open(path, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
    return digest.hexdigest()


def _jail_command(base: Path, scratch: Path, jail_root: Path, cwd: Path, argv: list[str],
                  env: dict[str, str]) -> list[str]:
    unshare = shutil.which("unshare")
    if not unshare:
        raise SandboxUnavailable("unshare is not installed")
    spec = {"root": str(jail_root), "work": str(base), "scratch": str(scratch), "cwd": str(cwd),
            "readonly": readonly_paths(), "argv": argv, "env": env,
            "uid": UNPRIVILEGED_UID if os.geteuid() == 0 else None}
    namespaces = ["-n", "-m", "-p", "-f", "--kill-child"]
    if os.geteuid() != 0:
        namespaces.insert(0, "-r")
    return [unshare, *namespaces, "--", sys.executable, "-I", "-B", str(JAIL), json.dumps(spec)]


@functools.lru_cache(maxsize=1)
def jail_available() -> tuple[bool, str]:
    """Probe the real jail once: hidden host, read-only work tree, no network."""
    base = Path(tempfile.mkdtemp(prefix="code-repair-probe-"))
    jail_root = Path(tempfile.mkdtemp(prefix="code-repair-jail-"))
    try:
        (base / RUNS_DIR).mkdir()
        (base / "readonly.txt").write_text("x")
        os.chmod(base / "readonly.txt", 0o644)
        _share_with_sandbox_user(base)
        scratch = _fresh_scratch(base)
        probe = ("import os,socket\n"
                 "assert not os.path.exists(os.environ['PROBE_HIDDEN'])\n"
                 "try:\n    open(os.environ['PROBE_READONLY'], 'a')\n    raise SystemExit(4)\n"
                 "except OSError:\n    pass\n"
                 "try:\n    socket.create_connection(('1.1.1.1', 443), timeout=2)\n    raise SystemExit(3)\n"
                 "except OSError:\n    pass\n"
                 "open(os.path.join(os.environ['PROBE_WORK'], 'ok'), 'w').write('1')\n")
        env = {"PATH": "/usr/bin:/bin", "PROBE_HIDDEN": str(BACKEND_ROOT / "app"),
               "PROBE_READONLY": str(base / "readonly.txt"), "PROBE_WORK": str(scratch)}
        result = subprocess.run(_jail_command(base, scratch, jail_root, scratch,
                                              [sys.executable, "-I", "-c", probe], env),
                                capture_output=True, text=True, timeout=60, preexec_fn=os.setsid)
        if result.returncode == 0 and read_output(scratch, "ok") == b"1":
            return True, ""
        return False, (result.stderr or result.stdout or f"exit {result.returncode}")[-500:]
    except (OSError, subprocess.SubprocessError, SandboxUnavailable) as exc:
        return False, str(exc)[:500]
    finally:
        shutil.rmtree(base, ignore_errors=True)
        shutil.rmtree(jail_root, ignore_errors=True)


def _environment(root: Path, home: Path) -> dict[str, str]:
    py = harness_python()
    return {
        "PATH": os.path.dirname(py) + ":/usr/bin:/bin",
        "USER": "sandbox", "LOGNAME": "sandbox",
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "CODE_REPAIR_SANDBOX": "1",
        # Deliberately unusable endpoints: no credentials ever enter the sandbox.
        "DATABASE_URL": "postgresql://sandbox:sandbox@127.0.0.1:9/sandbox",
        "REDIS_URL": "redis://127.0.0.1:9/0",
        "SESSION_SECRET": "code-repair-sandbox",
        "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "",
    }


def _limits(cpu_seconds: int, memory_bytes: int):
    def apply():
        os.setsid()
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        resource.setrlimit(resource.RLIMIT_FSIZE, (256 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return apply


def run(sandbox: Sandbox, args: list[str], *, timeout: int = 600, outputs: tuple[str, ...] = (),
        cpu_seconds: int = 900, memory_bytes: int = 4 * 1024 ** 3) -> dict:
    """Run the harness inside the jail; fail closed when it is unavailable.

    ``{scratch}`` in ``args`` is replaced by this run's fresh scratch directory,
    the only writable host path. Files named in ``outputs`` are read back
    without following links. The source, tests and inputs are read-only in the
    jail and digest-checked; any change discards the run.
    """
    available, reason = jail_available()
    if not available:
        raise SandboxUnavailable(
            "The isolated sandbox is unavailable on this server, so no drafted code was run. "
            "It needs Linux user, mount, network and PID namespaces (util-linux unshare). " + reason)
    before = tree_digest(sandbox.base)
    scratch = _fresh_scratch(sandbox.base)
    jail_root = Path(tempfile.mkdtemp(prefix="code-repair-jail-"))
    try:
        py = harness_python()
        argv = [py, "-B", "-m", "app.services.code_repair.harness",
                *(a.replace("{scratch}", str(scratch)) for a in args)]
        command = _jail_command(sandbox.base, scratch, jail_root, sandbox.root, argv,
                                _environment(sandbox.root, scratch / "home"))
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            preexec_fn=_limits(cpu_seconds, memory_bytes), close_fds=True, env={"PATH": "/usr/bin:/bin"},
        )
        output, timed_out, exceeded = drain_bounded(process, timeout, MAX_CAPTURED_OUTPUT_BYTES)
        # An over-long run is rejected: its output files are never trusted.
        files = {name: None if exceeded else read_output(scratch, name) for name in outputs}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # fd-based; never follows links
        shutil.rmtree(jail_root, ignore_errors=True)
    if tree_digest(sandbox.base) != before:
        raise SandboxTampered("Sandboxed code changed its own source, tests or inputs; the result was discarded.")
    text = (output or b"").decode("utf-8", errors="replace")
    if exceeded:
        text += (f"\n[sandbox] output exceeded {MAX_CAPTURED_OUTPUT_BYTES} bytes; "
                 "the run was stopped and rejected.")
    return {"code": process.returncode if not exceeded else (process.returncode or -signal.SIGKILL),
            "timedOut": timed_out, "outputExceeded": exceeded, "isolation": "namespace-jail",
            "output": text[-6000:], "files": files}


def _kill_group(process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except ProcessLookupError:
            pass


def drain_bounded(process, timeout: float, limit: int, *, keep: int = 64 * 1024):
    """Drain a child's stdout without buffering it all in this process.

    Only the last ``keep`` bytes are retained. If the child writes more than
    ``limit`` bytes in total, or runs past ``timeout``, its whole process
    group is killed and reaped. Returns (tail bytes, timed_out, exceeded).
    """
    import selectors
    import time
    deadline = time.monotonic() + timeout
    tail = bytearray()
    total = 0
    timed_out = exceeded = False
    stream = process.stdout
    fd = stream.fileno()
    os.set_blocking(fd, False)
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_group(process)
                break
            if not selector.select(timeout=min(remaining, 1.0)):
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                break
            total += len(chunk)
            tail += chunk
            if len(tail) > keep:
                del tail[:len(tail) - keep]
            if total > limit:
                exceeded = True
                _kill_group(process)
                break
    finally:
        selector.close()
        stream.close()
        process.wait()
    return bytes(tail), timed_out, exceeded
