"""アカウントロック (x.com/account/access) 検知の回帰テスト。"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from patchright.sync_api import TimeoutError as PlaywrightTimeoutError

import src.login as login_module
from src.login import (
    AccountLockedError,
    VerificationResult,
    get_cookies,
    verify_and_refresh_cookie,
)

COOKIES = {"ct0": "old-ct0", "auth_token": "old-auth-token"}


class TestAccountLock(unittest.TestCase):
    @patch("src.login.sentry_sdk")
    @patch("src.login._launch_context")
    @patch("src.login.sync_playwright")
    def test_lock_page_is_distinct_state_and_alerts(self, sync_pw, launch, sentry):
        page = MagicMock()
        page.url = "https://x.com/account/access"
        context = MagicMock()
        context.new_page.return_value = page
        launch.return_value = (MagicMock(), context)

        result, latest = verify_and_refresh_cookie(COOKIES, proxy=None)

        self.assertEqual(result, VerificationResult.ACCOUNT_LOCKED)
        self.assertIsNone(latest)
        message, = sentry.capture_message.call_args.args
        self.assertIn("account_locked", message)
        self.assertEqual(sentry.capture_message.call_args.kwargs["level"], "error")

    @patch("src.login.login")
    @patch("src.login.verify_and_refresh_cookie")
    def test_get_cookies_raises_without_full_login(self, verify, mock_login):
        verify.return_value = (VerificationResult.ACCOUNT_LOCKED, None)
        login_module._verify_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "u.json"
            cache.write_text(json.dumps(COOKIES), encoding="utf-8")
            with self.assertRaises(AccountLockedError):
                get_cookies("u", "p", None, None, cache, Path(tmp))
            saved = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(saved["ct0"], "old-ct0")
        self.assertEqual(saved["metadata"]["lastValidationResult"], "account_locked")
        mock_login.assert_not_called()

    @patch("src.login.login")
    @patch("src.login.verify_and_refresh_cookie")
    def test_cooldown_skips_verification(self, verify, mock_login):
        login_module._verify_cache.clear()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "u.json"
            at = datetime.now(timezone.utc) - timedelta(hours=1)
            cache.write_text(
                json.dumps(
                    {
                        **COOKIES,
                        "metadata": {
                            "lastValidationResult": "account_locked",
                            "lastValidationAt": at.isoformat(),
                        },
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"ACCOUNT_LOCK_COOLDOWN_SECONDS": "21600"}):
                with self.assertRaises(AccountLockedError):
                    get_cookies("u", "p", None, None, cache, Path(tmp))
            with patch.dict("os.environ", {"ACCOUNT_LOCK_COOLDOWN_SECONDS": "60"}):
                verify.return_value = (VerificationResult.ACCOUNT_LOCKED, None)
                with self.assertRaises(AccountLockedError):
                    get_cookies("u", "p", None, None, cache, Path(tmp))
        verify.assert_called_once()
        mock_login.assert_not_called()


    @patch("src.login._goto_with_retry")
    @patch("src.login._launch_context")
    @patch("src.login.sync_playwright")
    def test_navigation_timeout_on_lock_page_is_locked(self, sync_pw, launch, goto):
        goto.side_effect = PlaywrightTimeoutError("timeout")
        page = MagicMock()
        page.url = "https://x.com/account/access"
        context = MagicMock()
        context.new_page.return_value = page
        launch.return_value = (MagicMock(), context)
        with patch("src.login.sentry_sdk"):
            result, _ = verify_and_refresh_cookie(COOKIES, proxy=None)
        self.assertEqual(result, VerificationResult.ACCOUNT_LOCKED)

    def test_naive_or_future_timestamp_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "u.json"
            for value in ("2020-01-01T00:00:00", "2999-01-01T00:00:00+00:00"):
                cache.write_text(
                    json.dumps(
                        {
                            **COOKIES,
                            "metadata": {
                                "lastValidationResult": "account_locked",
                                "lastValidationAt": value,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertFalse(login_module._account_lock_cooldown_active(cache))


if __name__ == "__main__":
    unittest.main()
