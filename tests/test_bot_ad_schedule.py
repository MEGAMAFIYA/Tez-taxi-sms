"""🕒 bot_ad_schedule: vaqt oralig'i, interval va "hozir nima qilish kerak" qarori (sof mantiq)."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot_ad_schedule as s  # noqa: E402

TASH = timezone(timedelta(hours=5))


def at(h, m=0, sec=0, day=22):
    return datetime(2026, 12, day, h, m, sec, tzinfo=TASH)


def ts(h, m=0, sec=0, day=22):
    return at(h, m, sec, day).timestamp()


class ParseTime(unittest.TestCase):
    def test_valid_24h(self):
        for raw, exp in (("12:30", "12:30"), ("9:05", "09:05"), ("00:00", "00:00"), ("23:59", "23:59"), ("09.05", "09:05")):
            self.assertEqual(s.parse_hhmm(raw), exp)

    def test_invalid_rejected(self):
        for raw in ("24:00", "12:60", "abc", "", "1230", "12:5", "-1:00", "12:30:00", None, "25:10"):
            self.assertIsNone(s.parse_hhmm(raw), raw)

    def test_window(self):
        self.assertEqual(s.parse_window("12:30 - 14:30"), ("12:30", "14:30"))
        self.assertEqual(s.parse_window("12:30-14:30"), ("12:30", "14:30"))
        self.assertEqual(s.parse_window("22:00 – 02:00"), ("22:00", "02:00"))
        self.assertEqual(s.parse_window("9:00 - 18:00"), ("09:00", "18:00"))

    def test_window_invalid(self):
        for raw in ("12:30", "12:30 - 12:30", "12:30 - 25:00", "ab - cd", "", "12:30 - ", "12:30 14:30"):
            self.assertIsNone(s.parse_window(raw), raw)


class ParseInterval(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(s.parse_interval("60"), 60)
        self.assertEqual(s.parse_interval("60s"), 60)
        self.assertEqual(s.parse_interval("45 sek"), 45)
        self.assertEqual(s.parse_interval("2m"), 120)
        self.assertEqual(s.parse_interval("2 daq"), 120)
        self.assertEqual(s.parse_interval("86400"), 86400)

    def test_invalid(self):
        for raw in ("0", "00", "-5", "abc", "", "1.5", "86401", "0m", "25 soat", "9999999"):
            self.assertIsNone(s.parse_interval(raw), raw)


class Window(unittest.TestCase):
    def test_same_day(self):
        self.assertFalse(s.in_window("12:30", "14:30", at(12, 29, 59)))
        self.assertTrue(s.in_window("12:30", "14:30", at(12, 30)))
        self.assertTrue(s.in_window("12:30", "14:30", at(14, 29, 59)))
        self.assertFalse(s.in_window("12:30", "14:30", at(14, 30)))
        self.assertFalse(s.in_window("12:30", "14:30", at(3)))

    def test_midnight_crossing(self):
        w = ("22:00", "02:00")
        for h, m, exp in ((21, 59, False), (22, 0, True), (23, 30, True), (0, 0, True), (1, 59, True),
                          (2, 0, False), (12, 0, False)):
            self.assertEqual(s.in_window(*w, at(h, m)), exp, (h, m))

    def test_zero_length_never_active(self):
        self.assertFalse(s.in_window("10:00", "10:00", at(10)))

    def test_boundary_seconds(self):
        # tashqarida -> boshlanishgacha; ichkarida -> tugashgacha
        self.assertAlmostEqual(s.seconds_to_boundary("12:30", "14:30", at(12, 0)), 1800)
        self.assertAlmostEqual(s.seconds_to_boundary("12:30", "14:30", at(13, 0)), 5400)
        self.assertAlmostEqual(s.seconds_to_boundary("12:30", "14:30", at(15, 0)), 21.5 * 3600)  # ertangi 12:30
        self.assertAlmostEqual(s.seconds_to_boundary("22:00", "02:00", at(23, 0)), 3 * 3600)     # ertalab 02:00
        self.assertAlmostEqual(s.seconds_to_boundary("22:00", "02:00", at(1, 0)), 3600)
        self.assertAlmostEqual(s.seconds_to_boundary("22:00", "02:00", at(3, 0)), 19 * 3600)

    def test_valid_window(self):
        self.assertTrue(s.valid_window("12:30", "14:30"))
        self.assertTrue(s.valid_window("22:00", "02:00"))
        self.assertFalse(s.valid_window("12:30", "12:30"))
        self.assertFalse(s.valid_window("25:00", "02:00"))
        self.assertFalse(s.valid_window(None, "02:00"))


class Decide(unittest.TestCase):
    def ad(self, **kw):
        return {"start": "12:30", "end": "14:30", "interval_sec": 60, "last_sent_ts": 0, **kw}

    def test_outside_waits_until_start(self):
        act, delay = s.decide(self.ad(), ts(12, 0), False)
        self.assertEqual(act, "outside")
        self.assertAlmostEqual(delay, 1800.05 if 1800.05 < s.MAX_SLEEP_SEC else s.MAX_SLEEP_SEC, 1)

    def test_sends_immediately_at_window_start_even_if_last_sent_yesterday(self):
        ad = self.ad(last_sent_ts=ts(14, 29, day=21))
        self.assertEqual(s.decide(ad, ts(12, 30), False), ("send", 0.0))

    def test_waits_for_interval_inside_window(self):
        ad = self.ad(last_sent_ts=ts(12, 40))
        act, delay = s.decide(ad, ts(12, 40, 20), False)
        self.assertEqual(act, "wait")
        self.assertAlmostEqual(delay, 40, 1)

    def test_never_sleeps_past_window_end(self):
        ad = self.ad(interval_sec=7200, last_sent_ts=ts(14, 29))
        act, delay = s.decide(ad, ts(14, 29, 30), False)
        self.assertEqual(act, "wait")
        self.assertLessEqual(delay, 30.1)  # 14:30 da uyg'onadi va nofaol bo'ladi

    def test_gated_polls(self):
        self.assertEqual(s.decide(self.ad(), ts(13, 0), True), ("gated", s.GATE_POLL_SEC))

    def test_gate_does_not_matter_outside_window(self):
        self.assertEqual(s.decide(self.ad(), ts(9, 0), True)[0], "outside")

    def test_not_before_floor(self):
        ad = self.ad()
        self.assertEqual(s.decide(ad, ts(13, 0), False, not_before=ts(13, 0, 30))[0], "wait")
        self.assertEqual(s.decide(ad, ts(13, 1), False, not_before=ts(13, 0, 30))[0], "send")

    def test_after_gate_release_interval_is_not_broken(self):
        """Pauzadan keyin oraliq oxirgi yuborishdan hisoblanadi: o'tib ketgan bo'lsa — BIR marta yuboriladi."""
        ad = self.ad(last_sent_ts=ts(12, 40))
        self.assertEqual(s.decide(ad, ts(13, 10), False), ("send", 0.0))
        # yuborilgach yana to'liq interval kutiladi (qarz yuborishlar yo'q)
        ad["last_sent_ts"] = ts(13, 10)
        self.assertEqual(s.decide(ad, ts(13, 10, 1), False)[0], "wait")

    def test_midnight_window(self):
        ad = self.ad(start="22:00", end="02:00")
        self.assertEqual(s.decide(ad, ts(21, 0), False)[0], "outside")
        self.assertEqual(s.decide(ad, ts(23, 0), False)[0], "send")
        self.assertEqual(s.decide(ad, ts(1, 0, day=23), False)[0], "send")
        self.assertEqual(s.decide(ad, ts(2, 0, day=23), False)[0], "outside")


if __name__ == "__main__":
    unittest.main()
