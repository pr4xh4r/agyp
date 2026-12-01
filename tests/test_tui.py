"""Tests for TUI TerminalBuffer, mouse hit-testing, and buffered FIFO input parsing."""

from __future__ import annotations

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from agyp.tui import InputReader, TerminalBuffer, interactive_menu, pad_ansi, visible_len
from tests.helpers import make_container


class TestTuiBufferAndInput(unittest.TestCase):
    def test_terminal_buffer_tracks_option_rows_and_plain_mode(self) -> None:
        fake_out = io.StringIO()
        with redirect_stdout(fake_out):
            with TerminalBuffer(plain=True) as tbuf:
                print("Header line 1")
                print("Header line 2")
                tbuf.mark_option_row(0)
                print("\033[38;2;66;133;244mOption 0\033[0m")
                tbuf.mark_option_row(1)
                print("Option 1")

        self.assertEqual(tbuf.row_map, {3: 0, 4: 1})
        rendered = fake_out.getvalue()
        self.assertNotIn("\033[38;2;66;133;244m", rendered)
        self.assertIn("Option 0", rendered)

    def test_pad_ansi_and_visible_len(self) -> None:
        s = "\033[38;2;52;168;83m100%\033[0m"
        self.assertEqual(visible_len(s), 4)
        padded = pad_ansi(s, 10)
        self.assertEqual(visible_len(padded), 10)

    def test_input_reader_preserves_all_queued_arrow_and_mouse_events(self) -> None:
        reader = InputReader()
        try:
            # Rapid Down, Down, mouse release (ignored), focus-in (ignored), Up, Enter
            reader._rx_buf.extend(b"\x1b[B\x1b[B\x1b[<0;12;5m\x1b[I\x1b[A\r")
            events = []
            while reader._rx_buf:
                ev = reader._parse_next_from_buf()
                if ev is not reader._IGNORED:
                    events.append(ev)
            self.assertEqual(events, ["down", "down", "up", "enter"])

            # SGR scroll wheel + click + lone ESC followed by Enter
            reader._rx_buf.extend(b"\x1b[<65;1;1M\x1b[<64;1;1M\x1b[<0;10;15M\x1b\r")
            events2 = []
            while reader._rx_buf:
                ev = reader._parse_next_from_buf()
                if ev is not reader._IGNORED:
                    events2.append(ev)
            self.assertEqual(events2, ["down", "up", ("click", 15, 10), "escape", "enter"])
        finally:
            reader.close()

    def test_posix_pty_burst_arrow_keys_never_dropped(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX PTY test")
        import pty

        master_fd, slave_fd = pty.openpty()
        reader = InputReader()
        try:
            os.write(master_fd, b"\x1b[B\x1b[B\x1b[A\x1b[B\r")
            with open(slave_fd, "rb", buffering=0) as slave_file:
                with patch.object(sys, "stdin", slave_file):
                    with patch.object(slave_file, "isatty", return_value=True):
                        keys = [reader.get_key() for _ in range(5)]
            self.assertEqual(keys, ["down", "down", "up", "down", "enter"])
        finally:
            reader.close()
            try:
                os.close(master_fd)
            except OSError:
                pass

    def test_input_reader_parses_tab_refresh_home_end(self) -> None:
        reader = InputReader()
        try:
            # Tab, Ctrl+R, F5, Home, End, Enter
            reader._rx_buf.extend(b"\t\x12\x1b[15~\x1b[H\x1b[F\r")
            events = []
            while reader._rx_buf:
                ev = reader._parse_next_from_buf()
                if ev is not reader._IGNORED:
                    events.append(ev)
            self.assertEqual(events, ["tab", "refresh", "refresh", "home", "end", "enter"])
        finally:
            reader.close()

    def test_interactive_menu_1step_tab_refresh_scroll_and_launch(self) -> None:
        import tempfile
        from pathlib import Path
        from agyp.quota import QuotaResult

        class _ScriptedReader(InputReader):
            def __init__(self, script: list[str | tuple[str, int, int]], done_evt) -> None:
                super().__init__()
                self._script = list(script)
                self._done_evt = done_evt

            def get_key(self) -> str | tuple[str, int, int]:
                if not self._script:
                    return "quit"
                k = self._script.pop(0)
                if k == "enter":
                    self._done_evt.wait(timeout=1.5)
                return k

            def notify_tick(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            for idx in range(1, 9):
                name = f"p{idx}"
                container.profile_mgr.add_profile(name)
                container.store.save_meta(name, email=f"{name}@example.com")
                (container.paths.profile_dir(name) / ".auth_saved").write_text("1", encoding="utf-8")
            container.config_mgr.set_selected_profile("p1")

            import threading

            fetch_calls: list[bool] = []
            refresh_done = threading.Event()

            def _fake_batch(names: list[str], refresh: bool = False, network: bool = True) -> dict[str, QuotaResult]:
                fetch_calls.append(refresh)
                if refresh:
                    refresh_done.set()
                return {
                    n: QuotaResult(
                        profile=n,
                        status="AVAILABLE",
                        source="live",
                        gemini_5h={"pct": 90},
                        gemini_week={"pct": 90},
                        claude_5h={"pct": 85},
                        claude_week={"pct": 85},
                    )
                    for n in names
                }

            # Small 18-line terminal forces viewport scrolling (max_visible=5 over 8 profiles + 6 actions)
            script = ["refresh", "tab", "down", "down", "down", "down", "down", "enter"]
            reader = _ScriptedReader(script, refresh_done)
            out_buf = io.StringIO()
            try:
                with patch.object(container.quota_mgr, "batch_get_quotas", side_effect=_fake_batch):
                    with patch("shutil.get_terminal_size", return_value=os.terminal_size((100, 18))):
                        with redirect_stdout(out_buf):
                            selected, mode = interactive_menu(
                                container,
                                reader,
                                [f"p{i}" for i in range(1, 9)],
                                launch_mode=container.config_mgr.get_launch_mode(),
                                plain=True,
                            )
            finally:
                reader.close()

            self.assertEqual(selected, "p6")
            self.assertEqual(mode, "unified")
            self.assertEqual(container.config_mgr.get_launch_mode(), "unified")
            self.assertIn(True, fetch_calls)
            rendered = out_buf.getvalue()
            self.assertIn("Unified", rendered)
            self.assertIn("▲", rendered)
            self.assertIn("▼", rendered)

    def test_tui_keeps_unified_when_another_profile_holds_unified(self) -> None:
        import tempfile
        from pathlib import Path
        from agyp.quota import QuotaResult

        class _ScriptedReader(InputReader):
            def __init__(
                self,
                script: list[str | tuple[str, int, int]],
                prompts: list[str] | None = None,
            ) -> None:
                super().__init__()
                self._script = list(script)
                self._prompts = list(prompts or [])

            def get_key(self) -> str | tuple[str, int, int]:
                return self._script.pop(0) if self._script else "quit"

            def notify_tick(self) -> None:
                return None

            def prompt_input(self, _prompt: str) -> str:
                return self._prompts.pop(0) if self._prompts else ""

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            for name in ("p10", "p4"):
                container.profile_mgr.add_profile(name)
                container.store.save_meta(name, email=f"{name}@example.com")
                (container.paths.profile_dir(name) / ".auth_saved").write_text("1", encoding="utf-8")
            container.config_mgr.set_selected_profile("p10")

            lease = container.session_mgr.lease_registry.acquire_lease("p10", "unified")
            try:
                fake_q = {
                    n: QuotaResult(profile=n, status="AVAILABLE", source="live", gemini_5h={"pct": 90})
                    for n in ("p10", "p4")
                }
                with patch.object(container.quota_mgr, "batch_get_quotas", return_value=fake_q):
                    # Picking same profile p10 keeps unified
                    r1 = _ScriptedReader(["enter"])
                    with redirect_stdout(io.StringIO()):
                        sel1, mode1 = interactive_menu(
                            container, r1, ["p10", "p4"], launch_mode="unified", plain=True
                        )
                    r1.close()
                    self.assertEqual((sel1, mode1), ("p10", "unified"))

                    # Picking different profile p4 while p10 holds unified keeps unified (shared storage)
                    r2 = _ScriptedReader(["down", "enter"])
                    buf2 = io.StringIO()
                    with redirect_stdout(buf2):
                        sel2, mode2 = interactive_menu(
                            container, r2, ["p10", "p4"], launch_mode="unified", plain=True
                        )
                    r2.close()
                    self.assertEqual((sel2, mode2), ("p4", "unified"))
                    self.assertIn("share ~/.gemini storage", buf2.getvalue())

                    # Creating a new profile while p10 holds unified also keeps unified
                    r3 = _ScriptedReader(["down", "down", "enter", "enter"], prompts=["p12"])
                    with redirect_stdout(io.StringIO()):
                        sel3, mode3 = interactive_menu(
                            container, r3, ["p10", "p4"], launch_mode="unified", plain=True
                        )
                    r3.close()
                    self.assertEqual((sel3, mode3), ("p12", "unified"))
            finally:
                container.session_mgr.lease_registry.release_lease(lease)


if __name__ == "__main__":
    unittest.main()
