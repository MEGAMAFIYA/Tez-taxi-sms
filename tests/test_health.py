import threading
import unittest
from types import SimpleNamespace

from health_status import is_bot_ready, readiness_details


class HealthReadinessTests(unittest.TestCase):
    def setUp(self):
        self.ready = threading.Event()

    def test_not_ready_before_post_init(self):
        self.assertFalse(is_bot_ready(self.ready, None))
        self.assertEqual(readiness_details(self.ready, None)[1], "startup_or_shutdown_in_progress")

    def test_not_ready_without_application(self):
        self.ready.set()
        self.assertEqual(readiness_details(self.ready, None), (False, "application_missing"))

    def test_not_ready_without_updater(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=None)
        self.assertEqual(readiness_details(self.ready, app), (False, "updater_missing"))

    def test_ready_only_when_application_and_updater_are_running(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=SimpleNamespace(running=True))
        self.assertEqual(readiness_details(self.ready, app), (True, "ready"))

    def test_not_ready_when_application_stops(self):
        self.ready.set()
        app = SimpleNamespace(running=False, updater=SimpleNamespace(running=True))
        self.assertEqual(readiness_details(self.ready, app), (False, "application_not_running"))

    def test_not_ready_when_polling_stops(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=SimpleNamespace(running=False))
        self.assertEqual(readiness_details(self.ready, app), (False, "telegram_polling_not_running"))


if __name__ == "__main__":
    unittest.main()
