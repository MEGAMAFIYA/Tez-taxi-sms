import threading
import unittest
from types import SimpleNamespace

from health_status import is_bot_ready


class HealthReadinessTests(unittest.TestCase):
    def setUp(self):
        self.ready = threading.Event()

    def test_not_ready_before_post_init(self):
        self.assertFalse(is_bot_ready(self.ready, None))

    def test_not_ready_without_updater(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=None)
        self.assertFalse(is_bot_ready(self.ready, app))

    def test_ready_only_when_application_and_updater_are_running(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=SimpleNamespace(running=True))
        self.assertTrue(is_bot_ready(self.ready, app))

    def test_not_ready_when_polling_stops(self):
        self.ready.set()
        app = SimpleNamespace(running=True, updater=SimpleNamespace(running=False))
        self.assertFalse(is_bot_ready(self.ready, app))


if __name__ == "__main__":
    unittest.main()
