"""OAuth token parsing, OS-native keyring adapters (Win32/macOS/Linux), and token management."""

from __future__ import annotations

import base64
import ctypes
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Protocol

_DBUS_LOCK = threading.Lock()

from agyp.logging_utils import get_logger
from agyp.paths import AppPaths
from agyp.permissions import atomic_write_text, restrict_file_permissions

_log = get_logger("tokens")

KEYRING_TOKEN_FILE = "keyring_token.json"

TOKEN_RELPATHS: tuple[Path, ...] = (
    Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token",
    Path(".gemini") / "antigravity-cli" / "jetski-standalone-oauth-token",
    Path(".gemini") / "oauth_creds.json",
    Path(".gemini") / "google_accounts.json",
)

LOCAL_CLI_TOKEN_RELPATHS: tuple[Path, ...] = (
    TOKEN_RELPATHS[0],
    TOKEN_RELPATHS[1],
)


class CredentialOperationError(RuntimeError):
    """Raised when reading, writing, or verifying a credential fails."""


class KeyringBackend(Protocol):
    """Protocol for injectable keyring backends (OS-native or in-memory for tests)."""

    def is_available(self) -> bool: ...
    def backend_name(self) -> str: ...
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> bool: ...


# ── Token Parsing & Merging ────────────────────────────────────────────────────


def _parse_token_dict(token_str: str | dict[str, Any] | None) -> dict[str, Any] | None:
    if not token_str:
        return None
    if isinstance(token_str, dict):
        return token_str
    try:
        data = json.loads(token_str)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def extract_email_claim(token_str: str | dict[str, Any] | None) -> tuple[str | None, str]:
    """Extract email claim from token fields or JWT `id_token` payload."""
    data = _parse_token_dict(token_str)
    if not data:
        return None, "none"

    for key in ("id_token_email", "email"):
        val = data.get(key)
        if isinstance(val, str) and "@" in val:
            return val.strip().lower(), "token_email_field"

    tok_obj = data.get("token")
    if isinstance(tok_obj, dict):
        for key in ("id_token_email", "email"):
            val = tok_obj.get(key)
            if isinstance(val, str) and "@" in val:
                return val.strip().lower(), "token_email_field"

    id_token = data.get("id_token") or (tok_obj.get("id_token") if isinstance(tok_obj, dict) else None)
    if isinstance(id_token, str) and "." in id_token:
        try:
            parts = id_token.split(".")
            if len(parts) >= 2:
                padded = parts[1] + "=" * (-len(parts[1]) % 4)
                payload = json.loads(base64.urlsafe_b64decode(padded))
                email = payload.get("email")
                if isinstance(email, str) and "@" in email:
                    return email.strip().lower(), "id_token_jwt_claim"
        except Exception:
            pass
    return None, "none"


def extract_email(token_str: str | dict[str, Any] | None) -> str | None:
    """Return normalized lowercase email from token JSON or JWT `id_token`."""
    email, _ = extract_email_claim(token_str)
    return email


def extract_access_token(token_str: str | dict[str, Any] | None) -> str | None:
    data = _parse_token_dict(token_str)
    if not data:
        return None
    tok = data.get("token")
    if isinstance(tok, dict):
        val = tok.get("access_token")
        return val if isinstance(val, str) and val else None
    return None


def extract_refresh_token(token_str: str | dict[str, Any] | None) -> str | None:
    data = _parse_token_dict(token_str)
    if not data:
        return None
    tok = data.get("token")
    if isinstance(tok, dict):
        val = tok.get("refresh_token")
        return val if isinstance(val, str) and val else None
    return None


