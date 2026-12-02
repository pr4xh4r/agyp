"""Cross-platform zero-flicker alternate-screen TUI (POSIX + Windows 10/11)."""

from __future__ import annotations

import atexit
import ctypes
import io
import os
import re
import select
import shutil
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from agyp.colors import (
    C_BLUE,
    C_CYAN,
    C_GRAY,
    C_GREEN,
    C_JOIN,
    C_RED,
    C_RESET,
    C_WHITE,
    C_YELLOW,
    pad_ansi,
    strip_ansi,
    visible_len,
)
from agyp.container import AppContainer
from agyp.quota import (
    QuotaResult,
    format_quota_4col,
    format_quota_resets,
)
from agyp.store import VALID_LAUNCH_MODES, suggest_project_name
from agyp.validation import sanitize_name, sanitize_project_name
from agyp.version import APP_NAME, VERSION

if sys.platform != "win32":
    import termios

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_ORIG_TERMIOS: Any = None
_ORIG_WIN_OUT_MODE: int | None = None
_IN_RAW_SESSION = False
_ATEXIT_REGISTERED = False


def configure_console_encoding() -> None:
    """Ensure UTF-8 stdout/stderr on Windows so Unicode symbols never crash cp1252."""
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(encoding="utf-8", errors="replace")
                except Exception:
                    pass


def _enable_win_vt_mode() -> bool:
    """Enable ENABLE_VIRTUAL_TERMINAL_PROCESSING on Windows 10/11 stdout."""
    global _ORIG_WIN_OUT_MODE
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        if not handle or handle == -1:
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if _ORIG_WIN_OUT_MODE is None:
            _ORIG_WIN_OUT_MODE = mode.value
        ENABLE_VT = 0x0004
        if not (mode.value & ENABLE_VT):
            if not kernel32.SetConsoleMode(handle, mode.value | ENABLE_VT):
                return False
        return True
    except Exception:
        return False


def _capture_orig_termios() -> None:
    global _ORIG_TERMIOS, _ATEXIT_REGISTERED
    if sys.platform != "win32":
        try:
            if _ORIG_TERMIOS is None and sys.stdin.isatty():
                _ORIG_TERMIOS = termios.tcgetattr(sys.stdin.fileno())
        except Exception:
            pass
    if not _ATEXIT_REGISTERED:
        atexit.register(_reset_terminal)
        _ATEXIT_REGISTERED = True


def _reset_terminal() -> None:
    """Restore terminal state safely on exit."""
    try:
        if sys.platform != "win32":
            if sys.stdin.isatty() and _ORIG_TERMIOS is not None:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _ORIG_TERMIOS)
        elif _ORIG_WIN_OUT_MODE is not None:
            try:
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-11)
                if handle and handle != -1:
                    kernel32.SetConsoleMode(handle, _ORIG_WIN_OUT_MODE)
            except Exception:
                pass
        sys.stdout.write("\033[?1049l")
        sys.stdout.write("\033[?25h")
        if sys.platform != "win32":
            sys.stdout.write("\033[?1000l\033[?1002l\033[?1003l\033[?1015l\033[?1006l")
            sys.stdout.write("\033[?2004l")
        sys.stdout.flush()
    except Exception:
        pass


class TerminalBuffer:
    """Render an entire TUI frame in memory with line-number tracking for exact mouse hit-testing."""

    def __init__(self, plain: bool = False) -> None:
        self.old_stdout = sys.stdout
        self.buf = io.StringIO()
        self.plain = plain
        self.current_row = 1
        self.row_map: dict[int, int] = {}

    def write(self, s: str) -> int:
        out = strip_ansi(s) if self.plain else s
        self.current_row += out.count("\n")
        self.buf.write(out.replace("\n", "\033[K\n"))
        return len(s)

    def mark_option_row(self, option_idx: int) -> None:
        """Bind the current 1-based terminal line number to `option_idx` for mouse clicks."""
        self.row_map[self.current_row] = option_idx

    def flush(self) -> None:
        pass

    def __enter__(self) -> TerminalBuffer:
        sys.stdout = self  # type: ignore[assignment]
        return self

    def __exit__(self, *args: object) -> None:
        sys.stdout = self.old_stdout
        self.old_stdout.write("\033[?2026h\033[H")
        self.old_stdout.write(self.buf.getvalue())
        self.old_stdout.write("\033[0J\033[?2026l")
        self.old_stdout.flush()


class RawTerminalSession:
    """Keep terminal in cbreak/no-echo mode across interactive session (POSIX + Windows)."""

    def __init__(self) -> None:
        self.fd = sys.stdin.fileno() if (sys.platform != "win32" and sys.stdin.isatty()) else None

    def __enter__(self) -> RawTerminalSession:
        global _IN_RAW_SESSION
        _capture_orig_termios()
        if sys.platform == "win32":
            _enable_win_vt_mode()
            _IN_RAW_SESSION = True
            return self

        if self.fd is not None:
            try:
                raw_attr = termios.tcgetattr(self.fd)
                raw_attr[3] &= ~(termios.ECHO | termios.ICANON | getattr(termios, "ISIG", 0))
                if hasattr(termios, "ECHOCTL"):
                    raw_attr[3] &= ~termios.ECHOCTL
                if hasattr(termios, "ECHONL"):
                    raw_attr[3] &= ~termios.ECHONL
                raw_attr[6][termios.VMIN] = 1
                raw_attr[6][termios.VTIME] = 0
                termios.tcsetattr(self.fd, termios.TCSADRAIN, raw_attr)
                _IN_RAW_SESSION = True
                # Enable click + wheel tracking (1000 + SGR 1006) without drag-motion spam (1002)
                sys.stdout.write("\033[?1000h\033[?1006h")
                sys.stdout.flush()
            except Exception:
                pass
        return self

    def __exit__(self, *args: object) -> None:
        global _IN_RAW_SESSION
        _IN_RAW_SESSION = False
        if sys.platform == "win32":
            return
        try:
            sys.stdout.write("\033[?1006l\033[?1002l\033[?1000l")
            sys.stdout.flush()
        except Exception:
            pass
        if self.fd is not None and _ORIG_TERMIOS is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, _ORIG_TERMIOS)
            except Exception:
                pass


