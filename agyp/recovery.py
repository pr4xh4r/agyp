"""Transaction journal and crash recovery for global `gemini:antigravity` credential swaps."""

from __future__ import annotations

import json
import os
import time
from typing import Any

from agyp.locking import GlobalAuthLock, LockAcquisitionError, SessionLeaseRegistry
from agyp.logging_utils import get_logger
from agyp.paths import AppPaths
from agyp.permissions import atomic_write_json
from agyp.platform_adapter import PlatformAdapter
from agyp.store import ProfileStore
from agyp.tokens import CredentialStore, TokenManager

_log = get_logger("recovery")


class RecoveryError(RuntimeError):
    """Raised when restoring or verifying the pre-session global credential fails."""


class RecoveryManager:
    """Snapshots global `gemini:antigravity` before sessions and recovers after crashes."""

    def __init__(
        self,
        paths: AppPaths,
        cred_store: CredentialStore,
        store: ProfileStore,
        token_mgr: TokenManager,
        platform: PlatformAdapter,
    ) -> None:
        self.paths = paths
        self.cred_store = cred_store
        self.store = store
        self.token_mgr = token_mgr
        self.platform = platform

    def read_active_transaction(self) -> dict[str, Any] | None:
        if not self.paths.active_tx_file.is_file():
            return None
        try:
            data = json.loads(self.paths.active_tx_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def begin_transaction(self, profile_name: str, mode: str) -> None:
        self.paths.ensure_base_dirs()
        prev_global = self.cred_store.get_global_agy_token()
        if prev_global:
            self.cred_store.save_tx_global_backup(prev_global)
        else:
            self.cred_store.clear_tx_global_backup()

        pid = os.getpid()
        tx = {
            "profile": profile_name,
            "mode": mode,
            "pid": pid,
            "parent_pid": pid,
            "child_pid": None,
            "had_previous_global": bool(prev_global),
            "started_at": time.time(),
        }
        atomic_write_json(self.paths.active_tx_file, tx, restrict=True)

    def record_child_pid(self, child_pid: int) -> None:
        tx = self.read_active_transaction()
        if tx is None:
            return
        tx["child_pid"] = child_pid
        atomic_write_json(self.paths.active_tx_file, tx, restrict=True)

    def update_active_tx_pids(self, parent_pid: int, child_pid: int | None = None) -> None:
        tx = self.read_active_transaction()
        if tx is None:
            return
        tx["pid"] = parent_pid
        tx["parent_pid"] = parent_pid
        tx["child_pid"] = child_pid
        atomic_write_json(self.paths.active_tx_file, tx, restrict=True)

    def commit_and_restore(self) -> None:
        """Restore previous global `gemini:antigravity` token and verify before clearing journal."""
        tx = self.read_active_transaction()
        if tx is None:
            return

        if tx.get("had_previous_global"):
            prev = self.cred_store.get_tx_global_backup()
            if not prev:
                _log.error("Transaction backup missing for expected previous global credential.")
                raise RecoveryError(
                    "Expected previous global credential backup is missing. "
                    "Transaction journal preserved for safety."
                )
            try:
                self.cred_store.set_global_agy_token(prev)
                read_back = self.cred_store.get_global_agy_token()
                if read_back != prev:
                    raise RecoveryError("Read-back verification failed after restoring global credential.")
            except RecoveryError:
                raise
            except Exception as exc:
                _log.error("Failed to restore previous global credential: %s", exc)
                raise RecoveryError(
                    "Failed to restore previous global Antigravity credential. "
                    "Backup and journal were preserved for automatic recovery."
                ) from exc
        else:
            deleted = self.cred_store.delete_global_agy_token()
            remaining = self.cred_store.get_global_agy_token()
            if not deleted or remaining is not None:
                _log.error("Failed to delete temporary global Antigravity credential.")
                raise RecoveryError(
                    "Failed to remove temporary global Antigravity credential. "
                    "Transaction journal preserved for automatic recovery."
                )

        self.cred_store.clear_tx_global_backup()
        if self.paths.active_tx_file.is_file():
            try:
                self.paths.active_tx_file.unlink()
            except OSError:
                pass

    def recover_if_interrupted(self) -> str | None:
        """Recover from an interrupted session if no active sessions or PIDs remain."""
        self._recover_legacy_last_active()

        tx = self.read_active_transaction()
        if not tx:
            return None

        leases = SessionLeaseRegistry(self.paths.session_locks_dir)
        if any(s.get("mode") in ("unified", "login") for s in leases.list_active_sessions()):
            return None

        parent_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
        child_pid = int(tx.get("child_pid") or 0)
        if (parent_pid and self.platform.is_pid_running(parent_pid)) or (
            child_pid and self.platform.is_pid_running(child_pid)
        ):
            return None

        lock = GlobalAuthLock(self.paths.auth_lock_file, profile_name="recovery", phase="transition")
        try:
            lock.acquire()
        except LockAcquisitionError:
            return None

        try:
            if any(s.get("mode") in ("unified", "login") for s in leases.list_active_sessions()):
                return None
            tx = self.read_active_transaction()
            if not tx:
                return None
            parent_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
            child_pid = int(tx.get("child_pid") or 0)
            if (parent_pid and self.platform.is_pid_running(parent_pid)) or (
                child_pid and self.platform.is_pid_running(child_pid)
            ):
                return None

            profile_name = tx.get("profile")
            if isinstance(profile_name, str) and self.store.exists(profile_name):
                meta = self.store.load_meta(profile_name)
                has_cred = bool(self.cred_store.get_profile_token(profile_name))
                if has_cred or meta.get("email"):
                    try:
                        _, email, _ = self.token_mgr.sync_global_keyring_to_profile(
                            profile_name, bound_email=meta.get("email")
                        )
                        if email:
                            self.store.save_meta(profile_name, email=email)
                    except Exception as exc:
                        _log.warning("Recovery sync failed for '%s': %s", profile_name, exc)

            self.commit_and_restore()
            _log.info("Recovered interrupted transaction for profile '%s'.", profile_name)
            return profile_name if isinstance(profile_name, str) else None
        finally:
            lock.release()

    def _recover_legacy_last_active(self) -> None:
        """Recover from legacy v1.6.x `.last_active` crash marker if present."""
        laf = self.paths.last_active_file
        if not laf.is_file():
            return
        try:
            content = laf.read_text(encoding="utf-8").strip()
            last_p: str | None = None
            pid: int | None = None
            if content.startswith("{"):
                d = json.loads(content)
                last_p = d.get("profile")
                pid = d.get("pid")
            else:
                last_p = content

            if pid and self.platform.is_pid_running(int(pid)):
                return

            if last_p and self.store.exists(last_p):
                meta = self.store.load_meta(last_p)
                if self.cred_store.get_profile_token(last_p) or meta.get("email"):
                    self.token_mgr.sync_global_keyring_to_profile(
                        last_p, bound_email=meta.get("email")
                    )
            laf.unlink()
        except Exception:
            pass
