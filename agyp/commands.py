"""Non-interactive CLI command handlers for agyp."""

from __future__ import annotations

import json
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
from agyp.permissions import check_dir_permissions, restrict_file_permissions
from agyp.quota import (
    color_quota_pct,
    format_quota_4col,
    format_quota_resets,
    format_reset_delta,
    select_best_profile,
)
from agyp.recovery import RecoveryError
from agyp.session import AgyNotFoundError
from agyp.store import ALLOWED_CONFIG_KEYS, ProfileError
from agyp.tui import draw_header
from agyp.validation import ValidationError, ensure_within_directory, validate_profile_name
from agyp.version import VERSION

_EXCLUDED_TOKEN_FILENAMES = frozenset(
    {
        "antigravity-oauth-token",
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
        ("agyp <profile> [args...]", "Launch profile directly in isolated mode"),
        ("agyp next [--claude|--gemini] [--dry-run]", "Auto-switch to highest-quota profile"),
        ("agyp switch <profile> [--mode m] [-- args]", "Switch profile with explicit mode/cwd"),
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
                    "active_session": tx if alive else None,
                    "active_sessions": active_sessions,
                    "credential_backend": container.cred_store.backend_name(),
                },
                indent=2,
            )
        )
        return 0

    print(f"  Selected profile:  {selected or '—'}")
    if active_sessions:
        grouped: dict[str, list[dict]] = {}
        for s in active_sessions:
            grouped.setdefault(str(s.get("profile", "?")), []).append(s)
        summary_parts = [
            f"{p} ({lst[0].get('mode', '?')}, {len(lst)} term, PID {', '.join(str(x.get('pid', '?')) for x in lst)})"
            for p, lst in grouped.items()
        ]
        print(f"  Active sessions:   {'; '.join(summary_parts)}")
    elif tx and alive:
        print(f"  Active session:    profile='{tx.get('profile')}' (mode={tx.get('mode')}, PID={disp_pid})")
    else:
        print("  Active session:    none")
    print(f"  Credential store:  {container.cred_store.backend_name()}")
    return 0


def cmd_backup(container: AppContainer, profile: str, no_color: bool = False) -> int:
    try:
        s = container.profile_mgr.get_profile(profile)
    except (ValidationError, ProfileError) as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    container.paths.ensure_base_dirs()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    archive_path = container.paths.backups_dir / f"{s.name}-{stamp}.zip"
    pdir = s.profile_dir

    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in pdir.rglob("*"):
            if item.is_file() and not item.is_symlink() and item.name not in _EXCLUDED_TOKEN_FILENAMES:
                zf.write(item, arcname=str(item.relative_to(pdir)))
        meta_file = container.paths.profile_meta_file(s.name)
        if meta_file.is_file():
            zf.write(meta_file, arcname=".agyp_profile_meta.json")

    restrict_file_permissions(archive_path)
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
    with zipfile.ZipFile(archive, "r") as zf:
        safe_members: list[zipfile.ZipInfo] = []
        for member in zf.infolist():
            norm_name = member.filename.replace("\\", "/")
            member_path = Path(norm_name)
            if member_path.is_absolute():
                print(_c("Error: Invalid archive path.", C_RED, no_color))
                return 1
            try:
                resolved = ensure_within_directory(dest, dest / norm_name)
            except ValidationError:
                print(_c(f"Error: Refusing unsafe archive member '{member.filename}'.", C_RED, no_color))
                return 1
            # Reject traversal through pre-existing symlinks under dest
            cur = dest
            for part in resolved.relative_to(dest.resolve()).parts:
                cur = cur / part
                if cur.is_symlink():
                    print(_c(f"Error: Refusing restore over symlink '{part}'.", C_RED, no_color))
                    return 1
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


def cmd_launch(
    container: AppContainer,
    profile: str,
    agy_args: list[str],
    mode: str | None = None,
    no_color: bool = False,
) -> int:
    try:
        safe = validate_profile_name(profile)
    except ValidationError as exc:
        print(_c(f"Error: {exc}", C_RED, no_color))
        return 1

    eff_mode = mode or container.config_mgr.get("default_mode") or "isolated"
    email = container.profile_mgr.get_profile_email(safe) if container.store.exists(safe) else None
    email_tag = (
        f"  [{_c(email, C_CYAN, no_color)}]"
        if email
        else f"  [{_c('login required', C_YELLOW, no_color)}]"
    )
    print(
        f"\n{_c(f'Switching to profile {safe!r}', C_BLUE, no_color)}{email_tag}"
        f"  [{_c(eff_mode, C_GREEN if eff_mode == 'isolated' else C_YELLOW, no_color)}]"
    )
    if eff_mode == "unified" and container.session_mgr.inside_agy_session():
        print(_c("Warning: already inside an agy session; isolated mode recommended.", C_YELLOW, no_color))

    try:
        exit_code, dupes = container.session_mgr.launch_profile(
            safe, args=agy_args, mode=eff_mode, cwd=Path.cwd(), allow_create=True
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
    refresh: bool = False,
    dry_run: bool = False,
    as_json: bool = False,
    agy_args: list[str] | None = None,
    no_color: bool = False,
) -> int:
    """Auto-select the authenticated profile with highest remaining quota and launch it."""
    if family not in (None, "claude", "gemini"):
        msg = f"Invalid quota family '{family}'. Expected 'claude' or 'gemini'."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(_c(f"✗ {msg}", C_RED, no_color), file=sys.stderr)
        return 1

    if mode is not None and mode not in ("isolated", "unified"):
        msg = f"Invalid launch mode '{mode}'. Expected 'isolated' or 'unified'."
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(_c(f"✗ {msg}", C_RED, no_color), file=sys.stderr)
        return 1

    summaries = container.profile_mgr.list_profiles()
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

    eff_mode = mode or container.config_mgr.get_launch_mode()
    if mode is None and eff_mode == "unified":
        shared_other = [
            s
            for s in container.session_mgr.lease_registry.list_active_sessions()
            if s.get("mode") in ("unified", "login") and s.get("profile") != best.name
        ]
        if shared_other:
            eff_mode = "isolated"
        else:
            tx = container.recovery_mgr.read_active_transaction()
            if tx and tx.get("profile") and tx.get("profile") != best.name:
                t_pid = int(tx.get("parent_pid") or tx.get("pid") or 0)
                c_pid = int(tx.get("child_pid") or 0)
                if (t_pid and container.platform.is_pid_running(t_pid)) or (
                    c_pid and container.platform.is_pid_running(c_pid)
                ):
                    eff_mode = "isolated"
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
        print(
            _c(f"\n⚡ Auto-selected '{best.name}'", C_CYAN, no_color)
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
        no_color=no_color,
    )
