"""Dependency injection container wiring agyp services."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agyp.logging_utils import configure_logging
from agyp.paths import AppPaths, get_app_paths
from agyp.platform_adapter import PlatformAdapter, get_platform_adapter
from agyp.quota import QuotaManager
from agyp.recovery import RecoveryManager
from agyp.session import SessionManager
from agyp.store import ConfigManager, ProfileManager, ProfileStore, ProjectStore
from agyp.tokens import CredentialStore, KeyringBackend, TokenManager


@dataclass
class AppContainer:
    """Holds initialized service instances for CLI, TUI, and automated tests."""

    paths: AppPaths
    platform: PlatformAdapter
    cred_store: CredentialStore
    config_mgr: ConfigManager
    store: ProfileStore
    token_mgr: TokenManager
    profile_mgr: ProfileManager
    recovery_mgr: RecoveryManager
    session_mgr: SessionManager
    quota_mgr: QuotaManager
    project_store: ProjectStore


def build_container(
    profiles_dir: Path | None = None,
    keyring_backend: KeyringBackend | None = None,
    platform: PlatformAdapter | None = None,
) -> AppContainer:
    paths = get_app_paths(profiles_dir_override=profiles_dir)
    configure_logging(paths.log_file)
    plat = platform or get_platform_adapter()
    cred_store = CredentialStore(paths=paths, backend=keyring_backend)
    config_mgr = ConfigManager(paths=paths)
    store = ProfileStore(paths=paths)
    project_store = ProjectStore(paths=paths)
    token_mgr = TokenManager(cred_store=cred_store, paths=paths)
    profile_mgr = ProfileManager(
        paths=paths,
        store=store,
        cred_store=cred_store,
        config_mgr=config_mgr,
        token_mgr=token_mgr,
    )
    recovery_mgr = RecoveryManager(
        paths=paths,
        cred_store=cred_store,
        store=store,
        token_mgr=token_mgr,
        platform=plat,
    )
    session_mgr = SessionManager(
        paths=paths,
        platform=plat,
        config_mgr=config_mgr,
        store=store,
        profile_mgr=profile_mgr,
        cred_store=cred_store,
        token_mgr=token_mgr,
        recovery_mgr=recovery_mgr,
        project_store=project_store,
    )
    quota_mgr = QuotaManager(
        store=store,
        cred_store=cred_store,
        config_mgr=config_mgr,
        platform=plat,
    )
    return AppContainer(
        paths=paths,
        platform=plat,
        cred_store=cred_store,
        config_mgr=config_mgr,
        store=store,
        token_mgr=token_mgr,
        profile_mgr=profile_mgr,
        recovery_mgr=recovery_mgr,
        session_mgr=session_mgr,
        quota_mgr=quota_mgr,
        project_store=project_store,
    )
