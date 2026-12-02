"""Profile storage, metadata, and configuration management."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agyp.locking import GlobalAuthLock
from agyp.paths import AppPaths
from agyp.permissions import (
    atomic_write_json,
    is_link_or_junction,
    restrict_dir_permissions,
    safe_rename,
    safe_rmtree,
)
from agyp.tokens import CredentialStore, TokenManager, extract_email
from agyp.validation import sanitize_project_name, validate_profile_name, validate_project_name

VALID_LAUNCH_MODES = ("isolated", "unified", "project")

_EMAIL_RE = re.compile(
    r'(?:email[=:\s"\']+|authenticated successfully as\s+)([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})',
    re.IGNORECASE,
)

DEFAULT_CONFIG: dict[str, Any] = {
    "agy_path": None,
    "default_mode": "isolated",
    "start_screen": "mode",
    "quota_cache_ttl": 120,
    "auto_sync_interval": 3.0,
}

VALID_START_SCREENS = ("mode", "profiles")

ALLOWED_CONFIG_KEYS = frozenset(DEFAULT_CONFIG.keys())


class ProfileError(RuntimeError):
    """Base error for profile management operations."""


class ProfileNotFoundError(ProfileError):
    """Raised when a profile does not exist."""


class ProfileExistsError(ProfileError):
    """Raised when creating or renaming to an existing profile."""


@dataclass
class ProfileSummary:
    name: str
    email: str | None
    authenticated: bool
    created_at: str | None
    last_used: str | None
    is_selected: bool
    disk_bytes: int
    profile_dir: Path
    meta: dict[str, Any] = field(default_factory=dict)


class ConfigManager:
    """Manages `config.json` and `.state.json` inside `PROFILES_DIR`."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def load_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        if self.paths.config_file.is_file():
            try:
                raw = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    # Support legacy custom_cli_path key seamlessly
                    if raw.get("custom_cli_path") and not raw.get("agy_path"):
                        cfg["agy_path"] = raw["custom_cli_path"]
                    for k, v in raw.items():
                        if k in ALLOWED_CONFIG_KEYS:
                            cfg[k] = v
            except Exception:
                pass
        return cfg

    def get(self, key: str) -> Any:
        if key not in ALLOWED_CONFIG_KEYS:
            raise KeyError(
                f"Unknown config key '{key}'. Allowed: {', '.join(sorted(ALLOWED_CONFIG_KEYS))}"
            )
        return self.load_config().get(key)

    def set(self, key: str, value: Any) -> dict[str, Any]:
        if key not in ALLOWED_CONFIG_KEYS:
            raise KeyError(
                f"Unknown config key '{key}'. Allowed: {', '.join(sorted(ALLOWED_CONFIG_KEYS))}"
            )
        cfg = self.load_config()
        if key == "quota_cache_ttl":
            value = max(10, int(value))
        elif key == "auto_sync_interval":
            value = max(1.0, float(value))
        elif key == "default_mode" and value not in VALID_LAUNCH_MODES:
            raise ValueError("default_mode must be 'isolated', 'unified', or 'project'.")
        elif key == "start_screen" and value not in VALID_START_SCREENS:
            raise ValueError("start_screen must be 'mode' or 'profiles'.")
        elif key == "agy_path" and value == "":
            value = None
        cfg[key] = value
        self.paths.ensure_base_dirs()
        atomic_write_json(self.paths.config_file, cfg, restrict=True)
        if key == "default_mode":
            self.set_launch_mode(str(value))
        return cfg

    def load_state(self) -> dict[str, Any]:
        if self.paths.state_file.is_file():
            try:
                raw = json.loads(self.paths.state_file.read_text(encoding="utf-8"))
                return raw if isinstance(raw, dict) else {}
            except Exception:
                return {}
        return {}

    def get_selected_profile(self) -> str | None:
        val = self.load_state().get("selected_profile")
        return val if isinstance(val, str) and val else None

    def set_selected_profile(self, profile_name: str | None) -> None:
        state = self.load_state()
        if profile_name:
            state["selected_profile"] = profile_name
        else:
            state.pop("selected_profile", None)
        self.paths.ensure_base_dirs()
        atomic_write_json(self.paths.state_file, state, restrict=True)

    def get_launch_mode(self) -> str:
        val = self.load_state().get("launch_mode")
        if val in VALID_LAUNCH_MODES:
            return str(val)
        cfg_mode = self.get("default_mode")
        return str(cfg_mode) if cfg_mode in VALID_LAUNCH_MODES else "isolated"

    def set_launch_mode(self, mode: str) -> None:
        if mode not in VALID_LAUNCH_MODES:
            raise ValueError("launch_mode must be 'isolated', 'unified', or 'project'.")
        state = self.load_state()
        state["launch_mode"] = mode
        self.paths.ensure_base_dirs()
        atomic_write_json(self.paths.state_file, state, restrict=True)

    def get_active_project(self) -> str | None:
        val = self.load_state().get("active_project")
        return val if isinstance(val, str) and val else None

    def set_active_project(self, project_name: str | None) -> None:
        state = self.load_state()
        if project_name:
            state["active_project"] = validate_project_name(project_name)
        else:
            state.pop("active_project", None)
        self.paths.ensure_base_dirs()
        atomic_write_json(self.paths.state_file, state, restrict=True)


