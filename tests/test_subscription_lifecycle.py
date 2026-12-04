"""Obuna muddati: 30 kun, pauza/davom ettirish va faolsizlantirish."""
import unittest
from unittest.mock import patch

from tests._stub_telegram import install_stubs
install_stubs()

import storage


class SubscriptionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.original = storage._data.get("subscriptions", {}).copy()
        storage._data["subscriptions"] = {}

    def tearDown(self):
        storage._data["subscriptions"] = self.original

    def test_activation_starts_full_30_days(self):
        with patch.object(storage.time, "time", return_value=1000):
            rec = storage.activate_subscription(123)
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["expires_at"] - 1000, 30 * 86400)

    def test_pause_preserves_remaining_and_resume_continues_it(self):
        with patch.object(storage.time, "time", return_value=1000):
            storage.activate_subscription(123)
        with patch.object(storage.time, "time", return_value=1000 + 15 * 86400):
            paused = storage.pause_subscription(123)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["remaining_seconds"], 15 * 86400)
        with patch.object(storage.time, "time", return_value=1000 + 100 * 86400):
            resumed = storage.resume_subscription(123)
        self.assertEqual(resumed["status"], "active")
        self.assertEqual(resumed["expires_at"], 1000 + 115 * 86400)

    def test_deactivate_resets_remaining_to_zero(self):
        with patch.object(storage.time, "time", return_value=1000):
            storage.activate_subscription(123)
            rec = storage.deactivate_subscription(123)
        self.assertEqual(rec["status"], "inactive")
        self.assertEqual(rec["remaining_seconds"], 0)
        self.assertEqual(storage.subscription_days_left(123), 0)


if __name__ == "__main__":
    unittest.main()
