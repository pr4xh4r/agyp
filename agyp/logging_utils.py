"""Secret-redacting rotating logger for agyp."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

from agyp.permissions import restrict_dir_permissions, restrict_file_permissions

_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE),
    re.compile(
        r'("(?:access_token|refresh_token|id_token|client_secret)"\s*:\s*")[^"]+(")',
        re.IGNORECASE,
    ),
    re.compile(r"(GOCSPX-[A-Za-z0-9_-]{10,})"),
    re.compile(r"(ya29\.[A-Za-z0-9._\-]+)"),
    re.compile(r"(1//[A-Za-z0-9._\-]+)"),
]


def redact_secrets(text: str) -> str:
    """Scrub OAuth tokens, client secrets, and Bearer credentials from log text."""
    result = text
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            result = pat.sub(r"\1[REDACTED]\2", result)
        else:
            result = pat.sub("[REDACTED]", result)
    return result


class _SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def configure_logging(log_file: Path, level: int = logging.INFO) -> logging.Logger:
    """Configure rotating file logger with automatic secret redaction."""
    logger = logging.getLogger("agyp")
    logger.setLevel(level)

    # Reconfigure if target log_file changed (e.g., across tests)
    target = str(log_file.resolve())
    for h in list(logger.handlers):
        if isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", None) == target:
            return logger
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        restrict_dir_permissions(log_file.parent)
        handler = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        restrict_file_permissions(log_file)
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(formatter)
        handler.addFilter(_SecretRedactingFilter())
        logger.addHandler(handler)
    except OSError:
        pass
    return logger


def get_logger(name: str = "agyp") -> logging.Logger:
    """Return a child logger under `agyp`."""
    return logging.getLogger(name if name.startswith("agyp") else f"agyp.{name}")