def safe_merge_token(
    new_tok_str: str,
    existing_tok_str: str | None = None,
    bound_email: str | None = None,
) -> tuple[str | None, str | None, str]:
    """Safely merge newly observed OAuth token with existing profile token.

    1. Rejects tokens belonging to a different Google account or lacking email when bound.
    2. Preserves `refresh_token`, `id_token`, and `auth_method` if omitted on refresh.
    """
    if not new_tok_str:
        return None, None, "empty_token"

    new_data = _parse_token_dict(new_tok_str)
    if new_data is None:
        return None, None, "invalid_json"

    new_email = extract_email(new_data)
    if not bound_email and existing_tok_str:
        bound_email = extract_email(existing_tok_str)

    if bound_email:
        bound_norm = bound_email.strip().lower()
        if new_email and new_email != bound_norm:
            return None, None, f"mismatch: token is for {new_email}, profile is bound to {bound_norm}"
        if not new_email:
            return (
                None,
                None,
                f"rejected: token has no identifiable email, profile is bound to {bound_norm}",
            )

    existing_data = _parse_token_dict(existing_tok_str) or {}

    new_tok_obj = new_data.get("token")
    if not isinstance(new_tok_obj, dict):
        new_tok_obj = {}

    existing_tok_obj = existing_data.get("token")
    if not isinstance(existing_tok_obj, dict):
        existing_tok_obj = {}

    if not new_tok_obj.get("refresh_token") and existing_tok_obj.get("refresh_token"):
        new_tok_obj["refresh_token"] = existing_tok_obj["refresh_token"]

    merged = dict(new_data)
    merged["token"] = new_tok_obj

    if not merged.get("id_token") and existing_data.get("id_token"):
        merged["id_token"] = existing_data["id_token"]

    if not merged.get("auth_method") and existing_data.get("auth_method"):
        merged["auth_method"] = existing_data["auth_method"]

    final_email = bound_email.strip().lower() if bound_email else (new_email or extract_email(merged))
    if final_email:
        merged["id_token_email"] = final_email

    return json.dumps(merged, separators=(",", ":")), final_email, "ok"


# ── Native OS Keyring Backends (Zero external dependencies) ────────────────────


