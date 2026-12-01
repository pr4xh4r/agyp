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
from agyp.validation import sanitize_name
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
        if b0 == 18:  # \x12 (Ctrl+R)
            del self._rx_buf[0]
            return "refresh"
        if b0 == 3:
            del self._rx_buf[0]
            return "ctrl_c"
        if b0 in (8, 127):
            del self._rx_buf[0]
            return "backspace"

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


def ask_mode(reader: InputReader, plain: bool = False) -> str:
    options = [
        ("isolated", "Isolated", "(Incognito) · Each profile 100% separate · clean history & tokens"),
        ("unified", "Unified", "Shared history in ~/.gemini · token-only swap"),
        ("community", "", ""),
        ("quit", "", ""),
    ]
    idx = 0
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
            if key in ("tick", "other"):
                continue
            break
        if key == "up":
            idx = (idx - 1) % len(options)
        elif key == "down":
            idx = (idx + 1) % len(options)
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
) -> tuple[str | None, str]:
    mode = "main"
    selected_name = container.config_mgr.get_selected_profile()
    current_idx = profiles.index(selected_name) if selected_name in profiles else 0
    scroll_offset = 0
    options: list[str] = []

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
        nonlocal options
        if mode == "main":
            options = profiles + [
                "+ Add Profile",
                "~ Rename Profile",
                "- Delete Profile",
                f"{C_JOIN}◆ Community{C_RESET}",
                f"{C_GRAY}⇄ Switch Mode{C_RESET}",
                f"{C_GRAY}✕ Quit{C_RESET}",
            ]
        elif mode in ("delete", "rename"):
            options = profiles + [f"{C_GRAY}← Back{C_RESET}"]
        elif mode == "create":
            options = [f"{C_GREEN}› Enter Profile Name{C_RESET}", f"{C_GRAY}← Back{C_RESET}"]

    try:
        while True:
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
                    mode_label = (
                        "\033[38;2;112;230;39mIsolated (Incognito)\033[0m"
                        if launch_mode == "isolated"
                        else f"{C_YELLOW}Unified{C_RESET}"
                    )
                    if active_counts:
                        parts = [
                            f"{ap}×{cnt}" if cnt > 1 else ap
                            for ap, cnt in active_counts.items()
                        ]
                        active_banner = f"  {C_GRAY}· active:{C_RESET} {C_GREEN}{', '.join(parts)}{C_RESET}"
                    else:
                        active_banner = ""
                    print(
                        f" {C_WHITE}Select a profile to launch:{C_RESET}  {C_GRAY}mode:{C_RESET} {mode_label}{active_banner}\n"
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

                if vis_start > 0:
                    print(f"   {C_GRAY}▲ {vis_start} more above{C_RESET}")

                for i in range(vis_start, vis_end):
                    opt = options[i]
                    tbuf.mark_option_row(i)
                    suffix = ""
                    is_prof = i < len(profiles) and mode in ("main", "delete", "rename")
                    if is_prof:
                        email = email_cache.get(opt)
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
                                m_lbl = "unified" if "unified" in mset else "active"
                                c_lbl = f"×{active_counts[opt]}" if active_counts[opt] > 1 else ""
                                active_tag = f" {C_GREEN}● {m_lbl}{c_lbl}{C_RESET}"
                            else:
                                active_tag = ""
                            suffix = f"  {C_CYAN}[{email}]{C_RESET}{email_pad}{dupe_tag}{active_tag}{q_part}"
                        else:
                            suffix = f"  {C_YELLOW}[no account — login on launch]{C_RESET}"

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
                if mode == "main" and current_idx < len(profiles):
                    sel_p = profiles[current_idx]
                    if launch_mode == "unified" and any(
                        ap != sel_p and ("unified" in mset or "login" in mset)
                        for ap, mset in active_modes.items()
                    ):
                        holder_p = next(
                            ap
                            for ap, mset in active_modes.items()
                            if ap != sel_p and ("unified" in mset or "login" in mset)
                        )
                        reset_hint = (
                            f"\n {C_YELLOW}ℹ{C_RESET} {C_GRAY}'{holder_p}' holds ~/.gemini (unified); "
                            f"'{sel_p}' will launch in Isolated mode.{C_RESET}"
                        )
                    sel_q = container.quota_mgr.get_cached_mem(sel_p)
                    if sel_q and not sel_q.failed:
                        r_str = format_quota_resets(sel_q)
                        if r_str:
                            reset_hint += (
                                f"\n {C_CYAN}↻{C_RESET} {C_GRAY}{sel_p} quota refreshes:{C_RESET} "
                                f"{C_WHITE}{r_str}{C_RESET}"
                            )

                print(
                    f"\n {C_GRAY}↑/↓ move · Enter launch · Tab mode · Ctrl+R refresh{C_RESET}{reset_hint}"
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
                launch_mode = "unified" if launch_mode == "isolated" else "isolated"
                try:
                    container.config_mgr.set_launch_mode(launch_mode)
                except Exception:
                    pass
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
                if mode != "main":
                    mode = "main"
                    current_idx = 0
                    reader.drain()

            if key == "enter":
                if mode == "main":
                    n = len(profiles)
                    if current_idx < n:
                        chosen_prof = profiles[current_idx]
                        eff_launch_mode = (
                            "isolated"
                            if launch_mode == "unified"
                            and any(
                                ap != chosen_prof and ("unified" in mset or "login" in mset)
                                for ap, mset in active_modes.items()
                            )
                            else launch_mode
                        )
                        reader.drain()
                        return chosen_prof, eff_launch_mode
                    if current_idx == n:
                        mode = "create"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 1:
                        mode = "rename"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 2:
                        mode = "delete"
                        current_idx = 0
                        reader.drain()
                    elif current_idx == n + 3:
                        show_community(reader, plain=plain)
                        reader.drain()
                    elif current_idx == n + 4:
                        chosen_mode = ask_mode(reader, plain=plain)
                        if chosen_mode == "EXIT":
                            return "EXIT", launch_mode
                        launch_mode = chosen_mode
                        try:
                            container.config_mgr.set_launch_mode(launch_mode)
                        except Exception:
                            pass
                        reader.drain()
                    elif current_idx == n + 5:
                        reader.drain()
                        return "EXIT", launch_mode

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
                        eff_new_mode = (
                            "isolated"
                            if launch_mode == "unified"
                            and any(
                                ap != choice and ("unified" in mset or "login" in mset)
                                for ap, mset in active_modes.items()
                            )
                            else launch_mode
                        )
                        return choice, eff_new_mode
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
    container: AppContainer, plain: bool = False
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
    exiting = False

    try:
        with RawTerminalSession():
            profiles = container.store.list_names()
            selected_profile, mode = interactive_menu(
                container, reader, profiles, launch_mode=mode, plain=plain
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
