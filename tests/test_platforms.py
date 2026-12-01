"""Tests for Windows, Linux, and macOS platform adapters and private browser shims."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agyp.platform_adapter import LinuxPlatform, MacOSPlatform, WindowsPlatform


class TestPlatformAdapters(unittest.TestCase):
    def test_windows_adapter_env_isolation_and_fallback_paths(self) -> None:
        plat = WindowsPlatform()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "p1"
            env = plat.build_isolated_env({"PATH": "C:\\Windows"}, pdir)
            self.assertEqual(env["USERPROFILE"], str(pdir))
            self.assertEqual(env["HOME"], str(pdir))
            self.assertEqual(env["APPDATA"], str(pdir / "AppData" / "Roaming"))
            self.assertEqual(env["LOCALAPPDATA"], str(pdir / "AppData" / "Local"))
            self.assertTrue((pdir / "AppData" / "Roaming").is_dir())
            self.assertTrue((pdir / "AppData" / "Local").is_dir())

            fake_local = root / "LocalAppData"
            agy_exe = fake_local / "agy" / "bin" / "agy.exe"
            agy_exe.parent.mkdir(parents=True)
            agy_exe.write_text("exe", encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}, clear=False):
                with patch("shutil.which", return_value=None):
                    resolved = plat.resolve_agy_executable()
            self.assertEqual(resolved, agy_exe)

    def test_linux_and_macos_resolve_use_real_system_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            real_home = Path(td) / "real_user"
            agy_bin = real_home / ".local" / "bin" / "agy"
            agy_bin.parent.mkdir(parents=True)
            agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            agy_bin.chmod(0o755)

            for plat in (LinuxPlatform(), MacOSPlatform()):
                with patch("agyp.platform_adapter.get_system_home", return_value=real_home):
                    with patch.dict(os.environ, {"HOME": str(Path(td) / "sandbox")}, clear=False):
                        with patch("shutil.which", return_value=None):
                            self.assertEqual(plat.resolve_agy_executable(), agy_bin)

    def test_private_browser_shim_handles_spaces_without_percent_s_bug(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX shell shim execution test")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "Browser With Spaces"
            bdir.mkdir()
            out_file = root / "captured.json"
            py_script = bdir / "browser.py"
            py_script.write_text(
                f"import json, sys; open({str(out_file)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            fake_browser = bdir / "chrome"
            fake_browser.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n',
                encoding="utf-8",
            )
            fake_browser.chmod(0o755)

            # Test both MacOSPlatform and LinuxPlatform shim generation
            for plat in (MacOSPlatform(), LinuxPlatform()):
                out_file.unlink(missing_ok=True)
                shim_dir = root / f"shim_{plat.name}"
                env: dict[str, str] = {"PATH": "/usr/bin"}
                with patch.object(
                    plat, "find_private_browser_command", return_value=[str(fake_browser), "--incognito"]
                ):
                    ok = plat.setup_private_browser_env(env, shim_dir)
                self.assertTrue(ok)
                test_url = "https://accounts.google.com/o/oauth2/v2/auth?a=1&b=2"
                subprocess.run([env["BROWSER"], test_url], check=True, shell=False)
                self.assertEqual(json.loads(out_file.read_text()), ["--incognito", test_url])
                if plat.name == "linux":
                    self.assertTrue((shim_dir / "xdg-open").is_file())
                else:
                    self.assertFalse((shim_dir / "xdg-open").exists())

    def test_launch_process_wraps_windows_cmd_files_safely(self) -> None:
        from agyp.platform_adapter import launch_process

        class _DummyProc:
            pid = 1234
            _handle = None

            def poll(self):
                return 0

            def wait(self):
                return 0

        captured_cmds: list[list[str]] = []

        def _fake_popen(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return _DummyProc()

        with tempfile.TemporaryDirectory() as td:
            cmd_path = Path(td) / "agy.cmd"
            cmd_path.write_text("@echo off\r\n", encoding="utf-8")
            with (
                patch("agyp.platform_adapter.os.name", "nt"),
                patch("agyp.platform_adapter.subprocess.Popen", side_effect=_fake_popen),
            ):
                rc = launch_process(cmd_path, ["--version"], Path(td), {})
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("cmd.exe", captured_cmds[0][0].lower())
        self.assertEqual(captured_cmds[0][1:4], ["/d", "/s", "/c"])
        self.assertEqual(captured_cmds[0][4:], [str(cmd_path), "--version"])


if __name__ == "__main__":
    unittest.main()
