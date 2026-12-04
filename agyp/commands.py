"""Non-interactive CLI command handlers for agyp."""

from __future__ import annotations

import json
import os
import platform as py_platform
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from agyp.colors import (
    C_BLUE,
    C_CYAN,
    C_GRAY,
    C_GREEN,
    C_RED,
    C_RESET,
    C_WHITE,
    C_YELLOW,
    pad_ansi,
)
from agyp.container import AppContainer
from agyp.locking import LockAcquisitionError
from agyp.permissions import check_dir_permissions, is_link_or_junction, restrict_file_permissions
from agyp.quota import (
    color_quota_pct,
    format_quota_4col,
    format_quota_resets,
    format_reset_delta,
    select_best_profile,
)
from agyp.recovery import RecoveryError
from agyp.session import AgyNotFoundError, ProjectRequiredError
from agyp.store import (
    ALLOWED_CONFIG_KEYS,
    VALID_LAUNCH_MODES,
    ProfileError,
    ProjectError,
    detect_workspace_root,
    suggest_project_name,
)
from agyp.tui import draw_header
from agyp.validation import (
    ValidationError,
    ensure_within_directory,
    validate_profile_name,
    validate_project_name,
)
from agyp.version import VERSION

_EXCLUDED_TOKEN_FILENAMES = frozenset(
    {
        "antigravity-oauth-token",
        "jetski-standalone-oauth-token",
        "oauth_creds.json",
        "google_accounts.json",
        "keyring_token.json",
        "keyring_token.json.bak",
        "keyring_token.json.bak2",
        ".auth_saved",
    }
)


def _c(text: str, color: str, no_color: bool) -> str:
    return text if no_color else f"{color}{text}{C_RESET}"


def _format_bytes(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024:.1f} KB"


def print_help(no_color: bool = False) -> None:
    draw_header(plain=no_color)
    print(_c("Usage:\n", C_WHITE, no_color))
    lines = [
        ("agyp", "Launch interactive profile manager"),
        ("agyp --quick", "Open profiles list directly (skip mode screen)"),
        ("agyp <profile> [args...]", "Launch profile directly (uses active mode)"),
        ("agyp next [--claude|--gemini] [--dry-run]", "Auto-switch to highest-quota profile"),
        ("agyp handoff [--claude|--gemini] [--project p]", "Hand off active work to best other profile"),
        ("agyp switch <profile> [--mode m] [-- args]", "Switch profile with explicit mode/cwd"),
        ("agyp project [list|save|use|import|backup|...]", "Manage per-project shared history (e.g. filo)"),
        ("agyp list [--refresh|--cached]", "List profiles with 4-column live quotas"),
        ("agyp quota [--models] [--refresh]", "Detailed 4-col / per-model quota table (aliases: limits, usage)"),
        ("agyp info <profile> [--models]", "Detailed profile info, quotas & diagnostics"),
        ("agyp add <profile>", "Create a new profile"),
        ("agyp login <profile> [--email e] [--force]", "Run isolated verified OAuth sign-in"),
        ("agyp rename <old> <new>", "Rename a profile and its credentials"),
        ("agyp duplicate <src> <dst>", "Clone profile workspace (auth tokens stripped)"),
        ("agyp delete <profile> [--yes]", "Delete profile and saved credentials"),
        ("agyp reset-auth <profile>", "Clear saved tokens -> force fresh login (alias: logout)"),
        ("agyp use <profile>", "Set selected/active profile without launching"),
        ("agyp status", "Show active profile, session lock & keyring backend"),
        ("agyp doctor", "Check OS, agy binary, keyring, permissions & locks"),
        ("agyp backup <profile>", "Create non-secret zip backup of profile"),
        ("agyp restore <profile> [--archive p]", "Restore profile from backup zip"),
        ("agyp config [show|get|set]", "Inspect or update agyp settings"),
        ("agyp where / logs", "Show resolved paths or secret-redacted logs"),
        ("agyp --version / --help", "Show version or this help"),
    ]
    for cmd, desc in lines:
        print(f"  {_c(f'{cmd:<42}', C_WHITE, no_color)} {_c(desc, C_GRAY, no_color)}")
    print(f"\n{_c('Global flags: --plain  --no-color  --json', C_GRAY, no_color)}\n")


