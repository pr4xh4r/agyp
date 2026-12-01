"""Filesystem permissions, atomic writes, and Windows-safe file operations."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any


class FileOperationError(OSError):
    """Raised when a filesystem operation fails (e.g. file locked by a running process)."""


def _win32_principal() -> str | None:
    user = os.environ.get("USERNAME")
    if not user:
        return None
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def restrict_file_permissions(path: Path) -> None:
    """Restrict file access to the current user only."""
    if not path.exists():
        return
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return

    principal = _win32_principal()
    if not principal:
        return
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(F)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            shell=False,
            creationflags=creation_flags,
        )
    except OSError:
        pass


def restrict_dir_permissions(path: Path) -> None:
    """Restrict directory access to the current user only."""
    if not path.exists():
        return
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return

    principal = _win32_principal()
    if not principal:
        return
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            shell=False,
            creationflags=creation_flags,
        )
    except OSError:
        pass


def check_dir_permissions(path: Path) -> tuple[bool, str]:
    """Check whether `path` exists and has user-only permissions."""
    if not path.exists():
        return False, "Directory does not exist"
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            return False, f"Permissions {oct(mode)} are too open (expected 0o700)"
        return True, f"OK ({oct(mode)})"
    return True, "OK (Windows user directory)"


def atomic_write_text(path: Path, content: str, restrict: bool = False) -> None:
    """Atomically write UTF-8 text via temp file + fsync + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".agyp_tmp_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if restrict:
            restrict_file_permissions(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, restrict: bool = False) -> None:
    """Atomically write formatted JSON."""
    atomic_write_text(
        path,
        json.dumps(data, indent=2, default=str) + "\n",
        restrict=restrict,
    )


def is_link_or_junction(path: Path) -> bool:
    """Return True if `path` is a symlink or a Windows directory junction/reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    if os.name == "nt":
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & 0x400)
        except OSError:
            return False
    return False


def unlink_link_or_junction(path: Path) -> bool:
    """Safely remove a symlink or Windows junction without deleting target contents."""
    try:
        if path.is_symlink():
            path.unlink()
            return True
        if os.name == "nt" and is_link_or_junction(path):
            os.rmdir(path)
            return True
    except OSError:
        return False
    return False


def create_dir_link_or_junction(target: Path, link_path: Path) -> bool:
    """Create a directory symlink (POSIX) or junction (Windows) from `link_path` to `target`."""
    try:
        if os.name == "nt":
            import _winapi  # type: ignore[import-not-found]

            create_junction = getattr(_winapi, "CreateJunction", None)
            if create_junction is not None:
                create_junction(str(target), str(link_path))
                return True
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                shell=False,
                creationflags=creation_flags,
            )
            return res.returncode == 0 and is_link_or_junction(link_path)
        os.symlink(target, link_path, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


def strip_nested_links_and_junctions(root: Path) -> None:
    """Unlink any symlinks or Windows junctions under `root` without descending into targets."""
    if not root.exists() and not is_link_or_junction(root):
        return
    if is_link_or_junction(root):
        unlink_link_or_junction(root)
        return
    if not root.is_dir():
        return
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        p = Path(entry.path)
        if is_link_or_junction(p):
            unlink_link_or_junction(p)
        elif entry.is_dir(follow_symlinks=False):
            strip_nested_links_and_junctions(p)


def safe_rmtree(path: Path, retries: int = 4, delay: float = 0.2) -> None:
    """Remove a directory tree, retrying briefly on Windows transient file locks."""
    if not path.exists() and not is_link_or_junction(path):
        return
    strip_nested_links_and_junctions(path)
    if not path.exists() and not is_link_or_junction(path):
        return
    last_err: OSError | None = None
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            return
        except OSError as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(delay * (attempt + 1))
    raise FileOperationError(
        f"Could not remove '{path}' because files may be in use by a running process: {last_err}"
    ) from last_err


def safe_rename(src: Path, dst: Path, retries: int = 4, delay: float = 0.2) -> None:
    """Rename a file or directory, retrying briefly on Windows transient file locks."""
    last_err: OSError | None = None
    for attempt in range(retries):
        try:
            src.rename(dst)
            return
        except OSError as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(delay * (attempt + 1))
    raise FileOperationError(
        f"Could not rename '{src}' to '{dst}' (a file may be locked by another process): {last_err}"
    ) from last_err
