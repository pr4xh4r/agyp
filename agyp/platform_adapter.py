"""OS-specific platform adapters (Windows, Linux, macOS) and safe process runner."""

from __future__ import annotations

import ctypes
import os
import shlex
import shutil
import signal
import subprocess
import sys
import webbrowser
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agyp.paths import get_system_home

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


class ProcessLaunchError(RuntimeError):
    """Raised when `agy` fails to launch."""


class _Win32JobObject:
    """Assigns child process to a Windows Job Object with KILL_ON_JOB_CLOSE."""

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    def __init__(self) -> None:
        self._handle: int | None = None

    def attach(self, process_handle: int) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes.wintypes as wt

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _BASIC_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD),
                ]

            class _EXTENDED_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
            k32.CreateJobObjectW.restype = wt.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wt.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wt.DWORD,
            ]
            k32.SetInformationJobObject.restype = wt.BOOL
            k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
            k32.AssignProcessToJobObject.restype = wt.BOOL

            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _EXTENDED_LIMIT()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                job,
                self.JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok or not k32.AssignProcessToJobObject(job, process_handle):
                k32.CloseHandle(job)
                return
            self._handle = job
        except Exception:
            self._handle = None

    def close(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


class PlatformAdapter(ABC):
    """OS abstraction for agy discovery, environment isolation, browser shims, and PIDs."""

    name: str = "base"

    def resolve_agy_executable(self, custom_path: str | None = None) -> Path | None:
        env_path = os.environ.get("AGYP_AGY_PATH")
        if env_path:
            p = Path(env_path).expanduser()
            if self._is_executable_file(p):
                return p

        if custom_path:
            p = Path(custom_path).expanduser()
            if self._is_executable_file(p):
                return p

        found = shutil.which("agy")
        if found:
            p = Path(found)
            if self._is_executable_file(p):
                return p

        for candidate in self._fallback_agy_paths():
            if self._is_executable_file(candidate):
                return candidate

        return None

    @staticmethod
    def _is_executable_file(path: Path) -> bool:
        try:
            return path.is_file() and os.access(path, os.X_OK)
        except OSError:
            return False

    @abstractmethod
    def _fallback_agy_paths(self) -> list[Path]:
        """Return ordered fallback paths where `agy` may live."""

    def _build_posix_home_env(
        self,
        base_env: Mapping[str, str],
        target_home: Path,
        create_xdg: bool = True,
    ) -> dict[str, str]:
        env = dict(base_env)
        if create_xdg:
            for sub in (".config", ".local/share", ".cache", ".local/state"):
                (target_home / sub).mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(target_home)
        env["XDG_CONFIG_HOME"] = str(target_home / ".config")
        env["XDG_DATA_HOME"] = str(target_home / ".local" / "share")
        env["XDG_CACHE_HOME"] = str(target_home / ".cache")
        env["XDG_STATE_HOME"] = str(target_home / ".local" / "state")
        # Never inherit parent agy session's app data directory across profiles
        env.pop("ANTIGRAVITY_APP_DATA_DIR", None)
        return env

    @abstractmethod
    def build_isolated_env(
        self,
        base_env: Mapping[str, str],
        profile_dir: Path,
    ) -> dict[str, str]:
        """Return an isolated environment mapping pointing to `profile_dir`."""

    @abstractmethod
    def build_unified_env(
        self,
        base_env: Mapping[str, str],
        unified_home: Path,
    ) -> dict[str, str]:
        """Return a unified environment pointing to `unified_home` without file-token override."""

    @abstractmethod
    def is_pid_running(self, pid: int) -> bool:
        """Return True if process `pid` is currently alive."""

    @abstractmethod
    def find_private_browser_command(self) -> list[str] | None:
        """Return argv prefix to launch a private/incognito browser window."""

    def setup_private_browser_env(
        self,
        env: dict[str, str],
        shim_dir: Path,
        oauth_only: bool = False,
    ) -> bool:
        """Configure `BROWSER` (and `PATH` xdg-open shim on Linux) for incognito login.

        When `oauth_only=True`, only Google OAuth URLs are forced into incognito/private mode
        while other links fall back to the system opener.
        Returns True if a private browser command was detected and configured.
        """
        cmd = self.find_private_browser_command()
        if not cmd:
            return False

        shim_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            shim = shim_dir / "agyp-private-browser.cmd"
            quoted = " ".join(f'"{c}"' if " " in c or "\\" in c else c for c in cmd)
            if oauth_only:
                shim.write_text(
                    "@echo off\r\n"
                    'echo %* | findstr /I "accounts.google.com" >nul\r\n'
                    f"if not errorlevel 1 ({quoted} %*) else (start \"\" %*)\r\n",
                    encoding="utf-8",
                )
            else:
                shim.write_text(f"@echo off\r\n{quoted} %*\r\n", encoding="utf-8")
            env["BROWSER"] = str(shim)
            return True

        shim = shim_dir / "agyp-private-browser.sh"
        quoted = " ".join(shlex.quote(c) for c in cmd)
        real_xdg = shutil.which("xdg-open", path=env.get("PATH"))
        if oauth_only:
            fallback_cmd = (
                f'exec {shlex.quote(real_xdg)} "$@"'
                if real_xdg
                else f'exec {quoted} "$@"'
            )
            script_body = (
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  *accounts.google.com*)\n'
                f'    exec {quoted} "$@"\n'
                "    ;;\n"
                "  *)\n"
                f"    {fallback_cmd}\n"
                "    ;;\n"
                "esac\n"
            )
        else:
            script_body = f'#!/bin/sh\nexec {quoted} "$@"\n'

        shim.write_text(script_body, encoding="utf-8")
        shim.chmod(0o755)
        env["BROWSER"] = str(shim)

        if self.name == "linux":
            xdg_shim = shim_dir / "xdg-open"
            xdg_shim.write_text(script_body, encoding="utf-8")
            xdg_shim.chmod(0o755)
            env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"

        return True

    def open_url(self, url: str) -> bool:
        try:
            return bool(webbrowser.open(url))
        except Exception:
            return False