def cmd_list(
    container: AppContainer,
    refresh: bool = False,
    cached: bool = False,
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    summaries = container.profile_mgr.list_profiles()
    names = [s.name for s in summaries]
    quotas = container.quota_mgr.batch_get_quotas(names, refresh=refresh, network=not cached)

    if as_json:
        payload = [
            {
                "name": s.name,
                "email": s.email,
                "authenticated": s.authenticated,
                "selected": s.is_selected,
                "created_at": s.created_at,
                "last_used": s.last_used,
                "disk_bytes": s.disk_bytes,
                "quota": quotas[s.name].to_dict(),
            }
            for s in summaries
        ]
        print(json.dumps(payload, indent=2))
        return 0

    print()
    if not summaries:
        print(f"  {_c('No profiles yet. Run `agyp` or `agyp add <name>` to create one.', C_GRAY, no_color)}\n")
        return 0

    print(f"  {_c('Saved profiles:', C_WHITE, no_color)}\n")
    max_email_len = max((len(s.email or "") for s in summaries), default=0)
    name_w = max(6, max(len(s.name) for s in summaries) + 1)

    for s in summaries:
        marker = "*" if s.is_selected else "·"
        if s.email:
            is_dupe = any(
                other.name != s.name and other.email and other.email.lower() == s.email.lower()
                for other in summaries
            )
            dupe_tag = _c(" (duplicate)", C_YELLOW, no_color) if is_dupe else ""
            pad = " " * max(0, max_email_len - len(s.email))
            email_part = f"  {_c(f'[{s.email}]', C_CYAN, no_color)}{pad}{dupe_tag}"
            q = quotas[s.name]
            if q.failed:
                if q.is_expired or q.error == "expired":
                    q_part = f"  {_c('[session expired]', C_YELLOW, no_color)}"
                elif q.error == "offline_no_cache":
                    q_part = f"  {_c('[cached none]', C_GRAY, no_color)}"
                else:
                    err_lbl = q.error or "unavailable"
                    q_part = f"  {_c(f'[{err_lbl}]', C_GRAY, no_color)}"
            else:
                g5h, gwk, c5h, cwk = format_quota_4col(q, no_color=no_color)
                q_part = f"  {pad_ansi(g5h, 10)}  {pad_ansi(gwk, 10)}  {pad_ansi(c5h, 10)}  {pad_ansi(cwk, 10)}"
                if q.source == "stale":
                    q_part += _c(" (stale)", C_GRAY, no_color)
        else:
            email_part = f"  {_c('[no account — login on launch]', C_YELLOW, no_color)}"
            q_part = ""

        date_str = s.last_used[:10] if s.last_used else (s.created_at[:10] if s.created_at else "")
        date_label = f"last: {date_str}" if s.last_used else (f"created: {date_str}" if date_str else "")
        date_part = f"  {_c(date_label, C_GRAY, no_color)}" if date_label else ""
        print(f"  {_c(marker, C_BLUE, no_color)} {_c(f'{s.name:<{name_w}}', C_WHITE, no_color)}{email_part}{q_part}{date_part}")

    print()
    return 0


def cmd_quota(
    container: AppContainer,
    profile: str | None = None,
    refresh: bool = False,
    cached: bool = False,
    models: bool = False,
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    if refresh and cached:
        print(_c("Error: --refresh and --cached cannot be used together.", C_RED, no_color))
        return 1

    try:
        if profile:
            summaries = [container.profile_mgr.get_profile(profile)]
        else:
            summaries = container.profile_mgr.list_profiles()
    except (ValidationError, ProfileError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    if not summaries:
        if as_json:
            print("[]")
        else:
            print(f"\n  {_c('No profiles yet. Run `agyp` to create one.', C_GRAY, no_color)}\n")
        return 0

    names = [s.name for s in summaries]
    if not as_json and not cached and sys.stdout.isatty():
        sys.stdout.write(f"\r\033[K  {_c('Fetching quotas...', C_BLUE, no_color)}")
        sys.stdout.flush()
    quotas = container.quota_mgr.batch_get_quotas(names, refresh=refresh, network=not cached)
    if not as_json and not cached and sys.stdout.isatty():
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()

    if as_json:
        print(json.dumps([quotas[n].to_dict() for n in names], indent=2))
        return 0

    if models:
        print(f"\n  {_c('Per-Model Quota Usage:', C_WHITE, no_color)}\n")
        for s in summaries:
            q = quotas[s.name]
            acct = s.email or "—"
            print(f"  {_c(s.name, C_WHITE, no_color)} {_c(f'[{acct}]', C_CYAN, no_color)} {_c(f'({q.source})', C_GRAY, no_color)}")
            if not q.models:
                print(f"    {_c(q.error or 'No per-model quota data returned.', C_GRAY, no_color)}")
            else:
                for m in sorted(q.models, key=lambda x: (x.family, x.display_name.lower())):
                    pct_s = color_quota_pct(m.remaining_pct, no_color=no_color)
                    rst = format_reset_delta(m.reset_time) if m.reset_time else ""
                    rst_s = _c(f" (in {rst})", C_GRAY, no_color) if rst else ""
                    print(f"    {m.display_name:<30} {m.family:<8} {pct_s}  {m.status}{rst_s}")
            print()
        return 0

    print(f"\n  {_c('Account Limits & 4-Column Quota Usage:', C_WHITE, no_color)}\n")
    p_w = max(8, max(len(s.name) for s in summaries) + 2)
    e_w = max(24, max(len(s.email or "—") for s in summaries) + 2)
    sep = "─" * (p_w + e_w + 56) if not no_color else "-" * (p_w + e_w + 56)
    print(_c(f"  {'Profile':<{p_w}} {'Email':<{e_w}} {'G·5h':<10} {'G·Wk':<10} {'C·5h':<10} {'C·Wk':<10} {'Source'}", C_GRAY, no_color))
    print(f"  {_c(sep, C_GRAY, no_color)}")

    for s in summaries:
        q = quotas[s.name]
        email = s.email or "—"
        if q.failed:
            g5h = gwk = c5h = cwk = _c("—", C_GRAY, no_color)
            src = _c(q.error or "unavailable", C_YELLOW if q.is_expired else C_GRAY, no_color)
        else:
            g5h, gwk, c5h, cwk = format_quota_4col(q, no_color=no_color)
            src = _c(q.source if not q.error else f"{q.source} ({q.error})", C_GRAY, no_color)

        print(
            f"  {pad_ansi(_c(s.name, C_WHITE, no_color), p_w)} "
            f"{pad_ansi(_c(email, C_CYAN, no_color), e_w)} "
            f"{pad_ansi(g5h, 10)} {pad_ansi(gwk, 10)} {pad_ansi(c5h, 10)} {pad_ansi(cwk, 10)} {src}"
        )
        resets = format_quota_resets(q)
        if resets:
            print(f"  {'':<{p_w}} {_c(f'↻ resets: {resets}', C_GRAY, no_color)}")

    print()
    return 0


def cmd_info(
    container: AppContainer,
    profile: str,
    refresh: bool = False,
    cached: bool = False,
    models: bool = False,
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    if refresh and cached:
        print(_c("Error: --refresh and --cached cannot be used together.", C_RED, no_color))
        return 1
    try:
        s = container.profile_mgr.get_profile(profile)
    except (ValidationError, ProfileError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    q = container.quota_mgr.get_quota(s.name, refresh=refresh, network=not cached)
    if as_json:
        print(
            json.dumps(
                {
                    "name": s.name,
                    "email": s.email,
                    "authenticated": s.authenticated,
                    "selected": s.is_selected,
                    "created_at": s.created_at,
                    "last_used": s.last_used,
                    "disk_bytes": s.disk_bytes,
                    "path": str(s.profile_dir),
                    "quota": q.to_dict(),
                },
                indent=2,
            )
        )
        return 0

    W = 16
    tok_status = _c("saved", C_GREEN, no_color) if s.authenticated else _c("not saved — login required", C_YELLOW, no_color)
    print(f"\n  {_c(f'Profile: {s.name}', C_WHITE, no_color)}")
    print(f"  {'Email:':<{W}} {s.email or '—'}")
    print(f"  {'Auth token:':<{W}} {tok_status}")
    print(f"  {'Selected:':<{W}} {'Yes' if s.is_selected else 'No'}")
    print(f"  {'Quota status:':<{W}} {q.status} ({q.source})")

    for label, bucket in [
        ("Gemini (5h):", q.gemini_5h),
        ("Gemini (Weekly):", q.gemini_week),
        ("Claude (5h):", q.claude_5h),
        ("Claude (Weekly):", q.claude_week),
    ]:
        if bucket:
            pct = bucket.get("pct")
            rst = format_reset_delta(bucket.get("reset_time"))
            rst_s = _c(f" (resets in {rst})", C_GRAY, no_color) if (pct is not None and pct < 100 and rst) else ""
            print(f"  {label:<{W}} {color_quota_pct(pct, no_color=no_color)}{rst_s}")

    if q.error:
        print(f"  {'Diagnostic:':<{W}} {_c(q.error, C_YELLOW, no_color)}")
    print(f"  {'Created:':<{W}} {(s.created_at or '—')[:19]}")
    print(f"  {'Last used:':<{W}} {(s.last_used or '—')[:19]}")
    print(f"  {'Disk usage:':<{W}} {_format_bytes(s.disk_bytes)}")
    print(f"  {'Path:':<{W}} {s.profile_dir}\n")

    if models and q.models:
        print(f"  {_c('Model Breakdown:', C_WHITE, no_color)}")
        for m in sorted(q.models, key=lambda x: (x.family, x.display_name.lower())):
            print(f"    {m.display_name:<30} {color_quota_pct(m.remaining_pct, no_color=no_color)}  {m.status}")
        print()
    return 0


def cmd_doctor(
    container: AppContainer,
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    checks: list[dict[str, str]] = []
    checks.append(
        {
            "check": "Operating System",
            "status": "OK",
            "detail": f"{py_platform.system()} {py_platform.release()} ({container.platform.name})",
        }
    )
    checks.append(
        {
            "check": "Python Version",
            "status": "OK" if sys.version_info >= (3, 8) else "WARN",
            "detail": sys.version.split()[0],
        }
    )
    checks.append(
        {
            "check": "agyp Version",
            "status": "OK",
            "detail": f"v{VERSION} (profiles: {container.paths.profiles_dir})",
        }
    )

    exe = container.platform.resolve_agy_executable(custom_path=container.config_mgr.get("agy_path"))
    checks.append(
        {
            "check": "Antigravity CLI (agy)",
            "status": "OK" if exe else "FAIL",
            "detail": str(exe) if exe else "Not found in PATH, AGYP_AGY_PATH, or standard install paths",
        }
    )

    kr_ok = container.cred_store.is_keyring_available()
    checks.append(
        {
            "check": "OS Keyring Backend",
            "status": "OK" if kr_ok else "WARN",
            "detail": container.cred_store.backend_name()
            if kr_ok
            else "No OS keyring active — using 0600 restricted file fallback",
        }
    )

    if container.paths.profiles_dir.exists():
        perm_ok, perm_msg = check_dir_permissions(container.paths.profiles_dir)
        checks.append(
            {
                "check": "Profiles Directory",
                "status": "OK" if perm_ok else "WARN",
                "detail": f"{container.paths.profiles_dir} ({perm_msg})",
            }
        )
    else:
        checks.append(
            {
                "check": "Profiles Directory",
                "status": "OK",
                "detail": f"{container.paths.profiles_dir} (created on first profile)",
            }
        )

    profiles = container.profile_mgr.list_profiles()
    unauth = [p.name for p in profiles if not p.authenticated]
    checks.append(
        {
            "check": "Profiles Integrity",
            "status": "OK" if profiles else "INFO",
            "detail": f"{len(profiles)} profile(s), {len(unauth)} awaiting sign-in"
            if profiles
            else "No profiles yet",
        }
    )

    projects = container.project_store.list_projects(include_disk=False)
    stale_bindings = container.project_store.find_stale_bindings()
    if container.paths.projects_dir.exists():
        p_ok, p_msg = check_dir_permissions(container.paths.projects_dir)
        proj_detail = f"{len(projects)} project(s) ({p_msg})"
        proj_status = "OK" if p_ok else "WARN"
    else:
        proj_detail = "No saved projects yet"
        proj_status = "INFO"
    checks.append({"check": "Projects Storage", "status": proj_status, "detail": proj_detail})

    if stale_bindings:
        checks.append(
            {
                "check": "Project Bindings",
                "status": "WARN",
                "detail": f"{len(stale_bindings)} stale binding(s) (e.g. '{stale_bindings[0][0]}' -> '{stale_bindings[0][1]}'). Run `agyp project unbind`.",
            }
        )
    elif projects:
        checks.append(
            {
                "check": "Project Bindings",
                "status": "OK",
                "detail": "All bound project paths exist",
            }
        )

    snap_profs = [
        p.name for p in profiles if (p.profile_dir / ".isolated_snapshot").is_dir()
    ]
    if snap_profs:
        checks.append(
            {
                "check": "Isolated Snapshots",
                "status": "INFO",
                "detail": f"Preserved isolated state on: {', '.join(snap_profs)}",
            }
        )

    active_sessions = container.session_mgr.lease_registry.list_active_sessions()
    tx = container.recovery_mgr.read_active_transaction()
    if active_sessions:
        grouped: dict[str, list[dict]] = {}
        for s in active_sessions:
            grouped.setdefault(str(s.get("profile", "unknown")), []).append(s)
        parts = [
            f"{p} [{lst[0].get('mode', '?')}]×{len(lst)}"
            for p, lst in grouped.items()
        ]
        checks.append(
            {
                "check": "Active Session / Lock",
                "status": "INFO",
                "detail": f"Active session(s): {', '.join(parts)}",
            }
        )
    elif tx:
        parent_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
        child_pid = int(tx.get("child_pid") or 0)
        alive = (bool(parent_pid) and container.platform.is_pid_running(parent_pid)) or (
            bool(child_pid) and container.platform.is_pid_running(child_pid)
        )
        disp_pid = child_pid if (child_pid and container.platform.is_pid_running(child_pid)) else parent_pid
        checks.append(
            {
                "check": "Active Session / Lock",
                "status": "INFO" if alive else "WARN",
                "detail": (
                    f"Active session: profile='{tx.get('profile')}', PID={disp_pid}"
                    if alive
                    else f"Stale transaction for '{tx.get('profile')}' (auto-recovers on next run)"
                ),
            }
        )
    else:
        checks.append(
            {
                "check": "Active Session / Lock",
                "status": "OK",
                "detail": "No active locks or stale transactions",
            }
        )

    if as_json:
        print(json.dumps(checks, indent=2))
        return 0

    print(f"\n  {_c(f'agyp Diagnostics (v{VERSION})', C_WHITE, no_color)}\n")
    color_map = {"OK": C_GREEN, "INFO": C_CYAN, "WARN": C_YELLOW, "FAIL": C_RED}
    for row in checks:
        st = row["status"]
        st_s = pad_ansi(_c(st, color_map.get(st, C_WHITE), no_color), 6)
        print(f"  {st_s} {row['check']:<24} {_c(row['detail'], C_GRAY, no_color)}")
    print()
    return 0


def cmd_status(container: AppContainer, as_json: bool = False, no_color: bool = False) -> int:
    selected = container.config_mgr.get_selected_profile()
    launch_mode = container.config_mgr.get_launch_mode()
    cwd_project = container.project_store.resolve_project_for_path(Path.cwd())
    active_sessions = container.session_mgr.lease_registry.list_active_sessions()
    tx = container.recovery_mgr.read_active_transaction()
    parent_pid = int(tx.get("parent_pid") or tx.get("pid") or 0) if tx else 0
    child_pid = int(tx.get("child_pid") or 0) if tx else 0
    alive = bool(
        active_sessions
        or (
            tx
            and (
                (parent_pid and container.platform.is_pid_running(parent_pid))
                or (child_pid and container.platform.is_pid_running(child_pid))
            )
        )
    )
    disp_pid = (
        child_pid if (tx and child_pid and container.platform.is_pid_running(child_pid)) else parent_pid
    )
    if as_json:
        print(
            json.dumps(
                {
                    "selected_profile": selected,
                    "launch_mode": launch_mode,
                    "cwd_project": cwd_project,
                    "active_session": tx if alive else None,
                    "active_sessions": active_sessions,
                    "credential_backend": container.cred_store.backend_name(),
                },
                indent=2,
            )
        )
        return 0

    print(f"  Selected profile:  {selected or '—'}")
    print(f"  Launch mode:       {launch_mode}")
    print(f"  Project (cwd):     {cwd_project or '—'}")
    if active_sessions:
        grouped: dict[str, list[dict]] = {}
        for s in active_sessions:
            grouped.setdefault(str(s.get("profile", "?")), []).append(s)
        summary_parts = []
        for p, lst in grouped.items():
            m = lst[0].get("mode", "?")
            proj = lst[0].get("project")
            m_desc = f"project:{proj}" if m == "project" and proj else str(m)
            summary_parts.append(
                f"{p} ({m_desc}, {len(lst)} term, PID {', '.join(str(x.get('pid', '?')) for x in lst)})"
            )
        print(f"  Active sessions:   {'; '.join(summary_parts)}")
    elif tx and alive:
        print(f"  Active session:    profile='{tx.get('profile')}' (mode={tx.get('mode')}, PID={disp_pid})")
    else:
        print("  Active session:    none")
    print(f"  Credential store:  {container.cred_store.backend_name()}")
    return 0


def _backup_dir_to_zip(
    src_dir: Path,
    archive_path: Path,
    meta_file: Path | None = None,
    meta_arcname: str | None = None,
) -> None:
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root_str, dirs, files in os.walk(src_dir, followlinks=False):
            root_path = Path(root_str)
            dirs[:] = [d for d in dirs if not is_link_or_junction(root_path / d)]
            for fname in files:
                item = root_path / fname
                if (
                    item.is_file()
                    and not is_link_or_junction(item)
                    and item.name not in _EXCLUDED_TOKEN_FILENAMES
                ):
                    zf.write(item, arcname=str(item.relative_to(src_dir)))
        if meta_file is not None and meta_arcname and meta_file.is_file():
            zf.write(meta_file, arcname=meta_arcname)
    restrict_file_permissions(archive_path)


def _restore_zip_to_dir(
    archive: Path,
    dest: Path,
    no_color: bool = False,
) -> bool:
    with zipfile.ZipFile(archive, "r") as zf:
        safe_members: list[zipfile.ZipInfo] = []
        for member in zf.infolist():
            norm_name = member.filename.replace("\\", "/")
            member_path = Path(norm_name)
            if member_path.is_absolute():
                print(_c("Error: Invalid archive path.", C_RED, no_color))
                return False
            try:
                resolved = ensure_within_directory(dest, dest / norm_name)
            except ValidationError:
                print(_c(f"Error: Refusing unsafe archive member '{member.filename}'.", C_RED, no_color))
                return False
            cur = dest
            for part in resolved.relative_to(dest.resolve()).parts:
                cur = cur / part
                if cur.is_symlink():
                    print(_c(f"Error: Refusing restore over symlink '{part}'.", C_RED, no_color))
                    return False
            safe_members.append(member)

        for member in safe_members:
            if member.is_dir():
                target_dir = dest / member.filename.replace("\\", "/")
                target_dir.mkdir(parents=True, exist_ok=True)
                continue
            zf.extract(member, dest)
            extracted_file = dest / member.filename.replace("\\", "/")
            if extracted_file.is_file():
                restrict_file_permissions(extracted_file)
    return True


def cmd_backup(container: AppContainer, profile: str, no_color: bool = False) -> int:
    try:
        s = container.profile_mgr.get_profile(profile)
    except (ValidationError, ProfileError) as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    container.paths.ensure_base_dirs()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    archive_path = container.paths.backups_dir / f"{s.name}-{stamp}.zip"
    _backup_dir_to_zip(
        s.profile_dir,
        archive_path,
        meta_file=container.paths.profile_meta_file(s.name),
        meta_arcname=".agyp_profile_meta.json",
    )
    print(_c(f"✓ Backed up '{s.name}' to {archive_path}", C_GREEN, no_color))
    print(_c("  (Auth tokens excluded from zip for security.)", C_GRAY, no_color))
    return 0


def cmd_restore(
    container: AppContainer,
    profile: str,
    archive: Path | None = None,
    no_color: bool = False,
) -> int:
    try:
        safe = validate_profile_name(profile)
    except ValidationError as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    if archive is None:
        if not container.paths.backups_dir.is_dir():
            print(_c("Error: No backups directory found.", C_RED, no_color))
            return 1
        matches = sorted(
            container.paths.backups_dir.glob(f"{safe}-*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not matches:
            print(_c(f"Error: No backups found for profile '{safe}'.", C_RED, no_color))
            return 1
        archive = matches[0]

    if not archive.is_file():
        print(_c(f"Error: Backup archive '{archive}' not found.", C_RED, no_color))
        return 1

    dest = container.store.create_profile_dir(safe)
    if not _restore_zip_to_dir(archive, dest, no_color=no_color):
        return 1

    container.token_mgr.strip_auth_files(dest)
    extracted_meta = dest / ".agyp_profile_meta.json"
    if extracted_meta.is_file():
        try:
            meta_data = json.loads(extracted_meta.read_text(encoding="utf-8"))
            if isinstance(meta_data, dict):
                if not container.cred_store.get_profile_token(safe):
                    meta_data.pop("email", None)
                    meta_data.pop("quota", None)
                container.store.replace_meta(safe, meta_data)
        except Exception:
            pass
        extracted_meta.unlink()

    print(_c(f"✓ Restored '{safe}' from {archive}", C_GREEN, no_color))
    return 0


def cmd_config(
    container: AppContainer,
    args: list[str],
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    sub = args[0] if args else "show"
    if sub == "show":
        cfg = container.config_mgr.load_config()
        if as_json:
            print(json.dumps(cfg, indent=2))
        else:
            for k, v in cfg.items():
                print(f"  {k}: {v}")
        return 0
    if sub == "get" and len(args) == 2:
        key = args[1].replace("-", "_")
        try:
            print(container.config_mgr.get(key))
            return 0
        except KeyError as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
    if sub == "set" and len(args) == 3:
        key = args[1].replace("-", "_")
        try:
            cfg = container.config_mgr.set(key, args[2])
            print(_c(f"✓ Set {key} = {cfg[key]}", C_GREEN, no_color))
            return 0
        except (KeyError, ValueError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
    print(f"Usage: agyp config [show | get <key> | set <key> <val>] (keys: {', '.join(sorted(ALLOWED_CONFIG_KEYS))})")
    return 1


def cmd_where(container: AppContainer, as_json: bool = False) -> int:
    exe = container.platform.resolve_agy_executable(custom_path=container.config_mgr.get("agy_path"))
    data = {
        "profiles_dir": str(container.paths.profiles_dir),
        "config_file": str(container.paths.config_file),
        "log_file": str(container.paths.log_file),
        "backups_dir": str(container.paths.backups_dir),
        "agy_executable": str(exe) if exe else None,
    }
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        for k, v in data.items():
            print(f"  {k:<16} {v or '—'}")
    return 0


def cmd_logs(container: AppContainer, lines: int = 40) -> int:
    lf = container.paths.log_file
    if not lf.is_file():
        print("  No log entries yet.")
        return 0
    all_lines = lf.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in all_lines[-max(1, lines) :]:
        print(line)
    return 0


def _prompt_and_save_project_cli(
    container: AppContainer,
    cwd: Path,
    no_color: bool = False,
) -> str | None:
    suggested = suggest_project_name(cwd, stop_at=container.paths.system_home)
    root = detect_workspace_root(cwd, stop_at=container.paths.system_home)
    at_home = False
    try:
        at_home = cwd.resolve() == container.paths.system_home.resolve()
    except OSError:
        pass
    print(_c(f"\nNo saved project for '{root}'.", C_YELLOW, no_color))
    try:
        raw = input(f"Enter project name to save [{suggested}]: ")
    except (EOFError, KeyboardInterrupt):
        print(_c("\nCancelled.", C_GRAY, no_color))
        return None
    candidate = raw.strip() or suggested
    safe_proj = validate_project_name(candidate)
    if at_home:
        default_dir = container.paths.system_home / safe_proj
        try:
            raw_dir = input(f"Enter project folder [{default_dir}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print(_c("\nCancelled.", C_GRAY, no_color))
            return None
        target_dir = Path(raw_dir).expanduser() if raw_dir else default_dir
        if not target_dir.is_absolute():
            target_dir = cwd / target_dir
        container.project_store.set_workspace_dir(safe_proj, target_dir)
        container.config_mgr.set_active_project(safe_proj)
        print(_c(f"✓ Saved project '{safe_proj}' -> {target_dir.resolve()}", C_GREEN, no_color))
        return safe_proj

    container.project_store.save_project(safe_proj, bind_path=cwd)
    container.config_mgr.set_active_project(safe_proj)
    print(_c(f"✓ Saved project '{safe_proj}' for {root}", C_GREEN, no_color))
    return safe_proj


def cmd_project(
    container: AppContainer,
    args: list[str],
    as_json: bool = False,
    no_color: bool = False,
) -> int:
    sub = args[0] if args else "list"
    rest = args[1:] if args else []

    if sub in ("--help", "-h", "help"):
        print("Usage:")
        print("  agyp project [list]")
        print("  agyp project save [<name>] [--path <dir>]")
        print("  agyp project use <name> [--path <dir>]")
        print("  agyp project set-dir <name> <dir>")
        print("  agyp project unbind [<path>]")
        print("  agyp project rename <old> <new>")
        print("  agyp project import <profile> [<project>]")
        print("  agyp project backup <name>")
        print("  agyp project restore <name> [--archive <zip>]")
        print("  agyp project delete <name> [--yes]")
        return 0

    if sub == "list":
        cwd = Path.cwd()
        cwd_proj = container.project_store.resolve_project_for_path(cwd)
        items = container.project_store.list_projects(include_disk=True)
        if as_json:
            print(
                json.dumps(
                    {
                        "cwd_project": cwd_proj,
                        "projects": items,
                    },
                    indent=2,
                )
            )
            return 0
        print()
        if not items:
            print(
                _c(
                    "  No saved projects yet. Run `agyp project save <name>` or switch to Project mode in `agyp`.\n",
                    C_GRAY,
                    no_color,
                )
            )
            return 0
        print(_c("  Saved projects:\n", C_WHITE, no_color))
        name_w = max(8, max(len(it["name"]) for it in items) + 1)
        for it in items:
            p_name = it["name"]
            marker = "*" if p_name == cwd_proj else "·"
            size_s = _format_bytes(int(it.get("disk_bytes", 0)))
            paths = it.get("paths") or []
            path_s = ", ".join(paths) if paths else "(unbound)"
            last_p = f"  last:{it['last_profile']}" if it.get("last_profile") else ""
            print(
                f"  {_c(marker, C_GREEN if marker == '*' else C_GRAY, no_color)} "
                f"{_c(f'{p_name:<{name_w}}', C_CYAN if marker == '*' else C_WHITE, no_color)} "
                f"{_c(f'{size_s:>8}', C_GRAY, no_color)}  "
                f"{_c(path_s + last_p, C_GRAY, no_color)}"
            )
        print()
        return 0

    if sub in ("save", "add", "new", "name"):
        bind_dir = Path.cwd()
        pos: list[str] = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a in ("--path", "-p") and i + 1 < len(rest):
                bind_dir = Path(rest[i + 1]).expanduser()
                i += 2
            elif a.startswith("--path="):
                bind_dir = Path(a.split("=", 1)[1]).expanduser()
                i += 1
            else:
                pos.append(a)
                i += 1
        try:
            if pos:
                safe_proj = validate_project_name(pos[0])
                entry = container.project_store.save_project(safe_proj, bind_path=bind_dir)
                container.config_mgr.set_active_project(safe_proj)
                if as_json:
                    print(json.dumps({"ok": True, "project": entry}, indent=2))
                else:
                    bound = ", ".join(entry.get("paths") or [str(bind_dir)])
                    print(_c(f"✓ Saved project '{safe_proj}' ({bound})", C_GREEN, no_color))
                return 0
            if not sys.stdin.isatty():
                print(
                    _c("Error: Project name required in non-interactive mode: `agyp project save <name>`.", C_RED, no_color),
                    file=sys.stderr,
                )
                return 1
            chosen = _prompt_and_save_project_cli(container, bind_dir, no_color=no_color)
            return 0 if chosen else 1
        except (ValidationError, ProjectError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if sub in ("use", "bind"):
        bind_dir = Path.cwd()
        pos = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a in ("--path", "-p") and i + 1 < len(rest):
                bind_dir = Path(rest[i + 1]).expanduser()
                i += 2
            elif a.startswith("--path="):
                bind_dir = Path(a.split("=", 1)[1]).expanduser()
                i += 1
            else:
                pos.append(a)
                i += 1
        if len(pos) != 1:
            print(_c("Usage: agyp project use <name> [--path <dir>]", C_RED, no_color))
            return 1
        try:
            safe_proj = validate_project_name(pos[0])
            entry = container.project_store.save_project(safe_proj, bind_path=bind_dir)
            container.config_mgr.set_active_project(safe_proj)
            container.config_mgr.set_launch_mode("project")
            if as_json:
                print(json.dumps({"ok": True, "mode": "project", "project": entry}, indent=2))
            else:
                print(
                    _c(
                        f"✓ Bound '{detect_workspace_root(bind_dir, stop_at=container.paths.system_home)}' to project '{safe_proj}' (mode: project).",
                        C_GREEN,
                        no_color,
                    )
                )
            return 0
        except (ValidationError, ProjectError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if sub in ("set-dir", "set-path"):
        if len(rest) != 2:
            print(_c("Usage: agyp project set-dir <name> <dir>", C_RED, no_color))
            return 1
        try:
            entry = container.project_store.set_workspace_dir(
                rest[0], Path(rest[1]).expanduser()
            )
            if as_json:
                print(json.dumps({"ok": True, "project": entry}, indent=2))
            else:
                print(
                    _c(
                        f"✓ Set folder for '{entry['name']}' -> {entry['paths'][0]}",
                        C_GREEN,
                        no_color,
                    )
                )
            return 0
        except (ValidationError, ProjectError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if sub == "unbind":
        target = Path(rest[0]).expanduser() if rest else Path.cwd()
        removed = container.project_store.unbind_path(target)
        if as_json:
            print(json.dumps({"ok": True, "unbound_from": removed}, indent=2))
        elif removed:
            print(_c(f"✓ Unbound '{target}' from project '{removed}'.", C_GREEN, no_color))
        else:
            print(_c(f"No project binding found for '{target}'.", C_GRAY, no_color))
        return 0

    if sub == "rename":
        if len(rest) != 2:
            print(_c("Usage: agyp project rename <old-name> <new-name>", C_RED, no_color))
            return 1
        try:
            entry = container.project_store.rename_project(rest[0], rest[1])
            if container.config_mgr.get_active_project() == validate_project_name(rest[0]):
                container.config_mgr.set_active_project(entry["name"])
            if as_json:
                print(json.dumps({"ok": True, "project": entry}, indent=2))
            else:
                print(_c(f"✓ Renamed project '{rest[0]}' → '{entry['name']}'", C_GREEN, no_color))
            return 0
        except (ValidationError, ProjectError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if sub == "import":
        if not (1 <= len(rest) <= 2):
            print(_c("Usage: agyp project import <profile> [<project>]", C_RED, no_color))
            return 1
        prof_name = rest[0]
        proj_name = rest[1] if len(rest) == 2 else container.project_store.resolve_project_for_path(Path.cwd())
        if not proj_name:
            if sys.stdin.isatty():
                try:
                    proj_name = _prompt_and_save_project_cli(container, Path.cwd(), no_color=no_color)
                except ValidationError as exc:
                    print(_c(f"Error: {exc}", C_RED, no_color))
                    return 1
                if not proj_name:
                    return 1
            else:
                print(
                    _c("Error: Specify `<project>`: `agyp project import <profile> <project>`.", C_RED, no_color)
                )
                return 1
        try:
            count = container.session_mgr.import_profile_to_project(prof_name, proj_name)
            container.project_store.save_project(proj_name, bind_path=Path.cwd())
            if as_json:
                print(json.dumps({"ok": True, "profile": prof_name, "project": proj_name, "imported": count}, indent=2))
            else:
                print(_c(f"✓ Imported {count} folder(s) from '{prof_name}' into project '{proj_name}'.", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError, ProjectError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if sub == "backup":
        if len(rest) != 1:
            print(_c("Usage: agyp project backup <name>", C_RED, no_color))
            return 1
        try:
            proj = container.project_store.get_project(rest[0])
        except (ValidationError, ProjectError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        container.paths.ensure_base_dirs()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive_path = container.paths.backups_dir / f"project-{proj['name']}-{stamp}.zip"
        _backup_dir_to_zip(Path(proj["project_dir"]), archive_path)
        if as_json:
            print(json.dumps({"ok": True, "project": proj["name"], "archive": str(archive_path)}, indent=2))
        else:
            print(_c(f"✓ Backed up project '{proj['name']}' to {archive_path}", C_GREEN, no_color))
        return 0

    if sub == "restore":
        archive_str: str | None = None
        pos = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a in ("--archive", "-a") and i + 1 < len(rest):
                archive_str = rest[i + 1]
                i += 2
            elif a.startswith("--archive="):
                archive_str = a.split("=", 1)[1]
                i += 1
            else:
                pos.append(a)
                i += 1
        if len(pos) != 1:
            print(_c("Usage: agyp project restore <name> [--archive <zip>]", C_RED, no_color))
            return 1
        try:
            safe_proj = validate_project_name(pos[0])
        except ValidationError as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        archive = Path(archive_str).expanduser() if archive_str else None
        if archive is None:
            if not container.paths.backups_dir.is_dir():
                print(_c("Error: No backups directory found.", C_RED, no_color))
                return 1
            matches = sorted(
                container.paths.backups_dir.glob(f"project-{safe_proj}-*.zip"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not matches:
                print(_c(f"Error: No backups found for project '{safe_proj}'.", C_RED, no_color))
                return 1
            archive = matches[0]
        if not archive.is_file():
            print(_c(f"Error: Backup archive '{archive}' not found.", C_RED, no_color))
            return 1

        dest = container.project_store.project_dir(safe_proj)
        dest.mkdir(parents=True, exist_ok=True)
        if not _restore_zip_to_dir(archive, dest, no_color=no_color):
            return 1
        container.token_mgr.strip_auth_files(dest)
        container.project_store.save_project(safe_proj)
        if as_json:
            print(json.dumps({"ok": True, "project": safe_proj, "archive": str(archive)}, indent=2))
        else:
            print(_c(f"✓ Restored project '{safe_proj}' from {archive}", C_GREEN, no_color))
        return 0

    if sub == "delete":
        yes = "--yes" in rest or "-y" in rest
        pos = [a for a in rest if a not in ("--yes", "-y")]
        if len(pos) != 1:
            print(_c("Usage: agyp project delete <name> [--yes]", C_RED, no_color))
            return 1
        target = pos[0]
        try:
            container.project_store.get_project(target)
        except (ValidationError, ProjectError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        if not yes:
            try:
                ans = input(f"Permanently delete project '{target}' and its shared history? (y/N): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print(_c("Cancelled.", C_GRAY, no_color))
                return 0
            if ans != "y":
                print(_c("Cancelled.", C_GRAY, no_color))
                return 0
        try:
            container.project_store.delete_project(target)
            if container.config_mgr.get_active_project() == target:
                container.config_mgr.set_active_project(None)
            if as_json:
                print(json.dumps({"ok": True, "deleted": target}, indent=2))
            else:
                print(_c(f"✓ Deleted project '{target}'.", C_GREEN, no_color))
            return 0
        except (ValidationError, ProjectError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    print(_c(f"Unknown project subcommand: {sub}. Run `agyp project --help`.", C_YELLOW, no_color))
    return 1


def _check_auto_switch_candidate(
    container: AppContainer,
    current_profile: str,
    exit_code: int,
) -> tuple[str | None, str]:
    """Return `(next_profile, reason)` if `current_profile` is low/failed and a better alternative exists."""
    summaries = [s for s in container.profile_mgr.list_profiles() if s.authenticated]
    others = [s for s in summaries if s.name != current_profile]
    if not others:
        return None, ""
    quotas = container.quota_mgr.batch_get_quotas(
        [s.name for s in summaries], refresh=True, network=True
    )
    cur_q = quotas.get(current_profile)
    is_low = exit_code != 0
    if cur_q is not None:
        if cur_q.is_expired or cur_q.error == "expired":
            is_low = True
        else:
            for bucket in (cur_q.gemini_5h, cur_q.gemini_week, cur_q.claude_5h, cur_q.claude_week):
                if isinstance(bucket, dict) and isinstance(bucket.get("pct"), (int, float)):
                    if int(bucket["pct"]) <= 5:
                        is_low = True
                        break
    if not is_low:
        return None, ""
    best, reason = select_best_profile(others, quotas)
    if best is None:
        return None, ""
    return best.name, reason


def cmd_launch(
    container: AppContainer,
    profile: str,
    agy_args: list[str],
    mode: str | None = None,
    project_name: str | None = None,
    auto_switch: bool = False,
    no_color: bool = False,
    allow_create: bool = True,
) -> int:
    try:
        safe = validate_profile_name(profile)
    except ValidationError as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    eff_mode = mode or ("project" if project_name else container.config_mgr.get_launch_mode())
    cwd = Path.cwd()
    eff_project: str | None = None
    if eff_mode == "project":
        try:
            if project_name is not None:
                eff_project = validate_project_name(project_name)
            else:
                eff_project = container.project_store.resolve_project_for_path(cwd)
                if not eff_project:
                    try:
                        at_home = cwd.resolve() == container.paths.system_home.resolve()
                    except OSError:
                        at_home = False
                    if at_home:
                        active_p = container.config_mgr.get_active_project()
                        if active_p and container.project_store.exists(active_p):
                            eff_project = active_p
                if not eff_project:
                    if sys.stdin.isatty():
                        eff_project = _prompt_and_save_project_cli(container, cwd, no_color=no_color)
                        if not eff_project:
                            return 1
                    else:
                        raise ProjectRequiredError(cwd)
        except (ValidationError, ProjectRequiredError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    launch_cwd = cwd
    if eff_mode == "project" and eff_project:
        proj_ws = container.project_store.get_workspace_dir(eff_project)
        if proj_ws is not None and proj_ws.is_dir():
            try:
                cwd.resolve().relative_to(proj_ws.resolve())
            except ValueError:
                launch_cwd = proj_ws

    email = container.profile_mgr.get_profile_email(safe) if container.store.exists(safe) else None
    email_tag = (
        f"  [{_c(email, C_CYAN, no_color)}]"
        if email
        else f"  [{_c('login required', C_YELLOW, no_color)}]"
    )
    if eff_mode == "isolated":
        mode_tag = _c("isolated", C_GREEN, no_color)
    elif eff_mode == "project":
        mode_tag = _c(f"project: {eff_project}", C_CYAN, no_color)
    else:
        mode_tag = _c(eff_mode, C_YELLOW, no_color)
    print(f"\n{_c(f'Switching to profile {safe!r}', C_BLUE, no_color)}{email_tag}  [{mode_tag}]")
    if launch_cwd != cwd:
        print(_c(f"  Working dir: {launch_cwd}", C_GRAY, no_color))

    try:
        exit_code, dupes = container.session_mgr.launch_profile(
            safe,
            args=agy_args,
            mode=eff_mode,
            cwd=launch_cwd,
            allow_create=allow_create,
            project_name=eff_project,
        )
    except LockAcquisitionError as exc:
        print(_c(f"\nError: {exc}", C_RED, no_color))
        return 1
    except (AgyNotFoundError, RecoveryError, ValidationError, ProfileError, RuntimeError) as exc:
        print(_c(f"\nError: {exc}", C_RED, no_color))
        return 1

    if dupes:
        cur_email = container.profile_mgr.get_profile_email(safe) or "same account"
        print(
            f"\n{_c('⚠  Same Google account detected across profiles:', C_YELLOW, no_color)} "
            f"{safe} and {', '.join(dupes)} share [{cur_email}]."
        )
        print(f"   Fix: run `agyp reset-auth {safe}` then re-login with another Google account.\n")

    if auto_switch and sys.stdin.isatty():
        next_prof, reason = _check_auto_switch_candidate(container, safe, exit_code)
        if next_prof:
            ctx_desc = f" in project '{eff_project}'" if eff_mode == "project" and eff_project else ""
            print(
                _c(
                    f"\n⚡ '{safe}' is low/exhausted. Recommended handoff: '{next_prof}' ({reason}){ctx_desc}.",
                    C_YELLOW,
                    no_color,
                )
            )
            try:
                ans = input(f"Switch to '{next_prof}' now? [Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            if ans in ("", "y", "yes"):
                return cmd_launch(
                    container,
                    next_prof,
                    agy_args=agy_args,
                    mode=eff_mode,
                    project_name=eff_project,
                    auto_switch=True,
                    no_color=no_color,
                )

    return exit_code


def cmd_login(
    container: AppContainer,
    profile: str,
    expected_email: str | None = None,
    force: bool = False,
    no_color: bool = False,
) -> int:
    try:
        safe = validate_profile_name(profile)
        if not container.store.exists(safe):
            container.profile_mgr.add_profile(safe)
    except (ValidationError, ProfileError) as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    print(_c(f"\nStarting isolated OAuth sign-in for '{safe}'...", C_BLUE, no_color))

    def _on_step(_step_id: str, status: str, detail: str) -> None:
        sym = {"done": "✓", "warn": "!", "active": "●"}.get(status, "·")
        col = {"done": C_GREEN, "warn": C_YELLOW, "active": C_CYAN}.get(status, C_GRAY)
        print(f"  {_c(sym, col, no_color)} {detail}")

    try:
        res = container.session_mgr.login_profile(
            safe, expected_email=expected_email, force=force, on_step=_on_step
        )
    except (LockAcquisitionError, AgyNotFoundError, RecoveryError, ProfileError) as exc:
        print(_c(f"\nSign-in failed: {exc}", C_RED, no_color))
        return 1

    if not res.verified:
        print(_c(f"\n✗ Sign-in not verified: {res.error or 'unknown error'}", C_RED, no_color))
        return 1

    print(
        _c(f"\n✓ Profile '{res.profile}' bound to {res.email} ({res.identity_source})", C_GREEN, no_color)
    )
    return 0


def cmd_next(
    container: AppContainer,
    family: str | None = None,
    mode: str | None = None,
    project_name: str | None = None,
    refresh: bool = False,
    dry_run: bool = False,
    as_json: bool = False,
    agy_args: list[str] | None = None,
    no_color: bool = False,
    exclude_current: bool = False,
    auto_switch: bool = False,
) -> int:
    """Auto-select the authenticated profile with highest remaining quota and launch it."""
    if family not in (None, "claude", "gemini"):
        msg = f"Invalid quota family '{family}'. Expected 'claude' or 'gemini'."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(_c(f"✗ {msg}", C_RED, no_color), file=sys.stderr)
        return 1

    if mode is not None and mode not in VALID_LAUNCH_MODES:
        msg = f"Invalid launch mode '{mode}'. Expected 'isolated', 'unified', or 'project'."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(_c(f"✗ {msg}", C_RED, no_color), file=sys.stderr)
        return 1

    summaries = container.profile_mgr.list_profiles()
    if exclude_current:
        cur = container.config_mgr.get_selected_profile()
        filtered = [s for s in summaries if s.authenticated and s.name != cur]
        if filtered:
            summaries = filtered
    auth_names = [s.name for s in summaries if s.authenticated]
    quotas = (
        container.quota_mgr.batch_get_quotas(auth_names, refresh=refresh, network=True)
        if auth_names
        else {}
    )
    best, reason = select_best_profile(summaries, quotas, family=family)
    if best is None:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "family": family or "balanced",
                        "error": reason,
                    },
                    indent=2,
                )
            )
        else:
            print(_c(f"✗ {reason}", C_RED, no_color), file=sys.stderr)
        return 1

    eff_mode = mode or ("project" if project_name else container.config_mgr.get_launch_mode())
    eff_project: str | None = None
    if eff_mode == "project":
        try:
            eff_project = (
                validate_project_name(project_name)
                if project_name is not None
                else container.project_store.resolve_project_for_path(Path.cwd())
            )
        except ValidationError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(_c(f"✗ {exc}", C_RED, no_color), file=sys.stderr)
            return 1

    q = quotas.get(best.name)

    def _pct_of(bucket: dict | None) -> int | None:
        return bucket.get("pct") if isinstance(bucket, dict) else None

    if as_json:
        payload = {
            "ok": True,
            "profile": best.name,
            "email": best.email or None,
            "family": family or "balanced",
            "mode": eff_mode,
            "project": eff_project,
            "reason": reason,
            "dry_run": bool(dry_run),
            "quotas": {
                "g_5h": _pct_of(q.gemini_5h) if q else None,
                "g_wk": _pct_of(q.gemini_week) if q else None,
                "c_5h": _pct_of(q.claude_5h) if q else None,
                "c_wk": _pct_of(q.claude_week) if q else None,
            },
        }
        print(json.dumps(payload, indent=2))
        if dry_run:
            return 0
    else:
        g5h_col, gwk_col, c5h_col, cwk_col = (
            format_quota_4col(q, no_color=no_color) if q is not None else ("", "", "", "")
        )
        email_part = f"  [{best.email}]" if best.email else ""
        fam_label = family or "balanced"
        action_verb = "Handing off to" if exclude_current else "Auto-selected"
        print(
            _c(f"\n⚡ {action_verb} '{best.name}'", C_CYAN, no_color)
            + _c(email_part, C_GRAY, no_color)
            + _c(f"  ({fam_label}: {reason})", C_GRAY, no_color)
        )
        cols = [c for c in (g5h_col, gwk_col, c5h_col, cwk_col) if c]
        if cols:
            print(_c("   Quota: ", C_GRAY, no_color) + "  ".join(cols))
        if dry_run:
            return 0

    return cmd_launch(
        container,
        best.name,
        agy_args=list(agy_args or []),
        mode=eff_mode,
        project_name=project_name,
        auto_switch=auto_switch,
        no_color=no_color,
    )


def cmd_handoff(
    container: AppContainer,
    family: str | None = None,
    mode: str | None = None,
    project_name: str | None = None,
    refresh: bool = True,
    dry_run: bool = False,
    as_json: bool = False,
    agy_args: list[str] | None = None,
    no_color: bool = False,
) -> int:
    """Hand off active session to the best alternative profile, preserving project context."""
    eff_mode = mode
    if eff_mode is None:
        if project_name or container.project_store.resolve_project_for_path(Path.cwd()):
            eff_mode = "project"
    return cmd_next(
        container,
        family=family,
        mode=eff_mode,
        project_name=project_name,
        refresh=refresh,
        dry_run=dry_run,
        as_json=as_json,
        agy_args=agy_args,
        no_color=no_color,
        exclude_current=True,
        auto_switch=True,
    )
