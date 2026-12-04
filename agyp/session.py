"""Session orchestration for `agyp <profile>`, `agyp switch`, and `agyp login`."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agyp.locking import (
    GlobalAuthLock,
    LockAcquisitionError,
    SessionLease,
    SessionLeaseRegistry,
)
from agyp.logging_utils import get_logger
from agyp.paths import AppPaths
from agyp.permissions import (
    create_dir_link_or_junction,
    is_link_or_junction,
    safe_rename,
    safe_rmtree,
    unlink_link_or_junction,
)
from agyp.platform_adapter import PlatformAdapter, launch_process
from agyp.recovery import RecoveryManager
from agyp.store import ConfigManager, ProfileManager, ProfileStore, ProjectStore
from agyp.tokens import (
    TOKEN_RELPATHS,
    CredentialOperationError,
    CredentialStore,
    TokenManager,
    extract_email,
    extract_email_claim,
    safe_merge_token,
)
from agyp.validation import validate_project_name

_log = get_logger("session")

StepCallback = Callable[[str, str, str], None]


class AgyNotFoundError(FileNotFoundError):
    """Raised when the Antigravity CLI (`agy`) binary cannot be found."""


class ProjectRequiredError(RuntimeError):
    """Raised when launching in `project` mode without a saved or specified project."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        super().__init__(
            f"No saved project found for '{cwd}'. Pass --project <name> or name and save one first."
        )


@dataclass
class LoginResult:
    profile: str
    email: str | None
    verified: bool
    exit_code: int
    browser_isolated: bool
    identity_source: str = "none"
    browser_warning: str | None = None
    error: str | None = None


