"""Tests for quota parsing, past resetTime handling, error states, OAuth pairs, and 4-col formatting."""

from __future__ import annotations

import json
import tempfile
import time
import urllib.error
import unittest
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from agyp.quota import (
    QuotaResult,
    aggregate_models_by_family,
    format_quota_4col,
    parse_models_quotas,
    parse_summary_quotas,
    select_best_profile,
)
from agyp.store import ProfileSummary
from tests.helpers import make_container, make_token_json


def _http_err(code: int, body: dict | None = None, headers: dict | None = None) -> urllib.error.HTTPError:
    msg = Message()
    if headers:
        for k, v in headers.items():
            msg[k] = v
    fp = BytesIO(json.dumps(body).encode("utf-8")) if body is not None else BytesIO(b"{}")
    return urllib.error.HTTPError("https://example.com", code, f"HTTP {code}", msg, fp)


class TestQuotaManager(unittest.TestCase):
    def test_past_reset_time_resets_to_100_pct(self) -> None:
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()

        summary = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.0, "resetTime": past},
                        {"bucketId": "gemini-wk", "window": "weekly", "remainingFraction": 0.7, "resetTime": future},
                    ],
                }
            ]
        }
        c5h, cwk, g5h, gwk = parse_summary_quotas(summary)
        self.assertEqual(g5h, {"pct": 100, "reset_time": None})
        self.assertEqual(gwk, {"pct": 70, "reset_time": future})
        self.assertIsNone(c5h)
        self.assertIsNone(cwk)

        models = parse_models_quotas(
            {
                "claude-sonnet-4-5": {"quotaInfo": {"remainingFraction": 0.0, "resetTime": past}},
                "gpt-4o": {"modelProvider": "OPENAI", "quotaInfo": {"remainingFraction": 0.4}},
            }
        )
        by_id = {m.model_id: m for m in models}
        self.assertEqual(by_id["claude-sonnet-4-5"].remaining_pct, 100)
        self.assertIsNone(by_id["claude-sonnet-4-5"].reset_time)
        self.assertEqual(by_id["gpt-4o"].family, "openai")
        _, _, m_c5h, _, m_other = aggregate_models_by_family(models)
        self.assertEqual(m_c5h["pct"], 100)
        self.assertEqual(m_other["pct"], 40)

    def test_401_failure_flags_expired_instead_of_returning_stale_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token(
                "p1", make_token_json("p1@example.com", refresh_token=None)
            )
            # Seed older cached quota metadata
            container.store.save_meta(
                "p1",
                quota={"fetched_at": time.time() - 500, "gemini_5h": {"pct": 90, "reset_time": None}},
            )

            with patch.object(container.quota_mgr, "_query_api", side_effect=_http_err(401)):
                res = container.quota_mgr.get_quota("p1", refresh=True)
            self.assertTrue(res.failed)
            self.assertTrue(res.is_expired)
            self.assertEqual(res.error, "expired")

    def test_transient_timeout_uses_stale_cache_with_error_tag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.store.save_meta(
                "p1",
                quota={"fetched_at": time.time() - 500, "gemini_5h": {"pct": 80, "reset_time": None}},
            )

            with patch.object(container.quota_mgr, "_query_api", side_effect=TimeoutError("timed out")):
                res = container.quota_mgr.get_quota("p1", refresh=True)
            self.assertFalse(res.failed)
            self.assertEqual(res.source, "stale")
            self.assertEqual(res.error, "request_timeout")
            self.assertEqual(res.gemini_5h["pct"], 80)

    def test_oauth_multi_pair_fallback_and_429_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))
            container.quota_mgr._oauth_pairs = [("bad-id", "bad-sec"), ("good-id", "good-sec")]

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"access_token": "ya29.refreshed"}).encode("utf-8")

            with patch(
                "urllib.request.urlopen",
                side_effect=[_http_err(401, {"error": "invalid_client"}), _Resp()],
            ):
                atk, diag = container.quota_mgr._refresh_access_token("p1", "1//test-refresh")
            self.assertEqual(atk, "ya29.refreshed")
            self.assertEqual(diag, "ok")

            with (
                patch("time.sleep"),
                patch.object(
                    container.quota_mgr,
                    "_query_api",
                    side_effect=[
                        _http_err(429, headers={"Retry-After": "0.1"}),
                        {"buckets": [{"modelFamily": "gemini", "window": "5h", "remainingFraction": 0.5}]},
                        {"models": {}},
                    ],
                ),
            ):
                res = container.quota_mgr.get_quota("p1", refresh=True)
            self.assertEqual(res.source, "live")
            self.assertEqual(res.gemini_5h["pct"], 50)

    def test_4col_formatting_width(self) -> None:
        q = QuotaResult(
            profile="p1",
            status="AVAILABLE",
            source="live",
            gemini_5h={"pct": 100, "reset_time": None},
            gemini_week={"pct": 88, "reset_time": None},
            claude_5h={"pct": 5, "reset_time": None},
            claude_week=None,
        )
        cols = format_quota_4col(q, no_color=True)
        for col in cols:
            self.assertEqual(len(col), 10)

    def test_oauth_client_extraction_mmap_and_disk_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container, _ = make_container(root)
            cid = "1071006060591-" + "abc123def456.apps.googleusercontent" + ".com"
            sec = "GOCSPX-" + "1234567890" + "abcdefghijklmnopqr"
            fake_agy = root / "agy"
            fake_agy.write_bytes(
                b"\x00" * 64
                + cid.encode("ascii")
                + b"\x00" * 32
                + sec.encode("ascii")
                + b"\x00" * 64
            )
            fake_agy.chmod(0o755)
            container.config_mgr.set("agy_path", str(fake_agy))

            pairs = container.quota_mgr._get_oauth_client_pairs()
            self.assertEqual(pairs, [(cid, sec)])
            self.assertTrue(container.paths.oauth_cache_file.is_file())

            # Clear in-memory cache and confirm it loads from disk cache without mmap scanning binary
            container.quota_mgr._oauth_pairs = None
            with patch("mmap.mmap", side_effect=AssertionError("Should hit disk cache")):
                pairs2 = container.quota_mgr._get_oauth_client_pairs()
            self.assertEqual(pairs2, pairs)

    def test_select_best_profile_balanced_claude_gemini_and_tiebreak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            profiles = [
                ProfileSummary("p1", "p1@example.com", True, None, None, True, 0, root / "p1"),
                ProfileSummary("p2", "", False, None, None, False, 0, root / "p2"),
                ProfileSummary("p3", "p3@example.com", True, None, None, False, 0, root / "p3"),
                ProfileSummary("p4", "p4@example.com", True, None, None, False, 0, root / "p4"),
                ProfileSummary("p5", "p5@example.com", True, None, None, False, 0, root / "p5"),
            ]
            quotas = {
                "p1": QuotaResult(
                    profile="p1",
                    status="NEAR LIMIT",
                    source="live",
                    gemini_5h={"pct": 95},
                    gemini_week={"pct": 95},
                    claude_5h={"pct": 10},
                    claude_week={"pct": 10},
                ),
                "p3": QuotaResult(
                    profile="p3",
                    status="UNKNOWN",
                    source="unavailable",
                    failed=True,
                    error="expired",
                ),
                "p4": QuotaResult(
                    profile="p4",
                    status="AVAILABLE",
                    source="live",
                    gemini_5h={"pct": 45},
                    gemini_week={"pct": 40},
                    claude_5h={"pct": 80},
                    claude_week={"pct": 85},
                ),
                "p5": QuotaResult(
                    profile="p5",
                    status="NEAR LIMIT",
                    source="live",
                    gemini_5h={"pct": 25},
                    gemini_week={"pct": 25},
                    claude_5h={"pct": 25},
                    claude_week={"pct": 25},
                ),
            }

            best_bal, _ = select_best_profile(profiles, quotas, family=None)
            self.assertIsNotNone(best_bal)
            self.assertEqual(best_bal.name, "p4")

            best_claude, _ = select_best_profile(profiles, quotas, family="claude")
            self.assertIsNotNone(best_claude)
            self.assertEqual(best_claude.name, "p4")

            best_gemini, _ = select_best_profile(profiles, quotas, family="gemini")
            self.assertIsNotNone(best_gemini)
            self.assertEqual(best_gemini.name, "p1")

            # Equal scores break ties in favor of non-selected profile
            tied_quotas = {
                "p1": QuotaResult(
                    profile="p1",
                    status="AVAILABLE",
                    source="live",
                    gemini_5h={"pct": 80},
                    gemini_week={"pct": 80},
                    claude_5h={"pct": 80},
                    claude_week={"pct": 80},
                ),
                "p4": QuotaResult(
                    profile="p4",
                    status="AVAILABLE",
                    source="live",
                    gemini_5h={"pct": 80},
                    gemini_week={"pct": 80},
                    claude_5h={"pct": 80},
                    claude_week={"pct": 80},
                ),
            }
            tie_winner, _ = select_best_profile(profiles, tied_quotas, family=None)
            self.assertIsNotNone(tie_winner)
            self.assertEqual(tie_winner.name, "p4")

            # Exhausted target family returns None with explanation
            zero_claude = {
                "p1": QuotaResult(
                    profile="p1",
                    status="EXHAUSTED",
                    source="live",
                    gemini_5h={"pct": 90},
                    gemini_week={"pct": 90},
                    claude_5h={"pct": 0},
                    claude_week={"pct": 0},
                )
            }
            none_best, reason = select_best_profile([profiles[0]], zero_claude, family="claude")
            self.assertIsNone(none_best)
            self.assertIn("claude", reason.lower())

            none_auth, reason_auth = select_best_profile([profiles[1]], {}, family=None)
            self.assertIsNone(none_auth)
            self.assertIn("authenticated", reason_auth.lower())

    def test_exhausted_gemini_does_not_synthesize_100_and_empty_quota_caches_mem(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            container, _ = make_container(Path(td))
            container.profile_mgr.add_profile("p1")
            container.cred_store.set_profile_token("p1", make_token_json("p1@example.com"))

            # 0% Gemini 5h must NOT synthesize 100% weekly Gemini quota
            with patch.object(
                container.quota_mgr,
                "_query_api",
                side_effect=[
                    {"buckets": [{"modelFamily": "gemini", "window": "5h", "remainingFraction": 0.0}]},
                    {"models": {}},
                ],
            ):
                res_exhaust = container.quota_mgr.get_quota("p1", refresh=True)
            self.assertEqual(res_exhaust.gemini_5h, {"pct": 0, "reset_time": None})
            self.assertIsNone(res_exhaust.gemini_week)

            # Empty quota payload still populates _mem_cache so TUI does not spin forever
            with patch.object(
                container.quota_mgr,
                "_query_api",
                side_effect=[{}, {"models": {}}],
            ):
                res_empty = container.quota_mgr.get_quota("p1", refresh=True)
            self.assertTrue(res_empty.failed)
            self.assertEqual(res_empty.error, "quota_data_missing")
            self.assertIsNotNone(container.quota_mgr.get_cached_mem("p1"))

            # Logged-out profile does not serve stale cached quota
            container.profile_mgr.reset_auth("p1")
            res_after = container.quota_mgr.get_quota("p1", refresh=False, network=False)
            self.assertTrue(res_after.failed)
            self.assertEqual(res_after.error, "offline_no_cache")


if __name__ == "__main__":
    unittest.main()
