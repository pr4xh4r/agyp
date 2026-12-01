#!/usr/bin/env python3
"""agyp — Antigravity Profiles Manager entry point (zero external dependencies)."""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure sibling `agyp` package is importable when invoked via runpy or symlink.
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from agyp.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
