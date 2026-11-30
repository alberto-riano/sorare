import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

import token_expiry_alert


def _jwt(seconds_left):
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + seconds_left}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class TokenExpiryAlertTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, seconds_left, api_ok=True, now=None, token=None):
        config = {"JWT_TOKEN": token or _jwt(seconds_left), "TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"}
        with patch.object(token_expiry_alert, "check_token_with_api", return_value=api_ok), \
                patch.object(token_expiry_alert, "send_telegram", side_effect=lambda _c, text: self.sent.append(text)):
            token_expiry_alert.run(config=config, state_path=self.state_path, now=now)
        return json.loads(self.state_path.read_text())

    def test_valid_token_sends_nothing(self):
        state = self._run(5 * 86400)
        self.assertEqual(state["stage"], "ok")
        self.assertEqual(self.sent, [])

    def test_warns_once_when_expiring_soon(self):
        token = _jwt(3 * 3600)
        self._run(0, token=token)
        self._run(0, token=token)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("caduca pronto", self.sent[0])

    def test_expired_alerts_and_reminds_every_12_hours(self):
        now = datetime.now(timezone.utc)
        token = _jwt(-60)
        self._run(0, now=now, token=token)
        self._run(0, now=now + timedelta(hours=1), token=token)
        self._run(0, now=now + timedelta(hours=13), token=token)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("sin validez", self.sent[0])

    def test_rejected_by_sorare_counts_as_expired(self):
        state = self._run(5 * 86400, api_ok=False)
        self.assertEqual(state["stage"], "expired")
        self.assertIn("revocado", self.sent[0])

    def test_network_failure_does_not_alert(self):
        state = self._run(5 * 86400, api_ok=None)
        self.assertEqual(state["stage"], "ok")
        self.assertEqual(self.sent, [])

    def test_renewal_after_problem_sends_confirmation_once(self):
        self._run(-60)
        token = _jwt(10 * 86400)
        self._run(0, token=token)
        self._run(0, token=token)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("renovado", self.sent[1])


class TokenAlertBannerTests(TestCase):
    def setUp(self):
        cache.clear()
        user = get_user_model().objects.create_user(username="burguis", password="test-password")
        self.client.force_login(user)

    def tearDown(self):
        cache.clear()

    def _get(self, status, state=None):
        status = {"valid": not status["expired"], **status}
        with patch("dashboard.context_processors.renovar_token.get_token_status", return_value=status), \
                patch("dashboard.context_processors.token_expiry_alert.load_state", return_value=state or {}):
            return self.client.get(reverse("refresh_token"))

    def test_banner_when_expired(self):
        response = self._get({"expired": True, "seconds_left": -5, "expires_at": 1})
        self.assertContains(response, "token-alert-banner")
        self.assertContains(response, "ha caducado")

    def test_banner_when_rejected_by_sorare(self):
        exp = int(time.time()) + 86400 * 5
        response = self._get(
            {"expired": False, "seconds_left": 86400 * 5, "expires_at": exp},
            {"api_ok": False, "expires_at": exp},
        )
        self.assertContains(response, "Sorare rechaza el token")

    def test_warning_when_expiring_soon(self):
        exp = int(time.time()) + 3600 * 5
        response = self._get({"expired": False, "seconds_left": 3600 * 5, "expires_at": exp})
        self.assertContains(response, "flash-warning")

    def test_no_banner_when_valid(self):
        exp = int(time.time()) + 86400 * 5
        response = self._get({"expired": False, "seconds_left": 86400 * 5, "expires_at": exp})
        self.assertNotContains(response, "token-alert-banner")
