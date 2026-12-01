"""Shared TrueColor ANSI palette and padding utilities."""

from __future__ import annotations

import re

C_BLUE = "\033[38;2;66;133;244m"
C_GREEN = "\033[38;2;52;168;83m"
C_CYAN = "\033[38;2;76;201;240m"
C_RED = "\033[38;2;234;67;53m"
C_YELLOW = "\033[38;2;251;188;5m"
C_WHITE = "\033[37m"
C_GRAY = "\033[38;5;245m"
C_RESET = "\033[0m"
C_JOIN = "\033[38;2;112;230;39m"

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


def visible_len(s: str) -> int:
    """Return visible character width excluding ANSI escape sequences."""
    return len(_ANSI_RE.sub("", s))


def pad_ansi(s: str, width: int) -> str:
    """Pad string containing ANSI escape codes to target visible width."""
    return s + " " * max(0, width - visible_len(s))
