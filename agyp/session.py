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
from agyp.platform_adapter import PlatformAdapter, launch_process
from agyp.recovery import RecoveryManager
from agyp.store import ConfigManager, ProfileManager, ProfileStore
from agyp.tokens import (
    TOKEN_RELPATHS,
    CredentialOperationError,
    CredentialStore,
    TokenManager,
    extract_email,
    extract_email_claim,
    safe_merge_token,
)

_log = get_logger("session")

StepCallback = Callable[[str, str, str], None]


class AgyNotFoundError(FileNotFoundError):
    """Raised when the Antigravity CLI (`agy`) binary cannot be found."""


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
    ) -> None:
        self.paths = paths
        self.platform = platform
        self.config_mgr = config_mgr
        self.store = store
        self.profile_mgr = profile_mgr
        self.cred_store = cred_store
        self.token_mgr = token_mgr
        self.recovery_mgr = recovery_mgr
        self.lease_registry = SessionLeaseRegistry(self.paths.session_locks_dir)

    def resolve_agy(self) -> Path:
        exe = self.platform.resolve_agy_executable(custom_path=self.config_mgr.get("agy_path"))
        if not exe:
            raise AgyNotFoundError(
                "Error: 'agy' not found in PATH. Install Antigravity or run `agyp doctor` / "
                "`agyp config set agy-path <path>`."
            )
        return exe

    def inside_agy_session(self) -> bool:
        if ".agy_accounts" in str(self.paths.env_home):
            return True
        try:
            self.paths.env_home.resolve().relative_to(self.paths.profiles_dir.resolve())
            return True
        except ValueError:
            return False

    @classmethod
    def _safe_sync_tree(
        cls, src: Path, dst: Path, overwrite_existing: bool = True
    ) -> None:
        """Recursively sync `src` into `dst`, skipping symlinks and unwritable entries safely."""
        if not src.is_dir() or src.is_symlink():
            return
        if dst.is_symlink():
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
                if entry.is_symlink():
                    continue
                dst_entry = dst / entry.name
                if dst_entry.is_symlink():
                    continue

                if entry.is_dir(follow_symlinks=False):
                    cls._safe_sync_tree(
                        Path(entry.path),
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
            try:
                dst_cli.mkdir(parents=True, exist_ok=True)
                for fname in ("jetski_state.pbtxt", "settings.json", "installation_id"):
                    f = src_cli / fname
                    dst_f = dst_cli / fname
                    if dst_f.is_symlink():
                        continue
                    if not overwrite_existing and dst_f.exists():
                        continue
                    if f.is_file() and not f.is_symlink():
                        try:
                            shutil.copy2(f, dst_f)
                        except OSError as exc:
                            _log.debug("Skipping state file '%s': %s", f, exc)
            except OSError as exc:
                _log.debug("Skipping CLI state dir '%s': %s", dst_cli, exc)

            src_cache = src_cli / "cache"
            if src_cache.is_dir():
                cls._safe_sync_tree(
                    src_cache,
                    dst_cli / "cache",
                    overwrite_existing=overwrite_existing,
                )

    def swap_in_unified(self, profile_dir: Path) -> None:
        """Seed missing shared `.gemini` state and swap profile tokens into `env_home`."""
        target_home = self.paths.env_home
        self._sync_gemini_state(profile_dir, target_home, overwrite_existing=False)

        for rel in TOKEN_RELPATHS:
            src = profile_dir / rel
            dst = target_home / rel
            if dst.is_symlink():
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
        """Save updated `.gemini` state and tokens from `env_home` back to `profile_dir`."""
        target_home = self.paths.env_home
        self._sync_gemini_state(target_home, profile_dir, overwrite_existing=True)

        for rel in TOKEN_RELPATHS:
            src = target_home / rel
            dst = profile_dir / rel
            if dst.is_symlink():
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

    def launch_profile(
        self,
        profile_name: str,
        args: Sequence[str] = (),
        mode: str | None = None,
        cwd: Path | None = None,
        allow_create: bool = True,
    ) -> tuple[int, list[str]]:
        """Launch `agy` under `profile_name`, returning `(exit_code, duplicate_profiles)`.

        - `isolated` mode uses per-profile file token storage (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`),
          so ANY profile (same or different) can run concurrently in any number of terminals.
        - `unified` mode shares `~/.gemini` + global keyring, allowing multiple terminals for the
          SAME profile and blocking only conflicting DIFFERENT profiles in `unified`/`login` mode.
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
        launch_mode = mode or cfg.get("default_mode", "isolated")
        sync_interval = float(cfg.get("auto_sync_interval", 3.0))
        work_dir = cwd or Path.cwd()
        profile_dir = summary.profile_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        self.token_mgr.migrate_old_tokens(profile_dir)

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

        if launch_mode != "unified":
            # Isolated mode: per-profile file token storage -> fully parallel across all accounts!
            prof_lock = GlobalAuthLock(
                self.paths.locks_dir / f"prof_{summary.name}.lock",
                profile_name=summary.name,
                phase="transition",
            )
            prof_lock.acquire(timeout=2.0)
            try:
                existing_iso = [
                    s
                    for s in self.lease_registry.list_active_sessions()
                    if s.get("profile") == summary.name and s.get("mode") != "unified"
                ]
                login_same = [s for s in existing_iso if s.get("mode") == "login"]
                if login_same:
                    raise LockAcquisitionError(
                        f"Profile '{summary.name}' is currently signing in "
                        f"(PID {login_same[0].get('pid', '?')}). Wait for login to finish.",
                        holder=login_same[0],
                    )

                profile_tok = self.cred_store.get_profile_token(summary.name)
                fresh = not profile_tok and not self.token_mgr.has_local_token_files(profile_dir)

                if existing_iso and fresh:
                    raise LockAcquisitionError(
                        f"Profile '{summary.name}' is signing in for the first time "
                        f"(PID {existing_iso[0].get('pid', '?')}). Wait for sign-in to complete.",
                        holder=existing_iso[0],
                    )

                if not existing_iso:
                    if profile_tok:
                        tok_email = extract_email(profile_tok)
                        if summary.email and tok_email and tok_email != summary.email.lower():
                            raise RuntimeError(
                                f"Credential identity mismatch for '{summary.name}': "
                                f"token is {tok_email}, expected {summary.email}."
                            )
                        self.token_mgr.seed_local_token_file(profile_dir, profile_tok)
                    self.token_mgr.preseed_agy_slots(profile_dir)

                lease = self.lease_registry.acquire_lease(summary.name, "isolated")
                env = self.platform.build_isolated_env(os.environ, profile_dir)
                env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
                if fresh:
                    self.platform.setup_private_browser_env(env, shim_dir)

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
        else:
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
                    env = dict(os.environ)
                    self.config_mgr.set_selected_profile(summary.name)
                    self.store.save_meta(
                        summary.name, last_used=datetime.now(timezone.utc).isoformat()
                    )
                else:
                    shutil.rmtree(shim_dir, ignore_errors=True)
                    other_p = holder.get("profile", "unknown")
                    pid_s = holder.get("pid", "?")
                    raise LockAcquisitionError(
                        f"Profile '{other_p}' (PID {pid_s}) is currently active in shared mode (~/.gemini). "
                        f"Run `agyp {summary.name}` (isolated mode) to use it concurrently.",
                        holder=holder,
                    ) from exc
            else:
                try:
                    shared_sessions = [
                        s
                        for s in self.lease_registry.list_active_sessions()
                        if s.get("mode") in ("unified", "login")
                    ]
                    diff = [s for s in shared_sessions if s.get("profile") != summary.name]
                    if diff:
                        other_p = diff[0].get("profile", "unknown")
                        pids = ", ".join(str(s.get("pid", "?")) for s in diff)
                        raise LockAcquisitionError(
                            f"Profile '{other_p}' (PID {pids}) is currently active in {diff[0].get('mode')} mode (~/.gemini). "
                            f"Run `agyp {summary.name}` (isolated mode) or press Tab -> Isolated to run both concurrently.",
                            holder=diff[0],
                        )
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
                            self.cred_store.delete_global_agy_token()
                            stale_token = self.cred_store.get_global_agy_token()

                    lease = self.lease_registry.acquire_lease(summary.name, launch_mode)
                    if is_primary:
                        self.swap_in_unified(profile_dir)
                    env = dict(os.environ)

                    if fresh:
                        self.platform.setup_private_browser_env(env, shim_dir)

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

        try:
            def _sync_loop() -> None:
                while not stop_event.is_set():
                    try:
                        bound = self.store.load_meta(summary.name).get("email")
                        if launch_mode != "unified":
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
                if launch_mode == "unified" and not legacy_secondary:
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

            if launch_mode != "unified":
                prof_exit_lock = GlobalAuthLock(
                    self.paths.locks_dir / f"prof_{summary.name}.lock",
                    profile_name=summary.name,
                    phase="transition",
                )
                prof_exit_lock.acquire(timeout=2.0)
                try:
                    remaining_iso = [
                        s
                        for s in self.lease_registry.list_active_sessions()
                        if s.get("profile") == summary.name and s.get("mode") != "unified"
                    ]
                    if launched:
                        if not remaining_iso:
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
