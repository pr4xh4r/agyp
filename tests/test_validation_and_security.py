"""Tests for profile validation, path safety, secret redaction, and zip backup/restore."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path

from agyp.commands import cmd_backup, cmd_restore
from agyp.logging_utils import redact_secrets
from agyp.permissions import atomic_write_json
from agyp.validation import ValidationError, ensure_within_directory, validate_profile_name
from tests.helpers import make_container, make_token_json


class TestValidationAndSecurity(unittest.TestCase):
    def test_valid_and_invalid_profile_names(self) -> None:
        self.assertEqual(validate_profile_name("  work-1_dev "), "work-1_dev")
        self.assertEqual(validate_profile_name("client space"), "client space")

        for bad in (
            "",
            "   ",
            "../evil",
            "a/b",
            "a\\b",
            ".hidden",
            "trailing.",
            "a" * 65,
            "con",
            "NUL",
            "aux",
            "COM1",
            "lpt9",
            "bad@name",
            "-rf",
            "--refresh",
            "-",
        ):
            with self.assertRaises(ValidationError, msg=f"Should reject {bad!r}"):
                validate_profile_name(bad)

    def test_ensure_within_directory_blocks_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            base.mkdir()
            self.assertEqual(
                ensure_within_directory(base, base / "child"),
                (base / "child").resolve(),
            )
            with self.assertRaises(ValidationError):
                ensure_within_directory(base, base)
            with self.assertRaises(ValidationError):
                ensure_within_directory(base, Path(td) / "base_sibling")
            with self.assertRaises(ValidationError):
                ensure_within_directory(base, base / ".." / "escape")

    def test_secret_redaction_patterns(self) -> None:
        raw = (
            'Authorization: Bearer ya29.supersecret123 '
            '{"access_token":"ya29.abc","refresh_token":"1//xyz999","id_token":"eyJ.a.b"} '
            'client=GOCSPX-AbCdEfGhIjKlMnOpQrStUvWxYz12'
        )
        redacted = redact_secrets(raw)
        self.assertNotIn("ya29.supersecret123", redacted)
        self.assertNotIn("ya29.abc", redacted)
        self.assertNotIn("1//xyz999", redacted)
        self.assertNotIn("eyJ.a.b", redacted)
        self.assertNotIn("GOCSPX-AbCdEfGhIjKlMnOpQrStUvWxYz12", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_atomic_write_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "secret.json"
            atomic_write_json(target, {"ok": True}, restrict=True)
            self.assertTrue(target.is_file())
            if os.name != "nt":
                mode = stat.S_IMODE(target.stat().st_mode)
                self.assertEqual(mode, 0o600)

    def test_backup_excludes_tokens_and_restore_blocks_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            p = container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))

            cfg_file = p.profile_dir / ".gemini" / "config" / "settings.json"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text('{"theme":"dark"}', encoding="utf-8")

            tok_file = p.profile_dir / ".gemini" / "oauth_creds.json"
            tok_file.write_text('{"secret":"leak"}', encoding="utf-8")

            self.assertEqual(cmd_backup(container, "p1", no_color=True), 0)
            archives = list(container.paths.backups_dir.glob("p1-*.zip"))
            self.assertEqual(len(archives), 1)
            with zipfile.ZipFile(archives[0], "r") as zf:
                names = zf.namelist()
            self.assertTrue(any("settings.json" in n for n in names))
            self.assertFalse(any("oauth_creds.json" in n for n in names))

            # Zip slip archive must be rejected
            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../outside.txt", "pwned")
            self.assertEqual(cmd_restore(container, "p1", archive=evil_zip, no_color=True), 1)
            self.assertFalse((root / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