class _Win32CredBridge:
    """Zero-dependency Win32 Credential Manager adapter via `advapi32.dll`.

    Matches `go-keyring` UTF-8 JSON storage (`TargetName = "<service>:<username>"`).
    """

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168
    MAX_BLOB_BYTES = 2560  # Win32 CRED_MAX_CREDENTIAL_BLOB_SIZE (5 * 512)

    @staticmethod
    def _target_name(service: str, username: str) -> str:
        return f"{service}:{username}"

    @staticmethod
    def _load_advapi32() -> Any:
        return ctypes.WinDLL("advapi32", use_last_error=True)

    @staticmethod
    def _cred_struct() -> type[ctypes.Structure]:
        import ctypes.wintypes as wt

        class _CREDENTIALW(ctypes.Structure):
            _fields_ = [
                ("Flags", wt.DWORD),
                ("Type", wt.DWORD),
                ("TargetName", wt.LPWSTR),
                ("Comment", wt.LPWSTR),
                ("LastWritten", wt.FILETIME),
                ("CredentialBlobSize", wt.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
                ("Persist", wt.DWORD),
                ("AttributeCount", wt.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wt.LPWSTR),
                ("UserName", wt.LPWSTR),
            ]

        return _CREDENTIALW

    @staticmethod
    def _decode_blob(raw: bytes) -> str | None:
        try:
            text = raw.decode("utf-8").strip("\x00").strip()
            if text and "\x00" not in text:
                return text
        except UnicodeDecodeError:
            pass
        if len(raw) % 2 == 0:
            try:
                text16 = raw.decode("utf-16-le").strip("\x00").strip()
                if text16 and "\x00" not in text16 and isinstance(json.loads(text16), dict):
                    return text16
            except Exception:
                pass
        return None

    @classmethod
    def get_password(cls, service: str, username: str) -> str | None:
        if sys.platform != "win32":
            return None
        import ctypes.wintypes as wt

        cred_cls = cls._cred_struct()
        pcred_t = ctypes.POINTER(cred_cls)
        advapi32 = cls._load_advapi32()
        advapi32.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(pcred_t)]
        advapi32.CredReadW.restype = wt.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]

        target = cls._target_name(service, username)
        pcred = pcred_t()
        ok = advapi32.CredReadW(target, cls.CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
        if not ok:
            err = ctypes.get_last_error()
            if err == cls.ERROR_NOT_FOUND:
                return None
            raise CredentialOperationError(f"Win32 CredReadW failed for '{target}' (error {err}).")

        try:
            size = int(pcred.contents.CredentialBlobSize)
            if size <= 0 or not pcred.contents.CredentialBlob:
                return None
            raw = ctypes.string_at(pcred.contents.CredentialBlob, size)
            return cls._decode_blob(raw)
        finally:
            advapi32.CredFree(pcred)

    @classmethod
    def set_password(cls, service: str, username: str, password: str) -> None:
        if sys.platform != "win32":
            raise CredentialOperationError("Win32 Credential Manager only supported on Windows.")
        import ctypes.wintypes as wt

        raw = password.encode("utf-8")
        if len(raw) > cls.MAX_BLOB_BYTES:
            raise CredentialOperationError(
                f"Credential payload ({len(raw)} bytes) exceeds Windows Credential Manager "
                f"limit of {cls.MAX_BLOB_BYTES} bytes."
            )

        cred_cls = cls._cred_struct()
        advapi32 = cls._load_advapi32()
        advapi32.CredWriteW.argtypes = [ctypes.POINTER(cred_cls), wt.DWORD]
        advapi32.CredWriteW.restype = wt.BOOL

        target = cls._target_name(service, username)
        buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
        cred = cred_cls()
        cred.Flags = 0
        cred.Type = cls.CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = None
        cred.CredentialBlobSize = len(raw)
        cred.CredentialBlob = buf
        cred.Persist = cls.CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = username

        if not advapi32.CredWriteW(ctypes.byref(cred), 0):
            err = ctypes.get_last_error()
            raise CredentialOperationError(f"Win32 CredWriteW failed for '{target}' (error {err}).")

        read_back = cls.get_password(service, username)
        if read_back != password.strip():
            raise CredentialOperationError(f"Win32 CredWriteW verification failed for '{target}'.")

    @classmethod
    def delete_password(cls, service: str, username: str) -> bool:
        if sys.platform != "win32":
            return False
        import ctypes.wintypes as wt

        advapi32 = cls._load_advapi32()
        advapi32.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
        advapi32.CredDeleteW.restype = wt.BOOL

        target = cls._target_name(service, username)
        ok = advapi32.CredDeleteW(target, cls.CRED_TYPE_GENERIC, 0)
        if not ok:
            err = ctypes.get_last_error()
            if err != cls.ERROR_NOT_FOUND:
                return False
        try:
            return cls.get_password(service, username) is None
        except CredentialOperationError:
            return False


class _WindowsKeyringBackend:
    def is_available(self) -> bool:
        return sys.platform == "win32"

    def backend_name(self) -> str:
        return "Windows Credential Manager (Win32 advapi32)"

    def get_password(self, service: str, username: str) -> str | None:
        try:
            return _Win32CredBridge.get_password(service, username)
        except CredentialOperationError:
            return None

    def set_password(self, service: str, username: str, password: str) -> None:
        _Win32CredBridge.set_password(service, username, password)

    def delete_password(self, service: str, username: str) -> bool:
        return _Win32CredBridge.delete_password(service, username)


class _MacOSKeychainBackend:
    def is_available(self) -> bool:
        return sys.platform == "darwin" and shutil.which("security") is not None

    def backend_name(self) -> str:
        return "macOS Keychain (security CLI)"

    def get_password(self, service: str, username: str) -> str | None:
        try:
            out = subprocess.check_output(
                ["security", "find-generic-password", "-s", service, "-a", username, "-w"],
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            val = out.decode("utf-8").strip()
            return val or None
        except Exception:
            return None

    def set_password(self, service: str, username: str, password: str) -> None:
        try:
            subprocess.run(
                ["security", "add-generic-password", "-U", "-s", service, "-a", username, "-w", password],
                check=True,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
        except Exception as exc:
            raise CredentialOperationError(f"macOS Keychain write failed: {exc}") from exc

    def delete_password(self, service: str, username: str) -> bool:
        try:
            subprocess.run(
                ["security", "delete-generic-password", "-s", service, "-a", username],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            return self.get_password(service, username) is None
        except Exception:
            return False


class _LinuxSecretServiceBackend:
    """Zero-dependency Linux Secret Service backend (dbus -> secret-tool -> keyring)."""

    def __init__(self) -> None:
        self._avail_cached: bool | None = None
        self._avail_lock = threading.Lock()
        self._backend_label: str | None = None

    def _dbus_available(self) -> bool:
        try:
            with _DBUS_LOCK:
                import dbus

                bus = dbus.SessionBus()
                bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
            return True
        except Exception:
            return False

    def is_available(self) -> bool:
        with self._avail_lock:
            if self._avail_cached is not None:
                return self._avail_cached

            avail = False
            label = "unavailable (0600 file fallback)"
            if self._dbus_available():
                avail = True
                label = "Linux Secret Service (D-Bus)"
            elif shutil.which("secret-tool"):
                try:
                    res = subprocess.run(
                        ["secret-tool", "lookup", "service", "__agyp_probe__", "username", "__probe__"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        timeout=2,
                    )
                    err_txt = res.stderr.decode("utf-8", errors="ignore").lower()
                    if (
                        "cannot autolaunch" not in err_txt
                        and "failed" not in err_txt
                        and res.returncode in (0, 1)
                    ):
                        avail = True
                        label = "Linux Secret Service (secret-tool)"
                except Exception:
                    pass
            if not avail:
                try:
                    import keyring

                    kr = keyring.get_keyring()
                    cls_name = kr.__class__.__name__.lower() if kr else ""
                    if kr is not None and "fail" not in cls_name and "null" not in cls_name:
                        avail = True
                        label = f"python-keyring ({kr.__class__.__name__})"
                except Exception:
                    pass

            self._avail_cached = avail
            self._backend_label = label
            return avail

    def backend_name(self) -> str:
        if self._backend_label is None:
            self.is_available()
        return self._backend_label or "unavailable (0600 file fallback)"

    def get_password(self, service: str, username: str) -> str | None:
        try:
            with _DBUS_LOCK:
                import dbus

                bus = dbus.SessionBus()
                svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
                iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")
                res = iface.SearchItems({"service": service, "username": username})
                if res and res[0]:
                    _, session_path = iface.OpenSession("plain", dbus.String("", variant_level=1))
                    try:
                        item_obj = bus.get_object("org.freedesktop.secrets", res[0][0])
                        secret_struct = item_obj.GetSecret(
                            session_path, dbus_interface="org.freedesktop.Secret.Item"
                        )
                        return bytes(secret_struct[2]).decode("utf-8", errors="ignore") or None
                    finally:
                        try:
                            bus.get_object("org.freedesktop.secrets", session_path).Close(
                                dbus_interface="org.freedesktop.Secret.Session"
                            )
                        except Exception:
                            pass
        except Exception:
            pass

        if shutil.which("secret-tool"):
            try:
                out = subprocess.check_output(
                    ["secret-tool", "lookup", "service", service, "username", username],
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                tok = out.decode("utf-8").strip()
                if tok:
                    return tok
            except Exception:
                pass

        try:
            import keyring

            tok = keyring.get_password(service, username)
            if tok:
                return tok
        except Exception:
            pass

        return None

    def set_password(self, service: str, username: str, password: str) -> None:
        try:
            with _DBUS_LOCK:
                import dbus

                bus = dbus.SessionBus()
                svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
                iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")
                _, session_path = iface.OpenSession("plain", dbus.String("", variant_level=1))
                try:
                    res = iface.SearchItems({"service": service, "username": username})
                    for p in res[0]:
                        try:
                            bus.get_object("org.freedesktop.secrets", p).Delete(
                                dbus_interface="org.freedesktop.Secret.Item"
                            )
                        except Exception:
                            pass
                    col_obj = bus.get_object(
                        "org.freedesktop.secrets", "/org/freedesktop/secrets/aliases/default"
                    )
                    col_iface = dbus.Interface(col_obj, "org.freedesktop.Secret.Collection")
                    props = {
                        "org.freedesktop.Secret.Item.Label": dbus.String(
                            f"Password for '{username}' on '{service}'"
                        ),
                        "org.freedesktop.Secret.Item.Attributes": dbus.Dictionary(
                            {"service": service, "username": username}, signature="ss"
                        ),
                    }
                    secret = dbus.Struct(
                        (
                            session_path,
                            dbus.ByteArray(b""),
                            dbus.ByteArray(password.encode("utf-8")),
                            dbus.String("text/plain"),
                        )
                    )
                    col_iface.CreateItem(props, secret, True)
                    return
                finally:
                    try:
                        bus.get_object("org.freedesktop.secrets", session_path).Close(
                            dbus_interface="org.freedesktop.Secret.Session"
                        )
                    except Exception:
                        pass
        except Exception:
            pass

        if shutil.which("secret-tool"):
            try:
                subprocess.run(
                    [
                        "secret-tool",
                        "store",
                        f"--label=Password for '{username}' on '{service}'",
                        "service",
                        service,
                        "username",
                        username,
                    ],
                    input=password.encode("utf-8"),
                    check=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                return
            except Exception:
                pass

        try:
            import keyring

            keyring.set_password(service, username, password)
            return
        except Exception as exc:
            raise CredentialOperationError(f"Secret Service write failed: {exc}") from exc

    def delete_password(self, service: str, username: str) -> bool:
        success = False
        try:
            with _DBUS_LOCK:
                import dbus

                bus = dbus.SessionBus()
                svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
                iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")
                res = iface.SearchItems({"service": service, "username": username})
                items: list[Any] = []
                if res and len(res) > 0 and res[0]:
                    items.extend(res[0])
                if res and len(res) > 1 and res[1]:
                    items.extend(res[1])
                for p in items:
                    try:
                        bus.get_object("org.freedesktop.secrets", p).Delete(
                            dbus_interface="org.freedesktop.Secret.Item"
                        )
                        success = True
                    except Exception:
                        pass
        except Exception:
            pass

        if shutil.which("secret-tool"):
            try:
                res = subprocess.run(
                    ["secret-tool", "clear", "service", service, "username", username],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
                if res.returncode in (0, 1):
                    success = True
            except Exception:
                pass

        try:
            import keyring

            keyring.delete_password(service, username)
            success = True
        except Exception:
            pass

        return (success or self.is_available()) and self.get_password(service, username) is None


def get_default_keyring_backend() -> KeyringBackend:
    if sys.platform == "win32":
        return _WindowsKeyringBackend()
    if sys.platform == "darwin":
        return _MacOSKeychainBackend()
    return _LinuxSecretServiceBackend()


# ── Credential Store & Token Manager ───────────────────────────────────────────


class CredentialStore:
    """Manages OS-native keyring tokens for profiles + global `gemini:antigravity` slot.

    Uses OS keyring (`agyp.profiles`) as primary encrypted store, while transparently
    supporting and migrating legacy `~/agyp-profiles/<name>/keyring_token.json` files
    and falling back to `0o600` restricted files on headless Linux without Secret Service.
    """

    AGYP_SERVICE = "agyp.profiles"
    AGY_SERVICE = "gemini"
    AGY_USERNAME = "antigravity"
    TX_BACKUP_USERNAME = "backup:previous_global"

    def __init__(self, paths: AppPaths, backend: KeyringBackend | None = None) -> None:
        self.paths = paths
        self._backend = backend or get_default_keyring_backend()

    def backend_name(self) -> str:
        return self._backend.backend_name()

    def is_keyring_available(self) -> bool:
        try:
            return bool(self._backend.is_available())
        except Exception:
            return False

    @staticmethod
    def _profile_key(profile_name: str) -> str:
        return f"profile:{profile_name}"

    def _legacy_token_paths(self, profile_name: str) -> tuple[Path, Path]:
        pdir = self.paths.profile_dir(profile_name)
        return pdir / KEYRING_TOKEN_FILE, pdir / (KEYRING_TOKEN_FILE + ".bak")

    def _fallback_tx_file(self) -> Path:
        return self.paths.tx_dir / "previous_global.json"

    # ── Profile-scoped credentials ────────────────────────────────────────────

    def get_profile_token(self, profile_name: str) -> str | None:
        # 1. Primary: OS keyring
        if self.is_keyring_available():
            tok = self._backend.get_password(self.AGYP_SERVICE, self._profile_key(profile_name))
            if tok:
                return tok

        # 2. Legacy / headless fallback file (keyring_token.json / .bak)
        tok_file, bak_file = self._legacy_token_paths(profile_name)
        for candidate in (tok_file, bak_file):
            if candidate.is_file() and candidate.stat().st_size > 10:
                try:
                    raw = candidate.read_text(encoding="utf-8").strip()
                    if raw:
                        # Opportunistically migrate into OS keyring if available
                        if self.is_keyring_available():
                            try:
                                self._backend.set_password(
                                    self.AGYP_SERVICE, self._profile_key(profile_name), raw
                                )
                                if (
                                    self._backend.get_password(
                                        self.AGYP_SERVICE, self._profile_key(profile_name)
                                    )
                                    == raw
                                ):
                                    self._remove_legacy_token_files(profile_name)
                            except Exception:
                                pass
                        return raw
                except OSError:
                    pass
        return None

    def set_profile_token(self, profile_name: str, token_str: str) -> None:
        if not token_str:
            self.delete_profile_token(profile_name)
            return

        pdir = self.paths.profile_dir(profile_name)
        if self.is_keyring_available():
            try:
                self._backend.set_password(self.AGYP_SERVICE, self._profile_key(profile_name), token_str)
                read_back = self._backend.get_password(
                    self.AGYP_SERVICE, self._profile_key(profile_name)
                )
                if read_back == token_str:
                    self._remove_legacy_token_files(profile_name)
                    if pdir.is_dir():
                        try:
                            (pdir / ".auth_saved").touch()
                        except OSError:
                            pass
                    return
            except Exception as exc:
                _log.warning(
                    "OS keyring store failed for '%s' (%s); using 0600 file fallback.",
                    profile_name,
                    exc,
                )

        # Headless / oversized fallback: restricted 0o600 JSON + backup
        tok_file, bak_file = self._legacy_token_paths(profile_name)
        atomic_write_text(tok_file, token_str, restrict=True)
        atomic_write_text(bak_file, token_str, restrict=True)
        if pdir.is_dir():
            try:
                (pdir / ".auth_saved").touch()
            except OSError:
                pass

    def delete_profile_token(self, profile_name: str) -> bool:
        ok = True
        if self.is_keyring_available():
            try:
                self._backend.delete_password(self.AGYP_SERVICE, self._profile_key(profile_name))
                if self._backend.get_password(self.AGYP_SERVICE, self._profile_key(profile_name)):
                    ok = False
            except Exception:
                ok = False
        self._remove_legacy_token_files(profile_name)
        auth_marker = self.paths.profile_dir(profile_name) / ".auth_saved"
        if auth_marker.is_file():
            try:
                auth_marker.unlink()
            except OSError:
                pass
        return ok

    def rename_profile_token(self, old_name: str, new_name: str) -> None:
        tok = self.get_profile_token(old_name)
        if tok:
            self.set_profile_token(new_name, tok)
            if self.is_keyring_available():
                try:
                    self._backend.delete_password(self.AGYP_SERVICE, self._profile_key(old_name))
                except Exception:
                    pass

    def _remove_legacy_token_files(self, profile_name: str) -> None:
        tok_file, bak_file = self._legacy_token_paths(profile_name)
        for p in (tok_file, bak_file, tok_file.with_name(KEYRING_TOKEN_FILE + ".bak2")):
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass

    # ── Global Antigravity slot (gemini:antigravity) ──────────────────────────

    def get_global_agy_token(self) -> str | None:
        try:
            return self._backend.get_password(self.AGY_SERVICE, self.AGY_USERNAME)
        except Exception:
            return None

    def set_global_agy_token(self, token_str: str) -> None:
        if not token_str:
            self.delete_global_agy_token()
            return
        self._backend.set_password(self.AGY_SERVICE, self.AGY_USERNAME, token_str)
        read_back = self.get_global_agy_token()
        if read_back != token_str.strip():
            raise CredentialOperationError(
                "Global Antigravity credential read-back verification failed."
            )

    def delete_global_agy_token(self) -> bool:
        try:
            self._backend.delete_password(self.AGY_SERVICE, self.AGY_USERNAME)
            return self.get_global_agy_token() is None
        except Exception:
            return self.get_global_agy_token() is None

    # ── Transaction backup of pre-session global credential ───────────────────

    def save_tx_global_backup(self, token_str: str) -> None:
        if self.is_keyring_available():
            try:
                self._backend.set_password(self.AGYP_SERVICE, self.TX_BACKUP_USERNAME, token_str)
                if self.get_tx_global_backup() == token_str:
                    return
            except Exception:
                pass
        atomic_write_text(self._fallback_tx_file(), token_str, restrict=True)

    def get_tx_global_backup(self) -> str | None:
        if self.is_keyring_available():
            tok = self._backend.get_password(self.AGYP_SERVICE, self.TX_BACKUP_USERNAME)
            if tok:
                return tok
        fb = self._fallback_tx_file()
        if fb.is_file():
            try:
                return fb.read_text(encoding="utf-8")
            except OSError:
                return None
        return None

    def clear_tx_global_backup(self) -> None:
        if self.is_keyring_available():
            try:
                self._backend.delete_password(self.AGYP_SERVICE, self.TX_BACKUP_USERNAME)
            except Exception:
                pass
        fb = self._fallback_tx_file()
        if fb.is_file():
            try:
                fb.unlink()
            except OSError:
                pass


# ── Legacy helper compatibility + Local Sandbox Token Manager ─────────────────


class TokenManager:
    """Manages local `.gemini` / `.agy_accounts` auth files and syncs with `CredentialStore`."""

    def __init__(self, cred_store: CredentialStore, paths: AppPaths) -> None:
        self.cred_store = cred_store
        self.paths = paths

    def has_local_token_files(self, profile_dir: Path) -> bool:
        return any((profile_dir / rel).is_file() for rel in TOKEN_RELPATHS) or (
            (profile_dir / KEYRING_TOKEN_FILE).is_file()
            and (profile_dir / KEYRING_TOKEN_FILE).stat().st_size > 10
        )

    def migrate_old_tokens(self, profile_dir: Path) -> None:
        old_names = {
            "antigravity-oauth-token": TOKEN_RELPATHS[0],
            "jetski-standalone-oauth-token": TOKEN_RELPATHS[1],
            "oauth_creds.json": TOKEN_RELPATHS[2],
            "google_accounts.json": TOKEN_RELPATHS[3],
        }
        for fname, rel in old_names.items():
            old = profile_dir / fname
            new = profile_dir / rel
            if old.exists() and not new.exists():
                new.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old), str(new))

    def collect_token_candidates(self, profile_dir: Path) -> list[Path]:
        candidates = [profile_dir / rel for rel in TOKEN_RELPATHS]
        agy_inner = profile_dir / ".agy_accounts"
        if agy_inner.exists():
            try:
                for slot in agy_inner.iterdir():
                    if slot.is_dir():
                        for rel in TOKEN_RELPATHS:
                            candidates.append(slot / rel)
            except OSError:
                pass
        return candidates

    def preseed_agy_slots(self, profile_dir: Path) -> None:
        agy_inner = profile_dir / ".agy_accounts"
        if not agy_inner.exists():
            return
        try:
            for slot in agy_inner.iterdir():
                if not slot.is_dir():
                    continue
                for rel in TOKEN_RELPATHS:
                    src = profile_dir / rel
                    if src.is_file():
                        dst = slot / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                        restrict_file_permissions(dst)
        except OSError as exc:
            _log.debug("preseed_agy_slots error: %s", exc)

    def harvest_newest_token_files(self, profile_dir: Path, session_start_ts: float) -> None:
        for rel in TOKEN_RELPATHS:
            canonical = profile_dir / rel
            best_src: Path | None = None
            best_mtime = session_start_ts

            for candidate in self.collect_token_candidates(profile_dir):
                if candidate.name != canonical.name:
                    continue
                try:
                    mtime = candidate.stat().st_mtime
                    if mtime > best_mtime:
                        best_mtime = mtime
                        best_src = candidate
                except OSError:
                    pass

            if best_src is not None and best_src != canonical:
                canonical.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(best_src, canonical)
                restrict_file_permissions(canonical)

    def strip_auth_files(self, profile_dir: Path) -> int:
        """Remove ONLY auth credential files inside `profile_dir` (preserves config/cache)."""
        stripped = 0
        for rel in TOKEN_RELPATHS:
            p = profile_dir / rel
            if p.is_file():
                p.unlink()
                stripped += 1

        for legacy_name in (
            KEYRING_TOKEN_FILE,
            KEYRING_TOKEN_FILE + ".bak",
            KEYRING_TOKEN_FILE + ".bak2",
            ".auth_saved",
        ):
            lp = profile_dir / legacy_name
            if lp.is_file():
                lp.unlink()
                stripped += 1

        agy_inner = profile_dir / ".agy_accounts"
        if agy_inner.exists():
            try:
                for slot in agy_inner.iterdir():
                    if slot.is_dir():
                        for rel in TOKEN_RELPATHS:
                            t = slot / rel
                            if t.is_file():
                                t.unlink()
                                stripped += 1
            except OSError:
                pass

        return stripped

    def sync_global_keyring_to_profile(
        self,
        profile_name: str,
        bound_email: str | None = None,
        stale_token: str | None = None,
    ) -> tuple[bool, str | None, str]:
        """Read live global `gemini:antigravity` token and safely merge into `profile_name`."""
        existing_tok = self.cred_store.get_profile_token(profile_name)
        live_tok = self.cred_store.get_global_agy_token()
        if not live_tok:
            return False, None, "no_live_token"

        if not existing_tok and stale_token and live_tok == stale_token:
            return False, None, "stale_token_ignored"

        merged_tok, email, status = safe_merge_token(
            live_tok,
            existing_tok_str=existing_tok,
            bound_email=bound_email,
        )
        if not merged_tok:
            _log.warning("Token sync rejected for profile '%s': %s", profile_name, status)
            return False, None, status

        if merged_tok != existing_tok:
            self.cred_store.set_profile_token(profile_name, merged_tok)

        if email:
            profile_dir = self.paths.profile_dir(profile_name)
            profile_dir.mkdir(parents=True, exist_ok=True)
            marker = profile_dir / ".auth_saved"
            if not marker.exists():
                try:
                    marker.touch()
                except OSError:
                    pass

        return True, email, "ok"

    def seed_local_token_file(self, profile_dir: Path, token_str: str) -> None:
        """Write `token_str` atomically into isolated CLI token paths (0o600)."""
        if not token_str:
            return
        for rel in LOCAL_CLI_TOKEN_RELPATHS:
            target = profile_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, token_str, restrict=True)

    def sync_local_file_to_profile(
        self,
        profile_name: str,
        bound_email: str | None = None,
    ) -> tuple[bool, str | None, str]:
        """Read isolated CLI oauth token file and safely merge into `CredentialStore`."""
        profile_dir = self.paths.profile_dir(profile_name)
        existing_files = [
            profile_dir / rel for rel in LOCAL_CLI_TOKEN_RELPATHS if (profile_dir / rel).is_file()
        ]
        if not existing_files:
            return False, None, "no_local_token"

        def _mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        existing_files.sort(key=_mtime, reverse=True)
        live_tok = ""
        had_read_err = False
        for tok_file in existing_files:
            try:
                text = tok_file.read_text(encoding="utf-8").strip()
            except OSError:
                had_read_err = True
                continue
            if text:
                live_tok = text
                break
        if not live_tok:
            return False, None, "unreadable_local_token" if had_read_err else "empty_local_token"

        existing_tok = self.cred_store.get_profile_token(profile_name)
        merged_tok, email, status = safe_merge_token(
            live_tok,
            existing_tok_str=existing_tok,
            bound_email=bound_email,
        )
        if not merged_tok:
            _log.warning("Local token sync rejected for profile '%s': %s", profile_name, status)
            return False, None, status

        if merged_tok != existing_tok:
            self.cred_store.set_profile_token(profile_name, merged_tok)

        if email:
            profile_dir.mkdir(parents=True, exist_ok=True)
            marker = profile_dir / ".auth_saved"
            if not marker.exists():
                try:
                    marker.touch()
                except OSError:
                    pass

        return True, email, "ok"
