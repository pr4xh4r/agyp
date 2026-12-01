"""Validation utilities for profile names and safe filesystem paths."""

from __future__ import annotations

import re
from pathlib import Path

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9 _-]+$")

# Windows reserved device names (case-insensitive)
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class ValidationError(ValueError):
    """Raised when a profile name or path fails safety validation."""


def validate_profile_name(name: str) -> str:
    """Validate and normalize a profile name.

    Rejects empty strings, names > 64 chars, path traversal/separators,
    leading/trailing periods, characters outside [A-Za-z0-9 _-], and
    Windows reserved device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9).
    """
    if not isinstance(name, str):
        raise ValidationError("Profile name must be a string.")

    cleaned = name.strip()
    if not cleaned:
        raise ValidationError("Profile name cannot be empty.")

    if len(cleaned) > 64:
        raise ValidationError("Profile name cannot exceed 64 characters.")

    if "/" in cleaned or "\\" in cleaned or ".." in cleaned or cleaned.startswith("."):
        raise ValidationError(f"Invalid profile name '{name}': path characters are not allowed.")

    if cleaned.startswith("-"):
        raise ValidationError(
            f"Invalid profile name '{name}': profile names cannot start with '-'."
        )

    if cleaned.endswith(".") or name.endswith("."):
        raise ValidationError(f"Invalid profile name '{name}': trailing periods are not allowed.")

    if not _PROFILE_NAME_RE.match(cleaned):
        raise ValidationError(
            f"Invalid profile name '{name}': use only letters, numbers, spaces, '-' and '_'."
        )

    stem = cleaned.split(".")[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise ValidationError(
            f"Invalid profile name '{name}': '{stem}' is a reserved Windows device name."
        )

    return cleaned


def sanitize_name(name: str) -> str | None:
    """Return validated profile name, or None if invalid (backward-compatible helper)."""
    try:
        return validate_profile_name(name)
    except ValidationError:
        return None


def ensure_within_directory(base: Path, target: Path) -> Path:
    """Ensure `target` resolves strictly inside `base` (prevents path traversal)."""
    base_resolved = base.resolve()
    target_resolved = target.resolve()
    try:
        target_resolved.relative_to(base_resolved)
    except ValueError as exc:
        raise ValidationError(
            f"Path '{target}' escapes managed directory '{base}'."
        ) from exc
    if target_resolved == base_resolved:
        raise ValidationError(f"Path '{target}' must be a child of '{base}'.")
    return target_resolved
