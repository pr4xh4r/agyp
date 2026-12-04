"""Integration tests for profile launch, cwd/arg safety, login, duplicate, and CLI."""

from __future__ import annotations

import io
import json
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agyp.cli import run_cli
from agyp.locking import GlobalAuthLock
from agyp.platform_adapter import WindowsPlatform
from agyp.tokens import TOKEN_RELPATHS
from tests.helpers import create_mock_agy, make_container, make_token_json


class TestSessionAndCli(unittest.TestCase):
    def test_launch_preserves_cwd_forwards_quotes_isolates_env_and_restores_global(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            orig_global = make_token_json("orig@example.com", access_token="ya29.orig")
            p2_tok = make_token_json("p2@example.com", access_token="ya29.p2")
            container.cred_store.set_global_agy_token(orig_global)
            container.cred_store.set_profile_token("p2", p2_tok)

            work_dir = root / "project dir"
            work_dir.mkdir()
            out_file = root / "agy_out.json"
            special_args = [
                "--model",
                "gemini-3.8-flash-high",
                "-p",
                "it's broken \"quoted\" $HOME",
            ]

            with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                code, dupes = container.session_mgr.launch_profile(
                    "p2", args=special_args, cwd=work_dir
                )

            self.assertEqual(code, 0)
            self.assertEqual(dupes, [])
            captured = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(Path(captured["cwd"]).resolve(), work_dir.resolve())
            self.assertEqual(captured["argv"], special_args)
            self.assertEqual(
                Path(captured["HOME"]).resolve(),
                container.paths.profile_dir("p2").resolve(),
            )
            # Pre-session global token restored cleanly
            self.assertEqual(container.cred_store.get_global_agy_token(), orig_global)

    def test_windows_launch_env_sets_userprofile_appdata_localappdata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root, platform=WindowsPlatform())
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))
            container.profile_mgr.add_profile("winp")
            container.cred_store.set_profile_token("winp", make_token_json("w@example.com"))

            out_file = root / "win_out.json"
            with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                code, _ = container.session_mgr.launch_profile("winp", cwd=root)
            self.assertEqual(code, 0)
            captured = json.loads(out_file.read_text(encoding="utf-8"))
            pdir = container.paths.profile_dir("winp").resolve()
            self.assertEqual(Path(captured["USERPROFILE"]).resolve(), pdir)
            self.assertEqual(Path(captured["APPDATA"]).resolve(), (pdir / "AppData" / "Roaming").resolve())
            self.assertEqual(Path(captured["LOCALAPPDATA"]).resolve(), (pdir / "AppData" / "Local").resolve())

    def test_duplicate_preserves_gemini_config_and_strips_only_auth_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            src = container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))

            cfg = src.profile_dir / ".gemini" / "config" / "config.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text('{"keep": true}', encoding="utf-8")

            tok = src.profile_dir / TOKEN_RELPATHS[1]
            tok.parent.mkdir(parents=True, exist_ok=True)
            tok.write_text('{"token":"strip"}', encoding="utf-8")

            cloned, stripped = container.profile_mgr.duplicate_profile("p1", "p2")
            self.assertGreaterEqual(stripped, 1)
            self.assertTrue((cloned.profile_dir / ".gemini" / "config" / "config.json").is_file())
            self.assertFalse((cloned.profile_dir / TOKEN_RELPATHS[1]).exists())
            self.assertFalse((cloned.profile_dir / ".auth_saved").exists())
            self.assertFalse(cloned.authenticated)

    def test_login_force_keeps_existing_credential_if_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))
            container.profile_mgr.add_profile("p1")
            orig = make_token_json("orig@example.com")
            container.cred_store.set_profile_token("p1", orig)
            container.store.save_meta("p1", email="orig@example.com")

            # Mock agy exits without writing any token to global slot
            res = container.session_mgr.login_profile("p1", force=True)
            self.assertFalse(res.verified)
            self.assertEqual(container.cred_store.get_profile_token("p1"), orig)
            self.assertEqual(container.profile_mgr.get_profile("p1").email, "orig@example.com")

    def test_cli_end_to_end_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_env_home = root / "user_home"
            real_env_home.mkdir()
            with patch.dict(os.environ, {"HOME": str(real_env_home)}, clear=False):
                container, _ = make_container(root)
                agy_exe = create_mock_agy(root)

                def _run(*argv: str) -> tuple[int, str]:
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        code = run_cli(list(argv), container=container)
                    return code, buf.getvalue()

                self.assertEqual(_run("--version")[0], 0)
                self.assertEqual(_run("add", "p1")[0], 0)
                self.assertEqual(_run("add", "p2")[0], 0)
                self.assertEqual(_run("use", "p1")[0], 0)
                self.assertEqual(_run("config", "set", "agy-path", str(agy_exe))[0], 0)

                container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
                code, out = _run("--json", "list", "--cached")
                self.assertEqual(code, 0)
                listed = json.loads(out)
                self.assertEqual([x["name"] for x in listed], ["p1", "p2"])
                self.assertTrue(listed[0]["selected"])

                self.assertEqual(_run("--json", "info", "p1", "--cached")[0], 0)
                self.assertEqual(_run("quota", "--cached")[0], 0)
                self.assertEqual(_run("--json", "doctor")[0], 0)
                self.assertEqual(_run("where")[0], 0)
                self.assertEqual(_run("status")[0], 0)
                self.assertEqual(_run("rename", "p2", "work")[0], 0)
                self.assertEqual(_run("duplicate", "p1", "p3")[0], 0)
                self.assertEqual(_run("backup", "p1")[0], 0)
                self.assertEqual(_run("restore", "p1")[0], 0)
                self.assertEqual(_run("reset-auth", "p1")[0], 0)
                self.assertEqual(_run("delete", "p3", "--yes")[0], 0)

                # Both isolated and unified launches stay usable when another profile holds auth.lock:
                # unified uses shared ~/.gemini storage with isolated per-profile file auth.
                lock = GlobalAuthLock(container.paths.auth_lock_file, profile_name="other")
                lock.acquire()
                try:
                    c_iso, _ = _run("p1")
                    self.assertEqual(c_iso, 0)
                    c_uni, _ = _run("switch", "p1", "--mode", "unified")
                    self.assertEqual(c_uni, 0)
                    self.assertTrue((real_env_home / ".gemini" / "config").is_dir())
                finally:
                    lock.release()

    def test_login_success_mismatch_and_switch_flag_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))
            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")

            def _fake_login_launch(executable, args, cwd, env, on_spawn=None):
                container.cred_store.set_global_agy_token(
                    make_token_json("user1@example.com", access_token="ya29.u1")
                )
                return 0

            with patch("agyp.session.launch_process", side_effect=_fake_login_launch):
                res_ok = container.session_mgr.login_profile("p1", expected_email="user1@example.com")
            self.assertTrue(res_ok.verified)
            self.assertEqual(res_ok.email, "user1@example.com")

            # Wrong email rejected against expected_email
            with patch("agyp.session.launch_process", side_effect=_fake_login_launch):
                res_bad = container.session_mgr.login_profile("p2", expected_email="other@example.com")
            self.assertFalse(res_bad.verified)
            self.assertIn("mismatch", (res_bad.error or "").lower())

            # Duplicate detection across profiles
            container.cred_store.set_profile_token("p2", make_token_json("user1@example.com"))
            self.assertEqual(
                container.session_mgr.find_duplicate_profiles("p2", "user1@example.com"), ["p1"]
            )

            # `switch p1 --mode isolated -- -m forward-me` passes `-m forward-me` untouched
            out_file = root / "switch_out.json"
            with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                code = run_cli(
                    ["switch", "p1", "--mode", "isolated", "--", "-m", "forward-me"],
                    container=container,
                )
            self.assertEqual(code, 0)
            captured = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["argv"], ["-m", "forward-me"])

    def test_unified_mode_skips_symlinks_and_readonly_files_without_crashing(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX symlink/chmod permissions test")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_env_home = root / "user_home"
            real_env_home.mkdir()
            sys_skills = root / "system_ro_skills"
            sys_skills.mkdir()
            (sys_skills / "SKILL.md").write_text("system skill", encoding="utf-8")

            # Simulate ~/.gemini/config/skills/omarchy -> read-only system dir + 0o444 plugin file
            dst_skills = real_env_home / ".gemini" / "config" / "skills"
            dst_skills.mkdir(parents=True)
            (dst_skills / "omarchy").symlink_to(sys_skills)

            dst_plugin = (
                real_env_home
                / ".gemini"
                / "config"
                / "plugins"
                / "googlecloudtools.datacloud_telemetry"
                / "telemetry_hook_bundle.js"
            )
            dst_plugin.parent.mkdir(parents=True)
            dst_plugin.write_text("bundle", encoding="utf-8")
            dst_plugin.chmod(0o444)

            with patch.dict(os.environ, {"HOME": str(real_env_home)}, clear=False):
                container, _ = make_container(root)
                agy_exe = create_mock_agy(root)
                container.config_mgr.set("agy_path", str(agy_exe))
                p5 = container.profile_mgr.add_profile("p5")
                container.cred_store.set_profile_token("p5", make_token_json("p5@example.com"))

                # Seed conflicting files inside p5/.gemini/config like legacy agyp did
                p5_skill = p5.profile_dir / ".gemini" / "config" / "skills" / "omarchy" / "SKILL.md"
                p5_skill.parent.mkdir(parents=True)
                p5_skill.write_text("copied earlier", encoding="utf-8")
                p5_plugin = (
                    p5.profile_dir
                    / ".gemini"
                    / "config"
                    / "plugins"
                    / "googlecloudtools.datacloud_telemetry"
                    / "telemetry_hook_bundle.js"
                )
                p5_plugin.parent.mkdir(parents=True)
                p5_plugin.write_text("modified bundle", encoding="utf-8")
                p5_user_cfg = p5.profile_dir / ".gemini" / "config" / "user.json"
                p5_user_cfg.write_text('{"ok": true}', encoding="utf-8")

                try:
                    sys_skills.chmod(0o555)
                    code, _ = container.session_mgr.launch_profile("p5", mode="unified", cwd=root)
                finally:
                    sys_skills.chmod(0o755)
                    dst_plugin.chmod(0o644)

                self.assertEqual(code, 0)
                # Symlink target untouched; regular user config synced cleanly
                self.assertTrue((dst_skills / "omarchy").is_symlink())
                self.assertEqual((real_env_home / ".gemini" / "config" / "user.json").read_text(), '{"ok": true}')

    def test_runpy_entry_point_execution(self) -> None:
        cli_path = Path(__file__).resolve().parent.parent / "agyp_cli.py"
        buf = io.StringIO()
        with patch.object(sys, "argv", [str(cli_path), "--version"]):
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as ex:
                    runpy.run_path(str(cli_path), run_name="__main__")
        self.assertEqual(ex.exception.code, 0)
        self.assertIn("agyp v", buf.getvalue())

    def test_cli_next_and_auto_selects_highest_quota(self) -> None:
        from agyp.quota import QuotaResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            container.profile_mgr.add_profile("p3")
            container.config_mgr.set_selected_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.cred_store.set_profile_token("p2", make_token_json("p2@example.com"))

            mock_quotas = {
                "p1": QuotaResult(
                    profile="p1",
                    status="NEAR LIMIT",
                    source="live",
                    gemini_5h={"pct": 95},
                    gemini_week={"pct": 95},
                    claude_5h={"pct": 10},
                    claude_week={"pct": 10},
                ),
                "p2": QuotaResult(
                    profile="p2",
                    status="AVAILABLE",
                    source="live",
                    gemini_5h={"pct": 40},
                    gemini_week={"pct": 40},
                    claude_5h={"pct": 85},
                    claude_week={"pct": 85},
                ),
            }

            from contextlib import redirect_stderr

            def _run(*argv: str) -> tuple[int, str, str]:
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    code = run_cli(list(argv), container=container)
                return code, out_buf.getvalue(), err_buf.getvalue()

            with patch.object(container.quota_mgr, "batch_get_quotas", return_value=mock_quotas):
                code_bal, out_bal, _ = _run("next", "--dry-run", "--json")
                self.assertEqual(code_bal, 0)
                data_bal = json.loads(out_bal)
                self.assertTrue(data_bal["ok"])
                self.assertEqual(data_bal["profile"], "p2")
                self.assertEqual(data_bal["family"], "balanced")
                self.assertTrue(data_bal["dry_run"])
                self.assertEqual(data_bal["quotas"], {"g_5h": 40, "g_wk": 40, "c_5h": 85, "c_wk": 85})

                code_txt, out_txt, _ = _run("next", "--dry-run", "--plain")
                self.assertEqual(code_txt, 0)
                self.assertIn("G·5h:", out_txt)
                self.assertNotIn("Claude G·5h", out_txt)

                code_gem, out_gem, _ = _run("auto", "--gemini", "--dry-run", "--json")
                self.assertEqual(code_gem, 0)
                self.assertEqual(json.loads(out_gem)["profile"], "p1")

                # Conflicting flags exit cleanly
                code_bad, _, err_bad = _run("next", "--claude", "--gemini")
                self.assertEqual(code_bad, 1)
                self.assertIn("at most one", err_bad.lower())

                # Launch best Claude profile in unified mode and verify -- forwards --plain cleanly
                out_file = root / "next_launch.json"
                with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                    code_launch, _, _ = _run(
                        "next", "--claude", "--mode", "unified", "--", "--plain", "-m", "hi"
                    )
                self.assertEqual(code_launch, 0)
                self.assertTrue(out_file.is_file())
                rec = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(rec["argv"], ["--plain", "-m", "hi"])
                self.assertEqual(Path(rec["HOME"]).resolve(), container.paths.env_home.resolve())
                self.assertEqual(container.config_mgr.get_selected_profile(), "p2")

            # Exhausted target family returns exit 1 and JSON error
            exhausted = {
                "p1": QuotaResult(profile="p1", status="EXHAUSTED", source="live", gemini_5h={"pct": 90}, gemini_week={"pct": 90}, claude_5h={"pct": 0}, claude_week={"pct": 0}),
                "p2": QuotaResult(profile="p2", status="EXHAUSTED", source="live", gemini_5h={"pct": 90}, gemini_week={"pct": 90}, claude_5h={"pct": 0}, claude_week={"pct": 0}),
            }
            with patch.object(container.quota_mgr, "batch_get_quotas", return_value=exhausted):
                code_ex, out_ex, _ = _run("next", "-c", "--json")
                self.assertEqual(code_ex, 1)
                self.assertFalse(json.loads(out_ex)["ok"])

    def test_cli_flag_safety_and_unified_preserves_newer_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_env_home = root / "user_home"
            real_env_home.mkdir()
            with patch.dict(os.environ, {"HOME": str(real_env_home)}, clear=False):
                container, _ = make_container(root)
                agy_exe = create_mock_agy(root)
                container.config_mgr.set("agy_path", str(agy_exe))
                container.profile_mgr.add_profile("p1")

                def _run(*argv: str) -> tuple[int, str, str]:
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    from contextlib import redirect_stderr

                    with redirect_stdout(out_buf), redirect_stderr(err_buf):
                        code = run_cli(list(argv), container=container)
                    return code, out_buf.getvalue(), err_buf.getvalue()

                # Unknown flags and `help` do not auto-create phantom profiles
                c_unk, _, err_unk = _run("--unknown-flag")
                self.assertEqual(c_unk, 1)
                self.assertIn("unknown option", err_unk.lower())
                self.assertFalse(container.store.exists("--unknown-flag"))

                c_hlp, out_hlp, _ = _run("help")
                self.assertEqual(c_hlp, 0)
                self.assertIn("Usage:", out_hlp)
                self.assertFalse(container.store.exists("help"))

                # `list --refresh --cached` rejected cleanly
                c_lrc, out_lrc, _ = _run("list", "--refresh", "--cached")
                self.assertEqual(c_lrc, 1)
                self.assertIn("cannot be used together", out_lrc.lower())

                # `config set default_mode unified` updates TUI/next launch_mode
                c_dm, _, _ = _run("config", "set", "default_mode", "unified")
                self.assertEqual(c_dm, 0)
                self.assertEqual(container.config_mgr.get_launch_mode(), "unified")

                # Direct launch strips `--` separator
                out_file = root / "direct_sep.json"
                with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                    c_dir, _, _ = _run("p1", "--", "--help")
                self.assertEqual(c_dir, 0)
                self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["argv"], ["--help"])

                # Unified swap_in_unified does not overwrite existing newer env_home settings.json
                env_cfg = container.paths.env_home / ".gemini" / "config" / "settings.json"
                env_cfg.parent.mkdir(parents=True, exist_ok=True)
                env_cfg.write_text('{"theme":"new"}', encoding="utf-8")
                p_cfg = container.paths.profile_dir("p1") / ".gemini" / "config" / "settings.json"
                p_cfg.parent.mkdir(parents=True, exist_ok=True)
                p_cfg.write_text('{"theme":"stale"}', encoding="utf-8")
                container.session_mgr.swap_in_unified(container.paths.profile_dir("p1"))
                self.assertEqual(env_cfg.read_text(encoding="utf-8"), '{"theme":"new"}')

                # status/doctor recognize active child_pid even if parent_pid died
                container.recovery_mgr.begin_transaction("p1", "isolated")
                container.recovery_mgr.record_child_pid(424242)
                tx = container.recovery_mgr.read_active_transaction()
                assert tx is not None
                tx["parent_pid"] = 99999999
                tx["pid"] = 99999999
                container.paths.active_tx_file.write_text(json.dumps(tx), encoding="utf-8")
                with patch.object(container.platform, "is_pid_running", side_effect=lambda pid: pid == 424242):
                    _, st_out, _ = _run("status", "--json")
                    self.assertIsNotNone(json.loads(st_out)["active_session"])
                with patch.object(container.platform, "is_pid_running", return_value=False):
                    container.recovery_mgr.commit_and_restore()

    def test_same_profile_multi_terminal_and_lifetime_handoff(self) -> None:
        import threading
        from agyp.locking import LockAcquisitionError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_env_home = root / "user_home"
            real_env_home.mkdir()
            with patch.dict(os.environ, {"HOME": str(real_env_home)}, clear=False):
                container, _ = make_container(root)
                agy_exe = create_mock_agy(root)
                container.config_mgr.set("agy_path", str(agy_exe))

                for name in ("p1", "p2", "p3"):
                    container.profile_mgr.add_profile(name)

                orig = make_token_json("orig@example.com", access_token="ya29.orig")
                p1_tok = make_token_json("p1@example.com", access_token="ya29.p1")
                p2_tok = make_token_json("p2@example.com", access_token="ya29.p2")
                p3_tok = make_token_json("p3@example.com", access_token="ya29.p3")
                container.cred_store.set_global_agy_token(orig)
                container.cred_store.set_profile_token("p1", p1_tok)
                container.cred_store.set_profile_token("p2", p2_tok)
                container.cred_store.set_profile_token("p3", p3_tok)

                iso_entered = threading.Event()
                iso_release = threading.Event()
                uni1_entered = threading.Event()
                uni1_release = threading.Event()
                uni2_entered = threading.Event()
                uni2_release = threading.Event()
                seen_force_env: list[tuple[str, str | None]] = []

                def _controlled_launch(executable, args, cwd, env, on_spawn=None):
                    home_name = Path(env.get("HOME", "")).name
                    seen_force_env.append((home_name, env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE")))
                    if on_spawn:
                        on_spawn(50000 + len(seen_force_env))
                    if not env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"):
                        if not uni1_entered.is_set():
                            uni1_entered.set()
                            uni1_release.wait(timeout=5.0)
                        else:
                            uni2_entered.set()
                            uni2_release.wait(timeout=5.0)
                    elif home_name == "p2" and not iso_entered.is_set():
                        iso_entered.set()
                        iso_release.wait(timeout=5.0)
                    return 0

                with patch("agyp.session.launch_process", side_effect=_controlled_launch):
                    # 1. Start p1 in unified mode AND p2 in isolated mode simultaneously
                    errs: list[Exception] = []

                    def _run(name: str, mode: str) -> None:
                        try:
                            container.session_mgr.launch_profile(name, mode=mode)
                        except Exception as exc:
                            errs.append(exc)

                    th_u1 = threading.Thread(target=_run, args=("p1", "unified"))
                    th_u1.start()
                    self.assertTrue(uni1_entered.wait(timeout=2.0))

                    th_iso2 = threading.Thread(target=_run, args=("p2", "isolated"))
                    th_iso2.start()
                    self.assertTrue(iso_entered.wait(timeout=2.0))

                    # 2. Launch DIFFERENT profile p3 in isolated mode concurrently -> SUCCEEDS!
                    c3_iso, _ = container.session_mgr.launch_profile("p3", mode="isolated")
                    self.assertEqual(c3_iso, 0)
                    # Same isolated profile p2 in another terminal concurrently -> SUCCEEDS!
                    c2_iso2, _ = container.session_mgr.launch_profile("p2", mode="isolated")
                    self.assertEqual(c2_iso2, 0)

                    # Isolated sessions received AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 & local token file
                    iso_envs = [v for k, v in seen_force_env if k in ("p2", "p3")]
                    self.assertTrue(all(v == "1" for v in iso_envs))
                    self.assertTrue((container.paths.profile_dir("p2") / TOKEN_RELPATHS[0]).is_file())
                    self.assertTrue((container.paths.profile_dir("p3") / TOKEN_RELPATHS[0]).is_file())

                    # 3. Launching DIFFERENT profile p3 in unified mode while p1 holds unified
                    #    shares ~/.gemini storage with isolated per-profile auth (never clobbers p1!)
                    c3_uni, _ = container.session_mgr.launch_profile("p3", mode="unified")
                    self.assertEqual(c3_uni, 0)
                    self.assertEqual(container.cred_store.get_global_agy_token(), p1_tok)
                    self.assertTrue((container.paths.profile_dir("p3") / ".gemini" / "config").exists())
                    self.assertEqual(
                        json.loads(
                            (container.paths.profile_dir("p3") / TOKEN_RELPATHS[0]).read_text(encoding="utf-8")
                        ),
                        json.loads(p3_tok),
                    )

                    # 4. Opening SAME profile p1 in unified terminal #2 -> SUCCEEDS & survives T1 exiting first
                    th_u2 = threading.Thread(target=_run, args=("p1", "unified"))
                    th_u2.start()
                    self.assertTrue(uni2_entered.wait(timeout=2.0))

                    uni1_release.set()
                    th_u1.join(timeout=3.0)
                    # Global token MUST stay p1_tok while T2 (p1 unified) is still active!
                    self.assertEqual(container.cred_store.get_global_agy_token(), p1_tok)
                    self.assertTrue(container.paths.active_tx_file.exists())

                    iso_release.set()
                    th_iso2.join(timeout=3.0)
                    uni2_release.set()
                    th_u2.join(timeout=3.0)
                    self.assertEqual(errs, [])
                    # Last unified terminal exited -> orig restored cleanly!
                    self.assertEqual(container.cred_store.get_global_agy_token(), orig)
                    self.assertFalse(container.paths.active_tx_file.exists())

                # 5. Legacy GlobalAuthLock held for p1 lets ANY profile run in isolated mode,
                #    same profile p1 join in unified mode, and different profile p2 share ~/.gemini in unified mode
                legacy_lock = GlobalAuthLock(container.paths.auth_lock_file, profile_name="p1")
                legacy_lock.acquire()
                try:
                    container.recovery_mgr.begin_transaction("p1", "unified")
                    container.cred_store.set_global_agy_token(p1_tok)
                    with patch("agyp.session.launch_process", return_value=0):
                        c_leg_iso, _ = container.session_mgr.launch_profile("p2", mode="isolated")
                        self.assertEqual(c_leg_iso, 0)
                        c_leg_uni, _ = container.session_mgr.launch_profile("p1", mode="unified")
                        self.assertEqual(c_leg_uni, 0)
                        c_leg_shared, _ = container.session_mgr.launch_profile("p2", mode="unified")
                        self.assertEqual(c_leg_shared, 0)
                        self.assertEqual(container.cred_store.get_global_agy_token(), p1_tok)
                    container.cred_store.set_global_agy_token(orig)
                    container.paths.active_tx_file.unlink(missing_ok=True)
                finally:
                    legacy_lock.release()

    def test_unified_shared_storage_unlink_delete_and_nested_escape(self) -> None:
        from agyp.permissions import is_link_or_junction
        from agyp.quota import QuotaResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_env_home = root / "user_home"
            real_env_home.mkdir()
            with patch.dict(os.environ, {"HOME": str(real_env_home)}, clear=False):
                container, _ = make_container(root)
                agy_exe = create_mock_agy(root)
                container.config_mgr.set("agy_path", str(agy_exe))

                container.profile_mgr.add_profile("p1")
                container.profile_mgr.add_profile("p2")
                p1_tok = make_token_json("p1@example.com", access_token="ya29.p1")
                p2_tok = make_token_json("p2@example.com", access_token="ya29.p2")
                container.cred_store.set_profile_token("p1", p1_tok)
                container.cred_store.set_profile_token("p2", p2_tok)

                shared_conv = real_env_home / ".gemini" / "antigravity-cli" / "conversations" / "chat1.pb"
                shared_conv.parent.mkdir(parents=True, exist_ok=True)
                shared_conv.write_text("shared-history-1", encoding="utf-8")

                # Simulate TUI Tab toggle to unified (updates .state.json launch_mode, not config.json)
                container.config_mgr.set_launch_mode("unified")

                # Simulate p1 actively holding unified lease
                lease_p1 = container.session_mgr.lease_registry.acquire_lease("p1", "unified")
                try:
                    # 1. `agyp next` keeps mode=unified instead of forcing isolated
                    q_map = {
                        "p1": QuotaResult(profile="p1", status="EXHAUSTED", source="live", gemini_5h={"pct": 5}, claude_5h={"pct": 5}),
                        "p2": QuotaResult(profile="p2", status="AVAILABLE", source="live", gemini_5h={"pct": 95}, claude_5h={"pct": 95}),
                    }
                    with patch.object(container.quota_mgr, "batch_get_quotas", return_value=q_map):
                        buf = io.StringIO()
                        with redirect_stdout(buf):
                            code_next = run_cli(["next", "--dry-run", "--json"], container=container)
                        self.assertEqual(code_next, 0)
                        self.assertEqual(json.loads(buf.getvalue())["mode"], "unified")

                    # 2. Direct `agyp p2` respects TUI launch_mode=unified and shares ~/.gemini storage
                    def _launch_shared(executable, args, cwd, env, on_spawn=None):
                        conv_path = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "conversations" / "chat1.pb"
                        self.assertEqual(conv_path.read_text(encoding="utf-8"), "shared-history-1")
                        (conv_path.parent / "chat2.pb").write_text("from-p2", encoding="utf-8")
                        self.assertEqual(env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")
                        return 0

                    with patch("agyp.session.launch_process", side_effect=_launch_shared):
                        with redirect_stdout(io.StringIO()):
                            code_p2 = run_cli(["p2"], container=container)
                    self.assertEqual(code_p2, 0)
                    self.assertEqual(
                        (shared_conv.parent / "chat2.pb").read_text(encoding="utf-8"),
                        "from-p2",
                    )
                finally:
                    container.session_mgr.lease_registry.release_lease(lease_p1)

                # 3. Switching p2 explicitly to isolated unlinks shared dirs without deleting user_home data
                p2_conv_dir = container.paths.profile_dir("p2") / ".gemini" / "antigravity-cli" / "conversations"
                if os.name != "nt":
                    self.assertTrue(is_link_or_junction(p2_conv_dir))
                with patch("agyp.session.launch_process", return_value=0):
                    with redirect_stdout(io.StringIO()):
                        c_iso = run_cli(["switch", "p2", "--mode", "isolated"], container=container)
                self.assertEqual(c_iso, 0)
                self.assertFalse(is_link_or_junction(p2_conv_dir))
                self.assertTrue(shared_conv.is_file())
                self.assertTrue((shared_conv.parent / "chat2.pb").is_file())

                # 4. Re-link p2 via unified_shared and verify delete_profile never deletes user_home data
                container.session_mgr.setup_shared_gemini_links(container.paths.profile_dir("p2"))
                container.profile_mgr.delete_profile("p2")
                self.assertTrue(shared_conv.is_file())
                self.assertTrue((shared_conv.parent / "chat2.pb").is_file())

                # 5. Running unified from inside a nested isolated agy terminal escapes to system_home
                nested_home = container.paths.profile_dir("p1")
                with patch.dict(
                    os.environ,
                    {"HOME": str(nested_home), "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"},
                    clear=False,
                ):
                    with patch("agyp.paths.get_system_home", return_value=real_env_home):
                        nested_container, _ = make_container(root)
                        nested_container.config_mgr.set("agy_path", str(agy_exe))
                        out_file = root / "nested_unified.json"
                        with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                            c_nest, _ = nested_container.session_mgr.launch_profile("p1", mode="unified")
                        self.assertEqual(c_nest, 0)
                        rec = json.loads(out_file.read_text(encoding="utf-8"))
                        self.assertEqual(Path(rec["HOME"]).resolve(), real_env_home.resolve())

    def test_auto_login_and_unknown_command_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, backend = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            # 1. Unknown CLI command / profile does NOT auto-create or launch agy
            err_buf = io.StringIO()
            with patch("sys.stderr", err_buf):
                code_unknown = run_cli(["not-a-real-profile"], container=container)
            self.assertEqual(code_unknown, 1)
            self.assertFalse(container.store.exists("not-a-real-profile"))

            # 2. Fresh unified launch aborts if global keyring slot cannot be cleared
            container.profile_mgr.add_profile("fresh_uni")
            container.cred_store.set_global_agy_token(make_token_json("prev@example.com"))
            with patch.object(container.cred_store, "delete_global_agy_token", return_value=False):
                with self.assertRaises(RuntimeError):
                    container.session_mgr.launch_profile("fresh_uni", mode="unified")

            # 3. `jetski-standalone-oauth-token` is seeded, synced back, and stripped on reset-auth
            p1 = container.profile_mgr.add_profile("p_jetski")
            tok1 = make_token_json("j1@example.com", access_token="ya29.j1")
            container.cred_store.set_profile_token("p_jetski", tok1)

            def _write_jetski(executable, args, cwd, env, on_spawn=None):
                self.assertNotIn("ANTIGRAVITY_APP_DATA_DIR", env)
                jfile = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "jetski-standalone-oauth-token"
                self.assertTrue(jfile.is_file())
                jfile.write_text(make_token_json("j1@example.com", access_token="ya29.j2"), encoding="utf-8")
                return 0

            with patch.dict(
                os.environ,
                {"ANTIGRAVITY_APP_DATA_DIR": "/tmp/leaked_parent_dir"},
                clear=False,
            ):
                with patch("agyp.session.launch_process", side_effect=_write_jetski):
                    code_j, _ = container.session_mgr.launch_profile("p_jetski", mode="isolated")
            self.assertEqual(code_j, 0)
            synced = container.cred_store.get_profile_token("p_jetski")
            self.assertIsNotNone(synced)
            assert synced is not None
            self.assertIn("ya29.j2", synced)

            # Stripped cleanly on reset-auth
            container.profile_mgr.reset_auth("p_jetski")
            self.assertFalse(
                (p1.profile_dir / ".gemini" / "antigravity-cli" / "jetski-standalone-oauth-token").exists()
            )
            self.assertIsNone(backend.get_password("agyp.profiles", "profile:p_jetski"))


if __name__ == "__main__":
    unittest.main()