class InputReader:
    """Cross-platform key/mouse/tick reader with buffered FIFO escape parsing."""

    _IGNORED = object()
    _INCOMPLETE = object()

    def __init__(self) -> None:
        self._tick_event = threading.Event()
        self._rx_buf = bytearray()
        if sys.platform != "win32":
            self._pipe_r, self._pipe_w = os.pipe()
        else:
            self._pipe_r = self._pipe_w = -1

    def notify_tick(self) -> None:
        self._tick_event.set()
        if sys.platform != "win32" and self._pipe_w >= 0:
            try:
                os.write(self._pipe_w, b"\x00")
            except OSError:
                pass

    def close(self) -> None:
        if sys.platform != "win32":
            for fd in (self._pipe_r, self._pipe_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._pipe_r = self._pipe_w = -1

    def drain(self) -> None:
        self._rx_buf.clear()
        if not sys.stdin.isatty():
            return
        if sys.platform == "win32":
            import msvcrt

            while msvcrt.kbhit():
                try:
                    msvcrt.getwch()
                except Exception:
                    break
            return

        fd = sys.stdin.fileno()
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
        except Exception:
            pass
        while True:
            r, _, _ = select.select([fd], [], [], 0.005)
            if r:
                try:
                    if not os.read(fd, 1024):
                        break
                except Exception:
                    break
            else:
                break

    def prompt_input(self, prompt_text: str) -> str:
        """Prompt user for text line while temporarily restoring cooked/echo mode."""
        self.drain()
        if sys.platform == "win32":
            try:
                return input(prompt_text)
            finally:
                self.drain()

        fd = sys.stdin.fileno() if sys.stdin.isatty() else None
        try:
            sys.stdout.write("\033[?1006l\033[?1002l\033[?1000l")
            sys.stdout.flush()
        except Exception:
            pass
        if fd is not None and _ORIG_TERMIOS is not None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, _ORIG_TERMIOS)
            except Exception:
                pass
        try:
            return input(prompt_text)
        finally:
            self.drain()
            if fd is not None and _IN_RAW_SESSION:
                try:
                    raw_attr = termios.tcgetattr(fd)
                    raw_attr[3] &= ~(termios.ECHO | termios.ICANON | getattr(termios, "ISIG", 0))
                    if hasattr(termios, "ECHOCTL"):
                        raw_attr[3] &= ~termios.ECHOCTL
                    if hasattr(termios, "ECHONL"):
                        raw_attr[3] &= ~termios.ECHONL
                    raw_attr[6][termios.VMIN] = 1
                    raw_attr[6][termios.VTIME] = 0
                    termios.tcsetattr(fd, termios.TCSADRAIN, raw_attr)
                    sys.stdout.write("\033[?1000h\033[?1006h")
                    sys.stdout.flush()
                except Exception:
                    pass

    def get_key(self) -> str | tuple[str, int, int]:
        if not sys.stdin.isatty():
            return "other"

        if sys.platform == "win32":
            return self._get_key_win32()
        return self._get_key_posix()

    def _get_key_win32(self) -> str | tuple[str, int, int]:
        import msvcrt

        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    ch2 = msvcrt.getwch()
                    if ch == "\x00" and ch2 == "?":
                        return "refresh"
                    return {
                        "H": "up",
                        "P": "down",
                        "K": "left",
                        "M": "right",
                        "G": "home",
                        "O": "end",
                    }.get(ch2, "other")
                if ch == "\t":
                    return "tab"
                if ch == "\x10":
                    return "project_key"
                if ch in ("p", "P"):
                    return "project_key"
                if ch == "\x12":
                    return "refresh"
                if ch in ("\r", "\n"):
                    return "enter"
                if ch == "\x03":
                    return "ctrl_c"
                if ch == "\x1b":
                    return "escape"
                if ch in ("\x08", "\x7f"):
                    return "backspace"
                if ch == "/":
                    return "filter_key"
                if "1" <= ch <= "9":
                    return ("digit", int(ch))
                return "other"

            if self._tick_event.is_set():
                self._tick_event.clear()
                return "tick"

            self._tick_event.wait(0.05)

    def _parse_next_from_buf(self) -> Any:
        """Consume and return ONE event from `self._rx_buf`, `_IGNORED`, or `_INCOMPLETE`."""
        if not self._rx_buf:
            return self._INCOMPLETE

        b0 = self._rx_buf[0]
        if b0 in (13, 10):  # \r or \n
            del self._rx_buf[0]
            if b0 == 13 and self._rx_buf and self._rx_buf[0] == 10:
                del self._rx_buf[0]
            return "enter"
        if b0 == 9:  # \t (Tab)
            del self._rx_buf[0]
            return "tab"
        if b0 == 16:  # \x10 (Ctrl+P)
            del self._rx_buf[0]
            return "project_key"
        if b0 in (ord("p"), ord("P")):
            del self._rx_buf[0]
            return "project_key"
        if b0 == 18:  # \x12 (Ctrl+R)
            del self._rx_buf[0]
            return "refresh"
        if b0 == 3:
            del self._rx_buf[0]
            return "ctrl_c"
        if b0 in (8, 127):
            del self._rx_buf[0]
            return "backspace"
        if b0 == ord("/"):
            del self._rx_buf[0]
            return "filter_key"
        if ord("1") <= b0 <= ord("9"):
            del self._rx_buf[0]
            return ("digit", b0 - ord("0"))

        if b0 != 27:  # non-ESC byte
            del self._rx_buf[0]
            return "other"

        # ESC sequence parsing
        if len(self._rx_buf) < 2:
            return self._INCOMPLETE

        b1 = self._rx_buf[1]

        # SS3: \x1b O <char>
        if b1 == ord("O"):
            if len(self._rx_buf) < 3:
                return self._INCOMPLETE
            b2 = chr(self._rx_buf[2])
            del self._rx_buf[:3]
            return {
                "A": "up",
                "B": "down",
                "C": "right",
                "D": "left",
                "H": "home",
                "F": "end",
            }.get(b2, self._IGNORED)

        # CSI: \x1b [ ...
        if b1 == ord("["):
            if len(self._rx_buf) < 3:
                return self._INCOMPLETE

            # X10 mouse: \x1b [ M btn col row
            if self._rx_buf[2] == ord("M"):
                if len(self._rx_buf) < 6:
                    return self._INCOMPLETE
                btn = self._rx_buf[3] - 32
                col = self._rx_buf[4] - 32
                row = self._rx_buf[5] - 32
                del self._rx_buf[:6]
                if btn == 64:
                    return "up"
                if btn == 65:
                    return "down"
                if btn == 0:
                    return ("click", row, col)
                return self._IGNORED

            # SGR 1006 mouse or standard CSI ending in 0x40..0x7E
            end_idx: int | None = None
            limit = min(len(self._rx_buf), 48)
            for idx in range(2, limit):
                byte = self._rx_buf[idx]
                if 0x40 <= byte <= 0x7E:
                    end_idx = idx
                    break

            if end_idx is None:
                if len(self._rx_buf) >= 48:
                    # Malformed/unterminated CSI: drop ESC and continue
                    del self._rx_buf[0]
                    return "escape"
                return self._INCOMPLETE

            seq = bytes(self._rx_buf[: end_idx + 1])
            del self._rx_buf[: end_idx + 1]

            if seq.startswith(b"\x1b[<"):
                m = re.match(
                    r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])$",
                    seq.decode("latin1", errors="ignore"),
                )
                if m:
                    btn = int(m.group(1))
                    col = int(m.group(2))
                    row = int(m.group(3))
                    state = m.group(4)
                    if state == "M":
                        if btn == 64:
                            return "up"
                        if btn == 65:
                            return "down"
                        if btn == 0:
                            return ("click", row, col)
                    return self._IGNORED

            final = chr(seq[-1])
            if final == "A":
                return "up"
            if final == "B":
                return "down"
            if final == "C":
                return "right"
            if final == "D":
                return "left"
            if final == "H" or seq == b"\x1b[1~":
                return "home"
            if final == "F" or seq == b"\x1b[4~":
                return "end"
            if seq == b"\x1b[15~":  # F5
                return "refresh"
            return self._IGNORED

        # Lone ESC followed by unrelated byte -> return escape, keep following byte intact
        del self._rx_buf[0]
        return "escape"

    def _get_key_posix(self) -> str | tuple[str, int, int]:
        fd = sys.stdin.fileno()
        must_restore = False
        saved = None

        if not _IN_RAW_SESSION:
            try:
                saved = termios.tcgetattr(fd)
                raw = termios.tcgetattr(fd)
                raw[3] &= ~(termios.ECHO | termios.ICANON | getattr(termios, "ISIG", 0))
                if hasattr(termios, "ECHOCTL"):
                    raw[3] &= ~termios.ECHOCTL
                if hasattr(termios, "ECHONL"):
                    raw[3] &= ~termios.ECHONL
                raw[6][termios.VMIN] = 1
                raw[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSADRAIN, raw)
                must_restore = True
            except Exception:
                pass

        try:
            watch = [fd] + ([self._pipe_r] if self._pipe_r >= 0 else [])
            while True:
                # 1. Drain any complete event already queued in _rx_buf instantaneously
                while True:
                    parsed = self._parse_next_from_buf()
                    if parsed is self._IGNORED:
                        continue
                    if parsed is not self._INCOMPLETE:
                        return parsed
                    break

                # 2. If a partial ESC sequence is waiting at front of _rx_buf, allow brief 20ms follow-up
                if self._rx_buf:
                    r_esc, _, _ = select.select([fd], [], [], 0.02)
                    if r_esc:
                        try:
                            chunk = os.read(fd, 256)
                            if chunk:
                                self._rx_buf.extend(chunk)
                                continue
                        except Exception:
                            pass
                    # No trailing bytes arrived in 20ms -> lone ESC key
                    del self._rx_buf[0]
                    return "escape"

                # 3. Block cleanly on stdin + tick pipe
                try:
                    r, _, _ = select.select(watch, [], [])
                except Exception:
                    return "other"

                if self._pipe_r >= 0 and self._pipe_r in r:
                    try:
                        os.read(self._pipe_r, 64)
                    except Exception:
                        pass
                    self._tick_event.clear()
                    if fd not in r:
                        return "tick"

                if fd in r:
                    try:
                        chunk = os.read(fd, 256)
                    except Exception:
                        return "other"
                    if not chunk:
                        return "other"
                    self._rx_buf.extend(chunk)
        finally:
            if must_restore and saved is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                except Exception:
                    pass


