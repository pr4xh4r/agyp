"""Tests for Project-Scoped History (Project Mode), naming/saving, and TUI/CLI flows."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agyp.cli import run_cli
from agyp.locking import LockAcquisitionError
from agyp.permissions import is_link_or_junction
from agyp.quota import QuotaResult
from agyp.session import ProjectRequiredError
from agyp.store import detect_workspace_root, suggest_project_name
from agyp.tui import InputReader, interactive_menu
from agyp.validation import ValidationError, validate_project_name
from tests.helpers import create_mock_agy, make_container, make_token_json


class TestProjectMode(unittest.TestCase):
    def test_project_store_validation_root_detection_and_crud(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)

            for bad in ("", " ", "../escape", "a/b", ".hidden", "-bad", "CON", "proj."):
                with self.assertRaises(ValidationError):
                    validate_project_name(bad)

            repo = root / "workspace" / "filo"
            sub = repo / "packages" / "core"
            sub.mkdir(parents=True)
            (repo / ".git").mkdir()

            self.assertEqual(detect_workspace_root(sub, stop_at=root).resolve(), repo.resolve())
            self.assertEqual(suggest_project_name(sub, stop_at=root), "filo")

            # Save project bound from nested subdirectory -> resolves to repo root
            entry = container.project_store.save_project("filo", bind_path=sub)
            self.assertEqual(entry["name"], "filo")
            self.assertEqual(container.project_store.resolve_project_for_path(sub), "filo")
            self.assertEqual(container.project_store.resolve_project_for_path(repo), "filo")
            self.assertIsNone(container.project_store.resolve_project_for_path(root / "other"))

            # Rename updates directory and bindings
            container.project_store.rename_project("filo", "filo-v2")
            self.assertFalse(container.project_store.exists("filo"))
            self.assertTrue(container.project_store.exists("filo-v2"))
            self.assertEqual(container.project_store.resolve_project_for_path(sub), "filo-v2")

            # Unbind removes path mapping without deleting project data
            marker = container.project_store.project_dir("filo-v2") / ".gemini" / "keep.txt"
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("keep", encoding="utf-8")
            self.assertEqual(container.project_store.unbind_path(sub), "filo-v2")
            self.assertIsNone(container.project_store.resolve_project_for_path(sub))
            self.assertTrue(marker.is_file())

            # Delete removes project cleanly
            container.project_store.delete_project("filo-v2")
            self.assertFalse(container.project_store.exists("filo-v2"))

    def test_project_history_shared_across_profiles_and_preserves_isolated_stash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            filo_repo = root / "filo"
            filo_repo.mkdir()
            (filo_repo / ".git").mkdir()

            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            p1_tok = make_token_json("p1@example.com", access_token="ya29.p1")
            p2_tok = make_token_json("p2@example.com", access_token="ya29.p2")
            container.cred_store.set_profile_token("p1", p1_tok)
            container.cred_store.set_profile_token("p2", p2_tok)

            # Seed p1's isolated history before entering project mode
            p1_iso_chat = (
                container.paths.profile_dir("p1")
                / ".gemini"
                / "antigravity-cli"
                / "conversations"
                / "alpha_isolated.pb"
            )
            p1_iso_chat.parent.mkdir(parents=True, exist_ok=True)
            p1_iso_chat.write_text("alpha-only", encoding="utf-8")

            # Unnamed directory without --project fails cleanly in non-interactive API
            with self.assertRaises(ProjectRequiredError):
                container.session_mgr.launch_profile("p1", mode="project", cwd=filo_repo)

            # Launch p1 with explicit project_name="filo": binds filo_repo -> "filo", stashes isolated
            def _p1_session(executable, args, cwd, env, on_spawn=None):
                conv_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "conversations"
                self.assertFalse((conv_dir / "alpha_isolated.pb").exists())
                (conv_dir / "filo_chat_1.pb").write_text("filo-msg-1", encoding="utf-8")
                brain_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "brain"
                (brain_dir / "filo_note.md").write_text("filo-plan", encoding="utf-8")
                self.assertEqual(env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")
                return 0

            with patch("agyp.session.launch_process", side_effect=_p1_session):
                code1, _ = container.session_mgr.launch_profile(
                    "p1", mode="project", cwd=filo_repo, project_name="filo"
                )
            self.assertEqual(code1, 0)
            self.assertEqual(container.project_store.resolve_project_for_path(filo_repo), "filo")

            # Launch p2 in same folder without passing project_name (auto-resolved to "filo")
            def _p2_session(executable, args, cwd, env, on_spawn=None):
                conv_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "conversations"
                brain_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "brain"
                self.assertEqual((conv_dir / "filo_chat_1.pb").read_text(encoding="utf-8"), "filo-msg-1")
                self.assertEqual((brain_dir / "filo_note.md").read_text(encoding="utf-8"), "filo-plan")
                (conv_dir / "filo_chat_2.pb").write_text("filo-msg-2", encoding="utf-8")
                return 0

            with patch("agyp.session.launch_process", side_effect=_p2_session):
                code2, _ = container.session_mgr.launch_profile("p2", mode="project", cwd=filo_repo)
            self.assertEqual(code2, 0)

            proj_conv = (
                container.project_store.project_dir("filo")
                / ".gemini"
                / "antigravity-cli"
                / "conversations"
            )
            self.assertEqual((proj_conv / "filo_chat_2.pb").read_text(encoding="utf-8"), "filo-msg-2")

            # Switch p1 back to isolated mode -> filo is unlinked safely & alpha_isolated.pb is restored!
            with patch("agyp.session.launch_process", return_value=0):
                code3, _ = container.session_mgr.launch_profile("p1", mode="isolated", cwd=filo_repo)
            self.assertEqual(code3, 0)
            p1_conv_dir = (
                container.paths.profile_dir("p1") / ".gemini" / "antigravity-cli" / "conversations"
            )
            self.assertFalse(is_link_or_junction(p1_conv_dir))
            self.assertEqual(p1_iso_chat.read_text(encoding="utf-8"), "alpha-only")
            self.assertTrue((proj_conv / "filo_chat_1.pb").is_file())
            self.assertTrue((proj_conv / "filo_chat_2.pb").is_file())

    def test_project_concurrency_allows_cross_profile_and_blocks_same_profile_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            dir_a = root / "filo"
            dir_b = root / "other"
            dir_a.mkdir()
            dir_b.mkdir()
            container.project_store.save_project("filo", bind_path=dir_a)
            container.project_store.save_project("other", bind_path=dir_b)

            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.cred_store.set_profile_token("p2", make_token_json("p2@example.com"))

            p1_entered = threading.Event()
            p1_release = threading.Event()

            def _controlled(executable, args, cwd, env, on_spawn=None):
                if Path(env["HOME"]).name == "p1" and not p1_entered.is_set():
                    p1_entered.set()
                    p1_release.wait(timeout=5.0)
                return 0

            with patch("agyp.session.launch_process", side_effect=_controlled):
                t1 = threading.Thread(
                    target=lambda: container.session_mgr.launch_profile("p1", mode="project", cwd=dir_a)
                )
                t1.start()
                self.assertTrue(p1_entered.wait(timeout=2.0))

                # Different profile p2 on the SAME project "filo" succeeds concurrently
                c_p2, _ = container.session_mgr.launch_profile("p2", mode="project", cwd=dir_a)
                self.assertEqual(c_p2, 0)

                # Same profile p1 on the SAME project "filo" in another terminal succeeds concurrently
                c_p1_same, _ = container.session_mgr.launch_profile("p1", mode="project", cwd=dir_a)
                self.assertEqual(c_p1_same, 0)

                # Same profile p1 on a DIFFERENT project or isolated mode is blocked cleanly
                with self.assertRaises(LockAcquisitionError):
                    container.session_mgr.launch_profile("p1", mode="project", cwd=dir_b)
                with self.assertRaises(LockAcquisitionError):
                    container.session_mgr.launch_profile("p1", mode="isolated", cwd=dir_a)

                p1_release.set()
                t1.join(timeout=3.0)

    def test_cli_project_commands_prompt_and_flag_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))
            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.cred_store.set_profile_token("p2", make_token_json("p2@example.com"))

            # Seed isolated chat on p1 to test `agyp project import`
            p1_chat = (
                container.paths.profile_dir("p1")
                / ".gemini"
                / "antigravity-cli"
                / "conversations"
                / "imported.pb"
            )
            p1_chat.parent.mkdir(parents=True, exist_ok=True)
            p1_chat.write_text("from-p1", encoding="utf-8")

            repo = root / "filo"
            repo.mkdir()
            orig_cwd = Path.cwd()
            os.chdir(repo)
            try:
                # 1. `agyp project save filo`
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(run_cli(["--json", "project", "save", "filo"], container=container), 0)
                self.assertEqual(json.loads(buf.getvalue())["project"]["name"], "filo")

                # 2. `agyp project import p1 filo`
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(run_cli(["project", "import", "p1", "filo"], container=container), 0)
                self.assertTrue(
                    (
                        container.project_store.project_dir("filo")
                        / ".gemini"
                        / "antigravity-cli"
                        / "conversations"
                        / "imported.pb"
                    ).is_file()
                )

                # 3. `agyp p1 -p "hello"` preserves `-p "hello"` for agy (never hijacked!)
                out_file = root / "direct_prompt.json"
                with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(run_cli(["p1", "--project", "filo", "-p", "hello"], container=container), 0)
                self.assertEqual(json.loads(out_file.read_text())["argv"], ["-p", "hello"])

                # 4. `agyp next --mode project --dry-run --json` includes project name
                q_map = {
                    "p1": QuotaResult(profile="p1", status="EXHAUSTED", source="live", gemini_5h={"pct": 10}, claude_5h={"pct": 10}),
                    "p2": QuotaResult(profile="p2", status="AVAILABLE", source="live", gemini_5h={"pct": 95}, claude_5h={"pct": 95}),
                }
                next_buf = io.StringIO()
                with patch.object(container.quota_mgr, "batch_get_quotas", return_value=q_map):
                    with redirect_stdout(next_buf):
                        self.assertEqual(run_cli(["next", "--mode", "project", "--dry-run", "--json"], container=container), 0)
                next_json = json.loads(next_buf.getvalue())
                self.assertEqual(next_json["profile"], "p2")
                self.assertEqual(next_json["mode"], "project")
                self.assertEqual(next_json["project"], "filo")

                # 5. Interactive TTY prompt when launching in project mode on an unbound folder
                new_dir = root / "brand_new_app"
                new_dir.mkdir()
                os.chdir(new_dir)
                with patch("sys.stdin.isatty", return_value=True):
                    with patch("builtins.input", return_value="my-filo-app"):
                        with patch("agyp.session.launch_process", return_value=0):
                            with redirect_stdout(io.StringIO()):
                                code = run_cli(["switch", "p2", "--mode", "project"], container=container)
                self.assertEqual(code, 0)
                self.assertEqual(container.project_store.resolve_project_for_path(new_dir), "my-filo-app")
            finally:
                os.chdir(orig_cwd)

    def test_tui_project_naming_saving_and_3mode_tab_cycle(self) -> None:
        class _ScriptedReader(InputReader):
            def __init__(self, script: list[str], prompts: list[str] | None = None) -> None:
                super().__init__()
                self._script = list(script)
                self._prompts = list(prompts or [])

            def get_key(self) -> str:
                return self._script.pop(0) if self._script else "ctrl_c"

            def notify_tick(self) -> None:
                return None

            def prompt_input(self, _prompt: str) -> str:
                return self._prompts.pop(0) if self._prompts else ""

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            container.store.save_meta("p1", email="p1@example.com")
            container.store.save_meta("p2", email="p2@example.com")
            (container.paths.profile_dir("p1") / ".auth_saved").write_text("1", encoding="utf-8")
            (container.paths.profile_dir("p2") / ".auth_saved").write_text("1", encoding="utf-8")

            proj_dir = root / "filo"
            proj_dir.mkdir()
            orig_cwd = Path.cwd()
            os.chdir(proj_dir)
            try:
                fake_q = {
                    n: QuotaResult(profile=n, status="AVAILABLE", source="live", gemini_5h={"pct": 90})
                    for n in ("p1", "p2")
                }
                with patch.object(container.quota_mgr, "batch_get_quotas", return_value=fake_q):
                    # 1. Mode picker opens first -> pick Project -> see Projects screen with "← Back"
                    #    -> go Back to mode picker -> pick Project -> "+ Name & Save New Project" ("filo")
                    #    -> lands on All Profiles -> Enter launches p1 in project mode!
                    # ask_mode options: 0=Isolated, 1=Unified, 2=Project, 3=Community, 4=Quit
                    # project_pick (0 saved): 0=+ Name & Save New Project, 1=← Back
                    script_start = [
                        "down", "down", "enter",  # Choose Project
                        "down", "enter",          # Select "← Back" in Projects -> back to Choose launch mode
                        "enter",                  # Re-select Project (initial_mode remembered as "project")
                        "enter",                  # Select "+ Name & Save New Project" -> prompts "filo"
                        "enter",                  # Launch p1 on All Profiles
                    ]
                    r_start = _ScriptedReader(script_start, prompts=["filo"])
                    out_start = io.StringIO()
                    with redirect_stdout(out_start):
                        sel_s, mode_s = interactive_menu(
                            container,
                            r_start,
                            ["p1", "p2"],
                            launch_mode="isolated",
                            plain=True,
                            start_with_mode_picker=True,
                        )
                    r_start.close()
                    self.assertEqual((sel_s, mode_s), ("p1", "project"))
                    self.assertEqual(container.project_store.resolve_project_for_path(proj_dir), "filo")
                    self.assertIn("Choose launch mode:", out_start.getvalue())
                    self.assertIn("← Back", out_start.getvalue())

                    # 2. From All Profiles directly: Tab twice -> isolated -> unified -> project;
                    #    hit Enter on p1 in an unbound folder -> opens project_pick -> pick "+ Name & Save New Project"
                    dir_unbound = root / "unbound_app"
                    dir_unbound.mkdir()
                    os.chdir(dir_unbound)
                    r1 = _ScriptedReader(["tab", "tab", "enter", "enter"], prompts=["my-unbound"])
                    with redirect_stdout(io.StringIO()):
                        sel, mode = interactive_menu(
                            container, r1, ["p1", "p2"], launch_mode="isolated", plain=True
                        )
                    r1.close()
                    self.assertEqual((sel, mode), ("p1", "project"))
                    self.assertEqual(
                        container.project_store.resolve_project_for_path(dir_unbound), "my-unbound"
                    )

                    # 3. Pressing 'p' opens project picker; choosing "+ Name & Save New Project" and
                    #    hitting empty Enter accepts suggested folder name, then launch p2
                    dir2 = root / "api_service"
                    dir2.mkdir()
                    os.chdir(dir2)
                    r2 = _ScriptedReader(["project_key", "enter", "down", "enter"], prompts=[""])
                    with redirect_stdout(io.StringIO()):
                        sel2, mode2 = interactive_menu(
                            container, r2, ["p1", "p2"], launch_mode="isolated", plain=True
                        )
                    r2.close()
                    self.assertEqual((sel2, mode2), ("p2", "project"))
                    self.assertEqual(container.project_store.resolve_project_for_path(dir2), "api_service")
            finally:
                os.chdir(orig_cwd)

    def test_repo_agyp_json_project_backup_restore_doctor_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            agy_exe = create_mock_agy(root)
            container.config_mgr.set("agy_path", str(agy_exe))

            container.profile_mgr.add_profile("p1")
            container.profile_mgr.add_profile("p2")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.cred_store.set_profile_token("p2", make_token_json("p2@example.com"))
            container.config_mgr.set_selected_profile("p1")

            # 1. Repo-local .agyp.json auto-resolves project name on a fresh clone
            cloned = root / "cloned_filo"
            cloned.mkdir()
            (cloned / ".agyp.json").write_text(json.dumps({"project": "filo-shared"}), encoding="utf-8")
            self.assertEqual(container.project_store.resolve_project_for_path(cloned), "filo-shared")

            def _write_chat(executable, args, cwd, env, on_spawn=None):
                if on_spawn:
                    on_spawn(99999)
                c = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "conversations" / "repo.pb"
                c.write_text("from-clone", encoding="utf-8")
                return 0

            with patch("agyp.session.launch_process", side_effect=_write_chat):
                code, _ = container.session_mgr.launch_profile("p1", mode="project", cwd=cloned)
            self.assertEqual(code, 0)
            self.assertTrue(container.project_store.exists("filo-shared"))
            self.assertEqual(container.project_store.get_last_profile("filo-shared"), "p1")

            # 2. `agyp project backup` & `agyp project restore`
            orig_cwd = Path.cwd()
            os.chdir(cloned)
            try:
                b_buf = io.StringIO()
                with redirect_stdout(b_buf):
                    self.assertEqual(run_cli(["--json", "project", "backup", "filo-shared"], container=container), 0)
                archive = Path(json.loads(b_buf.getvalue())["archive"])
                self.assertTrue(archive.is_file())

                container.project_store.delete_project("filo-shared")
                self.assertFalse(container.project_store.exists("filo-shared"))

                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        run_cli(["project", "restore", "filo-shared", "--archive", str(archive)], container=container),
                        0,
                    )
                self.assertTrue(
                    (
                        container.project_store.project_dir("filo-shared")
                        / ".gemini"
                        / "antigravity-cli"
                        / "conversations"
                        / "repo.pb"
                    ).is_file()
                )

                # 3. `agyp handoff` picks p2 (skipping currently selected p1) in project mode
                q_map = {
                    "p1": QuotaResult(profile="p1", status="AVAILABLE", source="live", gemini_5h={"pct": 90}, claude_5h={"pct": 90}),
                    "p2": QuotaResult(profile="p2", status="AVAILABLE", source="live", gemini_5h={"pct": 60}, claude_5h={"pct": 60}),
                }
                h_buf = io.StringIO()
                with patch.object(container.quota_mgr, "batch_get_quotas", return_value=q_map):
                    with redirect_stdout(h_buf):
                        self.assertEqual(run_cli(["--json", "handoff", "--dry-run"], container=container), 0)
                h_json = json.loads(h_buf.getvalue())
                self.assertEqual(h_json["profile"], "p2")
                self.assertEqual(h_json["mode"], "project")
                self.assertEqual(h_json["project"], "filo-shared")

                # 4. --auto-switch prompts and switches to p2 when p1 exits with low quota
                q_low = {
                    "p1": QuotaResult(profile="p1", status="EXHAUSTED", source="live", gemini_5h={"pct": 0}, claude_5h={"pct": 0}),
                    "p2": QuotaResult(profile="p2", status="AVAILABLE", source="live", gemini_5h={"pct": 95}, claude_5h={"pct": 95}),
                }
                launched_homes: list[str] = []

                def _record_homes(executable, args, cwd, env, on_spawn=None):
                    launched_homes.append(Path(env["HOME"]).name)
                    return 0

                with patch("agyp.session.launch_process", side_effect=_record_homes):
                    with patch.object(container.quota_mgr, "batch_get_quotas", return_value=q_low):
                        with patch("sys.stdin.isatty", return_value=True):
                            with patch("builtins.input", return_value="y"):
                                with redirect_stdout(io.StringIO()):
                                    self.assertEqual(
                                        run_cli(["p1", "--mode", "project", "--auto-switch"], container=container),
                                        0,
                                    )
                self.assertEqual(launched_homes, ["p1", "p2"])

                # 5. `agyp doctor` detects stale bindings when bound folder is removed
                stale_dir = root / "deleted_folder"
                stale_dir.mkdir()
                container.project_store.save_project("stale-proj", bind_path=stale_dir)
                stale_dir.rmdir()
                doc_buf = io.StringIO()
                with redirect_stdout(doc_buf):
                    self.assertEqual(run_cli(["--json", "doctor"], container=container), 0)
                doc_rows = {r["check"]: r for r in json.loads(doc_buf.getvalue())}
                self.assertEqual(doc_rows["Project Bindings"]["status"], "WARN")
                self.assertIn("stale", doc_rows["Project Bindings"]["detail"])

                # 6. start_screen config + --quick flag
                self.assertEqual(container.config_mgr.get("start_screen"), "mode")
                container.config_mgr.set("start_screen", "profiles")
                self.assertEqual(container.config_mgr.get("start_screen"), "profiles")
                with patch("agyp.cli.run_interactive_tui", return_value=("p2", "project")) as mock_tui:
                    with patch("agyp.session.launch_process", return_value=0):
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(run_cli(["--quick"], container=container), 0)
                    mock_tui.assert_called_once()
                    self.assertTrue(mock_tui.call_args.kwargs.get("quick"))
            finally:
                os.chdir(orig_cwd)

    def test_tui_last_profile_digits_filter_and_project_crud(self) -> None:
        class _ScriptedReader(InputReader):
            def __init__(self, script: list[object], prompts: list[str] | None = None) -> None:
                super().__init__()
                self._script = list(script)
                self._prompts = list(prompts or [])

            def get_key(self) -> object:
                return self._script.pop(0) if self._script else "ctrl_c"

            def notify_tick(self) -> None:
                return None

            def prompt_input(self, _prompt: str) -> str:
                return self._prompts.pop(0) if self._prompts else ""

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            for name in ("alpha", "beta", "gamma"):
                container.profile_mgr.add_profile(name)
                container.store.save_meta(name, email=f"{name}@example.com")
                (container.paths.profile_dir(name) / ".auth_saved").write_text("1", encoding="utf-8")

            # Seed isolated chat on alpha to test TUI import
            a_chat = (
                container.paths.profile_dir("alpha")
                / ".gemini"
                / "antigravity-cli"
                / "conversations"
                / "tui_imp.pb"
            )
            a_chat.parent.mkdir(parents=True, exist_ok=True)
            a_chat.write_text("hi", encoding="utf-8")

            proj_dir = root / "filo"
            proj_dir.mkdir()
            container.project_store.save_project("filo", bind_path=proj_dir, last_profile="beta")
            container.project_store.save_project("temp-proj")

            orig_cwd = Path.cwd()
            os.chdir(proj_dir)
            try:
                fake_q = {
                    n: QuotaResult(profile=n, status="AVAILABLE", source="live", gemini_5h={"pct": 90})
                    for n in ("alpha", "beta", "gamma")
                }
                with patch.object(container.quota_mgr, "batch_get_quotas", return_value=fake_q):
                    # 1. Digit keys parse cleanly in InputReader
                    reader = InputReader()
                    try:
                        reader._rx_buf.extend(b"12/9")
                        evs = []
                        while reader._rx_buf:
                            evs.append(reader._parse_next_from_buf())
                        self.assertEqual(evs, [("digit", 1), ("digit", 2), "filter_key", ("digit", 9)])
                    finally:
                        reader.close()

                    # 2. Choose Project -> pick "filo" (index 1) -> last_profile "beta" is pre-highlighted -> Enter launches beta!
                    r1 = _ScriptedReader(
                        [("digit", 3), "enter", "enter"],  # 3=Project in ask_mode, Enter=filo, Enter=beta (★ last)
                    )
                    out1 = io.StringIO()
                    with redirect_stdout(out1):
                        sel1, mode1 = interactive_menu(
                            container,
                            r1,
                            ["alpha", "beta", "gamma"],
                            launch_mode="isolated",
                            plain=True,
                            start_with_mode_picker=True,
                        )
                    r1.close()
                    self.assertEqual((sel1, mode1), ("beta", "project"))
                    self.assertIn("★ last", out1.getvalue())

                    # 3. Filter '/' in main ("gam") + digit 1 launches "gamma" immediately!
                    r2 = _ScriptedReader(["filter_key", ("digit", 1)], prompts=["gam"])
                    with redirect_stdout(io.StringIO()):
                        sel2, mode2 = interactive_menu(
                            container,
                            r2,
                            ["alpha", "beta", "gamma"],
                            launch_mode="isolated",
                            plain=True,
                        )
                    r2.close()
                    self.assertEqual((sel2, mode2), ("gamma", "isolated"))

                    # 4. TUI Project CRUD: open project_pick ('P'), Rename "temp-proj" -> "renamed-proj",
                    #    Import from "alpha" into active "filo", Delete "renamed-proj", then Back + launch digit 1
                    # _enter_project_picker pre-highlights active "filo" (index 1).
                    # 0=+ Name, 1=filo, 2=temp-proj, 3=Unbind, 4=SetDir, 5=Rename, 6=Delete, 7=Import, 8=Back
                    r3 = _ScriptedReader(
                        [
                            "project_key",
                            "down", "down", "down", "down", "enter",                  # 1->5 Rename -> project_rename
                            "down", "enter",                                          # 0->1 temp-proj -> prompt "renamed-proj"
                            "down", "down", "down", "down", "down", "down", "enter",  # 1->7 Import -> project_import_prof
                            "enter",                                                  # 0=alpha -> imports into active "filo"
                            "down", "down", "down", "down", "down", "enter",          # 1->6 Delete -> project_delete
                            "down", "enter",                                          # 0->1 renamed-proj -> prompt "y"
                            "down", "down", "down", "down", "down", "down", "enter",  # 1->7 Back (1 proj left: 0..7) -> main
                            ("digit", 1),                                             # launch alpha
                        ],
                        prompts=["renamed-proj", "y"],
                    )
                    with redirect_stdout(io.StringIO()):
                        sel3, mode3 = interactive_menu(
                            container,
                            r3,
                            ["alpha", "beta", "gamma"],
                            launch_mode="project",
                            plain=True,
                        )
                    r3.close()
                    self.assertEqual((sel3, mode3), ("alpha", "project"))
                    self.assertFalse(container.project_store.exists("temp-proj"))
                    self.assertFalse(container.project_store.exists("renamed-proj"))
                    self.assertTrue(
                        (
                            container.project_store.project_dir("filo")
                            / ".gemini"
                            / "antigravity-cli"
                            / "conversations"
                            / "tui_imp.pb"
                        ).is_file()
                    )
            finally:
                os.chdir(orig_cwd)

    def test_launch_from_home_prompts_folder_and_moves_agy_cwd_into_project_dir(self) -> None:
        class _ScriptedReader(InputReader):
            def __init__(self, script: list[object], prompts: list[str] | None = None) -> None:
                super().__init__()
                self._script = list(script)
                self._prompts = list(prompts or [])

            def get_key(self) -> object:
                return self._script.pop(0) if self._script else "ctrl_c"

            def notify_tick(self) -> None:
                return None

            def prompt_input(self, _prompt: str) -> str:
                return self._prompts.pop(0) if self._prompts else ""

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home_dir"
            fake_home.mkdir()
            omni_dir = fake_home / "omni"
            omni_dir.mkdir()

            with patch("agyp.paths.get_system_home", return_value=fake_home):
                with patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                    container, _ = make_container(root)
                    agy_exe = create_mock_agy(root)
                    container.config_mgr.set("agy_path", str(agy_exe))
                    container.profile_mgr.add_profile("p7")
                    container.cred_store.set_profile_token("p7", make_token_json("p7@example.com"))
                    container.store.save_meta("p7", email="p7@example.com")
                    (container.paths.profile_dir("p7") / ".auth_saved").write_text("1", encoding="utf-8")

                    orig_cwd = Path.cwd()
                    os.chdir(fake_home)
                    try:
                        # 1. Previously created project mistakenly bound to `~` -> get_workspace_dir ignores `~`
                        container.project_store.save_project("omni", bind_path=fake_home)
                        self.assertIsNone(container.project_store.get_workspace_dir("omni"))
                        # Unrelated directory under fake_home does NOT match `~` as ancestor!
                        other_sub = fake_home / "other_repo"
                        other_sub.mkdir()
                        self.assertIsNone(container.project_store.resolve_project_for_path(other_sub))

                        # 2. Clicking "omni" from `~` in TUI prompts for folder (default ~/omni),
                        #    saves ~/omni, drops `~`, and launches `agy` inside ~/omni!
                        fake_q = {
                            "p7": QuotaResult(profile="p7", status="AVAILABLE", source="live", gemini_5h={"pct": 90})
                        }
                        r = _ScriptedReader(
                            [("digit", 3), ("digit", 1), "enter"],  # 3=Project, 1=omni, Enter=p7
                            prompts=[""],  # Accept default ~/omni
                        )
                        out_file = root / "omni_launch.json"
                        with patch.object(container.quota_mgr, "batch_get_quotas", return_value=fake_q):
                            with patch("agyp.tui.InputReader", return_value=r):
                                with patch("agyp.tui.RawTerminalSession.__enter__", return_value=None):
                                    with patch("agyp.tui.RawTerminalSession.__exit__", return_value=False):
                                        with patch.dict(os.environ, {"AGYP_TEST_OUTPUT": str(out_file)}, clear=False):
                                            with redirect_stdout(io.StringIO()):
                                                code = run_cli([], container=container)
                        self.assertEqual(code, 0)
                        self.assertEqual(
                            container.project_store.get_workspace_dir("omni").resolve(),
                            omni_dir.resolve(),
                        )
                        captured = json.loads(out_file.read_text(encoding="utf-8"))
                        self.assertEqual(Path(captured["cwd"]).resolve(), omni_dir.resolve())

                        # 3. `agyp project set-dir` updates project folder via CLI
                        omni_v2 = fake_home / "code" / "omni_v2"
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(
                                run_cli(["project", "set-dir", "omni", str(omni_v2)], container=container),
                                0,
                            )
                        self.assertEqual(
                            container.project_store.get_workspace_dir("omni").resolve(),
                            omni_v2.resolve(),
                        )
                    finally:
                        os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
