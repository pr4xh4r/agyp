"""Cross-platform exclusive file lock for global Antigravity auth slots."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agyp.permissions import restrict_dir_permissions, restrict_file_permissions


class LockAcquisitionError(RuntimeError):
    """Raised when another active agyp session holds the global authentication lock."""

    def __init__(self, message: str, holder: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.holder = holder or {}


class GlobalAuthLock:
    """Non-blocking exclusive lock backed by `msvcrt.locking` (Windows) or `fcntl.flock` (POSIX)."""

    def __init__(
        self,
        lock_file: Path,
        profile_name: str = "",
        phase: str = "session",
    ) -> None:
        self.lock_file = lock_file
        self.meta_file = lock_file.with_suffix(".lock.meta")
        self.profile_name = profile_name
        self.phase = phase
        self._fd: int | None = None

    def acquire(self, timeout: float = 0.0) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        deadline = time.monotonic() + max(0.0, timeout)

        while True:
            fd = os.open(str(self.lock_file), flags, 0o600)
            restrict_file_permissions(self.lock_file)
            try:
                self._lock_fd(fd)
                break
            except OSError as exc:
                holder = self._read_holder()
                try:
                    os.close(fd)
                except OSError:
                    pass
                if (
                    timeout > 0.0
                    and holder.get("phase") == "transition"
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.025)
                    continue
                holder_desc = ""
                if holder:
                    p = holder.get("profile", "unknown")
                    pid = holder.get("pid", "?")
                    holder_desc = f" (held by profile '{p}', PID {pid})"
                raise LockAcquisitionError(
                    f"Another agyp session is currently active{holder_desc}. "
                    "Wait for it to finish before switching accounts.",
                    holder=holder,
                ) from exc

        self._fd = fd
        self._write_holder(
            {
                "pid": os.getpid(),
                "profile": self.profile_name,
                "phase": self.phase,
                "acquired_at": time.time(),
            }
        )

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            self._write_holder({})
            self._unlock_fd(self._fd)
        except OSError:
            pass
        finally:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def read_holder(self) -> dict[str, Any]:
        return self._read_holder()

    def _read_holder(self) -> dict[str, Any]:
        try:
            if self.meta_file.exists():
                raw = self.meta_file.read_text(encoding="utf-8").strip()
                if raw:
                    data = json.loads(raw)
                    return data if isinstance(data, dict) else {}
        except Exception:
            pass
        return {}

    def _write_holder(self, payload: dict[str, Any]) -> None:
        try:
            if payload:
                self.meta_file.write_text(json.dumps(payload), encoding="utf-8")
                restrict_file_permissions(self.meta_file)
            elif self.meta_file.exists():
                self.meta_file.unlink()
        except OSError:
            pass

    @staticmethod
    def _lock_fd(fd: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock_fd(fd: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)

    def __enter__(self) -> GlobalAuthLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


@dataclass
class SessionLease:
    """Kernel-backed per-terminal lease allowing concurrent runs of the SAME profile."""

    lock: GlobalAuthLock
    profile: str
    mode: str
    pid: int
    child_pid: int | None = None
    acquired_at: float = 0.0
    project: str | None = None

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pid": self.pid,
            "child_pid": self.child_pid,
            "profile": self.profile,
            "mode": self.mode,
            "phase": "session",
            "acquired_at": self.acquired_at,
        }
        if self.project:
            data["project"] = self.project
        return data


class SessionLeaseRegistry:
    """Tracks all active per-terminal `agyp` sessions under `.locks/sessions/`."""

    def __init__(self, sessions_dir: Path) -> None:
        self.sessions_dir = sessions_dir

    def acquire_lease(
        self, profile_name: str, mode: str, project: str | None = None
    ) -> SessionLease:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(self.sessions_dir)
        pid = os.getpid()
        token = uuid.uuid4().hex[:8]
        lock_path = self.sessions_dir / f"sess_{pid}_{token}.lock"
        lock = GlobalAuthLock(lock_path, profile_name=profile_name, phase="session")
        lock.acquire()
        lease = SessionLease(
            lock=lock,
            profile=profile_name,
            mode=mode,
            pid=pid,
            acquired_at=time.time(),
            project=project,
        )
        lock._write_holder(lease.payload())
        return lease

    def update_child_pid(self, lease: SessionLease, child_pid: int) -> None:
        lease.child_pid = child_pid
        lease.lock._write_holder(lease.payload())

    def release_lease(self, lease: SessionLease) -> None:
        lock_file = lease.lock.lock_file
        meta_file = lease.lock.meta_file
        lease.lock.release()
        for p in (lock_file, meta_file):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    def list_active_sessions(self) -> list[dict[str, Any]]:
        if not self.sessions_dir.is_dir():
            return []
        active: list[dict[str, Any]] = []
        for entry in sorted(self.sessions_dir.glob("sess_*.lock")):
            probe = GlobalAuthLock(entry)
            try:
                probe.acquire()
            except LockAcquisitionError as exc:
                holder = dict(exc.holder)
                if holder:
                    active.append(holder)
                else:
                    active.append({"profile": "unknown", "pid": "?", "mode": "unknown"})
            except OSError:
                continue
            else:
                # Owner exited or crashed cleanly releasing kernel flock -> remove orphan files
                meta = probe.meta_file
                probe.release()
                for p in (entry, meta):
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass
        active.sort(key=lambda s: float(s.get("acquired_at") or 0.0))
        return active