class SessionManager:
    """Coordinates isolated and unified profile sessions with transactional keyring locking."""

    def __init__(
        self,
        paths: AppPaths,
        platform: PlatformAdapter,
        config_mgr: ConfigManager,
        store: ProfileStore,
        profile_mgr: ProfileManager,
        cred_store: CredentialStore,
        token_mgr: TokenManager,
        recovery_mgr: RecoveryManager,
        project_store: ProjectStore | None = None,
    ) -> None:
        self.paths = paths
        self.platform = platform
        self.config_mgr = config_mgr
        self.store = store
        self.profile_mgr = profile_mgr
        self.cred_store = cred_store
        self.token_mgr = token_mgr
        self.recovery_mgr = recovery_mgr
        self.project_store = project_store or ProjectStore(paths)
        self.lease_registry = SessionLeaseRegistry(self.paths.session_locks_dir)

    def resolve_agy(self) -> Path:
        exe = self.platform.resolve_agy_executable(custom_path=self.config_mgr.get("agy_path"))
        if not exe:
            raise AgyNotFoundError(
                "Error: 'agy' not found in PATH. Install Antigravity or run `agyp doctor` / "
                "`agyp config set agy-path <path>`."
            )
        return exe

    _SHARED_GEMINI_DIRS: tuple[Path, ...] = (
        Path(".gemini") / "config",
        Path(".gemini") / "antigravity-cli" / "conversations",
        Path(".gemini") / "antigravity-cli" / "brain",
        Path(".gemini") / "antigravity-cli" / "persistent_terminals",
        Path(".gemini") / "antigravity-cli" / "mcp",
        Path(".gemini") / "antigravity-cli" / "plugin_data",
    )
    _OPTIONAL_SHARED_CLI_DIRS: tuple[str, ...] = ("skills", "commands", "extensions")
    _SHARED_CLI_STATE_FILES: tuple[str, ...] = (
        "jetski_state.pbtxt",
        "settings.json",
        "installation_id",
    )
    _EXCLUDED_SYNC_NAMES: frozenset[str] = frozenset(
        {
            "antigravity-oauth-token",
            "jetski-standalone-oauth-token",
            "oauth_creds.json",
            "google_accounts.json",
            "keyring_token.json",
            "keyring_token.json.bak",
            "keyring_token.json.bak2",
        }
    )

    def inside_agy_session(self) -> bool:
        if ".agy_accounts" in str(self.paths.env_home):
            return True
        try:
            self.paths.env_home.resolve().relative_to(self.paths.profiles_dir.resolve())
            return True
        except ValueError:
            return False

    def unified_home(self) -> Path:
        """Return the shared home directory for unified storage, escaping nested isolated HOME."""
        if self.inside_agy_session():
            return self.paths.system_home
        return self.paths.env_home

    @classmethod
    def _safe_sync_tree(
        cls, src: Path, dst: Path, overwrite_existing: bool = True
    ) -> None:
        """Recursively sync `src` into `dst`, skipping links/junctions, auth files, and unwritable entries."""
        if not src.is_dir() or is_link_or_junction(src):
            return
        if is_link_or_junction(dst):
            return
        try:
            dst.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _log.debug("Skipping directory '%s': %s", dst, exc)
            return

        try:
            entries = list(os.scandir(src))
        except OSError as exc:
            _log.debug("Cannot scan '%s': %s", src, exc)
            return

        for entry in entries:
            try:
                if entry.name in cls._EXCLUDED_SYNC_NAMES or entry.is_symlink():
                    continue
                src_entry = Path(entry.path)
                if is_link_or_junction(src_entry):
                    continue
                dst_entry = dst / entry.name
                if is_link_or_junction(dst_entry):
                    continue

                if entry.is_dir(follow_symlinks=False):
                    cls._safe_sync_tree(
                        src_entry,
                        dst_entry,
                        overwrite_existing=overwrite_existing,
                    )
                elif entry.is_file(follow_symlinks=False):
                    src_st = entry.stat(follow_symlinks=False)
                    if dst_entry.exists():
                        if not overwrite_existing:
                            continue
                        try:
                            dst_st = dst_entry.stat(follow_symlinks=False)
                            if (
                                dst_st.st_size == src_st.st_size
                                and getattr(dst_st, "st_mtime_ns", int(dst_st.st_mtime * 1e9))
                                == getattr(src_st, "st_mtime_ns", int(src_st.st_mtime * 1e9))
                            ):
                                continue
                        except OSError:
                            pass
                    try:
                        shutil.copy2(entry.path, dst_entry)
                    except OSError as exc:
                        _log.debug("Skipping unwritable file '%s': %s", dst_entry, exc)
            except OSError as exc:
                _log.debug("Skipping entry '%s': %s", entry.path, exc)

    @classmethod
    def _sync_cli_state_files(
        cls,
        src_cli: Path,
        dst_cli: Path,
        overwrite_existing: bool = True,
        only_if_newer: bool = False,
    ) -> None:
        if not src_cli.is_dir():
            return
        try:
            dst_cli.mkdir(parents=True, exist_ok=True)
            for fname in cls._SHARED_CLI_STATE_FILES:
                f = src_cli / fname
                dst_f = dst_cli / fname
                if is_link_or_junction(dst_f) or not f.is_file() or is_link_or_junction(f):
                    continue
                if dst_f.exists():
                    if not overwrite_existing:
                        continue
                    if only_if_newer:
                        try:
                            if dst_f.stat().st_mtime >= f.stat().st_mtime:
                                continue
                        except OSError:
                            pass
                try:
                    shutil.copy2(f, dst_f)
                except OSError as exc:
                    _log.debug("Skipping state file '%s': %s", f, exc)
        except OSError as exc:
            _log.debug("Skipping CLI state dir '%s': %s", dst_cli, exc)

    @classmethod
    def _sync_gemini_state(
        cls, src_home: Path, dst_home: Path, overwrite_existing: bool = True
    ) -> None:
        """Sync non-secret `.gemini` config, CLI state, and cache between `src_home` and `dst_home`."""
        src_cfg = src_home / ".gemini" / "config"
        if src_cfg.is_dir():
            cls._safe_sync_tree(
                src_cfg,
                dst_home / ".gemini" / "config",
                overwrite_existing=overwrite_existing,
            )

        src_cli = src_home / ".gemini" / "antigravity-cli"
        if src_cli.is_dir():
            dst_cli = dst_home / ".gemini" / "antigravity-cli"
            cls._sync_cli_state_files(src_cli, dst_cli, overwrite_existing=overwrite_existing)

            src_cache = src_cli / "cache"
            if src_cache.is_dir():
                cls._safe_sync_tree(
                    src_cache,
                    dst_cli / "cache",
                    overwrite_existing=overwrite_existing,
                )

    def _shared_dir_relpaths(self, u_home: Path, profile_dir: Path) -> list[Path]:
        rels = list(self._SHARED_GEMINI_DIRS)
        for opt in self._OPTIONAL_SHARED_CLI_DIRS:
            rel = Path(".gemini") / "antigravity-cli" / opt
            if (u_home / rel).exists() or (profile_dir / rel).exists():
                rels.append(rel)
        return rels

    def setup_shared_gemini_links(
        self,
        profile_dir: Path,
        target_home: Path | None = None,
        merge_existing: bool = True,
    ) -> list[Path]:
        """Link non-auth `.gemini` storage dirs from `target_home` (or `unified_home`) into `profile_dir`.

        Returns any relative directory paths that could not be linked and fell back to tree sync.
        """
        u_home = target_home or self.unified_home()
        if profile_dir.resolve() == u_home.resolve():
            return []

        (u_home / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        (profile_dir / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        fallback_rels: list[Path] = []

        for rel in self._shared_dir_relpaths(u_home, profile_dir):
            src = u_home / rel
            dst = profile_dir / rel
            if not is_link_or_junction(src):
                src.mkdir(parents=True, exist_ok=True)

            if is_link_or_junction(dst):
                try:
                    if dst.resolve() == src.resolve():
                        continue
                except OSError:
                    pass
                unlink_link_or_junction(dst)
            elif dst.exists():
                if dst.is_dir():
                    if merge_existing:
                        self._safe_sync_tree(dst, src, overwrite_existing=False)
                    try:
                        safe_rmtree(dst)
                    except OSError as exc:
                        _log.debug("Could not replace '%s' with shared link: %s", dst, exc)
                        self._safe_sync_tree(src, dst, overwrite_existing=False)
                        fallback_rels.append(rel)
                        continue
                else:
                    fallback_rels.append(rel)
                    continue

            dst.parent.mkdir(parents=True, exist_ok=True)
            if not create_dir_link_or_junction(src, dst):
                self._safe_sync_tree(src, dst, overwrite_existing=False)
                fallback_rels.append(rel)

        self._sync_cli_state_files(
            u_home / ".gemini" / "antigravity-cli",
            profile_dir / ".gemini" / "antigravity-cli",
            overwrite_existing=True,
            only_if_newer=True,
        )
        return fallback_rels

    def _stash_isolated_state(self, profile_dir: Path) -> None:
        """Move real (non-link) isolated `.gemini` dirs/state aside before entering project mode."""
        snap_dir = profile_dir / ".isolated_snapshot"
        for rel in self._shared_dir_relpaths(profile_dir, profile_dir):
            src = profile_dir / rel
            if not src.exists() or is_link_or_junction(src):
                continue
            dst = snap_dir / rel
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    safe_rename(src, dst)
                except OSError:
                    self._safe_sync_tree(src, dst, overwrite_existing=True)
                    safe_rmtree(src)
            else:
                self._safe_sync_tree(src, dst, overwrite_existing=True)
                safe_rmtree(src)

        src_cli = profile_dir / ".gemini" / "antigravity-cli"
        dst_cli = snap_dir / ".gemini" / "antigravity-cli"
        for fname in self._SHARED_CLI_STATE_FILES:
            src_f = src_cli / fname
            if not src_f.is_file() or is_link_or_junction(src_f):
                continue
            dst_f = dst_cli / fname
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            if not dst_f.exists():
                try:
                    safe_rename(src_f, dst_f)
                except OSError:
                    shutil.copy2(src_f, dst_f)
                    src_f.unlink(missing_ok=True)
            else:
                self._sync_cli_state_files(
                    src_cli, dst_cli, overwrite_existing=True, only_if_newer=True
                )
                try:
                    src_f.unlink(missing_ok=True)
                except OSError:
                    pass

    def _restore_isolated_state(self, profile_dir: Path) -> None:
        """Restore stashed isolated `.gemini` state when returning to isolated mode."""
        snap_dir = profile_dir / ".isolated_snapshot"
        if not snap_dir.is_dir():
            return
        for rel in self._shared_dir_relpaths(snap_dir, snap_dir):
            src = snap_dir / rel
            if not src.exists() or is_link_or_junction(src):
                continue
            dst = profile_dir / rel
            if not dst.exists() and not is_link_or_junction(dst):
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    safe_rename(src, dst)
                except OSError:
                    self._safe_sync_tree(src, dst, overwrite_existing=False)
                    safe_rmtree(src)
            elif dst.is_dir() and not is_link_or_junction(dst):
                self._safe_sync_tree(src, dst, overwrite_existing=False)
                safe_rmtree(src)

        src_cli = snap_dir / ".gemini" / "antigravity-cli"
        dst_cli = profile_dir / ".gemini" / "antigravity-cli"
        for fname in self._SHARED_CLI_STATE_FILES:
            src_f = src_cli / fname
            if not src_f.is_file():
                continue
            dst_f = dst_cli / fname
            if not dst_f.exists() and not is_link_or_junction(dst_f):
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                try:
                    safe_rename(src_f, dst_f)
                except OSError:
                    shutil.copy2(src_f, dst_f)
                    src_f.unlink(missing_ok=True)
            else:
                try:
                    src_f.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            safe_rmtree(snap_dir)
        except OSError:
            pass

    def import_profile_to_project(self, profile_name: str, project_name: str) -> int:
        """Import non-auth `.gemini` history/config from `profile_name` into `project_name`."""
        summary = self.profile_mgr.get_profile(profile_name)
        safe_proj = validate_project_name(project_name)
        self.project_store.save_project(safe_proj)
        proj_dir = self.project_store.project_dir(safe_proj)
        pdir = summary.profile_dir
        snap_dir = pdir / ".isolated_snapshot"
        imported = 0

        for rel in self._shared_dir_relpaths(pdir, snap_dir):
            # Prefer isolated snapshot if profile currently points via link to another store
            src = snap_dir / rel if (snap_dir / rel).is_dir() else pdir / rel
            if not src.is_dir() or is_link_or_junction(src):
                continue
            dst = proj_dir / rel
            self._safe_sync_tree(src, dst, overwrite_existing=False)
            imported += 1

        for cli_root in (snap_dir / ".gemini" / "antigravity-cli", pdir / ".gemini" / "antigravity-cli"):
            if cli_root.is_dir() and not is_link_or_junction(cli_root):
                self._sync_cli_state_files(
                    cli_root,
                    proj_dir / ".gemini" / "antigravity-cli",
                    overwrite_existing=False,
                )
        return imported

    def unlink_shared_gemini_links(self, profile_dir: Path) -> None:
        """Unlink any shared `.gemini` links/junctions inside `profile_dir` for clean isolation."""
        rels = list(self._SHARED_GEMINI_DIRS) + [
            Path(".gemini") / "antigravity-cli" / opt for opt in self._OPTIONAL_SHARED_CLI_DIRS
        ]
        for rel in rels:
            dst = profile_dir / rel
            if is_link_or_junction(dst):
                unlink_link_or_junction(dst)

    def swap_in_unified(self, profile_dir: Path) -> None:
        """Seed missing shared `.gemini` state and swap profile tokens into `unified_home`."""
        target_home = self.unified_home()
        self._sync_gemini_state(profile_dir, target_home, overwrite_existing=False)

        for rel in TOKEN_RELPATHS:
            src = profile_dir / rel
            dst = target_home / rel
            if is_link_or_junction(dst):
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_file():
                    shutil.copy2(src, dst)
                elif dst.is_file():
                    dst.unlink()
            except OSError as exc:
                _log.debug("Token swap skipped for '%s': %s", dst, exc)

    def save_back_unified(self, profile_dir: Path) -> None:
        """Save updated `.gemini` state and tokens from `unified_home` back to `profile_dir`."""
        target_home = self.unified_home()
        self._sync_gemini_state(target_home, profile_dir, overwrite_existing=True)

        for rel in TOKEN_RELPATHS:
            src = target_home / rel
            dst = profile_dir / rel
            if is_link_or_junction(dst):
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_file():
                    shutil.copy2(src, dst)
            except OSError as exc:
                _log.debug("Token save-back skipped for '%s': %s", dst, exc)

    def find_duplicate_profiles(self, profile_name: str, email: str | None) -> list[str]:
        if not email:
            return []
        norm = email.strip().lower()
        return [
            p
            for p in self.store.list_names()
            if p != profile_name and (self.profile_mgr.get_profile_email(p) or "").lower() == norm
        ]

    def _build_primary_unified_env(self) -> dict[str, str]:
        if self.inside_agy_session():
            return self.platform.build_unified_env(os.environ, self.unified_home())
        env = dict(os.environ)
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
        env.pop("ANTIGRAVITY_APP_DATA_DIR", None)
        return env

    def _is_tx_alive_for_other_profile(self, profile_name: str) -> dict | None:
        tx = self.recovery_mgr.read_active_transaction()
        if not tx or not tx.get("profile") or tx.get("profile") == profile_name:
            return None
        t_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
        c_pid = int(tx.get("child_pid") or 0)
        if (t_pid and self.platform.is_pid_running(t_pid)) or (
            c_pid and self.platform.is_pid_running(c_pid)
        ):
            return tx
        return None

    def launch_profile(
        self,
        profile_name: str,
        args: Sequence[str] = (),
        mode: str | None = None,
        cwd: Path | None = None,
        allow_create: bool = True,
        project_name: str | None = None,
    ) -> tuple[int, list[str]]:
        """Launch `agy` under `profile_name`, returning `(exit_code, duplicate_profiles)`.

        - `isolated` mode uses per-profile home and file token storage (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`),
          so ANY profile (same or different) can run concurrently with completely separate history & tokens.
        - `unified` mode shares `~/.gemini` storage:
          - Primary holder (or multiple terminals of the same profile) uses global keyring + `~/.gemini`.
          - When another profile holds the global keyring, additional profiles launched in `unified`
            share `~/.gemini` storage via links while keeping per-profile file tokens (`unified_shared`),
            never overwriting each other's auth or downgrading to blank isolated storage.
        - `project` mode shares a named project's `.gemini` history (`~/agyp-profiles/.projects/<project>`)
          via links while keeping per-profile file tokens (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`), so
          switching accounts mid-project preserves all conversations and state.
        """
        self.recovery_mgr.recover_if_interrupted()

        if not self.store.exists(profile_name):
            if allow_create:
                summary = self.profile_mgr.add_profile(profile_name)
            else:
                summary = self.profile_mgr.get_profile(profile_name)
        else:
            summary = self.profile_mgr.get_profile(profile_name)

        agy_exe = self.resolve_agy()
        cfg = self.config_mgr.load_config()
        launch_mode = mode or self.config_mgr.get_launch_mode()
        sync_interval = float(cfg.get("auto_sync_interval", 3.0))
        work_dir = cwd or Path.cwd()
        profile_dir = summary.profile_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        self.token_mgr.migrate_old_tokens(profile_dir)

        resolved_project: str | None = None
        if launch_mode == "project":
            if project_name is not None:
                resolved_project = validate_project_name(project_name)
                existing_for_cwd = self.project_store.resolve_project_for_path(work_dir)
                bind_cwd = work_dir if existing_for_cwd is None else None
                self.project_store.save_project(resolved_project, bind_path=bind_cwd)
            else:
                resolved_project = self.project_store.resolve_project_for_path(work_dir)
                if not resolved_project:
                    raise ProjectRequiredError(work_dir)
                if not self.project_store.exists(resolved_project):
                    self.project_store.save_project(resolved_project, bind_path=work_dir)

        session_start_ts = time.time()
        stop_event = threading.Event()
        watcher: threading.Thread | None = None
        stale_token: str | None = None
        shim_dir = Path(tempfile.mkdtemp(prefix="agyp_browser_"))
        restore_err: Exception | None = None
        exit_code = 0
        launched = False
        lease: SessionLease | None = None
        is_primary = False
        legacy_secondary = False
        fresh = False
        env: dict[str, str] = {}
        fallback_sync_rels: list[Path] = []
        use_file_auth = launch_mode != "unified"
        file_lease_mode = "project" if launch_mode == "project" else "isolated"

        if launch_mode == "unified":
            tx_lock = GlobalAuthLock(
                self.paths.auth_lock_file, profile_name=summary.name, phase="transition"
            )
            try:
                tx_lock.acquire(timeout=2.0)
            except LockAcquisitionError as exc:
                holder = exc.holder or {}
                active_tx = self.recovery_mgr.read_active_transaction()
                profile_tok = self.cred_store.get_profile_token(summary.name)
                has_local = self.token_mgr.has_local_token_files(profile_dir)
                if (
                    holder.get("phase") != "transition"
                    and holder.get("profile") == summary.name
                    and (
                        active_tx is None
                        or (active_tx.get("profile") == summary.name and active_tx.get("mode") != "login")
                    )
                    and (profile_tok or has_local)
                ):
                    legacy_secondary = True
                    lease = self.lease_registry.acquire_lease(summary.name, launch_mode)
                    env = self._build_primary_unified_env()
                    self.config_mgr.set_selected_profile(summary.name)
                    self.store.save_meta(
                        summary.name, last_used=datetime.now(timezone.utc).isoformat()
                    )
                else:
                    use_file_auth = True
                    file_lease_mode = "unified_shared"
            else:
                try:
                    all_sessions = self.lease_registry.list_active_sessions()
                    shared_sessions = [
                        s for s in all_sessions if s.get("mode") in ("unified", "login")
                    ]
                    diff = [s for s in shared_sessions if s.get("profile") != summary.name]
                    other_tx = self._is_tx_alive_for_other_profile(summary.name)
                    same_shared_active = any(
                        s.get("profile") == summary.name and s.get("mode") == "unified_shared"
                        for s in all_sessions
                    )
                    if diff or other_tx is not None or same_shared_active:
                        use_file_auth = True
                        file_lease_mode = "unified_shared"
                    else:
                        login_sess = [s for s in shared_sessions if s.get("mode") == "login"]
                        if login_sess:
                            raise LockAcquisitionError(
                                f"Profile '{summary.name}' is currently signing in "
                                f"(PID {login_sess[0].get('pid', '?')}). Wait for login to finish.",
                                holder=login_sess[0],
                            )

                        profile_tok = self.cred_store.get_profile_token(summary.name)
                        fresh = not profile_tok and not self.token_mgr.has_local_token_files(profile_dir)

                        if shared_sessions and fresh:
                            raise LockAcquisitionError(
                                f"Profile '{summary.name}' is signing in for the first time "
                                f"(PID {shared_sessions[0].get('pid', '?')}). Wait for sign-in to complete.",
                                holder=shared_sessions[0],
                            )

                        is_primary = len(shared_sessions) == 0
                        if is_primary:
                            self.recovery_mgr.recover_if_interrupted()
                            self.recovery_mgr.begin_transaction(summary.name, launch_mode)
                            if profile_tok:
                                tok_email = extract_email(profile_tok)
                                if summary.email and tok_email and tok_email != summary.email.lower():
                                    raise RuntimeError(
                                        f"Credential identity mismatch for '{summary.name}': "
                                        f"token is {tok_email}, expected {summary.email}."
                                    )
                                self.cred_store.set_global_agy_token(profile_tok)
                            else:
                                deleted = self.cred_store.delete_global_agy_token()
                                remaining = self.cred_store.get_global_agy_token()
                                if not deleted or remaining is not None:
                                    raise RuntimeError(
                                        "Could not clear global Antigravity slot before launching fresh profile. "
                                        "Aborting to prevent automatic sign-in to the previous account."
                                    )

                        lease = self.lease_registry.acquire_lease(summary.name, launch_mode)
                        if is_primary:
                            self.swap_in_unified(profile_dir)
                        env = self._build_primary_unified_env()

                        if not self.platform.setup_private_browser_env(
                            env, shim_dir, oauth_only=not fresh
                        ):
                            _log.warning(
                                "No private browser detected for '%s'; OAuth may reuse an existing browser session.",
                                summary.name,
                            )

                        self.config_mgr.set_selected_profile(summary.name)
                        self.store.save_meta(
                            summary.name, last_used=datetime.now(timezone.utc).isoformat()
                        )
                except Exception:
                    shutil.rmtree(shim_dir, ignore_errors=True)
                    if lease is not None:
                        self.lease_registry.release_lease(lease)
                    still_shared = [
                        s
                        for s in self.lease_registry.list_active_sessions()
                        if s.get("mode") in ("unified", "login")
                    ]
                    if is_primary and not still_shared:
                        try:
                            self.recovery_mgr.commit_and_restore()
                        except Exception:
                            pass
                    raise
                finally:
                    tx_lock.release()

        if use_file_auth:
            # Isolated OR unified_shared mode: per-profile file token storage -> fully parallel across all accounts!
            prof_lock = GlobalAuthLock(
                self.paths.locks_dir / f"prof_{summary.name}.lock",
                profile_name=summary.name,
                phase="transition",
            )
            prof_lock.acquire(timeout=2.0)
            try:
                existing_file_sessions = [
                    s
                    for s in self.lease_registry.list_active_sessions()
                    if s.get("profile") == summary.name and s.get("mode") != "unified"
                ]
                login_same = [s for s in existing_file_sessions if s.get("mode") == "login"]
                if login_same:
                    raise LockAcquisitionError(
                        f"Profile '{summary.name}' is currently signing in "
                        f"(PID {login_same[0].get('pid', '?')}). Wait for login to finish.",
                        holder=login_same[0],
                    )

                profile_tok = self.cred_store.get_profile_token(summary.name)
                fresh = not profile_tok and not self.token_mgr.has_local_token_files(profile_dir)

                if existing_file_sessions and fresh:
                    raise LockAcquisitionError(
                        f"Profile '{summary.name}' is signing in for the first time "
                        f"(PID {existing_file_sessions[0].get('pid', '?')}). Wait for sign-in to complete.",
                        holder=existing_file_sessions[0],
                    )

                for active_s in existing_file_sessions:
                    s_mode = active_s.get("mode") or "isolated"
                    s_proj = active_s.get("project")
                    if s_mode != file_lease_mode or (
                        file_lease_mode == "project" and s_proj != resolved_project
                    ):
                        desc = f"project '{s_proj}'" if s_mode == "project" and s_proj else f"'{s_mode}' mode"
                        raise LockAcquisitionError(
                            f"Profile '{summary.name}' is currently active in {desc} "
                            f"(PID {active_s.get('pid', '?')}). Switch to another profile (e.g. `agyp next`) "
                            "or close that session first.",
                            holder=active_s,
                        )

                if file_lease_mode == "unified_shared":
                    fallback_sync_rels = self.setup_shared_gemini_links(profile_dir)
                elif file_lease_mode == "project" and resolved_project:
                    self._stash_isolated_state(profile_dir)
                    proj_home = self.project_store.project_dir(resolved_project)
                    fallback_sync_rels = self.setup_shared_gemini_links(
                        profile_dir, target_home=proj_home, merge_existing=False
                    )
                elif not any(
                    s.get("mode") in ("unified_shared", "project")
                    for s in existing_file_sessions
                ):
                    self.unlink_shared_gemini_links(profile_dir)
                    self._restore_isolated_state(profile_dir)

                if not existing_file_sessions:
                    if profile_tok:
                        tok_email = extract_email(profile_tok)
                        if summary.email and tok_email and tok_email != summary.email.lower():
                            raise RuntimeError(
                                f"Credential identity mismatch for '{summary.name}': "
                                f"token is {tok_email}, expected {summary.email}."
                            )
                        self.token_mgr.seed_local_token_file(profile_dir, profile_tok)
                    self.token_mgr.preseed_agy_slots(profile_dir)

                lease = self.lease_registry.acquire_lease(
                    summary.name, file_lease_mode, project=resolved_project
                )
                env = self.platform.build_isolated_env(os.environ, profile_dir)
                env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
                if not self.platform.setup_private_browser_env(
                    env, shim_dir, oauth_only=not fresh
                ):
                    _log.warning(
                        "No private browser detected for '%s'; OAuth may reuse an existing browser session.",
                        summary.name,
                    )

                self.config_mgr.set_selected_profile(summary.name)
                self.store.save_meta(
                    summary.name, last_used=datetime.now(timezone.utc).isoformat()
                )
            except Exception:
                shutil.rmtree(shim_dir, ignore_errors=True)
                if lease is not None:
                    self.lease_registry.release_lease(lease)
                raise
            finally:
                prof_lock.release()

        try:
            def _sync_loop() -> None:
                while not stop_event.is_set():
                    try:
                        bound = self.store.load_meta(summary.name).get("email")
                        if use_file_auth:
                            _, email, _ = self.token_mgr.sync_local_file_to_profile(
                                summary.name,
                                bound_email=bound,
                            )
                        else:
                            _, email, _ = self.token_mgr.sync_global_keyring_to_profile(
                                summary.name,
                                bound_email=bound,
                                stale_token=stale_token,
                            )
                        if email and email != bound:
                            self.store.save_meta(summary.name, email=email)
                    except Exception as exc:
                        _log.debug("Background sync error: %s", exc)
                    stop_event.wait(sync_interval)

            watcher = threading.Thread(
                target=_sync_loop, name=f"agyp-sync-{summary.name}", daemon=True
            )
            watcher.start()

            def _on_spawn(pid: int) -> None:
                nonlocal launched
                launched = True
                if lease is not None:
                    self.lease_registry.update_child_pid(lease, pid)
                if not use_file_auth and not legacy_secondary:
                    self.recovery_mgr.record_child_pid(pid)

            exit_code = launch_process(
                executable=agy_exe,
                args=args,
                cwd=work_dir,
                env=env,
                on_spawn=_on_spawn,
            )
        finally:
            stop_event.set()
            if watcher is not None:
                watcher.join(timeout=2.0)
            shutil.rmtree(shim_dir, ignore_errors=True)

            if lease is not None:
                self.lease_registry.release_lease(lease)

            if use_file_auth:
                prof_exit_lock = GlobalAuthLock(
                    self.paths.locks_dir / f"prof_{summary.name}.lock",
                    profile_name=summary.name,
                    phase="transition",
                )
                prof_exit_lock.acquire(timeout=2.0)
                try:
                    remaining_file_sessions = [
                        s
                        for s in self.lease_registry.list_active_sessions()
                        if s.get("profile") == summary.name and s.get("mode") != "unified"
                    ]
                    if launched:
                        if not remaining_file_sessions:
                            self.token_mgr.harvest_newest_token_files(profile_dir, session_start_ts)
                        try:
                            bound = self.store.load_meta(summary.name).get("email")
                            _, email, _ = self.token_mgr.sync_local_file_to_profile(
                                summary.name,
                                bound_email=bound,
                            )
                            if email and email != bound:
                                self.store.save_meta(summary.name, email=email)
                        except Exception as exc:
                            _log.warning("Final local token sync failed for '%s': %s", summary.name, exc)

                        if file_lease_mode == "unified_shared" and not remaining_file_sessions:
                            u_home = self.unified_home()
                            for rel in fallback_sync_rels:
                                self._safe_sync_tree(
                                    profile_dir / rel, u_home / rel, overwrite_existing=False
                                )
                            self._sync_cli_state_files(
                                profile_dir / ".gemini" / "antigravity-cli",
                                u_home / ".gemini" / "antigravity-cli",
                                overwrite_existing=True,
                                only_if_newer=True,
                            )
                        elif file_lease_mode == "project" and resolved_project:
                            proj_home = self.project_store.project_dir(resolved_project)
                            if not remaining_file_sessions:
                                for rel in fallback_sync_rels:
                                    self._safe_sync_tree(
                                        profile_dir / rel, proj_home / rel, overwrite_existing=False
                                    )
                                self._sync_cli_state_files(
                                    profile_dir / ".gemini" / "antigravity-cli",
                                    proj_home / ".gemini" / "antigravity-cli",
                                    overwrite_existing=True,
                                    only_if_newer=True,
                                )
                            try:
                                self.project_store.save_project(
                                    resolved_project, last_profile=summary.name
                                )
                            except Exception as exc:
                                _log.debug("Failed to update project metadata '%s': %s", resolved_project, exc)

                        cur_email = self.profile_mgr.get_profile_email(summary.name)
                        if not cur_email and self.token_mgr.has_local_token_files(profile_dir):
                            scanned = self.profile_mgr.scan_logs_for_email(summary.name, session_start_ts)
                            if scanned:
                                self.store.save_meta(summary.name, email=scanned)
                                cur_email = scanned
                        self.store.save_meta(
                            summary.name, last_used=datetime.now(timezone.utc).isoformat()
                        )
                    else:
                        cur_email = self.profile_mgr.get_profile_email(summary.name)
                finally:
                    prof_exit_lock.release()
            else:
                exit_lock = GlobalAuthLock(
                    self.paths.auth_lock_file, profile_name=summary.name, phase="transition"
                )
                acquired_exit_lock = False
                if not legacy_secondary:
                    try:
                        exit_lock.acquire(timeout=2.0)
                        acquired_exit_lock = True
                    except LockAcquisitionError:
                        acquired_exit_lock = False

                try:
                    remaining_unified = [
                        s
                        for s in self.lease_registry.list_active_sessions()
                        if s.get("profile") == summary.name and s.get("mode") == "unified"
                    ]

                    if launched:
                        try:
                            bound = self.store.load_meta(summary.name).get("email")
                            _, email, _ = self.token_mgr.sync_global_keyring_to_profile(
                                summary.name,
                                bound_email=bound,
                                stale_token=stale_token,
                            )
                            if email and email != bound:
                                self.store.save_meta(summary.name, email=email)
                        except Exception as exc:
                            _log.warning("Final token sync failed for '%s': %s", summary.name, exc)

                        if not legacy_secondary and not remaining_unified:
                            try:
                                self.save_back_unified(profile_dir)
                            except Exception as exc:
                                _log.warning("Unified save-back failed for '%s': %s", summary.name, exc)

                        cur_email = self.profile_mgr.get_profile_email(summary.name)
                        if not cur_email and self.token_mgr.has_local_token_files(profile_dir):
                            scanned = self.profile_mgr.scan_logs_for_email(summary.name, session_start_ts)
                            if scanned:
                                self.store.save_meta(summary.name, email=scanned)
                                cur_email = scanned

                        self.store.save_meta(
                            summary.name, last_used=datetime.now(timezone.utc).isoformat()
                        )
                    else:
                        cur_email = self.profile_mgr.get_profile_email(summary.name)

                    if not legacy_secondary:
                        try:
                            if remaining_unified:
                                surv = remaining_unified[0]
                                surv_pid = int(surv.get("pid") or 0)
                                surv_child = surv.get("child_pid")
                                self.recovery_mgr.update_active_tx_pids(
                                    surv_pid, int(surv_child) if surv_child else None
                                )
                            else:
                                self.recovery_mgr.commit_and_restore()
                        except Exception as exc:
                            restore_err = exc
                finally:
                    if acquired_exit_lock:
                        exit_lock.release()

                if restore_err is not None:
                    raise restore_err

        dupes = self.find_duplicate_profiles(summary.name, cur_email)
        return exit_code, dupes

    def login_profile(
        self,
        profile_name: str,
        expected_email: str | None = None,
        force: bool = False,
        cwd: Path | None = None,
        on_step: StepCallback | None = None,
    ) -> LoginResult:
        """Run an isolated OAuth login session and verify account ownership before binding."""

        def _step(step_id: str, status: str, detail: str = "") -> None:
            if on_step is not None:
                on_step(step_id, status, detail)

        self.recovery_mgr.recover_if_interrupted()
        summary = self.profile_mgr.get_profile(profile_name)
        agy_exe = self.resolve_agy()
        _step("validate", "done", f"Profile '{summary.name}' validated")

        work_dir = cwd or Path.cwd()
        profile_dir = summary.profile_dir
        profile_dir.mkdir(parents=True, exist_ok=True)

        active_shared = [
            s
            for s in self.lease_registry.list_active_sessions()
            if s.get("mode") in ("unified", "login") or s.get("profile") == summary.name
        ]
        if active_shared:
            raise LockAcquisitionError(
                f"Another agyp session is currently active (held by profile '{active_shared[0].get('profile')}', "
                f"PID {active_shared[0].get('pid')}). Close active sessions before running login.",
                holder=active_shared[0],
            )

        lock = GlobalAuthLock(self.paths.auth_lock_file, profile_name=summary.name, phase="session")
        lock.acquire()
        _step("lock", "done", "Global authentication lock acquired")
        login_lease = self.lease_registry.acquire_lease(summary.name, "login")

        shim_dir = Path(tempfile.mkdtemp(prefix="agyp_login_"))
        restore_err: Exception | None = None
        browser_isolated = False

        try:
            self.token_mgr.strip_auth_files(profile_dir)
            if force:
                bound_email = expected_email.strip().lower() if expected_email else None
            else:
                bound_email = (
                    expected_email.strip().lower()
                    if expected_email
                    else (summary.email.lower() if summary.email else None)
                )

            self.recovery_mgr.begin_transaction(summary.name, "login")

            deleted = self.cred_store.delete_global_agy_token()
            remaining = self.cred_store.get_global_agy_token()
            if not deleted or remaining is not None:
                return LoginResult(
                    profile=summary.name,
                    email=None,
                    verified=False,
                    exit_code=1,
                    browser_isolated=False,
                    error=(
                        "Could not clear global Antigravity slot before sign-in. "
                        "Aborting to prevent cross-account contamination."
                    ),
                )

            env = self.platform.build_isolated_env(os.environ, profile_dir)
            env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
            browser_isolated = self.platform.setup_private_browser_env(env, shim_dir)
            browser_warning: str | None = None
            if not browser_isolated:
                browser_warning = (
                    "No supported private browser detected; your default browser may reuse an "
                    "existing Google session. Pick the intended account carefully."
                )

            _step("env", "done", "Isolated environment prepared")
            if browser_warning:
                _step("browser", "warn", browser_warning)
            _step("auth", "active", "Waiting for Google sign-in in Antigravity")

            exit_code = launch_process(
                executable=agy_exe,
                args=(),
                cwd=work_dir,
                env=env,
                on_spawn=self.recovery_mgr.record_child_pid,
            )

            _step("verify", "active", "Verifying OAuth identity claim")
            captured_tok = self.cred_store.get_global_agy_token()
            if not captured_tok:
                return LoginResult(
                    profile=summary.name,
                    email=None,
                    verified=False,
                    exit_code=exit_code,
                    browser_isolated=browser_isolated,
                    browser_warning=browser_warning,
                    error="No credentials captured during sign-in (cancelled or incomplete).",
                )

            detected_email, id_source = extract_email_claim(captured_tok)
            if not detected_email:
                return LoginResult(
                    profile=summary.name,
                    email=None,
                    verified=False,
                    exit_code=exit_code,
                    browser_isolated=browser_isolated,
                    browser_warning=browser_warning,
                    error="Token returned, but no Google email claim was found.",
                )

            existing_tok = None if force else self.cred_store.get_profile_token(summary.name)
            merged_tok, final_email, status = safe_merge_token(
                captured_tok,
                existing_tok_str=existing_tok,
                bound_email=bound_email,
            )
            if not merged_tok or not final_email:
                return LoginResult(
                    profile=summary.name,
                    email=detected_email,
                    verified=False,
                    exit_code=exit_code,
                    browser_isolated=browser_isolated,
                    identity_source=id_source,
                    browser_warning=browser_warning,
                    error=(
                        f"Account binding rejected ({status}). "
                        f"Run `agyp reset-auth {summary.name}` to clear existing binding."
                    ),
                )

            _step("save", "active", "Persisting profile credentials")
            try:
                self.cred_store.set_profile_token(summary.name, merged_tok)
            except CredentialOperationError as exc:
                return LoginResult(
                    profile=summary.name,
                    email=final_email,
                    verified=False,
                    exit_code=exit_code,
                    browser_isolated=browser_isolated,
                    identity_source=id_source,
                    browser_warning=browser_warning,
                    error=f"Credential verification failed: {exc}",
                )

            self.store.save_meta(
                summary.name,
                email=final_email,
                quota=None if force else summary.meta.get("quota"),
                last_used=datetime.now(timezone.utc).isoformat(),
            )
            self.config_mgr.set_selected_profile(summary.name)
            _step("save", "done", f"Bound to {final_email} ({id_source})")

            return LoginResult(
                profile=summary.name,
                email=final_email,
                verified=True,
                exit_code=exit_code,
                browser_isolated=browser_isolated,
                identity_source=id_source,
                browser_warning=browser_warning,
            )
        finally:
            shutil.rmtree(shim_dir, ignore_errors=True)
            self.lease_registry.release_lease(login_lease)
            try:
                self.recovery_mgr.commit_and_restore()
            except Exception as exc:
                restore_err = exc
            finally:
                lock.release()

            if restore_err is not None:
                raise restore_err
