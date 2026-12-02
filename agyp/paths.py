"""Cross-platform path resolution for agyp profiles, metadata, locks, and logs."""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from agyp.validation import ensure_within_directory, validate_profile_name, validate_project_name


def get_env_home() -> Path:
    """Return the active environment home directory (respects isolated HOME/USERPROFILE)."""
    if sys.platform == "win32":
        env_home = os.environ.get("USERPROFILE") or os.environ.get("HOME")
        if env_home:
            return Path(env_home)
        return Path.home()

    env_home = os.environ.get("HOME")
    if env_home:
        return Path(env_home)
    return get_system_home()


def get_system_home() -> Path:
    """Return the real OS user home directory even when HOME/USERPROFILE is overridden."""
    if sys.platform == "win32":
        try:
            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_PROFILE = 40 (0x0028)
            hr = ctypes.windll.shell32.SHGetFolderPathW(0, 40, 0, 0, buf)
            if hr == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
        up = os.environ.get("USERPROFILE")
        if up:
            return Path(up)
        hd = os.environ.get("HOMEDRIVE", "")
        hp = os.environ.get("HOMEPATH", "")
        if hd or hp:
            return Path(f"{hd}{hp}")
        return Path.home()

    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, AttributeError):
        env_home = os.environ.get("HOME")
        return Path(env_home) if env_home else Path.home()


@dataclass(frozen=True)
class AppPaths:
    """Resolved paths for agyp storage (preserves ~/agyp-profiles layout)."""

    profiles_dir: Path
    system_home: Path
    env_home: Path

    @property
    def config_file(self) -> Path:
        return self.profiles_dir / "config.json"

    @property
    def state_file(self) -> Path:
        return self.profiles_dir / ".state.json"

    @property
    def last_active_file(self) -> Path:
        return self.profiles_dir / ".last_active"

    @property
    def meta_dir(self) -> Path:
        return self.profiles_dir / ".meta"

    @property
    def locks_dir(self) -> Path:
        return self.profiles_dir / ".locks"

    @property
    def session_locks_dir(self) -> Path:
        return self.locks_dir / "sessions"

    @property
    def auth_lock_file(self) -> Path:
        return self.locks_dir / "auth.lock"

    @property
    def tx_dir(self) -> Path:
        return self.profiles_dir / ".tx"

    @property
    def active_tx_file(self) -> Path:
        return self.tx_dir / "active_tx.json"

    @property
    def logs_dir(self) -> Path:
        return self.profiles_dir / ".logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "agyp.log"

    @property
    def backups_dir(self) -> Path:
        return self.profiles_dir / ".backups"

    @property
    def oauth_cache_file(self) -> Path:
        return self.profiles_dir / ".oauth_cache.json"

    @property
    def projects_dir(self) -> Path:
        return self.profiles_dir / ".projects"

    @property
    def projects_index_file(self) -> Path:
        return self.projects_dir / "projects.json"

    def profile_dir(self, name: str) -> Path:
        safe = validate_profile_name(name)
        return ensure_within_directory(self.profiles_dir, self.profiles_dir / safe)

    def project_dir(self, name: str) -> Path:
        safe = validate_project_name(name)
        return ensure_within_directory(self.projects_dir, self.projects_dir / safe)

    def profile_meta_file(self, name: str) -> Path:
        safe = validate_profile_name(name)
        return ensure_within_directory(self.meta_dir, self.meta_dir / f"{safe}.json")

    def ensure_base_dirs(self) -> None:
        for d in (
            self.profiles_dir,
            self.meta_dir,
            self.locks_dir,
            self.session_locks_dir,
            self.tx_dir,
            self.logs_dir,
            self.backups_dir,
            self.projects_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_app_paths(profiles_dir_override: Path | None = None) -> AppPaths:
    """Resolve `AppPaths`, honoring `AGYP_PROFILES_DIR` for overrides and tests."""
    sys_home = get_system_home()
    env_home = get_env_home()
    if profiles_dir_override is not None:
        pdir = Path(profiles_dir_override)
    else:
        override = os.environ.get("AGYP_PROFILES_DIR")
        pdir = Path(override).expanduser() if override else (sys_home / "agyp-profiles")
    return AppPaths(profiles_dir=pdir, system_home=sys_home, env_home=env_home)