class LinuxPlatform(PlatformAdapter):
    """Linux implementation using real passwd home and XDG isolation."""

    name = "linux"

    def _fallback_agy_paths(self) -> list[Path]:
        real_home = get_system_home()
        return [
            real_home / ".local" / "bin" / "agy",
            Path("/usr/local/bin/agy"),
            Path("/usr/bin/agy"),
            real_home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        ]

    def build_isolated_env(
        self,
        base_env: Mapping[str, str],
        profile_dir: Path,
    ) -> dict[str, str]:
        return self._build_posix_home_env(base_env, profile_dir, create_xdg=True)

    def build_unified_env(
        self,
        base_env: Mapping[str, str],
        unified_home: Path,
    ) -> dict[str, str]:
        env = self._build_posix_home_env(base_env, unified_home, create_xdg=False)
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
        return env

    def is_pid_running(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def find_private_browser_command(self) -> list[str] | None:
        candidates = [
            ("google-chrome-stable", "--incognito"),
            ("google-chrome", "--incognito"),
            ("chromium-browser", "--incognito"),
            ("chromium", "--incognito"),
            ("brave-browser", "--incognito"),
            ("brave", "--incognito"),
            ("microsoft-edge", "--inprivate"),
            ("firefox", "--private-window"),
            ("firefox-esr", "--private-window"),
        ]
        for binary, flag in candidates:
            found = shutil.which(binary)
            if found:
                return [found, flag]
        return None


class MacOSPlatform(PlatformAdapter):
    """macOS implementation using real passwd home, Homebrew paths, and `.app` incognito shims."""

    name = "macos"

    def _fallback_agy_paths(self) -> list[Path]:
        real_home = get_system_home()
        return [
            real_home / ".local" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            real_home / ".gemini" / "antigravity-cli" / "bin" / "agy",
        ]

    def build_isolated_env(
        self,
        base_env: Mapping[str, str],
        profile_dir: Path,
    ) -> dict[str, str]:
        return self._build_posix_home_env(base_env, profile_dir, create_xdg=True)

    def build_unified_env(
        self,
        base_env: Mapping[str, str],
        unified_home: Path,
    ) -> dict[str, str]:
        env = self._build_posix_home_env(base_env, unified_home, create_xdg=False)
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
        return env

    def is_pid_running(self, pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def find_private_browser_command(self) -> list[str] | None:
        real_home = get_system_home()
        mac_apps = [
            (
                Path("/Applications/Google Chrome.app"),
                ["open", "-na", "Google Chrome", "--args", "--incognito"],
            ),
            (
                Path("/Applications/Brave Browser.app"),
                ["open", "-na", "Brave Browser", "--args", "--incognito"],
            ),
            (
                Path("/Applications/Microsoft Edge.app"),
                ["open", "-na", "Microsoft Edge", "--args", "--inprivate"],
            ),
            (
                Path("/Applications/Firefox.app"),
                ["open", "-na", "Firefox", "--args", "--private-window"],
            ),
            (
                real_home / "Applications" / "Google Chrome.app",
                ["open", "-na", "Google Chrome", "--args", "--incognito"],
            ),
            (
                real_home / "Applications" / "Brave Browser.app",
                ["open", "-na", "Brave Browser", "--args", "--incognito"],
            ),
        ]
        for app_path, cmd in mac_apps:
            if app_path.exists():
                return cmd

        for binary, flag in [
            ("google-chrome", "--incognito"),
            ("chromium", "--incognito"),
            ("firefox", "--private-window"),
        ]:
            found = shutil.which(binary)
            if found:
                return [found, flag]
        return None


class WindowsPlatform(PlatformAdapter):
    """Native Windows 10/11 implementation (no Bash, WSL, or symlinks required)."""

    name = "windows"

    @staticmethod
    def _is_executable_file(path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            return False

    def _fallback_agy_paths(self) -> list[Path]:
        candidates: list[Path] = []
        local_app_data = os.environ.get("LOCALAPPDATA")
        app_data = os.environ.get("APPDATA")
        sys_home = get_system_home()
        program_files = os.environ.get("PROGRAMFILES")

        if local_app_data:
            candidates.append(Path(local_app_data) / "agy" / "bin" / "agy.exe")
            candidates.append(Path(local_app_data) / "Programs" / "agy" / "agy.exe")
        if app_data:
            candidates.append(Path(app_data) / "npm" / "agy.cmd")
        candidates.extend(
            [
                sys_home / ".gemini" / "antigravity-cli" / "bin" / "agy.exe",
                sys_home / ".gemini" / "bin" / "agy.exe",
                sys_home / ".local" / "bin" / "agy.exe",
            ]
        )
        if program_files:
            candidates.append(Path(program_files) / "Antigravity" / "agy.exe")
        return candidates

    def _build_win_home_env(
        self,
        base_env: Mapping[str, str],
        target_home: Path,
        create_dirs: bool = True,
    ) -> dict[str, str]:
        env = dict(base_env)
        roaming = target_home / "AppData" / "Roaming"
        local = target_home / "AppData" / "Local"
        if create_dirs:
            target_home.mkdir(parents=True, exist_ok=True)
            roaming.mkdir(parents=True, exist_ok=True)
            local.mkdir(parents=True, exist_ok=True)

        env["USERPROFILE"] = str(target_home)
        env["HOME"] = str(target_home)
        env["APPDATA"] = str(roaming)
        env["LOCALAPPDATA"] = str(local)
        env.pop("ANTIGRAVITY_APP_DATA_DIR", None)
        return env

    def build_isolated_env(
        self,
        base_env: Mapping[str, str],
        profile_dir: Path,
    ) -> dict[str, str]:
        return self._build_win_home_env(base_env, profile_dir, create_dirs=True)

    def build_unified_env(
        self,
        base_env: Mapping[str, str],
        unified_home: Path,
    ) -> dict[str, str]:
        env = self._build_win_home_env(base_env, unified_home, create_dirs=False)
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
        return env

    def is_pid_running(self, pid: int) -> bool:
        if pid <= 0 or sys.platform != "win32":
            return False
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == _STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)

    def find_private_browser_command(self) -> list[str] | None:
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")

        candidates: list[tuple[list[Path | str], str]] = [
            (
                [
                    Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    "msedge",
                ],
                "--inprivate",
            ),
            (
                [
                    Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
                    Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
                    Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe"
                    if local
                    else Path(""),
                    "chrome",
                ],
                "--incognito",
            ),
            (
                [
                    Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                    Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
                    if local
                    else Path(""),
                    "brave",
                ],
                "--incognito",
            ),
            (
                [
                    Path(pf) / "Mozilla Firefox" / "firefox.exe",
                    Path(pf86) / "Mozilla Firefox" / "firefox.exe",
                    "firefox",
                ],
                "--private-window",
            ),
        ]
        for paths, flag in candidates:
            for item in paths:
                if isinstance(item, str):
                    found = shutil.which(item)
                    if found:
                        return [found, flag]
                elif str(item) and item.is_file():
                    return [str(item), flag]
        return None


def get_platform_adapter() -> PlatformAdapter:
    if sys.platform == "win32":
        return WindowsPlatform()
    if sys.platform == "darwin":
        return MacOSPlatform()
    return LinuxPlatform()


def launch_process(
    executable: Path,
    args: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    on_spawn: Callable[[int], None] | None = None,
) -> int:
    """Launch `executable` directly with `shell=False`, preserving `cwd` and forwarding signals."""
    if os.name == "nt" and executable.suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        cmd = [comspec, "/d", "/s", "/c", str(executable), *args]
    else:
        cmd = [str(executable), *args]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=dict(env),
            shell=False,
        )
    except OSError as exc:
        raise ProcessLaunchError(f"Failed to launch '{executable}': {exc}") from exc

    job = _Win32JobObject()
    if sys.platform == "win32" and hasattr(proc, "_handle") and proc._handle:
        job.attach(int(proc._handle))

    if on_spawn is not None:
        on_spawn(proc.pid)

    def _forward_sigint(signum: int, frame: object) -> None:
        if proc.poll() is None:
            try:
                proc.send_signal(signum)
            except Exception:
                pass

    old_sigint = signal.getsignal(signal.SIGINT)
    try:
        signal.signal(signal.SIGINT, _forward_sigint)
    except (ValueError, OSError):
        old_sigint = None

    try:
        return proc.wait()
    finally:
        job.close()
        if old_sigint is not None:
            try:
                signal.signal(signal.SIGINT, old_sigint)
            except (ValueError, OSError):
                pass
