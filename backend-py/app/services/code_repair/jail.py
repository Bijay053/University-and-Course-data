"""Filesystem/network jail for drafted scraper code (Linux namespaces).

Run as ``unshare [-r] -n -m -p -f --kill-child -- python -I -B jail.py SPEC``.
The process is already in fresh network (loopback only), mount and PID
namespaces. This launcher then:

1. makes every mount private (nothing propagates back to the host);
2. builds a new root on a tmpfs containing only read-only binds of the
   interpreter/library paths and of the sandbox work tree (source, tests,
   inputs), a private ``/tmp``, the four harmless device nodes, and one fresh
   per-run scratch directory (the only writable host path);
3. ``pivot_root``s into it and detaches the old root, so the host filesystem
   — the live checkout, ``/etc``, credentials, ``/proc`` — is unreachable;
4. drops every capability (bounding and ambient sets), sets no_new_privs and,
   when started as real root, switches to an unprivileged UID;
5. ``execve``s the harness with an explicit, credential-free environment.

Any failure exits non-zero before the harness runs: there is no fallback.
Standard library only; ``-I`` keeps it independent of the sandbox copy.
"""
import ctypes
import json
import os
import platform
import sys

MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 1, 2, 4, 8
MS_REMOUNT, MS_BIND, MS_REC, MS_PRIVATE = 32, 4096, 16384, 1 << 18
MS_NOATIME, MS_NODIRATIME, MS_RELATIME = 1024, 2048, 1 << 21
ST_FLAGS = {2: MS_NOSUID, 4: MS_NODEV, 8: MS_NOEXEC, 1024: MS_NOATIME, 2048: MS_NODIRATIME, 4096: MS_RELATIME}
MNT_DETACH = 2
PR_CAPBSET_DROP, PR_SET_NO_NEW_PRIVS, PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL = 24, 38, 47, 4
SYS_PIVOT_ROOT = {"x86_64": 155, "aarch64": 41}

libc = ctypes.CDLL(None, use_errno=True)


def _check(result, what):
    if result != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"{what}: {os.strerror(err)}")


def mount(source, target, fstype=None, flags=0, data=None):
    _check(libc.mount(source.encode() if source else None, target.encode(),
                      fstype.encode() if fstype else None, ctypes.c_ulong(flags),
                      data.encode() if data else None), f"mount {target}")


def _mount_points_under(target: str) -> list[str]:
    points = []
    with open("/proc/self/mountinfo") as handle:  # still the host /proc before pivot_root
        for line in handle:
            point = line.split()[4].encode().decode("unicode_escape")
            if point == target or point.startswith(target.rstrip("/") + "/"):
                points.append(point)
    return points


def _locked_flags(path: str) -> int:
    flags, vfs = 0, os.statvfs(path).f_flag
    for st_bit, ms_bit in ST_FLAGS.items():
        if vfs & st_bit:
            flags |= ms_bit
    return flags


def bind_readonly(source: str, target: str) -> None:
    """Recursive bind (the kernel refuses to hide locked submounts), then make
    the bind and every submount below it read-only; any failure aborts."""
    if os.path.isdir(source):
        os.makedirs(target, exist_ok=True)
    else:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        open(target, "a").close()
    mount(source, target, None, MS_BIND | MS_REC)
    points = _mount_points_under(target)
    if target not in points:
        raise OSError(f"bind of {source} not visible")
    for point in points:
        mount(None, point, None, MS_BIND | MS_REMOUNT | MS_RDONLY | _locked_flags(point))
        if not os.statvfs(point).f_flag & 1:
            raise OSError(f"{point} is still writable")


def main() -> None:
    spec = json.loads(sys.argv[1])
    root, work = spec["root"], spec["work"]
    mount(None, "/", None, MS_REC | MS_PRIVATE)
    os.makedirs(root, exist_ok=True)
    mount("jail", root, "tmpfs", MS_NOSUID | MS_NODEV, "size=64m,mode=0755")
    for path in spec["readonly"]:
        if os.path.islink(path):
            os.makedirs(os.path.dirname(root + path), exist_ok=True)
            os.symlink(os.readlink(path), root + path)
        elif os.path.exists(path):
            bind_readonly(path, root + path)
    os.makedirs(root + "/tmp", exist_ok=True)
    mount("jailtmp", root + "/tmp", "tmpfs", MS_NOSUID | MS_NODEV, "size=1g,mode=1777")
    bind_readonly(work, root + work)  # source, tests and inputs: immutable to drafted code
    scratch = spec["scratch"]
    if not (scratch.startswith(work.rstrip("/") + "/") and os.path.isdir(root + scratch)):
        raise OSError("scratch must be inside the work tree")
    mount(scratch, root + scratch, None, MS_BIND)  # the only writable host path
    os.makedirs(root + "/dev", exist_ok=True)
    for name in ("null", "zero", "urandom", "random"):
        open(root + "/dev/" + name, "a").close()
        mount("/dev/" + name, root + "/dev/" + name, None, MS_BIND)
    number = SYS_PIVOT_ROOT.get(platform.machine())
    if number is None:
        raise OSError(f"unsupported architecture {platform.machine()}")
    os.makedirs(root + "/.old", exist_ok=True)
    os.chdir(root)
    _check(libc.syscall(number, b".", b".old"), "pivot_root")
    os.chdir("/")
    _check(libc.umount2(b"/.old", MNT_DETACH), "detach old root")
    os.rmdir("/.old")
    mount(None, "/", None, MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV)
    for cap in range(64):
        libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)
    libc.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)
    uid = spec.get("uid")
    if uid is not None:
        os.setgroups([])
        os.setgid(uid)
        os.setuid(uid)
    _check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
    os.chdir(spec["cwd"])
    os.execve(spec["argv"][0], spec["argv"], spec["env"])


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # never fall through to an unjailed harness
        print(f"code-repair jail setup failed: {exc}", file=sys.stderr)
        os._exit(97)