def clear_screen() -> None:
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def draw_header(plain: bool = False) -> None:
    brand = f"{APP_NAME}  v{VERSION}"
    beta = "(CROSS-PLATFORM)"
    pad = " " * max(0, (len(APP_NAME) - len(beta)) // 2)
    if plain:
        print(f"  {brand} {beta}")
        print("\n" + "-" * 53 + "\n")
        return

    print(
        f"       \033[38;2;237;125;49m▄\033[38;2;237;125;49m▀\033[38;2;225;85;53m▀\033[38;2;225;85;53m▄\033[0m       "
    )
    print(
        f"      \033[38;2;226;166;59m▀\033[38;2;232;134;54m▀\033[38;2;237;125;49m▀\033[38;2;225;85;53m▀\033[38;2;211;64;71m▀\033[38;2;211;64;71m▀\033[0m      "
    )
    print(
        f"     \033[38;2;125;180;82m▀\033[38;2;125;180;82m▀\033[38;2;161;179;71m▀\033[38;2;213;137;67m▀\033[38;2;225;85;53m▀\033[38;2;162;94;153m▀\033[38;2;162;94;153m▀\033[38;2;162;94;153m▀\033[0m     {C_WHITE}{brand}{C_RESET}"
    )
    print(
        f"    \033[38;2;108;190;90m▄\033[38;2;71;135;214m▀\033[38;2;71;135;214m▀    \033[38;2;104;113;200m▀\033[38;2;100;102;203m▀\033[38;2;100;102;203m▄\033[0m    {C_YELLOW}{pad}{beta}{C_RESET}"
    )
    print(
        f"   \033[38;2;85;181;222m▄\033[38;2;71;135;214m▀\033[38;2;71;135;214m▀      \033[38;2;71;135;214m▀\033[38;2;71;135;214m▀\033[38;2;71;135;214m▄\033[0m   "
    )
    print(f"\n{C_GRAY}─────────────────────────────────────────────────────{C_RESET}\n")


def show_community(reader: InputReader, plain: bool = False) -> None:
    light = "\033[38;2;112;230;39m"
    mid = "\033[38;2;71;200;50m"
    dark = "\033[38;2;30;160;18m"
    logo = [
        f"     {light}█▄ ▄█{C_RESET}",
        f"      {mid}▀█▀{C_RESET}",
        f"     {dark}█▀ ▀█{C_RESET}",
    ]
    links = [
        ("  X (Twitter)", "https://x.com/buildx_main"),
        ("  Telegram", "https://t.me/buildx_main"),
        ("  Reddit", "https://reddit.com/r/buildx_main"),
        ("  Discord", "https://discord.gg/ShZRBUZ7AX"),
        ("←  Go Back", None),
    ]
    idx = 0
    while True:
        with TerminalBuffer(plain=plain) as tbuf:
            draw_header(plain=plain)
            if not plain:
                for line in logo:
                    print(line)
            print(f"\n {C_WHITE}Join the Build x Community!{C_RESET}\n")
            for i, (label, url) in enumerate(links):
                tbuf.mark_option_row(i)
                if i == idx:
                    if url:
                        print(f"  {C_BLUE}❯ {label}{C_RESET}  \033[38;2;100;100;100m{url}\033[0m")
                    else:
                        print(f"  {C_BLUE}❯ {label}{C_RESET}")
                else:
                    if url:
                        print(f"    {C_GRAY}{label}{C_RESET}  \033[38;2;100;100;100m{url}\033[0m")
                    else:
                        print(f"    {C_GRAY}{label}{C_RESET}")
            print(
                f"\n {C_GRAY}↑/↓ or scroll to move · Enter or click to open · Esc to go back{C_RESET}"
            )

        while True:
            key = reader.get_key()
            if key in ("tick", "other"):
                continue
            break
        if key == "up":
            idx = (idx - 1) % len(links)
        elif key == "down":
            idx = (idx + 1) % len(links)
        elif isinstance(key, tuple) and key[0] == "click":
            clicked_idx = tbuf.row_map.get(key[1])
            if clicked_idx is not None:
                idx = clicked_idx
                key = "enter"

        if key == "enter":
            url = links[idx][1]
            if url:
                webbrowser.open(url)
            else:
                reader.drain()
                return
        elif key in ("ctrl_c", "escape", "backspace"):
            reader.drain()
            return


def ask_mode(
    reader: InputReader, plain: bool = False, initial_mode: str = "isolated"
) -> str:
    options = [
        ("isolated", "Isolated", "(Incognito) · Each profile 100% separate · clean history & tokens"),
        ("unified", "Unified", "Shared storage in ~/.gemini · isolated per-account auth"),
        ("project", "Project", "Shared per-project history (e.g. filo) · isolated per-account auth"),
        ("community", "", ""),
        ("quit", "", ""),
    ]
    mode_keys = [o[0] for o in options]
    idx = mode_keys.index(initial_mode) if initial_mode in mode_keys else 0
    while True:
        with TerminalBuffer(plain=plain) as tbuf:
            draw_header(plain=plain)
            print(f" {C_WHITE}Choose launch mode:{C_RESET}\n")
            for i, (label, tag, desc) in enumerate(options):
                tbuf.mark_option_row(i)
                if i == idx:
                    if label == "quit":
                        print(f"  {C_BLUE}❯ {C_GRAY}✕ Quit{C_RESET}")
                    elif label == "community":
                        print(f"  {C_BLUE}❯ {C_JOIN}◆ Community{C_RESET}")
                    else:
                        print(f"  {C_BLUE}❯ {C_WHITE}{tag}{C_RESET}  {C_GRAY}{desc}{C_RESET}")
                else:
                    if label == "quit":
                        print(f"    {C_GRAY}✕ Quit{C_RESET}")
                    elif label == "community":
                        print(f"    {C_JOIN}◆ Community{C_RESET}")
                    else:
                        print(f"    {C_GRAY}{tag}{C_RESET}  {C_GRAY}{desc}{C_RESET}")
            print(f"\n {C_GRAY}↑/↓ or scroll to move · Enter or click to confirm{C_RESET}")

        while True:
            key = reader.get_key()
            if key in ("tick", "other", "project_key", "tab", "refresh", "filter_key"):
                continue
            break
        if key == "up":
            idx = (idx - 1) % len(options)
        elif key == "down":
            idx = (idx + 1) % len(options)
        elif key == "home":
            idx = 0
        elif key == "end":
            idx = len(options) - 1
        elif isinstance(key, tuple) and key[0] == "digit":
            d = int(key[1])
            if 1 <= d <= len(options):
                idx = d - 1
                key = "enter"
        elif isinstance(key, tuple) and key[0] == "click":
            clicked_idx = tbuf.row_map.get(key[1])
            if clicked_idx is not None:
                idx = clicked_idx
                key = "enter"

        if key == "enter":
            lbl = options[idx][0]
            reader.drain()
            if lbl == "quit":
                return "EXIT"
            if lbl == "community":
                show_community(reader, plain=plain)
                reader.drain()
            else:
                return lbl
        elif key in ("ctrl_c", "escape"):
            reader.drain()
            return "EXIT"


def interactive_menu(
    container: AppContainer,
    reader: InputReader,
    profiles: list[str],
    launch_mode: str = "isolated",
    plain: bool = False,
    start_with_mode_picker: bool = False,
) -> tuple[str | None, str]:
    mode = "choose_mode" if start_with_mode_picker else "main"
    selected_name = container.config_mgr.get_selected_profile()
    current_idx = profiles.index(selected_name) if selected_name in profiles else 0
    scroll_offset = 0
    options: list[str] = []
    cwd = Path.cwd()
    active_project: str | None = container.project_store.resolve_project_for_path(cwd)
    suggested_project: str = suggest_project_name(cwd, stop_at=container.paths.system_home)
    saved_projects_cache: list[dict[str, Any]] = []
    visible_projects: list[dict[str, Any]] = []
    project_actions: list[tuple[str, str]] = []
    visible_profiles: list[str] = list(profiles)
    filter_text: str = ""
    pending_launch_profile: str | None = None
    import_source_profile: str | None = None
    project_pick_return_to: str = "main"

    def _preferred_profile_name() -> str | None:
        if launch_mode == "project" and active_project:
            lp = container.project_store.get_last_profile(active_project)
            if lp and lp in visible_profiles:
                return lp
        return selected_name if selected_name in visible_profiles else None

    def _preferred_profile_idx() -> int:
        pref = _preferred_profile_name()
        return visible_profiles.index(pref) if pref in visible_profiles else 0

    def _prompt_filter() -> str:
        sys.stdout.write("\033[?1049l\033[?25h")
        sys.stdout.flush()
        try:
            clear_screen()
            draw_header(plain=plain)
            prompt_msg = " Filter (empty to clear): " if plain else f" {C_CYAN}Filter{C_RESET} {C_GRAY}(empty to clear){C_RESET}: "
            return reader.prompt_input(prompt_msg).strip()
        except (EOFError, KeyboardInterrupt):
            return ""
        finally:
            sys.stdout.write("\033[?1049h\033[?25l")
            sys.stdout.flush()

    def _is_at_system_home() -> bool:
        try:
            return cwd.resolve() == container.paths.system_home.resolve()
        except OSError:
            return False

    def _suggest_project_folder(proj_name: str) -> Path:
        sys_home = container.paths.system_home
        for cand in (
            sys_home / proj_name,
            sys_home / "projects" / proj_name,
            sys_home / "code" / proj_name,
            sys_home / "dev" / proj_name,
        ):
            if cand.is_dir():
                return cand
        return sys_home / proj_name

    def _prompt_project_folder(proj_name: str) -> Path | None:
        default_dir = _suggest_project_folder(proj_name)
        sys.stdout.write("\033[?1049l\033[?25h")
        sys.stdout.flush()
        try:
            clear_screen()
            draw_header(plain=plain)
            print(f" {C_CYAN}Project:{C_RESET} {proj_name}")
            print(f" {C_GRAY}Tip: Enter accepts [{default_dir}] (created if missing), Ctrl+C cancels{C_RESET}\n")
            prompt_msg = f" Project folder [{default_dir}]: "
            if not plain:
                prompt_msg = f" {C_CYAN}Project folder{C_RESET} {C_GRAY}[{default_dir}]{C_RESET}: "
            raw_dir = reader.prompt_input(prompt_msg)
        except (EOFError, KeyboardInterrupt):
            return None
        finally:
            sys.stdout.write("\033[?1049h\033[?25l")
            sys.stdout.flush()
        raw_clean = raw_dir.strip()
        target = Path(raw_clean).expanduser() if raw_clean else default_dir
        if not target.is_absolute():
            target = cwd / target
        try:
            return target.resolve()
        except OSError:
            return target

    def _prompt_and_save_project() -> str | None:
        nonlocal active_project
        at_home = _is_at_system_home()
        sys.stdout.write("\033[?1049l\033[?25h")
        sys.stdout.flush()
        try:
            clear_screen()
            draw_header(plain=plain)
            if not at_home:
                print(f" {C_GRAY}Folder:{C_RESET} {cwd}")
            print(f" {C_GRAY}Tip: press Enter to accept [{suggested_project}], or Ctrl+C to go back{C_RESET}\n")
            prompt_msg = f" Project name [{suggested_project}]: "
            if not plain:
                prompt_msg = f" {C_CYAN}Project name{C_RESET} {C_GRAY}[{suggested_project}]{C_RESET}: "
            raw = reader.prompt_input(prompt_msg)
        except (EOFError, KeyboardInterrupt):
            sys.stdout.write("\033[?1049h\033[?25l")
            sys.stdout.flush()
            return None
        sys.stdout.write("\033[?1049h\033[?25l")
        sys.stdout.flush()

        candidate = raw.strip() or suggested_project
        chosen = sanitize_project_name(candidate)
        if not chosen:
            print(
                f"\n {C_RED}Invalid project name '{candidate}'. Use letters, numbers, '_', '-', spaces (no leading '-').{C_RESET}"
            )
            time.sleep(1.2)
            return None

        if at_home:
            folder = _prompt_project_folder(chosen)
            if folder is None:
                return None
            container.project_store.set_workspace_dir(chosen, folder)
        else:
            container.project_store.save_project(chosen, bind_path=cwd)
        container.config_mgr.set_active_project(chosen)
        active_project = chosen
        return chosen

    def _enter_project_picker(return_to: str | None = None) -> None:
        nonlocal mode, current_idx, saved_projects_cache, project_pick_return_to, filter_text
        if return_to is not None:
            project_pick_return_to = return_to
        filter_text = ""
        saved_projects_cache = container.project_store.list_projects(include_disk=False)
        mode = "project_pick"
        if active_project:
            names = [p["name"] for p in saved_projects_cache]
            current_idx = (names.index(active_project) + 1) if active_project in names else 0
        else:
            current_idx = 0

    def _fast_email(p: str) -> str | None:
        pdir = container.paths.profile_dir(p)
        meta = container.store.load_meta(p)
        if meta.get("email") and (
            (pdir / ".auth_saved").is_file() or container.token_mgr.has_local_token_files(pdir)
        ):
            return str(meta["email"])
        return None

    email_cache: dict[str, str | None] = {p: _fast_email(p) for p in profiles}
    max_email_len = max((len(email_cache.get(p) or "") for p in profiles), default=0)
    _G5W, _GKW, _C5W, _CKW = 10, 10, 10, 10

    def _refresh_email_cache() -> None:
        nonlocal email_cache, max_email_len
        email_cache = {p: container.profile_mgr.get_profile_email(p) for p in profiles}
        max_email_len = max((len(email_cache.get(p) or "") for p in profiles), default=0)

    spin_frame = [0]
    stop_ticker = threading.Event()
    ticker_lock = threading.Lock()
    ticker_active = [False]
    refreshing_flag = [False]
    fetch_gen = [0]

    def _start_ticker() -> None:
        with ticker_lock:
            if ticker_active[0]:
                return
            ticker_active[0] = True

        def _quota_ticker() -> None:
            ticks = 0
            try:
                while ticks < 25 and not stop_ticker.is_set():
                    if stop_ticker.wait(0.45):
                        break
                    ticks += 1
                    cur_profiles = list(profiles)
                    all_done = not refreshing_flag[0] and all(
                        container.quota_mgr.get_cached_mem(p) is not None for p in cur_profiles
                    )
                    reader.notify_tick()
                    if all_done:
                        break
            finally:
                with ticker_lock:
                    ticker_active[0] = False

        threading.Thread(target=_quota_ticker, daemon=True).start()

    def _start_fetch(force_refresh: bool = False) -> None:
        fetch_gen[0] += 1
        my_gen = fetch_gen[0]
        target_profiles = list(profiles)
        if force_refresh:
            container.quota_mgr.clear_mem_cache()
        refreshing_flag[0] = True
        _start_ticker()

        def _worker() -> None:
            nonlocal email_cache, max_email_len
            try:
                updated = {
                    p: container.profile_mgr.get_profile_email(p)
                    for p in target_profiles
                    if container.store.exists(p)
                }
                if my_gen != fetch_gen[0]:
                    return
                email_cache = updated
                max_email_len = max((len(updated.get(p) or "") for p in target_profiles), default=0)
                reader.notify_tick()
                live_targets = [p for p in target_profiles if container.store.exists(p)]
                container.quota_mgr.batch_get_quotas(
                    live_targets, refresh=force_refresh, network=True
                )
            finally:
                if my_gen == fetch_gen[0]:
                    refreshing_flag[0] = False
                reader.notify_tick()

        threading.Thread(target=_worker, daemon=True).start()

    _start_fetch(force_refresh=False)

    def build_options() -> None:
        nonlocal options, visible_profiles, visible_projects, project_actions
        q_filter = filter_text.strip().lower()
        if mode == "main":
            visible_profiles = (
                [
                    p
                    for p in profiles
                    if q_filter in p.lower() or q_filter in (email_cache.get(p) or "").lower()
                ]
                if q_filter
                else list(profiles)
            )
            proj_lbl = (
                f"{C_CYAN}◈ Project: {active_project}{C_RESET}"
                if active_project
                else f"{C_CYAN}◈ Name / Select Project{C_RESET}"
            )
            options = visible_profiles + [
                "+ Add Profile",
                "~ Rename Profile",
                "- Delete Profile",
                f"{C_JOIN}◆ Community{C_RESET}",
                f"{C_GRAY}⇄ Switch Mode{C_RESET}",
                proj_lbl,
                f"{C_GRAY}✕ Quit{C_RESET}",
            ]
        elif mode in ("delete", "rename", "project_import_prof"):
            visible_profiles = list(profiles)
            options = visible_profiles + [f"{C_GRAY}← Back{C_RESET}"]
        elif mode == "create":
            options = [f"{C_GREEN}› Enter Profile Name{C_RESET}", f"{C_GRAY}← Back{C_RESET}"]
        elif mode == "project_pick":
            visible_projects = (
                [p for p in saved_projects_cache if q_filter in p["name"].lower()]
                if q_filter
                else list(saved_projects_cache)
            )
            items = [f"{C_GREEN}+ Name & Save New Project{C_RESET}"]
            items.extend(p["name"] for p in visible_projects)
            project_actions = []
            if active_project:
                project_actions.append(("unbind", f"{C_YELLOW}× Unbind Current Folder{C_RESET}"))
            if saved_projects_cache:
                project_actions.append(("set_dir", "⌖ Set Project Folder"))
                project_actions.append(("rename", "~ Rename Project"))
                project_actions.append(("delete", "- Delete Project"))
            if profiles:
                project_actions.append(("import", f"{C_CYAN}⇄ Import History from Profile{C_RESET}"))
            project_actions.append(("back", f"{C_GRAY}← Back{C_RESET}"))
            items.extend(lbl for _, lbl in project_actions)
            options = items
        elif mode in ("project_set_dir", "project_rename", "project_delete", "project_import_proj"):
            visible_projects = list(saved_projects_cache)
            options = [p["name"] for p in visible_projects] + [f"{C_GRAY}← Back{C_RESET}"]

    try:
        while True:
            if mode == "choose_mode":
                chosen_mode = ask_mode(reader, plain=plain, initial_mode=launch_mode)
                if chosen_mode == "EXIT":
                    return "EXIT", launch_mode
                launch_mode = chosen_mode
                try:
                    container.config_mgr.set_launch_mode(launch_mode)
                except Exception:
                    pass
                if launch_mode == "project":
                    active_project = container.project_store.resolve_project_for_path(cwd)
                    pending_launch_profile = None
                    _enter_project_picker(return_to="choose_mode")
                else:
                    mode = "main"
                    filter_text = ""
                    visible_profiles = list(profiles)
                    current_idx = _preferred_profile_idx()
                reader.drain()
                continue

            build_options()
            if current_idx >= len(options):
                current_idx = max(0, len(options) - 1)

            term_lines = shutil.get_terminal_size((80, 24)).lines
            max_visible = max(5, term_lines - 16)
            max_name_len = max((len(p) for p in profiles), default=4)
            live_sessions = container.session_mgr.lease_registry.list_active_sessions()
            active_counts: dict[str, int] = {}
            active_modes: dict[str, set[str]] = {}
            for s in live_sessions:
                sp = s.get("profile")
                if sp:
                    sp_s = str(sp)
                    active_counts[sp_s] = active_counts.get(sp_s, 0) + 1
                    active_modes.setdefault(sp_s, set()).add(str(s.get("mode") or "isolated"))
            if not active_counts:
                # Also detect legacy single-lock active session if running alongside upgraded TUI
                tx = container.recovery_mgr.read_active_transaction()
                if tx and tx.get("profile"):
                    tx_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
                    if tx_pid and container.platform.is_pid_running(tx_pid):
                        tp = str(tx["profile"])
                        active_counts[tp] = 1
                        active_modes[tp] = {str(tx.get("mode") or "unified")}
            if len(options) <= max_visible:
                scroll_offset = 0
            else:
                if current_idx < scroll_offset:
                    scroll_offset = current_idx
                elif current_idx >= scroll_offset + max_visible:
                    scroll_offset = current_idx - max_visible + 1
                scroll_offset = max(0, min(scroll_offset, len(options) - max_visible))

            vis_start = scroll_offset
            vis_end = min(len(options), scroll_offset + max_visible)

            with TerminalBuffer(plain=plain) as tbuf:
                spin_frame[0] += 1
                spin_char = _SPINNER[spin_frame[0] % len(_SPINNER)]
                draw_header(plain=plain)
                if mode == "main":
                    if launch_mode == "isolated":
                        mode_label = "\033[38;2;112;230;39mIsolated (Incognito)\033[0m"
                    elif launch_mode == "unified":
                        mode_label = f"{C_YELLOW}Unified{C_RESET}"
                    elif active_project:
                        mode_label = f"{C_CYAN}Project ({active_project}){C_RESET}"
                    else:
                        mode_label = f"{C_YELLOW}Project (unnamed — Enter/P to name){C_RESET}"
                    if active_counts:
                        parts = [
                            f"{ap}×{cnt}" if cnt > 1 else ap
                            for ap, cnt in active_counts.items()
                        ]
                        active_banner = f"  {C_GRAY}· active:{C_RESET} {C_GREEN}{', '.join(parts)}{C_RESET}"
                    else:
                        active_banner = ""
                    filter_banner = (
                        f"  {C_GRAY}· filter:{C_RESET} {C_CYAN}{filter_text}{C_RESET}"
                        if filter_text
                        else ""
                    )
                    print(
                        f" {C_WHITE}Select a profile to launch:{C_RESET}  {C_GRAY}mode:{C_RESET} {mode_label}{active_banner}{filter_banner}\n"
                    )
                elif mode == "delete":
                    print(f" {C_RED}Select a profile to delete:{C_RESET}\n")
                    if not profiles:
                        print(f" {C_GRAY}  (No profiles exist yet.){C_RESET}\n")
                elif mode == "rename":
                    print(f" {C_YELLOW}Select a profile to rename:{C_RESET}\n")
                    if not profiles:
                        print(f" {C_GRAY}  (No profiles exist yet.){C_RESET}\n")
                elif mode == "create":
                    print(f" {C_GREEN}Create New Profile:{C_RESET}\n")
                elif mode == "project_pick":
                    f_tag = f"  {C_GRAY}· filter:{C_RESET} {C_CYAN}{filter_text}{C_RESET}" if filter_text else ""
                    print(
                        f" {C_CYAN}Select or Name Project:{C_RESET}  {C_GRAY}{cwd}{C_RESET}{f_tag}\n"
                    )
                elif mode == "project_set_dir":
                    print(f" {C_CYAN}Select a project to set its folder:{C_RESET}\n")
                elif mode == "project_rename":
                    print(f" {C_YELLOW}Select a project to rename:{C_RESET}\n")
                elif mode == "project_delete":
                    print(f" {C_RED}Select a project to delete:{C_RESET}\n")
                elif mode == "project_import_prof":
                    print(f" {C_CYAN}Import history from which profile?{C_RESET}\n")
                elif mode == "project_import_proj":
                    print(f" {C_CYAN}Import '{import_source_profile}' into which project?{C_RESET}\n")

                if vis_start > 0:
                    print(f"   {C_GRAY}▲ {vis_start} more above{C_RESET}")

                proj_last_prof = (
                    container.project_store.get_last_profile(active_project)
                    if (mode == "main" and launch_mode == "project" and active_project)
                    else None
                )
                for i in range(vis_start, vis_end):
                    opt = options[i]
                    tbuf.mark_option_row(i)
                    suffix = ""
                    is_prof = i < len(visible_profiles) and mode in ("main", "delete", "rename", "project_import_prof")
                    if is_prof:
                        email = email_cache.get(opt)
                        last_tag = (
                            f" {C_CYAN}★ last{C_RESET}"
                            if (proj_last_prof and opt == proj_last_prof)
                            else ""
                        )
                        if email:
                            is_dupe = any(p != opt and email_cache.get(p) == email for p in profiles)
                            dupe_tag = f" {C_YELLOW}(dupe){C_RESET}" if is_dupe else ""
                            email_pad = " " * max(0, max_email_len - len(email))
                            q: QuotaResult | None = container.quota_mgr.get_cached_mem(opt)
                            if q is None:
                                sp = f"{C_GRAY}{spin_char}{C_RESET}"
                                q_part = (
                                    f"  {pad_ansi(sp, _G5W)}"
                                    f"  {pad_ansi('', _GKW)}"
                                    f"  {pad_ansi('', _C5W)}"
                                    f"  {pad_ansi('', _CKW)}"
                                )
                            elif q.failed:
                                if q.is_expired or q.error == "expired":
                                    q_part = f"  {C_YELLOW}[session expired — login on launch]{C_RESET}"
                                elif q.error == "no_token":
                                    q_part = f"  {C_YELLOW}[no token — login on launch]{C_RESET}"
                                else:
                                    q_part = f"  {C_GRAY}— {q.error or 'unreachable'}{C_RESET}"
                            else:
                                g5h, gwk, c5h, cwk = format_quota_4col(q, no_color=plain)
                                stale_tag = f" {C_GRAY}(stale){C_RESET}" if q.source == "stale" else ""
                                q_part = (
                                    f"  {pad_ansi(g5h, _G5W)}"
                                    f"  {pad_ansi(gwk, _GKW)}"
                                    f"  {pad_ansi(c5h, _C5W)}"
                                    f"  {pad_ansi(cwk, _CKW)}{stale_tag}"
                                    if any([g5h, gwk, c5h, cwk])
                                    else f"  {C_GRAY}— no quota data{C_RESET}"
                                )
                            if mode == "main" and opt in active_counts:
                                mset = active_modes.get(opt, set())
                                if "project" in mset:
                                    m_lbl = "project"
                                elif "unified" in mset or "unified_shared" in mset:
                                    m_lbl = "unified"
                                else:
                                    m_lbl = "active"
                                c_lbl = f"×{active_counts[opt]}" if active_counts[opt] > 1 else ""
                                active_tag = f" {C_GREEN}● {m_lbl}{c_lbl}{C_RESET}"
                            else:
                                active_tag = ""
                            suffix = f"  {C_CYAN}[{email}]{C_RESET}{email_pad}{dupe_tag}{last_tag}{active_tag}{q_part}"
                        else:
                            suffix = f"  {C_YELLOW}[no account — login on launch]{C_RESET}{last_tag}"
                    elif mode == "project_pick" and 1 <= i <= len(visible_projects):
                        p_entry = visible_projects[i - 1]
                        ws = container.project_store.get_workspace_dir(p_entry["name"])
                        p_tag = f"  {C_CYAN}★ active{C_RESET}" if p_entry["name"] == active_project else ""
                        p_loc = (
                            f"  {C_GRAY}{ws}{C_RESET}"
                            if ws
                            else f"  {C_YELLOW}(no folder set){C_RESET}"
                        )
                        suffix = f"{p_tag}{p_loc}"

                    p_disp = f"{opt:<{max_name_len}}" if is_prof else opt
                    if i == current_idx:
                        print(f"  {C_BLUE}❯ {p_disp}{suffix}{C_RESET}")
                    else:
                        if not opt.startswith("\033"):
                            print(f"    {C_WHITE}{p_disp}{C_RESET}{suffix}")
                        else:
                            print(f"    {p_disp}{suffix}")

                if vis_end < len(options):
                    print(f"   {C_GRAY}▼ {len(options) - vis_end} more below{C_RESET}")

                reset_hint = ""
                if mode == "main" and current_idx < len(visible_profiles):
                    sel_p = visible_profiles[current_idx]
                    if launch_mode == "project" and active_project:
                        ws_dir = container.project_store.get_workspace_dir(active_project)
                        ws_hint = f" · folder: {ws_dir}" if ws_dir else ""
                        reset_hint = (
                            f"\n {C_CYAN}◈{C_RESET} {C_GRAY}Project '{active_project}': shares conversations & brain across profiles{ws_hint}.{C_RESET}"
                        )
                    elif launch_mode == "unified" and any(
                        ap != sel_p and ("unified" in mset or "login" in mset)
                        for ap, mset in active_modes.items()
                    ):
                        holder_p = next(
                            ap
                            for ap, mset in active_modes.items()
                            if ap != sel_p and ("unified" in mset or "login" in mset)
                        )
                        reset_hint = (
                            f"\n {C_YELLOW}ℹ{C_RESET} {C_GRAY}'{holder_p}' holds ~/.gemini (primary); "
                            f"'{sel_p}' will share ~/.gemini storage with isolated auth.{C_RESET}"
                        )
                    sel_q = container.quota_mgr.get_cached_mem(sel_p)
                    if sel_q and not sel_q.failed:
                        r_str = format_quota_resets(sel_q)
                        if r_str:
                            reset_hint += (
                                f"\n {C_CYAN}↻{C_RESET} {C_GRAY}{sel_p} quota refreshes:{C_RESET} "
                                f"{C_WHITE}{r_str}{C_RESET}"
                            )

                if mode == "main":
                    print(
                        f"\n {C_GRAY}↑/↓ or 1-9 launch · / filter · Tab mode · P project · Ctrl+R refresh{C_RESET}{reset_hint}"
                    )
                elif mode == "project_pick":
                    print(
                        f"\n {C_GRAY}↑/↓ or 1-9 select · / filter · Enter confirm · Esc back{C_RESET}"
                    )
                else:
                    print(
                        f"\n {C_GRAY}↑/↓ or scroll to move · Enter or click to select · Esc to go back{C_RESET}"
                    )

            while True:
                key = reader.get_key()
                if key != "other":
                    break

            if key == "tick":
                continue
            if key == "up":
                current_idx = (current_idx - 1) % len(options)
            elif key == "down":
                current_idx = (current_idx + 1) % len(options)
            elif key == "home":
                current_idx = 0
            elif key == "end":
                current_idx = len(options) - 1
            elif key == "tab" and mode == "main":
                cur_m_idx = (
                    VALID_LAUNCH_MODES.index(launch_mode)
                    if launch_mode in VALID_LAUNCH_MODES
                    else 0
                )
                launch_mode = VALID_LAUNCH_MODES[(cur_m_idx + 1) % len(VALID_LAUNCH_MODES)]
                if launch_mode == "project" and not active_project:
                    active_project = container.project_store.resolve_project_for_path(cwd)
                try:
                    container.config_mgr.set_launch_mode(launch_mode)
                except Exception:
                    pass
            elif key == "project_key" and mode == "main":
                pending_launch_profile = None
                _enter_project_picker(return_to="main")
                reader.drain()
            elif key == "filter_key" and mode in ("main", "project_pick"):
                filter_text = _prompt_filter()
                current_idx = 0
                reader.drain()
            elif isinstance(key, tuple) and key[0] == "digit":
                d = int(key[1])
                if mode == "main" and 1 <= d <= len(visible_profiles):
                    current_idx = d - 1
                    key = "enter"
                elif mode == "project_pick" and 1 <= d <= len(visible_projects):
                    current_idx = d
                    key = "enter"
            elif key == "refresh" and mode == "main":
                _start_fetch(force_refresh=True)
            elif isinstance(key, tuple) and key[0] == "click":
                clicked_idx = tbuf.row_map.get(key[1])
                if clicked_idx is not None:
                    if current_idx == clicked_idx:
                        key = "enter"
                    else:
                        current_idx = clicked_idx
            elif key == "ctrl_c":
                reader.drain()
                return "EXIT", launch_mode
            elif key == "escape":
                if filter_text:
                    filter_text = ""
                    current_idx = 0
                    reader.drain()
                elif mode == "project_pick":
                    pending_launch_profile = None
                    mode = project_pick_return_to
                    current_idx = 0
                    reader.drain()
                elif mode in ("project_set_dir", "project_rename", "project_delete", "project_import_prof"):
                    mode = "project_pick"
                    current_idx = 0
                    reader.drain()
                elif mode == "project_import_proj":
                    mode = "project_import_prof"
                    current_idx = 0
                    reader.drain()
                elif mode != "main":
                    pending_launch_profile = None
                    mode = "main"
                    current_idx = 0
                    reader.drain()
                elif start_with_mode_picker:
                    mode = "choose_mode"
                    reader.drain()

            if key == "enter":
                if mode == "main":
                    n = len(visible_profiles)
                    if current_idx < n:
                        chosen_prof = visible_profiles[current_idx]
                        if launch_mode == "project" and not active_project:
                            pending_launch_profile = chosen_prof
                            _enter_project_picker(return_to="main")
                            reader.drain()
                            continue
                        reader.drain()
                        return chosen_prof, launch_mode
                    if current_idx == n:
                        mode = "create"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 1:
                        filter_text = ""
                        mode = "rename"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 2:
                        filter_text = ""
                        mode = "delete"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 3:
                        show_community(reader, plain=plain)
                        reader.drain()
                    elif current_idx == n + 4:
                        mode = "choose_mode"
                        reader.drain()
                    elif current_idx == n + 5:
                        pending_launch_profile = None
                        _enter_project_picker(return_to="main")
                        reader.drain()
                    elif current_idx == n + 6:
                        reader.drain()
                        return "EXIT", launch_mode

                elif mode == "project_pick":
                    num_vis = len(visible_projects)
                    if current_idx == 0:
                        chosen_proj = _prompt_and_save_project()
                        if chosen_proj:
                            launch_mode = "project"
                            try:
                                container.config_mgr.set_launch_mode(launch_mode)
                            except Exception:
                                pass
                            if pending_launch_profile:
                                prof_to_go = pending_launch_profile
                                pending_launch_profile = None
                                reader.drain()
                                return prof_to_go, launch_mode
                            mode = "main"
                            filter_text = ""
                            visible_profiles = list(profiles)
                            current_idx = _preferred_profile_idx()
                        else:
                            saved_projects_cache = container.project_store.list_projects(include_disk=False)
                        reader.drain()
                    elif 1 <= current_idx <= num_vis:
                        chosen_proj = visible_projects[current_idx - 1]["name"]
                        ws_dir = container.project_store.get_workspace_dir(chosen_proj)
                        if _is_at_system_home():
                            if ws_dir is None:
                                folder = _prompt_project_folder(chosen_proj)
                                if folder is None:
                                    saved_projects_cache = container.project_store.list_projects(
                                        include_disk=False
                                    )
                                    reader.drain()
                                    continue
                                container.project_store.set_workspace_dir(chosen_proj, folder)
                            else:
                                container.project_store.save_project(chosen_proj)
                        else:
                            container.project_store.save_project(chosen_proj, bind_path=cwd)
                        container.config_mgr.set_active_project(chosen_proj)
                        active_project = chosen_proj
                        launch_mode = "project"
                        try:
                            container.config_mgr.set_launch_mode(launch_mode)
                        except Exception:
                            pass
                        if pending_launch_profile:
                            prof_to_go = pending_launch_profile
                            pending_launch_profile = None
                            reader.drain()
                            return prof_to_go, launch_mode
                        mode = "main"
                        filter_text = ""
                        visible_profiles = list(profiles)
                        current_idx = _preferred_profile_idx()
                        reader.drain()
                    else:
                        act_idx = current_idx - (num_vis + 1)
                        act_key = (
                            project_actions[act_idx][0]
                            if 0 <= act_idx < len(project_actions)
                            else "back"
                        )
                        if act_key == "unbind":
                            container.project_store.unbind_path(cwd)
                            active_project = None
                            container.config_mgr.set_active_project(None)
                            saved_projects_cache = container.project_store.list_projects(include_disk=False)
                            current_idx = 0
                        elif act_key == "set_dir":
                            filter_text = ""
                            mode = "project_set_dir"
                            current_idx = 0
                        elif act_key == "rename":
                            filter_text = ""
                            mode = "project_rename"
                            current_idx = 0
                        elif act_key == "delete":
                            filter_text = ""
                            mode = "project_delete"
                            current_idx = 0
                        elif act_key == "import":
                            filter_text = ""
                            mode = "project_import_prof"
                            current_idx = 0
                        else:
                            pending_launch_profile = None
                            filter_text = ""
                            mode = project_pick_return_to
                            current_idx = 0
                        reader.drain()

                elif mode == "project_set_dir":
                    if current_idx < len(visible_projects):
                        p_target = visible_projects[current_idx]["name"]
                        folder = _prompt_project_folder(p_target)
                        if folder is not None:
                            container.project_store.set_workspace_dir(p_target, folder)
                    _enter_project_picker()
                    reader.drain()

                elif mode == "project_rename":
                    if current_idx < len(visible_projects):
                        p_old = visible_projects[current_idx]["name"]
                        sys.stdout.write("\033[?1049l\033[?25h")
                        sys.stdout.flush()
                        try:
                            clear_screen()
                            draw_header(plain=plain)
                            raw = reader.prompt_input(
                                strip_ansi(f" {C_YELLOW}Rename project '{p_old}' to:{C_RESET} ")
                                if plain
                                else f" {C_YELLOW}Rename project '{p_old}' to:{C_RESET} "
                            ).strip()
                        except (EOFError, KeyboardInterrupt):
                            raw = ""
                        sys.stdout.write("\033[?1049h\033[?25l")
                        sys.stdout.flush()
                        if raw:
                            new_p = sanitize_project_name(raw)
                            if not new_p:
                                print(f"\n {C_RED}Invalid project name '{raw}'.{C_RESET}")
                                time.sleep(1.2)
                            elif container.project_store.exists(new_p):
                                print(f"\n {C_YELLOW}Project '{new_p}' already exists.{C_RESET}")
                                time.sleep(1.2)
                            else:
                                try:
                                    container.project_store.rename_project(p_old, new_p)
                                    if active_project == p_old:
                                        active_project = new_p
                                        container.config_mgr.set_active_project(new_p)
                                except Exception:
                                    pass
                    _enter_project_picker()
                    reader.drain()

                elif mode == "project_delete":
                    if current_idx < len(visible_projects):
                        p_del = visible_projects[current_idx]["name"]
                        sys.stdout.write("\033[?1049l\033[?25h")
                        sys.stdout.flush()
                        try:
                            clear_screen()
                            draw_header(plain=plain)
                            ans = (
                                reader.prompt_input(
                                    strip_ansi(f" {C_RED}Permanently delete project '{p_del}'? (y/N):{C_RESET} ")
                                    if plain
                                    else f" {C_RED}Permanently delete project '{p_del}'? (y/N):{C_RESET} "
                                )
                                .strip()
                                .lower()
                            )
                        except (EOFError, KeyboardInterrupt):
                            ans = ""
                        sys.stdout.write("\033[?1049h\033[?25l")
                        sys.stdout.flush()
                        if ans == "y":
                            try:
                                container.project_store.delete_project(p_del)
                                if active_project == p_del:
                                    active_project = None
                                    container.config_mgr.set_active_project(None)
                            except Exception:
                                pass
                    _enter_project_picker()
                    reader.drain()

                elif mode == "project_import_prof":
                    if current_idx < len(visible_profiles):
                        import_source_profile = visible_profiles[current_idx]
                        if active_project:
                            try:
                                container.session_mgr.import_profile_to_project(
                                    import_source_profile, active_project
                                )
                            except Exception:
                                pass
                            _enter_project_picker()
                        else:
                            saved_projects_cache = container.project_store.list_projects(include_disk=False)
                            if saved_projects_cache:
                                mode = "project_import_proj"
                                current_idx = 0
                            else:
                                target_p = _prompt_and_save_project()
                                if target_p:
                                    try:
                                        container.session_mgr.import_profile_to_project(
                                            import_source_profile, target_p
                                        )
                                    except Exception:
                                        pass
                                _enter_project_picker()
                    else:
                        _enter_project_picker()
                    reader.drain()

                elif mode == "project_import_proj":
                    if current_idx < len(visible_projects) and import_source_profile:
                        target_p = visible_projects[current_idx]["name"]
                        try:
                            container.session_mgr.import_profile_to_project(
                                import_source_profile, target_p
                            )
                        except Exception:
                            pass
                    import_source_profile = None
                    _enter_project_picker()
                    reader.drain()

                elif mode == "create":
                    if current_idx == 0:
                        sys.stdout.write("\033[?1049l\033[?25h")
                        sys.stdout.flush()
                        try:
                            clear_screen()
                            draw_header(plain=plain)
                            raw = reader.prompt_input(
                                strip_ansi(f" {C_GREEN}New profile name:{C_RESET} ")
                                if plain
                                else f" {C_GREEN}New profile name:{C_RESET} "
                            )
                        except (EOFError, KeyboardInterrupt):
                            raw = ""
                        sys.stdout.write("\033[?1049h\033[?25l")
                        sys.stdout.flush()
                        if not raw.strip():
                            mode = "main"
                            current_idx = 0
                            continue
                        choice = sanitize_name(raw)
                        if not choice:
                            print(
                                f"\n {C_RED}Invalid profile name '{raw.strip()}'. Use letters, numbers, '_', '-', spaces (no leading '-').{C_RESET}"
                            )
                            time.sleep(1.2)
                            continue
                        if container.store.exists(choice):
                            print(f"\n {C_YELLOW}Profile '{choice}' already exists.{C_RESET}")
                            time.sleep(1.2)
                            continue
                        if launch_mode == "project" and not active_project:
                            pending_launch_profile = choice
                            _enter_project_picker(return_to="main")
                            continue
                        return choice, launch_mode
                    mode = "main"
                    current_idx = 0

                elif mode == "rename":
                    if current_idx < len(profiles):
                        p_old = profiles[current_idx]
                        sys.stdout.write("\033[?1049l\033[?25h")
                        sys.stdout.flush()
                        try:
                            clear_screen()
                            draw_header(plain=plain)
                            raw = reader.prompt_input(
                                strip_ansi(f" {C_YELLOW}Rename '{p_old}' to:{C_RESET} ")
                                if plain
                                else f" {C_YELLOW}Rename '{p_old}' to:{C_RESET} "
                            ).strip()
                        except (EOFError, KeyboardInterrupt):
                            raw = ""
                        sys.stdout.write("\033[?1049h\033[?25l")
                        sys.stdout.flush()
                        if raw:
                            new_name = sanitize_name(raw)
                            if not new_name:
                                print(
                                    f"\n {C_RED}Invalid profile name '{raw}'.{C_RESET}"
                                )
                                time.sleep(1.2)
                            elif container.store.exists(new_name):
                                print(
                                    f"\n {C_YELLOW}Profile '{new_name}' already exists.{C_RESET}"
                                )
                                time.sleep(1.2)
                            else:
                                try:
                                    container.profile_mgr.rename_profile(p_old, new_name)
                                    profiles[profiles.index(p_old)] = new_name
                                    profiles.sort()
                                    container.quota_mgr.rename_mem_cache(p_old, new_name)
                                    _refresh_email_cache()
                                except Exception:
                                    pass
                    mode = "main"
                    current_idx = 0

                elif mode == "delete":
                    if current_idx < len(profiles):
                        p_del = profiles[current_idx]
                        sys.stdout.write("\033[?1049l\033[?25h")
                        sys.stdout.flush()
                        try:
                            clear_screen()
                            draw_header(plain=plain)
                            ans = (
                                reader.prompt_input(
                                    strip_ansi(f" {C_RED}Permanently delete '{p_del}'? (y/N):{C_RESET} ")
                                    if plain
                                    else f" {C_RED}Permanently delete '{p_del}'? (y/N):{C_RESET} "
                                )
                                .strip()
                                .lower()
                            )
                        except (EOFError, KeyboardInterrupt):
                            ans = ""
                        sys.stdout.write("\033[?1049h\033[?25l")
                        sys.stdout.flush()
                        if ans == "y":
                            try:
                                container.profile_mgr.delete_profile(p_del)
                                profiles.remove(p_del)
                                container.quota_mgr.drop_mem_cache(p_del)
                                _refresh_email_cache()
                            except Exception:
                                pass
                    mode = "main"
                    current_idx = 0
    finally:
        stop_ticker.set()

    return None, launch_mode


def run_interactive_tui(
    container: AppContainer, plain: bool = False, quick: bool = False
) -> tuple[str | None, str | None]:
    """Run 1-step interactive TUI and return `(selected_profile, launch_mode)` or `(None, None)`."""
    configure_console_encoding()
    if sys.platform == "win32":
        if not _enable_win_vt_mode():
            plain = True

    _capture_orig_termios()
    sys.stdout.write("\033[?1049h\033[?25l")
    sys.stdout.flush()

    reader = InputReader()
    selected_profile: str | None = None
    mode: str = container.config_mgr.get_launch_mode()
    start_screen = str(container.config_mgr.get("start_screen") or "mode")
    start_picker = (not quick) and (start_screen == "mode")
    exiting = False

    try:
        with RawTerminalSession():
            profiles = container.store.list_names()
            selected_profile, mode = interactive_menu(
                container,
                reader,
                profiles,
                launch_mode=mode,
                plain=plain,
                start_with_mode_picker=start_picker,
            )
            if selected_profile == "EXIT" or not selected_profile:
                exiting = True
    except KeyboardInterrupt:
        exiting = True
    finally:
        reader.close()
        _reset_terminal()

    if exiting:
        goodbye = f"\r\n  ♥ Thanks for using {APP_NAME}!\r\n\r\n"
        print(goodbye if plain else f"\r\n  {C_JOIN}♥ Thanks for using {APP_NAME}!{C_RESET}\r\n")
        return None, None

    return selected_profile, mode
