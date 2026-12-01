"""Quota and per-model usage retrieval, caching, 4-column formatting, and OAuth refresh."""

from __future__ import annotations

import json
import math
import mmap
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agyp.colors import C_GRAY, C_GREEN, C_RED, C_RESET, C_YELLOW
from agyp.logging_utils import get_logger
from agyp.permissions import atomic_write_json
from agyp.platform_adapter import PlatformAdapter
from agyp.store import ConfigManager, ProfileStore
from agyp.tokens import (
    CredentialStore,
    extract_access_token,
    extract_refresh_token,
    safe_merge_token,
)

_log = get_logger("quota")

_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
_MODELS_API_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
_QUOTA_SUMMARY_API_URL = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
)


def _safe_parse_fraction(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return max(0.0, min(1.0, num))


def _parse_iso_dt(val: Any) -> datetime | None:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    try:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_reset_in_past(reset_str: str | None, now_utc: datetime | None = None) -> bool:
    dt = _parse_iso_dt(reset_str)
    if dt is None:
        return False
    now = now_utc or datetime.now(timezone.utc)
    return (dt - now).total_seconds() <= 0


def format_reset_delta(reset_str: str | None) -> str:
    """Format an ISO 8601 reset timestamp into concise relative duration (e.g. '3h 52m')."""
    dt = _parse_iso_dt(reset_str)
    if dt is None:
        return ""
    total_seconds = int((dt - datetime.now(timezone.utc)).total_seconds())
    if total_seconds <= 0:
        return ""
    mins = total_seconds // 60
    hours = mins // 60
    days = hours // 24
    if days > 0:
        rem_h = hours % 24
        return f"{days}d {rem_h}h" if rem_h else f"{days}d"
    if hours > 0:
        rem_m = mins % 60
        return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"
    return f"{mins}m"


def _classify_model_family(model_id: str, model_info: dict[str, Any] | None = None) -> str:
    mid = model_id.lower()
    provider = str(
        (model_info or {}).get("modelProvider") or (model_info or {}).get("apiProvider") or ""
    ).lower()
    if "gemini" in mid or "google" in provider:
        return "gemini"
    if "claude" in mid or "anthropic" in provider:
        return "claude"
    if mid.startswith("gpt") or "openai" in mid or "openai" in provider:
        return "openai"
    return "other"


def _classify_bucket_status(pct: int | None, disabled: bool = False) -> str:
    if disabled:
        return "UNAVAILABLE"
    if pct is None:
        return "NOT_REPORTED"
    if pct <= 0:
        return "EXHAUSTED"
    if pct <= 25:
        return "NEAR LIMIT"
    return "AVAILABLE"


@dataclass
class ModelQuota:
    model_id: str
    display_name: str
    family: str
    remaining_fraction: float | None = None
    remaining_pct: int | None = None
    reset_time: str | None = None
    status: str = "NOT_REPORTED"
    disabled: bool = False
    model_provider: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "family": self.family,
            "remaining_fraction": self.remaining_fraction,
            "remaining_pct": self.remaining_pct,
            "reset_time": self.reset_time,
            "status": self.status,
            "disabled": self.disabled,
            "model_provider": self.model_provider,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModelQuota:
        return cls(
            model_id=str(data.get("model_id") or ""),
            display_name=str(data.get("display_name") or data.get("model_id") or ""),
            family=str(data.get("family") or "other"),
            remaining_fraction=data.get("remaining_fraction"),
            remaining_pct=data.get("remaining_pct"),
            reset_time=data.get("reset_time"),
            status=str(data.get("status") or "NOT_REPORTED"),
            disabled=bool(data.get("disabled", False)),
            model_provider=data.get("model_provider"),
        )


@dataclass
class QuotaResult:
    profile: str
    status: str  # AVAILABLE | NEAR LIMIT | EXHAUSTED | UNKNOWN
    source: str  # live | cached | stale | unavailable
    gemini_5h: dict[str, Any] | None = None
    gemini_week: dict[str, Any] | None = None
    claude_5h: dict[str, Any] | None = None
    claude_week: dict[str, Any] | None = None
    other_bucket: dict[str, Any] | None = None
    models: list[ModelQuota] = field(default_factory=list)
    fetched_at: float | None = None
    failed: bool = False
    error: str | None = None
    summary_diag: str | None = None
    models_diag: str | None = None
    refresh_diag: str | None = None

    @property
    def is_expired(self) -> bool:
        return self.error in (
            "expired",
            "http_401_unauthorized",
            "refresh_token_missing",
            "token_refresh_failed",
        ) or (self.refresh_diag in ("refresh_token_missing", "token_refresh_failed"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "status": self.status,
            "source": self.source,
            "gemini": self.gemini_5h,
            "claude": self.claude_week or self.claude_5h,
            "gemini_5h": self.gemini_5h,
            "gemini_week": self.gemini_week,
            "claude_5h": self.claude_5h,
            "claude_week": self.claude_week,
            "other": self.other_bucket,
            "models": [m.to_dict() for m in self.models],
            "fetched_at": self.fetched_at,
            "failed": self.failed,
            "error": self.error,
            "diagnostics": {
                "summary": self.summary_diag,
                "models": self.models_diag,
                "refresh": self.refresh_diag,
            },
        }

    @classmethod
    def from_cached_dict(
        cls,
        profile: str,
        raw: dict[str, Any],
        source: str,
        error: str | None = None,
    ) -> QuotaResult:
        raw_models = raw.get("models")
        models: list[ModelQuota] = []
        if isinstance(raw_models, list):
            for item in raw_models:
                if isinstance(item, dict) and item.get("model_id"):
                    models.append(ModelQuota.from_dict(item))
        diags = raw.get("diagnostics") if isinstance(raw.get("diagnostics"), dict) else {}

        g5h = raw.get("gemini_5h") or raw.get("gemini")
        gwk = raw.get("gemini_week")
        c5h = raw.get("claude_5h")
        cwk = raw.get("claude_week") or raw.get("claude")
        other = raw.get("other")
        status = raw.get("status") or compute_quota_status(
            g5h, gwk, c5h, cwk, other=other, models=models
        )

        return cls(
            profile=profile,
            status=str(status),
            source=source,
            gemini_5h=g5h,
            gemini_week=gwk,
            claude_5h=c5h,
            claude_week=cwk,
            other_bucket=other,
            models=models,
            fetched_at=raw.get("fetched_at"),
            failed=bool(raw.get("failed", False)),
            error=error,
            summary_diag=diags.get("summary"),
            models_diag=diags.get("models"),
            refresh_diag=diags.get("refresh"),
        )


def compute_quota_status(
    g5h: dict[str, Any] | None,
    gwk: dict[str, Any] | None,
    c5h: dict[str, Any] | None,
    cwk: dict[str, Any] | None,
    other: dict[str, Any] | None = None,
    models: list[ModelQuota] | None = None,
) -> str:
    pcts = [
        b["pct"]
        for b in (g5h, gwk, c5h, cwk, other)
        if isinstance(b, dict) and isinstance(b.get("pct"), int)
    ]
    if not pcts and models:
        pcts = [m.remaining_pct for m in models if isinstance(m.remaining_pct, int)]
    if not pcts:
        return "UNKNOWN"
    lowest = min(pcts)
    if lowest <= 0:
        return "EXHAUSTED"
    if lowest <= 25:
        return "NEAR LIMIT"
    return "AVAILABLE"


def parse_summary_quotas(
    summary_data: dict[str, Any] | None,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
]:
    """Parse `retrieveUserQuotaSummary`, resetting any past-due resetTime to 100%."""
    c5h = cwk = g5h = gwk = None
    if not summary_data or not isinstance(summary_data, dict):
        return c5h, cwk, g5h, gwk

    now_utc = datetime.now(timezone.utc)
    bucket_entries: list[tuple[dict[str, Any], str]] = []

    top_buckets = summary_data.get("buckets") or summary_data.get("quotaBuckets") or []
    if isinstance(top_buckets, list):
        for b in top_buckets:
            if isinstance(b, dict):
                bucket_entries.append((b, ""))

    groups = summary_data.get("groups") or []
    if isinstance(groups, list):
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            grp_name = str(grp.get("displayName") or grp.get("name") or "").lower()
            grp_buckets = grp.get("buckets") or []
            if isinstance(grp_buckets, list):
                for b in grp_buckets:
                    if isinstance(b, dict):
                        bucket_entries.append((b, grp_name))

    for b, grp_name in bucket_entries:
        fam_raw = " ".join(
            str(b.get(k) or "")
            for k in ("bucketId", "modelFamily", "family", "quotaId", "name", "displayName")
        ).lower()
        fam = f"{fam_raw} {grp_name}".strip()
        win = str(
            b.get("window")
            or b.get("duration")
            or b.get("period")
            or b.get("bucketId")
            or b.get("quotaId")
            or ""
        ).lower()

        frac = _safe_parse_fraction(b.get("remainingFraction"))
        if frac is None and "remainingTokens" in b and "totalTokens" in b:
            try:
                if float(b["totalTokens"]) > 0:
                    frac = _safe_parse_fraction(float(b["remainingTokens"]) / float(b["totalTokens"]))
            except (TypeError, ValueError, ZeroDivisionError):
                frac = None

        raw_rst = b.get("resetTime")
        rst = raw_rst.strip() if isinstance(raw_rst, str) and _parse_iso_dt(raw_rst) else None

        if frac is None and rst is None:
            continue

        pct = max(0, min(100, round(frac * 100))) if frac is not None else (0 if rst else 100)
        if rst and _is_reset_in_past(rst, now_utc):
            pct = 100
            rst = None

        entry = {"pct": pct, "reset_time": rst}
        is_week = "week" in win or "7d" in win or "168h" in win or "wk" in win

        if "claude" in fam or "anthropic" in fam:
            if is_week:
                if cwk is None or pct < cwk["pct"]:
                    cwk = entry
            else:
                if c5h is None or pct < c5h["pct"]:
                    c5h = entry
        elif "gemini" in fam:
            if is_week:
                if gwk is None or pct < gwk["pct"]:
                    gwk = entry
            else:
                if g5h is None or pct < g5h["pct"]:
                    g5h = entry

    return c5h, cwk, g5h, gwk


def parse_models_quotas(models_dict: dict[str, Any] | None) -> list[ModelQuota]:
    """Parse per-model quotas from `fetchAvailableModels`, honoring past `resetTime`."""
    if not models_dict or not isinstance(models_dict, dict):
        return []

    now_utc = datetime.now(timezone.utc)
    results: list[ModelQuota] = []
    for m_id, m_info in models_dict.items():
        if not isinstance(m_id, str) or not isinstance(m_info, dict):
            continue

        display_name = str(m_info.get("displayName") or m_id)
        disabled = bool(m_info.get("disabled", False))
        family = _classify_model_family(m_id, m_info)
        provider = m_info.get("modelProvider") or m_info.get("apiProvider")
        provider_str = str(provider) if provider is not None else None

        q_info = m_info.get("quotaInfo")
        frac: float | None = None
        pct: int | None = None
        rst: str | None = None

        if isinstance(q_info, dict):
            frac = _safe_parse_fraction(q_info.get("remainingFraction"))
            raw_rst = q_info.get("resetTime")
            rst = raw_rst.strip() if isinstance(raw_rst, str) and _parse_iso_dt(raw_rst) else None

            if rst and _is_reset_in_past(rst, now_utc):
                frac = 1.0
                pct = 100
                rst = None
            elif frac is not None:
                pct = max(0, min(100, round(frac * 100)))
            elif rst is not None:
                pct = 0

        status = _classify_bucket_status(pct, disabled=disabled)
        results.append(
            ModelQuota(
                model_id=m_id,
                display_name=display_name,
                family=family,
                remaining_fraction=frac,
                remaining_pct=pct,
                reset_time=rst,
                status=status,
                disabled=disabled,
                model_provider=provider_str,
            )
        )
    return results


def aggregate_models_by_family(
    models: list[ModelQuota],
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
]:
    """Derive (g5h, gwk, c5h, cwk, other) from parsed `ModelQuota` list."""
    g5h = gwk = c5h = cwk = other = None
    now = datetime.now(timezone.utc)

    for m in models:
        if m.remaining_pct is None:
            continue

        is_weekly = False
        if m.reset_time:
            dt = _parse_iso_dt(m.reset_time)
            if dt is not None and (dt - now).total_seconds() > 12 * 3600:
                is_weekly = True

        entry = {"pct": m.remaining_pct, "reset_time": m.reset_time}
        if m.family == "gemini":
            if is_weekly:
                if gwk is None or m.remaining_pct < gwk["pct"]:
                    gwk = entry
            else:
                if g5h is None or m.remaining_pct < g5h["pct"]:
                    g5h = entry
        elif m.family == "claude":
            if is_weekly:
                if cwk is None or m.remaining_pct < cwk["pct"]:
                    cwk = entry
            else:
                if c5h is None or m.remaining_pct < c5h["pct"]:
                    c5h = entry
        else:
            if other is None or m.remaining_pct < other["pct"]:
                other = entry

    return g5h, gwk, c5h, cwk, other


def _classify_http_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return "http_401_unauthorized"
        if exc.code == 403:
            return "http_403_forbidden"
        if exc.code == 429:
            return "http_429_rate_limited"
        if 500 <= exc.code < 600:
            return "http_5xx_server_error"
        return f"http_{exc.code}"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "request_timeout"
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return "request_timeout"
        return "network_unavailable"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "malformed_api_response"
    return "network_unavailable"


class QuotaManager:
    """Fetches, caches, refreshes, and formats 4-column + per-model quotas."""

    def __init__(
        self,
        store: ProfileStore,
        cred_store: CredentialStore,
        config_mgr: ConfigManager,
        platform: PlatformAdapter,
    ) -> None:
        self.store = store
        self.cred_store = cred_store
        self.config_mgr = config_mgr
        self.platform = platform
        self._mem_cache: dict[str, QuotaResult] = {}
        self._oauth_pairs: list[tuple[str, str]] | None = None
        self._oauth_lock = threading.Lock()
        self._working_oauth_pair: tuple[str, str] | None = None
        self._profile_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for_profile(self, profile_name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._profile_locks.get(profile_name)
            if lock is None:
                lock = threading.Lock()
                self._profile_locks[profile_name] = lock
            return lock

    def get_cached_mem(self, profile_name: str) -> QuotaResult | None:
        return self._mem_cache.get(profile_name)

    def clear_mem_cache(self) -> None:
        self._mem_cache.clear()

    def rename_mem_cache(self, old_name: str, new_name: str) -> None:
        q = self._mem_cache.pop(old_name, None)
        if q is not None:
            q.profile = new_name
            self._mem_cache[new_name] = q

    def drop_mem_cache(self, profile_name: str) -> None:
        self._mem_cache.pop(profile_name, None)

    def _get_oauth_client_pairs(self) -> list[tuple[str, str]]:
        if self._oauth_pairs is not None:
            return self._oauth_pairs

        with self._oauth_lock:
            if self._oauth_pairs is not None:
                return self._oauth_pairs

            exe = self.platform.resolve_agy_executable(
                custom_path=self.config_mgr.get("agy_path")
            )
            pairs: list[tuple[str, str]] = []
            if exe and Path(exe).is_file():
                exe_path = Path(exe).resolve()
                cache_file = self.store.paths.oauth_cache_file
                try:
                    st = exe_path.stat()
                    sig = {
                        "exe": str(exe_path),
                        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
                        "size": int(st.st_size),
                    }
                except OSError:
                    sig = None

                if sig and cache_file.is_file():
                    try:
                        cached = json.loads(cache_file.read_text(encoding="utf-8"))
                        if (
                            isinstance(cached, dict)
                            and cached.get("exe") == sig["exe"]
                            and cached.get("mtime_ns") == sig["mtime_ns"]
                            and cached.get("size") == sig["size"]
                            and isinstance(cached.get("pairs"), list)
                        ):
                            pairs = [
                                (str(p[0]), str(p[1]))
                                for p in cached["pairs"]
                                if isinstance(p, (list, tuple)) and len(p) == 2
                            ]
                            if pairs:
                                self._oauth_pairs = pairs
                                return pairs
                    except Exception:
                        pass

                cids: list[str] = []
                secs: list[str] = []
                suffix = b".apps.googleusercontent.com"
                try:
                    if st.st_size > 0:
                        with exe_path.open("rb") as fh:
                            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                                pos = 0
                                while True:
                                    idx = mm.find(suffix, pos)
                                    if idx == -1:
                                        break
                                    win = mm[max(0, idx - 64) : idx + len(suffix)]
                                    m = re.search(
                                        rb"([0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com)$",
                                        win,
                                    )
                                    if m:
                                        cid = m.group(1).decode("utf-8")
                                        if cid not in cids:
                                            cids.append(cid)
                                    pos = idx + len(suffix)

                                pos = 0
                                while True:
                                    idx = mm.find(b"GOCSPX-", pos)
                                    if idx == -1:
                                        break
                                    win = mm[idx : idx + 35]
                                    m = re.match(rb"(GOCSPX-[A-Za-z0-9_-]{28})", win)
                                    if m:
                                        sec = m.group(1).decode("utf-8")
                                        if sec not in secs:
                                            secs.append(sec)
                                    pos = idx + 7
                except OSError:
                    pass

                cids.sort(key=lambda c: (0 if c.startswith("1071006060591-") else 1))
                for cid in cids:
                    for sec in secs:
                        pairs.append((cid, sec))

                if pairs and sig:
                    try:
                        atomic_write_json(
                            cache_file,
                            {**sig, "pairs": [list(p) for p in pairs]},
                            restrict=True,
                        )
                    except OSError:
                        pass

            self._oauth_pairs = pairs
            return pairs

    def _refresh_access_token(self, profile_name: str, refresh_token: str) -> tuple[str | None, str]:
        if not refresh_token:
            return None, "refresh_token_missing"

        pairs: list[tuple[str, str]] = []
        if self._working_oauth_pair is not None:
            pairs.append(self._working_oauth_pair)
        for p in self._get_oauth_client_pairs():
            if p not in pairs:
                pairs.append(p)

        if not pairs:
            return None, "token_refresh_failed"

        last_err = "token_refresh_failed"
        for cid, sec in pairs:
            try:
                payload = urllib.parse.urlencode(
                    {
                        "client_id": cid,
                        "client_secret": sec,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    _OAUTH_TOKEN_URL,
                    data=payload,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                new_atk = data.get("access_token")
                if new_atk:
                    self._working_oauth_pair = (cid, sec)
                    with self._lock_for_profile(profile_name):
                        tok_str = self.cred_store.get_profile_token(profile_name)
                        if tok_str:
                            t_data = json.loads(tok_str)
                            if isinstance(t_data.get("token"), dict):
                                t_data["token"]["access_token"] = new_atk
                                t_data["token"]["expiry"] = datetime.now(timezone.utc).isoformat()
                                meta_email = self.store.load_meta(profile_name).get("email")
                                merged, _, status = safe_merge_token(
                                    json.dumps(t_data),
                                    existing_tok_str=tok_str,
                                    bound_email=meta_email,
                                )
                                if merged and status == "ok":
                                    self.cred_store.set_profile_token(profile_name, merged)
                    return str(new_atk), "ok"
            except urllib.error.HTTPError as exc:
                err_code = ""
                try:
                    body = json.loads(exc.read().decode("utf-8", errors="ignore"))
                    err_code = str(body.get("error") or "")
                except Exception:
                    pass
                finally:
                    exc.close()
                if err_code in ("invalid_client", "unauthorized_client"):
                    last_err = "token_refresh_failed"
                    continue
                last_err = "token_refresh_failed"
                break
            except Exception as exc:
                _log.debug("Token refresh failed for '%s': %s", profile_name, type(exc).__name__)
                last_err = _classify_http_error(exc)
                break

        return None, last_err

    @staticmethod
    def _query_api(url: str, access_token: str) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "User-Agent": "antigravity-cli",
            },
            data=b"{}",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("API response is not a JSON object")
        return data

    def _query_endpoint_with_429_retry(self, url: str, access_token: str) -> dict[str, Any]:
        for attempt in range(2):
            try:
                return self._query_api(url, access_token)
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt == 0:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    exc.close()
                    delay = 0.5
                    if retry_after:
                        try:
                            delay = min(2.0, max(0.1, float(retry_after)))
                        except ValueError:
                            delay = 0.5
                    time.sleep(delay)
                    continue
                raise
        raise RuntimeError("unreachable")

    def get_quota(
        self,
        profile_name: str,
        refresh: bool = False,
        network: bool = True,
    ) -> QuotaResult:
        ttl = int(self.config_mgr.get("quota_cache_ttl") or 120)
        now = time.time()

        pdir = self.store.paths.profile_dir(profile_name)
        has_auth_hint = (pdir / ".auth_saved").is_file() or bool(
            self.cred_store.get_profile_token(profile_name)
        )

        if not refresh and has_auth_hint:
            cached = self._mem_cache.get(profile_name)
            if cached and (
                (cached.fetched_at and now - cached.fetched_at < ttl) or not network
            ):
                if cached.failed:
                    return cached
                return QuotaResult(
                    profile=cached.profile,
                    status=cached.status,
                    source="cached"
                    if (cached.fetched_at and now - cached.fetched_at < ttl)
                    else cached.source,
                    gemini_5h=cached.gemini_5h,
                    gemini_week=cached.gemini_week,
                    claude_5h=cached.claude_5h,
                    claude_week=cached.claude_week,
                    other_bucket=cached.other_bucket,
                    models=list(cached.models),
                    fetched_at=cached.fetched_at,
                    failed=cached.failed,
                    error=cached.error,
                    summary_diag=cached.summary_diag,
                    models_diag=cached.models_diag,
                    refresh_diag=cached.refresh_diag,
                )

            meta = self.store.load_meta(profile_name)
            m_quota = meta.get("quota")
            if isinstance(m_quota, dict) and isinstance(m_quota.get("fetched_at"), (int, float)):
                age = now - float(m_quota["fetched_at"])
                if age < ttl or not network:
                    res = QuotaResult.from_cached_dict(
                        profile_name,
                        m_quota,
                        source="cached" if age < ttl else "stale",
                    )
                    self._mem_cache[profile_name] = res
                    return res

        if not network:
            return QuotaResult(
                profile=profile_name,
                status="UNKNOWN",
                source="unavailable",
                failed=True,
                error="offline_no_cache",
            )

        tok_str = self.cred_store.get_profile_token(profile_name)
        if not tok_str:
            res = QuotaResult(
                profile=profile_name,
                status="UNKNOWN",
                source="unavailable",
                fetched_at=now,
                failed=True,
                error="no_account",
            )
            self._mem_cache[profile_name] = res
            return res

        access_token = extract_access_token(tok_str)
        refresh_token = extract_refresh_token(tok_str)
        if not access_token:
            res = QuotaResult(
                profile=profile_name,
                status="UNKNOWN",
                source="unavailable",
                fetched_at=now,
                failed=True,
                error="no_token",
            )
            self._mem_cache[profile_name] = res
            return res

        summary_data: dict[str, Any] | None = None
        models_data: dict[str, Any] | None = None
        summary_diag = "ok"
        models_diag = "ok"
        refresh_diag: str | None = None
        refreshed = False

        for _ in range(2):
            if summary_data is None:
                try:
                    summary_data = self._query_endpoint_with_429_retry(
                        _QUOTA_SUMMARY_API_URL, access_token
                    )
                    summary_diag = "ok"
                except urllib.error.HTTPError as exc:
                    try:
                        if exc.code == 401 and not refreshed:
                            if not refresh_token:
                                summary_diag = "refresh_token_missing"
                            else:
                                new_atk, r_diag = self._refresh_access_token(
                                    profile_name, refresh_token
                                )
                                refresh_diag = r_diag
                                if new_atk:
                                    access_token = new_atk
                                    refreshed = True
                                    continue
                                summary_diag = r_diag
                        else:
                            summary_diag = _classify_http_error(exc)
                    finally:
                        exc.close()
                except Exception as exc:
                    summary_diag = _classify_http_error(exc)

            if models_data is None:
                try:
                    models_data = self._query_endpoint_with_429_retry(
                        _MODELS_API_URL, access_token
                    )
                    models_diag = "ok"
                except urllib.error.HTTPError as exc:
                    try:
                        if exc.code == 401 and not refreshed:
                            if not refresh_token:
                                models_diag = "refresh_token_missing"
                            else:
                                new_atk, r_diag = self._refresh_access_token(
                                    profile_name, refresh_token
                                )
                                refresh_diag = r_diag
                                if new_atk:
                                    access_token = new_atk
                                    refreshed = True
                                    continue
                                models_diag = r_diag
                        else:
                            models_diag = _classify_http_error(exc)
                    finally:
                        exc.close()
                except Exception as exc:
                    models_diag = _classify_http_error(exc)
            break

        if summary_data is None and models_data is None:
            primary_err = summary_diag if summary_diag != "ok" else models_diag
            is_auth_err = primary_err in (
                "http_401_unauthorized",
                "refresh_token_missing",
                "token_refresh_failed",
            )
            meta = self.store.load_meta(profile_name)
            m_quota = meta.get("quota")
            if isinstance(m_quota, dict) and isinstance(m_quota.get("fetched_at"), (int, float)) and not is_auth_err:
                stale = QuotaResult.from_cached_dict(
                    profile_name,
                    m_quota,
                    source="stale",
                    error=primary_err,
                )
                stale.summary_diag = summary_diag
                stale.models_diag = models_diag
                stale.refresh_diag = refresh_diag
                self._mem_cache[profile_name] = stale
                return stale

            err_res = QuotaResult(
                profile=profile_name,
                status="UNKNOWN",
                source="unavailable",
                fetched_at=now,
                failed=True,
                error="expired" if is_auth_err else primary_err,
                summary_diag=summary_diag,
                models_diag=models_diag,
                refresh_diag=refresh_diag,
            )
            self._mem_cache[profile_name] = err_res
            return err_res

        s_c5h, s_cwk, s_g5h, s_gwk = parse_summary_quotas(summary_data)
        raw_models = models_data.get("models", {}) if isinstance(models_data, dict) else {}
        if models_data is not None and not isinstance(raw_models, dict):
            models_diag = "malformed_api_response"
            raw_models = {}

        parsed_models = parse_models_quotas(raw_models)
        m_g5h, m_gwk, m_c5h, m_cwk, m_other = aggregate_models_by_family(parsed_models)

        g5h = s_g5h or m_g5h
        gwk = s_gwk or m_gwk
        c5h = s_c5h or m_c5h
        cwk = s_cwk or m_cwk

        if g5h is not None and gwk is None and g5h.get("pct") == 100:
            gwk = {"pct": 100, "reset_time": None}
        elif gwk is not None and g5h is None and gwk.get("pct") == 100:
            g5h = {"pct": 100, "reset_time": None}

        if cwk is not None and c5h is None and cwk.get("pct") == 100:
            c5h = {"pct": 100, "reset_time": None}
        elif c5h is not None and cwk is None and c5h.get("pct") == 100:
            cwk = {"pct": 100, "reset_time": None}

        status = compute_quota_status(
            g5h, gwk, c5h, cwk, other=m_other, models=parsed_models
        )
        has_any = any(x is not None for x in (g5h, gwk, c5h, cwk, m_other)) or any(
            m.remaining_pct is not None for m in parsed_models
        )

        res = QuotaResult(
            profile=profile_name,
            status=status,
            source="live" if has_any else "unavailable",
            gemini_5h=g5h,
            gemini_week=gwk,
            claude_5h=c5h,
            claude_week=cwk,
            other_bucket=m_other,
            models=parsed_models,
            fetched_at=now,
            failed=not has_any,
            error=None if has_any else "quota_data_missing",
            summary_diag=summary_diag,
            models_diag=models_diag,
            refresh_diag=refresh_diag,
        )
        if self.store.exists(profile_name):
            self._mem_cache[profile_name] = res
        if has_any and self.store.exists(profile_name):
            self.store.save_meta(
                profile_name,
                quota={
                    "status": res.status,
                    "gemini": res.gemini_5h,
                    "claude": res.claude_week or res.claude_5h,
                    "gemini_5h": res.gemini_5h,
                    "gemini_week": res.gemini_week,
                    "claude_5h": res.claude_5h,
                    "claude_week": res.claude_week,
                    "other": res.other_bucket,
                    "models": [m.to_dict() for m in res.models],
                    "fetched_at": res.fetched_at,
                    "diagnostics": {
                        "summary": res.summary_diag,
                        "models": res.models_diag,
                        "refresh": res.refresh_diag,
                    },
                },
            )
        return res

    def batch_get_quotas(
        self,
        profile_names: list[str],
        refresh: bool = False,
        network: bool = True,
        max_workers: int = 10,
    ) -> dict[str, QuotaResult]:
        if not profile_names:
            return {}
        results: dict[str, QuotaResult] = {}
        workers = min(len(profile_names), max_workers)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                name: pool.submit(self.get_quota, name, refresh, network)
                for name in profile_names
            }
            for name, fut in futures.items():
                try:
                    results[name] = fut.result()
                except Exception as exc:
                    results[name] = QuotaResult(
                        profile=name,
                        status="UNKNOWN",
                        source="unavailable",
                        failed=True,
                        error=_classify_http_error(exc),
                    )
        return results


# ── Formatting Helpers ─────────────────────────────────────────────────────────


def color_quota_pct(pct: int | None, no_color: bool = False) -> str:
    if pct is None:
        return "—" if no_color else f"{C_GRAY}—{C_RESET}"
    if no_color:
        return f"{pct:>3}%"
    if pct >= 75:
        c = C_GREEN
    elif pct >= 25:
        c = C_YELLOW
    else:
        c = C_RED
    return f"{c}{pct:>3}%{C_RESET}"


def format_quota_4col(
    q: QuotaResult | None, no_color: bool = False
) -> tuple[str, str, str, str]:
    """Return fixed-width (10 visible chars each) 4-column strings: G·5h, G·Wk, C·5h, C·Wk."""
    if q is None or q.failed:
        return ("", "", "", "")
    if not any([q.gemini_5h, q.gemini_week, q.claude_5h, q.claude_week]):
        return ("", "", "", "")

    def _fmt(data: dict[str, Any] | None, label: str) -> str:
        if not data:
            return f"{label}:    \u2014" if no_color else f"{C_GRAY}{label}:    \u2014{C_RESET}"
        pct = data.get("pct")
        if no_color:
            return f"{label}: {color_quota_pct(pct, no_color=True)}"
        return f"{C_GRAY}{label}:{C_RESET} {color_quota_pct(pct, no_color=False)}"

    return (
        _fmt(q.gemini_5h, "G\u00b75h"),
        _fmt(q.gemini_week, "G\u00b7Wk"),
        _fmt(q.claude_5h, "C\u00b75h"),
        _fmt(q.claude_week, "C\u00b7Wk"),
    )


def format_quota_resets(q: QuotaResult | None) -> str:
    if not q or q.failed:
        return ""
    items: list[str] = []
    for data, lbl in [
        (q.gemini_5h, "G\u00b75h"),
        (q.gemini_week, "G\u00b7Wk"),
        (q.claude_5h, "C\u00b75h"),
        (q.claude_week, "C\u00b7Wk"),
    ]:
        if data:
            pct = data.get("pct")
            rst = (
                format_reset_delta(data.get("reset_time"))
                if (pct is not None and pct < 100)
                else ""
            )
            if rst:
                items.append(f"{lbl} in {rst}")
    return " · ".join(items)


def _bucket_pct(bucket: dict[str, Any] | None) -> int | None:
    if isinstance(bucket, dict) and isinstance(bucket.get("pct"), int):
        return int(bucket["pct"])
    return None


def select_best_profile(
    profiles: list[Any],
    quotas: dict[str, QuotaResult],
    family: str | None = None,
) -> tuple[Any | None, str]:
    """Select the highest-quota authenticated profile, preferring non-selected on ties.

    Returns `(ProfileSummary | None, reason)`.
    """
    candidates: list[tuple[tuple[float, ...], Any]] = []
    any_authed = False

    for s in profiles:
        if not s.authenticated:
            continue
        any_authed = True
        q = quotas.get(s.name)
        if q is None or q.failed or q.is_expired:
            continue

        g5 = _bucket_pct(q.gemini_5h)
        gw = _bucket_pct(q.gemini_week)
        c5 = _bucket_pct(q.claude_5h)
        cw = _bucket_pct(q.claude_week)

        g_vals = [x for x in (g5, gw) if x is not None]
        c_vals = [x for x in (c5, cw) if x is not None]
        g_eff = min(g_vals) if g_vals else -1
        c_eff = min(c_vals) if c_vals else -1
        not_current = 0 if s.is_selected else 1

        if family == "claude":
            if c_eff <= 0:
                continue
            score: tuple[float, ...] = (
                c_eff,
                c5 if c5 is not None else -1,
                cw if cw is not None else -1,
                g_eff,
                not_current,
            )
        elif family == "gemini":
            if g_eff <= 0:
                continue
            score = (
                g_eff,
                g5 if g5 is not None else -1,
                gw if gw is not None else -1,
                c_eff,
                not_current,
            )
        else:
            known = g_vals + c_vals
            if not known or max(g_eff, c_eff) <= 0:
                continue
            score = (
                min(known),
                max(g_eff, c_eff),
                sum(known) / len(known),
                not_current,
            )

        candidates.append((score, s))

    if not any_authed:
        return None, "No authenticated profiles found. Run `agyp login <name>` first."
    if not candidates:
        fam_label = f"{family} " if family else ""
        return None, f"No authenticated profile has available {fam_label}quota right now."

    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    winner = candidates[0][1]
    wq = quotas.get(winner.name)
    parts: list[str] = []
    if wq:
        for b, lbl in (
            (wq.gemini_5h, "G·5h"),
            (wq.gemini_week, "G·Wk"),
            (wq.claude_5h, "C·5h"),
            (wq.claude_week, "C·Wk"),
        ):
            pct = _bucket_pct(b)
            if pct is not None:
                parts.append(f"{lbl} {pct}%")
    return winner, ", ".join(parts) if parts else "highest remaining quota"
