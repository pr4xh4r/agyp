"""Shared test helpers (in-memory keyring, mock agy binary, token generator)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from agyp.container import AppContainer, build_container
from agyp.platform_adapter import PlatformAdapter


class MemoryKeyringBackend:
    """In-memory KeyringBackend for isolated tests."""

    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.store: dict[tuple[str, str], str] = {}

    def is_available(self) -> bool:
        return self.available

    def backend_name(self) -> str:
        return "MemoryKeyringBackend" if self.available else "unavailable"

    def get_password(self, service: str, username: str) -> str | None:
        if not self.available:
            return None
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if not self.available:
            raise RuntimeError("No keyring backend")
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> bool:
        if not self.available:
            return False
        self.store.pop((service, username), None)
        return True


def make_container(
    tmp_dir: Path,
    available: bool = True,
    platform: PlatformAdapter | None = None,
) -> tuple[AppContainer, MemoryKeyringBackend]:
    backend = MemoryKeyringBackend(available=available)
    container = build_container(
        profiles_dir=tmp_dir / "agyp-profiles",
        keyring_backend=backend,
        platform=platform,
    )
    return container, backend


def make_token_json(
    email: str = "user@example.com",
    access_token: str = "ya29.test-access",
    refresh_token: str | None = "1//test-refresh",
    id_token: str | None = None,
) -> str:
    tok: dict[str, str] = {"access_token": access_token, "token_type": "Bearer"}
    if refresh_token is not None:
        tok["refresh_token"] = refresh_token
    payload: dict[str, object] = {
        "id_token_email": email,
        "auth_method": "oauth2",
        "token": tok,
    }
    if id_token:
        payload["id_token"] = id_token
    return json.dumps(payload)


def create_mock_agy(tmp_dir: Path) -> Path:
    script = tmp_dir / "mock_agy.py"
    script.write_text(
        """
import json, os, sys
out_file = os.environ.get("AGYP_TEST_OUTPUT")
payload = {
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "HOME": os.environ.get("HOME"),
    "USERPROFILE": os.environ.get("USERPROFILE"),
    "APPDATA": os.environ.get("APPDATA"),
    "LOCALAPPDATA": os.environ.get("LOCALAPPDATA"),
    "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME"),
    "BROWSER": os.environ.get("BROWSER"),
    "PATH": os.environ.get("PATH"),
}
if out_file:
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
sys.exit(int(os.environ.get("AGYP_TEST_EXIT_CODE", "0")))
""".strip(),
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_dir / "agy.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = tmp_dir / "agy"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrapper
