"""Main CLI router for agyp."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from agyp.colors import C_GRAY, C_GREEN, C_RED, C_YELLOW
from agyp.commands import (
    _c,
    cmd_backup,
    cmd_config,
    cmd_doctor,
    cmd_handoff,
    cmd_info,
    cmd_launch,
    cmd_list,
    cmd_login,
    cmd_logs,
    cmd_next,
    cmd_project,
    cmd_quota,
    cmd_restore,
    cmd_status,
    cmd_where,
    print_help,
)
from agyp.container import AppContainer, build_container
from agyp.store import VALID_LAUNCH_MODES, ProfileError
from agyp.tui import configure_console_encoding, run_interactive_tui
from agyp.validation import ValidationError
from agyp.version import VERSION

_SUBCOMMANDS = frozenset(
    {
        "list",
        "quota",
        "limits",
        "usage",
        "info",
        "add",
        "login",
        "logout",
        "reset-auth",
        "rename",
        "delete",
        "duplicate",
        "use",
        "status",
        "switch",
        "next",
        "auto",
        "handoff",
        "project",
        "projects",
        "doctor",
        "backup",
        "restore",
        "config",
        "where",
        "logs",
    }
)


def _extract_leading_globals(argv: list[str]) -> tuple[bool, bool, bool, bool, list[str]]:
    plain = False
    no_color = False
    as_json = False
    quick = False
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--plain":
            plain = True
            i += 1
        elif a == "--no-color":
            no_color = True
            i += 1
        elif a == "--json":
            as_json = True
            i += 1
        elif a in ("--quick", "-q"):
            quick = True
            i += 1
        else:
            rest = argv[i:]
            break
    if os.environ.get("NO_COLOR") is not None:
        no_color = True
    return plain, no_color, as_json, quick, rest


def _pop_subcommand_globals(
    args: list[str], plain: bool, no_color: bool, as_json: bool
) -> tuple[bool, bool, bool, list[str]]:
    filtered: list[str] = []
    for a in args:
        if a == "--plain":
            plain = True
        elif a == "--no-color":
            no_color = True
        elif a == "--json":
            as_json = True
        else:
            filtered.append(a)
    if plain:
        no_color = True
    return plain, no_color, as_json, filtered


def _parse_flag_value(args: list[str], long_flag: str, short_flag: str | None = None) -> tuple[str | None, list[str]]:
    val: str | None = None
    rem: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == long_flag or (short_flag and a == short_flag):
            if i + 1 >= len(args):
                raise ValueError(f"Missing value for {a}.")
            val = args[i + 1]
            i += 2
            continue
        if a.startswith(long_flag + "="):
            val = a.split("=", 1)[1]
            i += 1
            continue
        rem.append(a)
        i += 1
    return val, rem


def run_cli(argv: list[str] | None = None, container: AppContainer | None = None) -> int:
    configure_console_encoding()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    plain, no_color, as_json, quick, args = _extract_leading_globals(raw_argv)
    if plain:
        no_color = True

    if args and args[0] in ("--version", "-v"):
        print(f"agyp v{VERSION}")
        return 0

    if args and args[0] in ("--help", "-h"):
        print_help(no_color=no_color or plain)
        return 0

    ctx = container or build_container()
    ctx.recovery_mgr.recover_if_interrupted()

    if not args:
        selected, mode = run_interactive_tui(ctx, plain=plain or no_color, quick=quick)
        if not selected or not mode:
            return 0
        tui_project = ctx.config_mgr.get_active_project() if mode == "project" else None
        return cmd_launch(
            ctx, selected, agy_args=[], mode=mode, project_name=tui_project, no_color=no_color
        )

    cmd = args[0]
    rest = args[1:]

    if cmd not in _SUBCOMMANDS:
        if cmd == "help" and not ctx.store.exists("help"):
            print_help(no_color=no_color or plain)
            return 0
        if cmd.startswith("-"):
            print(
                _c(
                    f"Error: unknown option '{cmd}'. Run `agyp --help` for usage.",
                    C_RED,
                    no_color or plain,
                ),
                file=sys.stderr,
            )
            return 1
        # Direct profile launch: agyp <profile> [--mode m] [--project p] [--] [agy-args...]
        direct_mode: str | None = None
        direct_project: str | None = None
        direct_auto_switch = False
        direct_args: list[str] = []
        eff_no_color = bool(no_color or plain)
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--":
                direct_args.extend(rest[i + 1 :])
                break
            if a == "--mode":
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                direct_mode = rest[i + 1]
                i += 2
                continue
            if a.startswith("--mode="):
                direct_mode = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--project", "-P"):
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                direct_project = rest[i + 1]
                i += 2
                continue
            if a.startswith("--project="):
                direct_project = a.split("=", 1)[1]
                i += 1
                continue
            if a == "--auto-switch":
                direct_auto_switch = True
                i += 1
                continue
            direct_args = rest[i:]
            break

        if direct_mode and direct_mode not in VALID_LAUNCH_MODES:
            print(
                _c("Error: --mode must be 'isolated', 'unified', or 'project'.", C_RED, eff_no_color),
                file=sys.stderr,
            )
            return 1
        if direct_project and direct_mode and direct_mode != "project":
            print(
                _c("Error: --project can only be used with --mode project.", C_RED, eff_no_color),
                file=sys.stderr,
            )
            return 1
        if not ctx.store.exists(cmd):
            print(
                _c(
                    f"Error: unknown command or profile '{cmd}'. Run `agyp add {cmd}` or "
                    f"`agyp login {cmd}` to create it, or `agyp --help` for usage.",
                    C_RED,
                    eff_no_color,
                ),
                file=sys.stderr,
            )
            return 1
        return cmd_launch(
            ctx,
            cmd,
            agy_args=direct_args,
            mode=direct_mode,
            project_name=direct_project,
            auto_switch=direct_auto_switch,
            no_color=eff_no_color,
            allow_create=False,
        )

    if cmd == "switch":
        mode: str | None = None
        project_name: str | None = None
        auto_switch = False
        agy_args: list[str] = []
        profile: str | None = None
        eff_no_color = bool(no_color or plain)
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--":
                agy_args = rest[i + 1 :]
                break
            if a in ("--mode", "-m"):
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                mode = rest[i + 1]
                i += 2
                continue
            if a.startswith("--mode="):
                mode = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--project", "-P"):
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                project_name = rest[i + 1]
                i += 2
                continue
            if a.startswith("--project="):
                project_name = a.split("=", 1)[1]
                i += 1
                continue
            if a == "--auto-switch":
                auto_switch = True
                i += 1
                continue
            if a in ("--plain", "--no-color"):
                eff_no_color = True
                i += 1
                continue
            if a in ("--help", "-h"):
                print(
                    "Usage: agyp switch [<profile>] [--mode isolated|unified|project] "
                    "[--project <name>] [--auto-switch] [-- <agy-args>]"
                )
                return 0
            if profile is None and not a.startswith("-"):
                profile = a
                i += 1
                continue
            agy_args = rest[i:]
            break

        profile_from_cli = profile is not None
        if not profile:
            selected, sel_mode = run_interactive_tui(ctx, plain=eff_no_color, quick=quick)
            if not selected:
                return 0
            profile = selected
            mode = mode or sel_mode
            if mode == "project" and project_name is None:
                project_name = ctx.config_mgr.get_active_project()
        if mode and mode not in VALID_LAUNCH_MODES:
            print(_c("Error: --mode must be 'isolated', 'unified', or 'project'.", C_RED, eff_no_color))
            return 1
        if project_name and mode and mode != "project":
            print(_c("Error: --project can only be used with --mode project.", C_RED, eff_no_color))
            return 1
        return cmd_launch(
            ctx,
            profile,
            agy_args=agy_args,
            mode=mode,
            project_name=project_name,
            auto_switch=auto_switch,
            no_color=eff_no_color,
            allow_create=not profile_from_cli,
        )

    if cmd in ("next", "auto", "handoff"):
        is_handoff = cmd == "handoff"
        family: str | None = None
        next_mode: str | None = None
        next_project: str | None = None
        refresh = is_handoff
        dry_run = False
        auto_switch = is_handoff
        next_json = bool(as_json)
        eff_no_color = bool(no_color or plain)
        agy_args = []
        i = 0
        while i < len(rest):
            a = rest[i]
            if a == "--":
                agy_args = rest[i + 1 :]
                break
            if a in ("--claude", "-c"):
                if family == "gemini":
                    print(_c("Error: specify at most one of --claude or --gemini.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                family = "claude"
                i += 1
                continue
            if a in ("--gemini", "-g"):
                if family == "claude":
                    print(_c("Error: specify at most one of --claude or --gemini.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                family = "gemini"
                i += 1
                continue
            if a in ("--mode", "-m"):
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                next_mode = rest[i + 1]
                i += 2
                continue
            if a.startswith("--mode="):
                next_mode = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--project", "-P"):
                if i + 1 >= len(rest):
                    print(_c(f"Error: missing value for {a}.", C_RED, eff_no_color), file=sys.stderr)
                    return 1
                next_project = rest[i + 1]
                i += 2
                continue
            if a.startswith("--project="):
                next_project = a.split("=", 1)[1]
                i += 1
                continue
            if a in ("--refresh", "-r", "--refresh-usage"):
                refresh = True
                i += 1
                continue
            if a in ("--dry-run", "-n"):
                dry_run = True
                i += 1
                continue
            if a == "--auto-switch":
                auto_switch = True
                i += 1
                continue
            if a == "--json":
                next_json = True
                i += 1
                continue
            if a in ("--plain", "--no-color"):
                eff_no_color = True
                i += 1
                continue
            if a in ("--help", "-h"):
                print(
                    f"Usage: agyp {cmd} [--claude|--gemini] [--mode isolated|unified|project] "
                    "[--project <name>] [--refresh] [--dry-run] [--auto-switch] [--json] [-- <agy-args>]"
                )
                return 0
            agy_args = rest[i:]
            break

        if next_mode and next_mode not in VALID_LAUNCH_MODES:
            print(
                _c("Error: --mode must be 'isolated', 'unified', or 'project'.", C_RED, eff_no_color),
                file=sys.stderr,
            )
            return 1
        if next_project and next_mode and next_mode != "project":
            print(
                _c("Error: --project can only be used with --mode project.", C_RED, eff_no_color),
                file=sys.stderr,
            )
            return 1

        if is_handoff:
            return cmd_handoff(
                ctx,
                family=family,
                mode=next_mode,
                project_name=next_project,
                refresh=refresh,
                dry_run=dry_run,
                as_json=next_json,
                agy_args=agy_args,
                no_color=eff_no_color,
            )
        return cmd_next(
            ctx,
            family=family,
            mode=next_mode,
            project_name=next_project,
            refresh=refresh,
            dry_run=dry_run,
            as_json=next_json,
            agy_args=agy_args,
            no_color=eff_no_color,
            auto_switch=auto_switch,
        )

    plain, no_color, as_json, rest = _pop_subcommand_globals(rest, plain, no_color, as_json)

    if cmd == "project":
        return cmd_project(ctx, rest, as_json=as_json, no_color=no_color)

    if cmd == "projects":
        return cmd_project(ctx, ["list", *rest], as_json=as_json, no_color=no_color)

    if "--help" in rest or "-h" in rest:
        print_help(no_color=no_color)
        return 0

    if cmd == "list":
        refresh = "--refresh" in rest or "--refresh-usage" in rest or "-r" in rest
        cached = "--cached" in rest or "-c" in rest
        if refresh and cached:
            print(_c("Error: --refresh and --cached cannot be used together.", C_RED, no_color))
            return 1
        return cmd_list(ctx, refresh=refresh, cached=cached, as_json=as_json, no_color=no_color)

    if cmd in ("quota", "limits", "usage"):
        refresh = "--refresh" in rest or "-r" in rest
        cached = "--cached" in rest or "-c" in rest
        models = "--models" in rest or "-m" in rest
        pos = [a for a in rest if a not in ("--refresh", "-r", "--cached", "-c", "--models", "-m", "--all", "-a")]
        bad_flags = [a for a in pos if a.startswith("-")]
        if bad_flags:
            print(_c(f"Error: unknown option '{bad_flags[0]}'.", C_RED, no_color))
            return 1
        prof = pos[0] if pos else None
        return cmd_quota(
            ctx,
            profile=prof,
            refresh=refresh,
            cached=cached,
            models=models,
            as_json=as_json,
            no_color=no_color,
        )

    if cmd == "info":
        refresh = "--refresh" in rest or "-r" in rest
        cached = "--cached" in rest or "-c" in rest
        models = "--models" in rest or "-m" in rest
        pos = [a for a in rest if a not in ("--refresh", "-r", "--cached", "-c", "--models", "-m")]
        bad_flags = [a for a in pos if a.startswith("-")]
        if bad_flags:
            print(_c(f"Error: unknown option '{bad_flags[0]}'.", C_RED, no_color))
            return 1
        if len(pos) != 1:
            print(_c("Usage: agyp info <profile-name> [--refresh] [--cached] [--models]", C_RED, no_color))
            return 1
        return cmd_info(
            ctx,
            pos[0],
            refresh=refresh,
            cached=cached,
            models=models,
            as_json=as_json,
            no_color=no_color,
        )

    if cmd == "add":
        if len(rest) != 1:
            print(_c("Usage: agyp add <profile-name>", C_RED, no_color))
            return 1
        try:
            created = ctx.profile_mgr.add_profile(rest[0])
            print(_c(f"✓ Created profile '{created.name}'. Run `agyp login {created.name}` or `agyp {created.name}`.", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "login":
        try:
            expected_email, rem = _parse_flag_value(rest, "--email", "-e")
        except ValueError as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        force = "--force" in rem or "-f" in rem
        pos = [a for a in rem if a not in ("--force", "-f")]
        if len(pos) != 1:
            print(_c("Usage: agyp login <profile-name> [--email <email>] [--force]", C_RED, no_color))
            return 1
        return cmd_login(ctx, pos[0], expected_email=expected_email, force=force, no_color=no_color)

    if cmd in ("reset-auth", "logout"):
        if len(rest) != 1:
            print(_c(f"Usage: agyp {cmd} <profile-name>", C_RED, no_color))
            return 1
        try:
            cleared = ctx.profile_mgr.reset_auth(rest[0])
            print(_c(f"✓ Auth cleared for '{rest[0]}' ({cleared} item(s) removed).", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "rename":
        if len(rest) != 2:
            print(_c("Usage: agyp rename <old-name> <new-name>", C_RED, no_color))
            return 1
        try:
            renamed = ctx.profile_mgr.rename_profile(rest[0], rest[1])
            print(_c(f"✓ Renamed '{rest[0]}' → '{renamed.name}'", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "duplicate":
        if len(rest) != 2:
            print(_c("Usage: agyp duplicate <src-name> <dst-name>", C_RED, no_color))
            return 1
        try:
            cloned, stripped = ctx.profile_mgr.duplicate_profile(rest[0], rest[1])
            print(_c(f"✓ Duplicated '{rest[0]}' → '{cloned.name}' ({stripped} auth file(s) stripped).", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "delete":
        yes = "--yes" in rest or "-y" in rest
        pos = [a for a in rest if a not in ("--yes", "-y")]
        if len(pos) != 1:
            print(_c("Usage: agyp delete <profile-name> [--yes]", C_RED, no_color))
            return 1
        target = pos[0]
        try:
            ctx.profile_mgr.get_profile(target)
        except (ValidationError, ProfileError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        if not yes:
            try:
                ans = input(f"Permanently delete profile '{target}'? (y/N): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print(_c("Cancelled.", C_GRAY, no_color))
                return 0
            if ans != "y":
                print(_c("Cancelled.", C_GRAY, no_color))
                return 0
        try:
            ctx.profile_mgr.delete_profile(target)
            print(_c(f"✓ Deleted profile '{target}'.", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError, OSError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "use":
        if len(rest) != 1:
            print(_c("Usage: agyp use <profile-name>", C_RED, no_color))
            return 1
        try:
            s = ctx.profile_mgr.get_profile(rest[0])
            ctx.config_mgr.set_selected_profile(s.name)
            print(_c(f"✓ Active profile set to '{s.name}'.", C_GREEN, no_color))
            return 0
        except (ValidationError, ProfileError) as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1

    if cmd == "status":
        return cmd_status(ctx, as_json=as_json, no_color=no_color)

    if cmd == "doctor":
        return cmd_doctor(ctx, as_json=as_json, no_color=no_color)

    if cmd == "backup":
        if len(rest) != 1:
            print(_c("Usage: agyp backup <profile-name>", C_RED, no_color))
            return 1
        return cmd_backup(ctx, rest[0], no_color=no_color)

    if cmd == "restore":
        try:
            archive_str, rem = _parse_flag_value(rest, "--archive", "-a")
        except ValueError as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        if len(rem) != 1:
            print(_c("Usage: agyp restore <profile-name> [--archive <path>]", C_RED, no_color))
            return 1
        return cmd_restore(
            ctx,
            rem[0],
            archive=Path(archive_str) if archive_str else None,
            no_color=no_color,
        )

    if cmd == "config":
        return cmd_config(ctx, rest, as_json=as_json, no_color=no_color)

    if cmd == "where":
        return cmd_where(ctx, as_json=as_json)

    if cmd == "logs":
        try:
            lines_str, _ = _parse_flag_value(rest, "--lines", "-n")
        except ValueError as exc:
            print(_c(f"Error: {exc}", C_RED, no_color))
            return 1
        try:
            n_lines = int(lines_str) if lines_str else 40
        except ValueError:
            print(_c("Error: --lines must be an integer.", C_RED, no_color))
            return 1
        return cmd_logs(ctx, lines=n_lines)

    print(_c(f"Unknown command: {cmd}", C_YELLOW, no_color))
    return 1


def main() -> None:
    try:
        sys.exit(run_cli())
    except KeyboardInterrupt:
        sys.exit(130)