class ProfileStore:
    """Low-level storage for `~/agyp-profiles/<name>` and `.meta/<name>.json`."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self._meta_locks: dict[str, threading.Lock] = {}
        self._meta_guard = threading.Lock()

    def _lock_for_meta(self, name: str) -> threading.Lock:
        with self._meta_guard:
            lock = self._meta_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._meta_locks[name] = lock
            return lock

    def list_names(self) -> list[str]:
        if not self.paths.profiles_dir.is_dir():
            return []
        return sorted(
            d.name
            for d in self.paths.profiles_dir.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        )

    def exists(self, name: str) -> bool:
        try:
            return self.paths.profile_dir(name).is_dir()
        except ValueError:
            return False

    def create_profile_dir(self, name: str) -> Path:
        self.paths.ensure_base_dirs()
        restrict_dir_permissions(self.paths.profiles_dir)
        pdir = self.paths.profile_dir(name)
        pdir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(pdir)
        return pdir

    def load_meta(self, name: str) -> dict[str, Any]:
        try:
            meta_file = self.paths.profile_meta_file(name)
        except ValueError:
            return {}
        if meta_file.is_file():
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
                return raw if isinstance(raw, dict) else {}
            except Exception:
                return {}
        return {}

    def save_meta(self, name: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock_for_meta(name):
            meta = self.load_meta(name)
            for k, v in kwargs.items():
                if v is None:
                    meta.pop(k, None)
                else:
                    meta[k] = v
            self.paths.meta_dir.mkdir(parents=True, exist_ok=True)
            restrict_dir_permissions(self.paths.meta_dir)
            atomic_write_json(self.paths.profile_meta_file(name), meta, restrict=True)
            return meta

    def replace_meta(self, name: str, data: dict[str, Any]) -> None:
        self.paths.meta_dir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(self.paths.meta_dir)
        atomic_write_json(self.paths.profile_meta_file(name), data, restrict=True)

    def rename_meta(self, old_name: str, new_name: str) -> None:
        old_file = self.paths.profile_meta_file(old_name)
        new_file = self.paths.profile_meta_file(new_name)
        if old_file.is_file():
            safe_rename(old_file, new_file)

    def delete_meta(self, name: str) -> None:
        meta_file = self.paths.profile_meta_file(name)
        if meta_file.is_file():
            try:
                meta_file.unlink()
            except OSError:
                pass

    def get_disk_usage_bytes(self, name: str) -> int:
        return _dir_disk_usage_bytes(self.paths.profile_dir(name))


def _dir_disk_usage_bytes(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    total = 0
    for root_str, dirs, files in os.walk(directory, followlinks=False):
        root_path = Path(root_str)
        dirs[:] = [d for d in dirs if not is_link_or_junction(root_path / d)]
        for fname in files:
            item = root_path / fname
            try:
                if not is_link_or_junction(item) and item.is_file():
                    total += item.stat().st_size
            except OSError:
                pass
    return total


def _normalize_fs_path(path: Path) -> str:
    try:
        return str(path.expanduser().resolve())
    except OSError:
        return str(path.expanduser())


def detect_workspace_root(cwd: Path, stop_at: Path | None = None) -> Path:
    """Walk upward from `cwd` for a `.git` marker, stopping before `stop_at`."""
    try:
        resolved = cwd.expanduser().resolve()
    except OSError:
        resolved = cwd.expanduser()
    stop_resolved: Path | None = None
    if stop_at is not None:
        try:
            stop_resolved = stop_at.expanduser().resolve()
        except OSError:
            stop_resolved = stop_at.expanduser()

    cur = resolved
    while True:
        if stop_resolved is not None and cur == stop_resolved:
            break
        if (cur / ".git").exists():
            return cur
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return resolved


def suggest_project_name(cwd: Path, stop_at: Path | None = None) -> str:
    """Suggest a valid default project name from `cwd` or its git root."""
    root = detect_workspace_root(cwd, stop_at=stop_at)
    raw = root.name or cwd.name or "project"
    cleaned = sanitize_project_name(raw)
    if cleaned:
        return cleaned
    ascii_norm = re.sub(r"[^A-Za-z0-9 _-]+", "-", raw).strip(" .-")
    cleaned = sanitize_project_name(ascii_norm)
    return cleaned or "project"


class ProjectError(ProfileError):
    """Base error for project storage operations."""


class ProjectNotFoundError(ProjectError):
    """Raised when a saved project does not exist."""


class ProjectExistsError(ProjectError):
    """Raised when renaming or creating a project that already exists."""


class ProjectStore:
    """Fast, lock-guarded storage for project-scoped `.gemini` history and path bindings."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self._mem_lock = threading.Lock()
        self._cached_sig: tuple[int, int] | None = None
        self._cached_index: dict[str, Any] = {"projects": {}, "path_bindings": {}}

    @staticmethod
    def _empty_index() -> dict[str, Any]:
        return {"projects": {}, "path_bindings": {}}

    def _read_index_unlocked(self) -> dict[str, Any]:
        idx_file = self.paths.projects_index_file
        if not idx_file.is_file():
            self._cached_sig = None
            self._cached_index = self._empty_index()
            return {"projects": {}, "path_bindings": {}}
        try:
            st = idx_file.stat()
            sig = (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
            if self._cached_sig == sig:
                return {
                    "projects": {k: dict(v) for k, v in self._cached_index["projects"].items()},
                    "path_bindings": dict(self._cached_index["path_bindings"]),
                }
            raw = json.loads(idx_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
            projects = raw.get("projects")
            bindings = raw.get("path_bindings")
            normalized = {
                "projects": dict(projects) if isinstance(projects, dict) else {},
                "path_bindings": dict(bindings) if isinstance(bindings, dict) else {},
            }
            self._cached_sig = sig
            self._cached_index = normalized
            return {
                "projects": {k: dict(v) for k, v in normalized["projects"].items()},
                "path_bindings": dict(normalized["path_bindings"]),
            }
        except Exception:
            return self._empty_index()

    def _load_index(self) -> dict[str, Any]:
        with self._mem_lock:
            return self._read_index_unlocked()

    def _write_index_unlocked(self, index: dict[str, Any]) -> None:
        self.paths.projects_dir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(self.paths.projects_dir)
        atomic_write_json(self.paths.projects_index_file, index, restrict=True)
        try:
            st = self.paths.projects_index_file.stat()
            self._cached_sig = (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
            self._cached_index = {
                "projects": {k: dict(v) for k, v in index["projects"].items()},
                "path_bindings": dict(index["path_bindings"]),
            }
        except OSError:
            self._cached_sig = None

    def _mutate_index(self, mutator: Any) -> Any:
        lock = GlobalAuthLock(self.paths.locks_dir / "projects.lock", phase="transition")
        lock.acquire(timeout=2.0)
        try:
            with self._mem_lock:
                self._cached_sig = None  # Force fresh disk read under lock
                index = self._read_index_unlocked()
                result = mutator(index)
                self._write_index_unlocked(index)
                return result
        finally:
            lock.release()

    def exists(self, name: str) -> bool:
        try:
            return self.paths.project_dir(name).is_dir()
        except ValueError:
            return False

    def project_dir(self, name: str) -> Path:
        return self.paths.project_dir(name)

    def read_repo_config(self, cwd: Path) -> dict[str, Any] | None:
        """Read optional repo-local `.agyp.json` from `cwd` or its workspace root."""
        root = detect_workspace_root(cwd, stop_at=self.paths.system_home)
        seen: set[str] = set()
        for base in (cwd, root):
            key = _normalize_fs_path(base)
            if key in seen:
                continue
            seen.add(key)
            cfg_path = base / ".agyp.json"
            if not cfg_path.is_file() or is_link_or_junction(cfg_path):
                continue
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                out: dict[str, Any] = {}
                proj = raw.get("project")
                if isinstance(proj, str):
                    safe_proj = sanitize_project_name(proj)
                    if safe_proj:
                        out["project"] = safe_proj
                mode_val = raw.get("mode")
                if mode_val in VALID_LAUNCH_MODES:
                    out["mode"] = str(mode_val)
                if out:
                    return out
            except Exception:
                continue
        return None

    def resolve_project_for_path(self, cwd: Path) -> str | None:
        """Resolve saved project name for `cwd` (bindings, ancestor, or repo `.agyp.json`)."""
        index = self._load_index()
        bindings: dict[str, str] = index.get("path_bindings", {})

        norm_cwd = _normalize_fs_path(cwd)
        root_path = detect_workspace_root(cwd, stop_at=self.paths.system_home)
        norm_root = _normalize_fs_path(root_path)

        if bindings:
            for candidate in (norm_cwd, norm_root):
                proj = bindings.get(candidate)
                if proj and self.exists(proj):
                    return proj

            cwd_path = Path(norm_cwd)
            sys_home_norm = _normalize_fs_path(self.paths.system_home)
            best_match: tuple[int, str] | None = None
            for bound_str, proj in bindings.items():
                if not proj or not self.exists(proj):
                    continue
                if bound_str == sys_home_norm:
                    continue
                bound_path = Path(bound_str)
                try:
                    cwd_path.relative_to(bound_path)
                except ValueError:
                    continue
                depth = len(bound_path.parts)
                if best_match is None or depth > best_match[0]:
                    best_match = (depth, proj)
            if best_match:
                return best_match[1]

        repo_cfg = self.read_repo_config(cwd)
        if repo_cfg and repo_cfg.get("project"):
            return str(repo_cfg["project"])
        return None

    def get_workspace_dir(self, name: str) -> Path | None:
        """Return the saved non-home workspace directory for `name` if it exists."""
        try:
            safe = validate_project_name(name)
        except ValueError:
            return None
        index = self._load_index()
        entry = index.get("projects", {}).get(safe)
        if not isinstance(entry, dict):
            return None
        sys_home_norm = _normalize_fs_path(self.paths.system_home)
        for p_str in entry.get("paths") or []:
            if not isinstance(p_str, str) or not p_str:
                continue
            p = Path(p_str)
            if _normalize_fs_path(p) == sys_home_norm:
                continue
            if p.is_dir():
                return p
        return None

    def set_workspace_dir(self, name: str, folder: Path) -> dict[str, Any]:
        """Set `folder` as the primary workspace directory for `name` (removing any stray `~` binding)."""
        safe = validate_project_name(name)
        resolved = folder.expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        norm_folder = _normalize_fs_path(resolved)
        sys_home_norm = _normalize_fs_path(self.paths.system_home)
        pdir = self.paths.project_dir(safe)
        self.paths.ensure_base_dirs()
        pdir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(pdir)
        now = datetime.now(timezone.utc).isoformat()

        def _apply(index: dict[str, Any]) -> dict[str, Any]:
            projects = index["projects"]
            bindings = index["path_bindings"]
            entry = dict(projects.get(safe) or {})
            entry.setdefault("name", safe)
            entry.setdefault("created_at", now)
            entry["last_used"] = now
            if bindings.get(sys_home_norm) == safe:
                bindings.pop(sys_home_norm, None)
            old_paths = [
                p for p in (entry.get("paths") or []) if p != sys_home_norm and p != norm_folder
            ]
            old_proj = bindings.get(norm_folder)
            if old_proj and old_proj != safe and old_proj in projects:
                projects[old_proj]["paths"] = [
                    p for p in (projects[old_proj].get("paths") or []) if p != norm_folder
                ]
            bindings[norm_folder] = safe
            entry["paths"] = [norm_folder, *old_paths]
            projects[safe] = entry
            return dict(entry)

        return self._mutate_index(_apply)

    def get_last_profile(self, name: str) -> str | None:
        try:
            safe = validate_project_name(name)
        except ValueError:
            return None
        index = self._load_index()
        entry = index.get("projects", {}).get(safe)
        if isinstance(entry, dict):
            lp = entry.get("last_profile")
            return str(lp) if isinstance(lp, str) and lp else None
        return None

    def find_stale_bindings(self) -> list[tuple[str, str]]:
        """Return `(bound_path, project_name)` entries whose folder no longer exists."""
        index = self._load_index()
        stale: list[tuple[str, str]] = []
        for bound_str, proj in sorted(index.get("path_bindings", {}).items()):
            if not Path(bound_str).exists() or not self.exists(proj):
                stale.append((bound_str, proj))
        return stale

    def save_project(
        self,
        name: str,
        bind_path: Path | None = None,
        last_profile: str | None = None,
        use_workspace_root: bool = True,
    ) -> dict[str, Any]:
        """Create or update a named project and optionally bind `bind_path` to it."""
        safe = validate_project_name(name)
        pdir = self.paths.project_dir(safe)
        self.paths.ensure_base_dirs()
        pdir.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(pdir)

        norm_bind: str | None = None
        if bind_path is not None:
            target_path = (
                detect_workspace_root(bind_path, stop_at=self.paths.system_home)
                if use_workspace_root
                else bind_path
            )
            norm_bind = _normalize_fs_path(target_path)

        now = datetime.now(timezone.utc).isoformat()

        def _apply(index: dict[str, Any]) -> dict[str, Any]:
            projects = index["projects"]
            bindings = index["path_bindings"]
            entry = dict(projects.get(safe) or {})
            entry.setdefault("name", safe)
            entry.setdefault("created_at", now)
            entry["last_used"] = now
            paths_list = list(entry.get("paths") or [])
            if norm_bind:
                old_proj = bindings.get(norm_bind)
                if old_proj and old_proj != safe and old_proj in projects:
                    old_paths = [p for p in projects[old_proj].get("paths", []) if p != norm_bind]
                    projects[old_proj]["paths"] = old_paths
                bindings[norm_bind] = safe
                if norm_bind not in paths_list:
                    paths_list.append(norm_bind)
            entry["paths"] = paths_list
            if last_profile:
                entry["last_profile"] = last_profile
            projects[safe] = entry
            return dict(entry)

        return self._mutate_index(_apply)

    def unbind_path(self, path: Path, use_workspace_root: bool = True) -> str | None:
        """Remove directory binding for `path` without deleting project history."""
        target = (
            detect_workspace_root(path, stop_at=self.paths.system_home)
            if use_workspace_root
            else path
        )
        norm = _normalize_fs_path(target)

        def _apply(index: dict[str, Any]) -> str | None:
            bindings = index["path_bindings"]
            removed_proj = bindings.pop(norm, None)
            if removed_proj and removed_proj in index["projects"]:
                proj = index["projects"][removed_proj]
                proj["paths"] = [p for p in proj.get("paths", []) if p != norm]
            return removed_proj

        return self._mutate_index(_apply)

    def get_project(self, name: str) -> dict[str, Any]:
        safe = validate_project_name(name)
        if not self.exists(safe):
            raise ProjectNotFoundError(f"Project '{safe}' does not exist.")
        index = self._load_index()
        entry = dict(index["projects"].get(safe) or {"name": safe, "paths": []})
        entry["name"] = safe
        entry["project_dir"] = str(self.paths.project_dir(safe))
        return entry

    def list_projects(self, include_disk: bool = False) -> list[dict[str, Any]]:
        index = self._load_index()
        projects = index.get("projects", {})
        names: set[str] = set()
        if self.paths.projects_dir.is_dir():
            for d in self.paths.projects_dir.iterdir():
                if d.is_dir() and not d.name.startswith("."):
                    names.add(d.name)
        for name in projects:
            if self.exists(name):
                names.add(name)

        result: list[dict[str, Any]] = []
        for name in sorted(names):
            entry = dict(projects.get(name) or {"name": name, "paths": []})
            entry["name"] = name
            entry["project_dir"] = str(self.paths.project_dir(name))
            if include_disk:
                entry["disk_bytes"] = _dir_disk_usage_bytes(self.paths.project_dir(name))
            result.append(entry)
        return result

    def rename_project(self, old_name: str, new_name: str) -> dict[str, Any]:
        old_safe = validate_project_name(old_name)
        new_safe = validate_project_name(new_name)
        if not self.exists(old_safe):
            raise ProjectNotFoundError(f"Project '{old_safe}' does not exist.")
        if self.exists(new_safe):
            raise ProjectExistsError(f"Project '{new_safe}' already exists.")

        src = self.paths.project_dir(old_safe)
        dst = self.paths.project_dir(new_safe)
        safe_rename(src, dst)

        def _apply(index: dict[str, Any]) -> dict[str, Any]:
            projects = index["projects"]
            bindings = index["path_bindings"]
            entry = dict(projects.pop(old_safe, {}) or {})
            entry["name"] = new_safe
            projects[new_safe] = entry
            for b_path, b_proj in list(bindings.items()):
                if b_proj == old_safe:
                    bindings[b_path] = new_safe
            return dict(entry)

        return self._mutate_index(_apply)

    def delete_project(self, name: str) -> None:
        safe = validate_project_name(name)
        if not self.exists(safe):
            raise ProjectNotFoundError(f"Project '{safe}' does not exist.")
        safe_rmtree(self.paths.project_dir(safe))

        def _apply(index: dict[str, Any]) -> None:
            index["projects"].pop(safe, None)
            bindings = index["path_bindings"]
            for b_path in [k for k, v in bindings.items() if v == safe]:
                bindings.pop(b_path, None)

        self._mutate_index(_apply)

    def get_disk_usage_bytes(self, name: str) -> int:
        return _dir_disk_usage_bytes(self.paths.project_dir(name))


class ProfileManager:
    """High-level profile lifecycle (CRUD, email detection, duplication, auth reset)."""

    def __init__(
        self,
        paths: AppPaths,
        store: ProfileStore,
        cred_store: CredentialStore,
        config_mgr: ConfigManager,
        token_mgr: TokenManager,
    ) -> None:
        self.paths = paths
        self.store = store
        self.cred_store = cred_store
        self.config_mgr = config_mgr
        self.token_mgr = token_mgr

    def list_profiles(self) -> list[ProfileSummary]:
        selected = self.config_mgr.get_selected_profile()
        return [self.get_profile(name, selected_name=selected) for name in self.store.list_names()]

    def get_profile_email(self, name: str) -> str | None:
        pdir = self.paths.profile_dir(name)
        tok = self.cred_store.get_profile_token(name)
        if tok:
            email = extract_email(tok)
            if email:
                meta = self.store.load_meta(name)
                if meta.get("email") != email:
                    self.store.save_meta(name, email=email)
                return email

        has_tokens = bool(tok) or self.token_mgr.has_local_token_files(pdir)
        if not has_tokens:
            return None

        meta = self.store.load_meta(name)
        if meta.get("email"):
            return str(meta["email"])

        email = self._search_email_in_log(pdir / ".gemini" / "antigravity-cli" / "cli.log")
        if email:
            self.store.save_meta(name, email=email)
            return email
        return None

    def get_profile(self, name: str, selected_name: str | None = None) -> ProfileSummary:
        safe = validate_profile_name(name)
        if not self.store.exists(safe):
            raise ProfileNotFoundError(f"Profile '{safe}' does not exist.")
        if selected_name is None:
            selected_name = self.config_mgr.get_selected_profile()

        pdir = self.paths.profile_dir(safe)
        tok = self.cred_store.get_profile_token(safe)
        authenticated = bool(tok) or self.token_mgr.has_local_token_files(pdir)
        email = self.get_profile_email(safe) if authenticated else None
        meta = self.store.load_meta(safe)
        return ProfileSummary(
            name=safe,
            email=email,
            authenticated=authenticated,
            created_at=meta.get("created_at"),
            last_used=meta.get("last_used"),
            is_selected=(safe == selected_name),
            disk_bytes=self.store.get_disk_usage_bytes(safe),
            profile_dir=pdir,
            meta=meta,
        )

    def add_profile(self, name: str) -> ProfileSummary:
        safe = validate_profile_name(name)
        if self.store.exists(safe):
            raise ProfileExistsError(f"Profile '{safe}' already exists.")
        self.store.create_profile_dir(safe)
        self.store.save_meta(safe, created_at=datetime.now(timezone.utc).isoformat())
        return self.get_profile(safe)

    def rename_profile(self, old_name: str, new_name: str) -> ProfileSummary:
        old_safe = validate_profile_name(old_name)
        new_safe = validate_profile_name(new_name)
        if not self.store.exists(old_safe):
            raise ProfileNotFoundError(f"Profile '{old_safe}' does not exist.")
        if self.store.exists(new_safe):
            raise ProfileExistsError(f"Profile '{new_safe}' already exists.")

        src = self.paths.profile_dir(old_safe)
        dst = self.paths.profile_dir(new_safe)
        safe_rename(src, dst)
        self.store.rename_meta(old_safe, new_safe)
        self.cred_store.rename_profile_token(old_safe, new_safe)

        if self.config_mgr.get_selected_profile() == old_safe:
            self.config_mgr.set_selected_profile(new_safe)
        return self.get_profile(new_safe)

    def duplicate_profile(self, src_name: str, dst_name: str) -> tuple[ProfileSummary, int]:
        """Clone workspace/settings while stripping ONLY auth token artifacts."""
        src_safe = validate_profile_name(src_name)
        dst_safe = validate_profile_name(dst_name)
        if not self.store.exists(src_safe):
            raise ProfileNotFoundError(f"Profile '{src_safe}' does not exist.")
        if self.store.exists(dst_safe):
            raise ProfileExistsError(f"Profile '{dst_safe}' already exists.")

        src_dir = self.paths.profile_dir(src_safe)
        dst_dir = self.paths.profile_dir(dst_safe)

        def _ignore_links(directory: str, names: list[str]) -> list[str]:
            base = Path(directory)
            return [n for n in names if is_link_or_junction(base / n)]

        shutil.copytree(src_dir, dst_dir, symlinks=True, ignore_dangling_symlinks=True, ignore=_ignore_links)
        restrict_dir_permissions(dst_dir)

        stripped = self.token_mgr.strip_auth_files(dst_dir)
        cli_log = dst_dir / ".gemini" / "antigravity-cli" / "cli.log"
        if cli_log.is_file():
            try:
                cli_log.unlink()
            except OSError:
                pass
        self.store.replace_meta(
            dst_safe,
            {"created_at": datetime.now(timezone.utc).isoformat()},
        )
        return self.get_profile(dst_safe), stripped

    def delete_profile(self, name: str) -> None:
        safe = validate_profile_name(name)
        if not self.store.exists(safe):
            raise ProfileNotFoundError(f"Profile '{safe}' does not exist.")
        target = self.paths.profile_dir(safe)
        safe_rmtree(target)
        self.store.delete_meta(safe)
        self.cred_store.delete_profile_token(safe)
        if self.config_mgr.get_selected_profile() == safe:
            self.config_mgr.set_selected_profile(None)

    def reset_auth(self, name: str) -> int:
        safe = validate_profile_name(name)
        if not self.store.exists(safe):
            raise ProfileNotFoundError(f"Profile '{safe}' does not exist.")
        pdir = self.paths.profile_dir(safe)
        cleared = self.token_mgr.strip_auth_files(pdir)
        if self.cred_store.delete_profile_token(safe):
            cleared += 1
        self.store.save_meta(safe, email=None, quota=None)
        return cleared

    @staticmethod
    def _parse_log_creation_time(log_path: Path) -> float | None:
        m = re.match(r"^cli-(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})\.log$", log_path.name)
        if m:
            try:
                dt = datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                    int(m.group(4)),
                    int(m.group(5)),
                    int(m.group(6)),
                )
                return dt.timestamp()
            except Exception:
                pass
        return None

    @classmethod
    def _search_email_in_log(cls, log_path: Path, session_start_ts: float | None = None) -> str | None:
        if not log_path.is_file():
            return None
        if session_start_ts:
            log_created = cls._parse_log_creation_time(log_path)
            if log_created is not None and log_created < session_start_ts - 5:
                return None
            try:
                if log_path.stat().st_mtime < session_start_ts - 5:
                    return None
            except OSError:
                return None

        try:
            with open(log_path, encoding="utf-8", errors="ignore") as fh:
                for line in reversed(fh.readlines()):
                    m = _EMAIL_RE.search(line)
                    if m:
                        if session_start_ts:
                            tm = re.match(
                                r"^[IWEF](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})", line
                            )
                            if tm:
                                try:
                                    now_dt = datetime.fromtimestamp(session_start_ts)
                                    line_dt = datetime(
                                        now_dt.year,
                                        int(tm.group(1)),
                                        int(tm.group(2)),
                                        int(tm.group(3)),
                                        int(tm.group(4)),
                                        int(tm.group(5)),
                                    )
                                    if line_dt.timestamp() < session_start_ts - 5:
                                        continue
                                except Exception:
                                    pass
                        return m.group(1).strip().lower()
        except OSError:
            pass
        return None

    def scan_logs_for_email(self, profile_name: str, session_start_ts: float | None = None) -> str | None:
        pdir = self.paths.profile_dir(profile_name)
        email = self._search_email_in_log(
            pdir / ".gemini" / "antigravity-cli" / "cli.log",
            session_start_ts=session_start_ts,
        )
        if email:
            return email

        prof_log_dir = pdir / ".gemini" / "antigravity-cli" / "log"
        if prof_log_dir.is_dir():
            try:
                logs = sorted(
                    (f for f in prof_log_dir.iterdir() if f.name.endswith(".log")),
                    key=lambda f: f.stat().st_mtime,
                    reverse=True,
                )
                for lf in logs:
                    email = self._search_email_in_log(lf, session_start_ts=session_start_ts)
                    if email:
                        return email
            except OSError:
                pass

        if session_start_ts:
            log_dir = self.paths.env_home / ".gemini" / "antigravity-cli" / "log"
            if log_dir.is_dir():
                try:
                    logs = sorted(
                        (f for f in log_dir.iterdir() if f.name.endswith(".log")),
                        key=lambda f: f.stat().st_mtime,
                        reverse=True,
                    )
                    for lf in logs[:10]:
                        email = self._search_email_in_log(lf, session_start_ts=session_start_ts)
                        if email:
                            return email
                except OSError:
                    pass

        return None
