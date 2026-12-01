"""Tests for token parsing, keyring migration, GlobalAuthLock, and RecoveryManager."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agyp.locking import GlobalAuthLock, LockAcquisitionError, SessionLeaseRegistry
from agyp.recovery import RecoveryError
from agyp.tokens import (
    KEYRING_TOKEN_FILE,
    CredentialOperationError,
    _Win32CredBridge,
    extract_email_claim,
    safe_merge_token,
)
from tests.helpers import make_container, make_token_json


def _make_jwt(email: str) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


class TestTokensAndRecovery(unittest.TestCase):
    def test_extract_email_claim_and_safe_merge_token(self) -> None:
        jwt = _make_jwt("jwt.user@example.com")
        tok = json.dumps({"id_token": jwt, "token": {"access_token": "ya29.1"}})
        email, src = extract_email_claim(tok)
        self.assertEqual(email, "jwt.user@example.com")
        self.assertEqual(src, "id_token_jwt_claim")

        old = make_token_json("a@example.com", access_token="ya29.old", refresh_token="1//keep")
        new_without_rt = json.dumps(
            {"id_token_email": "a@example.com", "token": {"access_token": "ya29.new"}}
        )
        merged, final_email, status = safe_merge_token(new_without_rt, old, bound_email="a@example.com")
        self.assertEqual(status, "ok")
        self.assertEqual(final_email, "a@example.com")
        assert merged is not None
        parsed = json.loads(merged)
        self.assertEqual(parsed["token"]["access_token"], "ya29.new")
        self.assertEqual(parsed["token"]["refresh_token"], "1//keep")

        # Reject mismatching email
        wrong = make_token_json("other@example.com")
        m_bad, _, st_bad = safe_merge_token(wrong, old, bound_email="a@example.com")
        self.assertIsNone(m_bad)
        self.assertIn("mismatch", st_bad)

    def test_legacy_keyring_file_migrates_to_os_keyring_and_headless_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Keyring available: migrates legacy file into keyring and removes plaintext file
            container, backend = make_container(root, available=True)
            p = container.profile_mgr.add_profile("p1")
            legacy = p.profile_dir / KEYRING_TOKEN_FILE
            tok = make_token_json("legacy@example.com")
            legacy.write_text(tok, encoding="utf-8")

            loaded = container.cred_store.get_profile_token("p1")
            self.assertEqual(loaded, tok)
            self.assertFalse(legacy.exists())
            self.assertEqual(backend.get_password("agyp.profiles", "profile:p1"), tok)

            # 2. Headless (no keyring): stores in 0600 fallback file
            headless_c, _ = make_container(root / "headless", available=False)
            p2 = headless_c.profile_mgr.add_profile("p2")
            headless_c.cred_store.set_profile_token("p2", tok)
            self.assertTrue((p2.profile_dir / KEYRING_TOKEN_FILE).is_file())
            self.assertEqual(headless_c.cred_store.get_profile_token("p2"), tok)

    def test_global_auth_lock_blocks_concurrent_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / ".locks" / "auth.lock"
            l1 = GlobalAuthLock(lock_file, profile_name="p1")
            l2 = GlobalAuthLock(lock_file, profile_name="p2")
            l1.acquire()
            try:
                with self.assertRaises(LockAcquisitionError) as ctx:
                    l2.acquire()
                self.assertIn("p1", str(ctx.exception))
            finally:
                l1.release()
            l2.acquire()
            l2.release()

    def test_recovery_restores_previous_global_and_respects_live_child_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            container.profile_mgr.add_profile("p1")
            orig = make_token_json("orig@example.com")
            container.cred_store.set_global_agy_token(orig)

            container.recovery_mgr.begin_transaction("p1", "isolated")
            container.recovery_mgr.record_child_pid(424242)
            # Overwrite global slot as active session
            container.cred_store.set_global_agy_token(make_token_json("p1@example.com"))

            tx = container.recovery_mgr.read_active_transaction()
            assert tx is not None
            tx["parent_pid"] = 99999999
            tx["pid"] = 99999999
            container.paths.active_tx_file.write_text(json.dumps(tx), encoding="utf-8")

            # Child PID alive -> recovery skips
            with patch.object(container.platform, "is_pid_running", side_effect=lambda pid: pid == 424242):
                self.assertIsNone(container.recovery_mgr.recover_if_interrupted())
                self.assertTrue(container.paths.active_tx_file.exists())

            # Child PID dead -> recovery restores original global credential
            with patch.object(container.platform, "is_pid_running", return_value=False):
                self.assertEqual(container.recovery_mgr.recover_if_interrupted(), "p1")
                self.assertFalse(container.paths.active_tx_file.exists())
                self.assertEqual(container.cred_store.get_global_agy_token(), orig)

    def test_recovery_fails_loudly_if_backup_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            container.profile_mgr.add_profile("p1")
            container.cred_store.set_global_agy_token(make_token_json("orig@example.com"))
            container.recovery_mgr.begin_transaction("p1", "isolated")
            container.cred_store.clear_tx_global_backup()

            with self.assertRaises(RecoveryError):
                container.recovery_mgr.commit_and_restore()
            self.assertTrue(container.paths.active_tx_file.exists())

    def test_win32_cred_bridge_blob_decoding_and_size_limit(self) -> None:
        valid = '{"id_token_email":"u@example.com","token":{"access_token":"x"}}'
        self.assertEqual(_Win32CredBridge._decode_blob(valid.encode("utf-8")), valid)
        self.assertEqual(_Win32CredBridge._decode_blob(valid.encode("utf-16-le")), valid)
        self.assertIsNone(_Win32CredBridge._decode_blob(b"\xff\xfe\xfd"))

        with patch("agyp.tokens.sys.platform", "win32"):
            oversized = json.dumps({"pad": "x" * 3000})
            with self.assertRaises(CredentialOperationError):
                _Win32CredBridge.set_password("gemini", "antigravity", oversized)

    def test_session_lease_registry_tracks_live_and_cleans_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            container.profile_mgr.add_profile("p1")
            reg = SessionLeaseRegistry(container.paths.session_locks_dir)

            # Orphan stale file (unlocked) should be cleaned up automatically
            container.paths.session_locks_dir.mkdir(parents=True, exist_ok=True)
            orphan = container.paths.session_locks_dir / "sess_999999_deadbeef.lock"
            orphan.write_text("", encoding="utf-8")
            self.assertEqual(reg.list_active_sessions(), [])
            self.assertFalse(orphan.exists())

            lease1 = reg.acquire_lease("p1", "isolated")
            lease2 = reg.acquire_lease("p1", "unified")
            try:
                active = reg.list_active_sessions()
                self.assertEqual(len(active), 2)
                self.assertEqual({a["mode"] for a in active}, {"isolated", "unified"})

                # Recovery skips while any lease is live even if tx parent_pid looks dead
                container.recovery_mgr.begin_transaction("p1", "isolated")
                tx = container.recovery_mgr.read_active_transaction()
                assert tx is not None
                tx["parent_pid"] = 99999999
                tx["pid"] = 99999999
                container.paths.active_tx_file.write_text(json.dumps(tx), encoding="utf-8")
                with patch.object(container.platform, "is_pid_running", return_value=False):
                    self.assertIsNone(container.recovery_mgr.recover_if_interrupted())
                    self.assertTrue(container.paths.active_tx_file.exists())
            finally:
                reg.release_lease(lease2)
                reg.release_lease(lease1)

            with patch.object(container.platform, "is_pid_running", return_value=False):
                self.assertEqual(container.recovery_mgr.recover_if_interrupted(), "p1")
                self.assertFalse(container.paths.active_tx_file.exists())


if __name__ == "__main__":
    unittest.main()
