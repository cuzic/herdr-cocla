from __future__ import annotations

import json
import os
import errno
import stat as stat_module
import uuid
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .errors import CoclaError


def process_instance(pid: int) -> str | None:
    """Return Linux's boot-scoped process start identifier when /proc is visible."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        fields = stat.rsplit(")", 1)[1].split()
        if fields[0] != "Z":
            return f"{boot}:{fields[19]}"
    except (OSError, IndexError, UnicodeError):
        pass
    return None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        if path.is_symlink():
            raise CoclaError("unsafe_state_directory", f"state directory must not be a symlink: {path}")
        info = path.stat()
        if info.st_uid != os.getuid():
            raise CoclaError("unsafe_state_directory", f"state directory is not owned by the current user: {path}")
        if not stat_module.S_ISDIR(info.st_mode):
            raise CoclaError("unsafe_state_directory", f"state path is not a directory: {path}")
        path.chmod(0o700)
    return path


def atomic_json(path: Path, value: dict) -> None:
    ensure_private_dir(path.parent)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    with temp.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    if os.name != "nt":
        temp.chmod(0o600)
    temp.replace(path)


def read_json(path: Path, *, max_bytes: int = 2_000_000, restrict_permissions: bool = True) -> dict:
    flags = os.O_RDONLY
    flags |= getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise CoclaError("not_found", f"file not found: {path}") from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EMLINK}:
            raise CoclaError("unsafe_artifact", "result must not be a symlink") from exc
        raise
    try:
        file_stat = os.fstat(fd)
        if not stat_module.S_ISREG(file_stat.st_mode):
            raise CoclaError("unsafe_artifact", "result must be a regular file")
        if os.name != "nt":
            if file_stat.st_uid != os.getuid():
                raise CoclaError("unsafe_artifact", "artifact is not owned by the current user")
            try:
                if restrict_permissions:
                    os.fchmod(fd, 0o600)
            except OSError as exc:
                raise CoclaError("unsafe_artifact", "artifact permissions could not be restricted") from exc
        if file_stat.st_size > max_bytes:
            raise CoclaError("artifact_too_large", f"artifact exceeds {max_bytes} bytes")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            value = json.load(handle)
    except json.JSONDecodeError as exc:
        raise CoclaError("invalid_json", f"invalid JSON in {path.name}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(value, dict):
        raise CoclaError("invalid_json", "JSON artifact must be an object")
    return value


@contextmanager
def terminal_lock(root: Path, terminal: str, *, wait_seconds: float = 0) -> Iterator[None]:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in terminal)
    lock = ensure_private_dir(root / "locks") / f"{safe}.lock"
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if _stale(lock) and _remove_stale(lock):
                continue
            if time.monotonic() >= deadline:
                raise CoclaError("session_busy", f"session {terminal} already has an active job")
            time.sleep(0.1)
    try:
        atomic_json(lock / "owner.json", {"pid": os.getpid(), "acquired_at": utc_now()})
        yield
    finally:
        try:
            (lock / "owner.json").unlink(missing_ok=True)
            lock.rmdir()
        except OSError:
            pass


def _stale(lock: Path) -> bool:
    """The holder died: its pid is gone, or it never wrote owner.json within a minute."""
    try:
        owner_pid = int(read_json(lock / "owner.json", max_bytes=4096).get("pid", 0))
    except (CoclaError, TypeError, ValueError):
        owner_pid = 0
    return not _pid_is_alive(owner_pid) if owner_pid else _older_than(lock, 60)


def _remove_stale(lock: Path) -> bool:
    """Remove a stale lock, deciding again under a guard so two removers cannot take a new holder's lock."""
    try:
        import fcntl
    except ImportError:
        fcntl = None
    with (lock.parent / ".expire.guard").open("a") as guard:
        if fcntl is not None:
            fcntl.flock(guard, fcntl.LOCK_EX)
        if not lock.exists():
            return True  # its holder released it meanwhile
        if not _stale(lock):
            return False  # a new holder took it meanwhile
        try:
            (lock / "owner.json").unlink(missing_ok=True)
            lock.rmdir()
            return True
        except OSError:
            return False


def _older_than(path: Path, seconds: float) -> bool:
    try:
        return time.time() - path.stat().st_mtime > seconds
    except OSError:
        return False


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True

