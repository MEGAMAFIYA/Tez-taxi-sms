"""🤖 BOT reklamalari: ko'p reklama, wizard, kunlik taymer, obuna ustuvorligi, tiklanish, parallel himoya."""
import asyncio
import heapq
import itertools
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._stub_telegram import install_stubs
install_stubs()

import bot_ad_schedule as sched  # noqa: E402
import config  # noqa: E402
import storage  # noqa: E402
import telegram_mtproto  # noqa: E402
from handlers import ads, bot_ads  # noqa: E402

TASH = timezone(timedelta(hours=5))
SUBS = {
    111: {"number": 1, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1001},
    222: {"number": 2, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1002},
}
NAMES = {1001: "Davron", 1002: "Sevinch"}


def ts(h, m=0, sec=0, day=22):
    return datetime(2026, 12, day, h, m, sec, tzinfo=TASH).timestamp()


class FloodWaitError(Exception):
    seconds = 9


class ChatWriteForbiddenError(Exception):
    pass


def run(c):
    return asyncio.run(c)


class Clock:
    """Virtual vaqt: bot_ads._now va _sleep shu soatga ulanadi — soatlab kutish bir lahzada o'tadi.
    Bir nechta fon vazifasi to'g'ri ishlashi uchun hodisa-rejalashtiruvchi: har sleep uyg'onish vaqtini
    ro'yxatga oladi, soat esa FAQAT barcha vazifalar bloklanganda eng yaqin uyg'onishga siljiydi."""
    def __init__(self, t):
        self.t = t
        self.waiters = []
        self._seq = itertools.count()

    def now(self):
        return self.t

    async def sleep(self, seconds):
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiters, (self.t + seconds, next(self._seq), fut))
        await fut

    async def _settle(self):
        for _ in range(40):
            await asyncio.sleep(0)

    async def run_until(self, until):
        while True:
            await self._settle()
            self.waiters = [w for w in self.waiters if not w[2].done()]
            heapq.heapify(self.waiters)
            if self.waiters and self.waiters[0][0] <= until:
                wake, _, fut = heapq.heappop(self.waiters)
                self.t = max(self.t, wake)
                fut.set_result(None)
            else:
                self.t = max(self.t, until)
                await self._settle()
                return


class Bot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text, parse_mode=None):
        self.messages.append((chat_id, text))


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(storage._data["ads"]), dict(storage._data["bot_ads"]), storage._data.get("bot_ad"))
        storage._data["ads"], storage._data["bot_ads"], storage._data["bot_ad"] = {}, {}, {}
        self.sent, self.errors = [], {}
        self.dialogs = {1001: [(-1001, "Qarindoshlar", True), (-1002, "Do'stlar", True), (-1009, "Kanal", False)],
                        1002: [(-1003, "Sevinch guruhi", True)], 1: []}

        def make_client(i):
            async def get_dialogs(limit=None):
                if self.dialogs_error:
                    raise self.dialogs_error
                return [types.SimpleNamespace(id=d, name=n, is_group=g) for d, n, g in self.dialogs[i]]
            return types.SimpleNamespace(idx=i, get_dialogs=get_dialogs)
        self.dialogs_error = None
        self.clients = {i: make_client(i) for i in (1001, 1002, 1)}
        self.client_error = None
        self.clock = Clock(ts(12, 0))
        self.app = types.SimpleNamespace(bot=Bot())
        for d in (bot_ads._failures, bot_ads._wait_until, bot_ads._not_before, bot_ads._last_persist,
                  bot_ads._flood_notified):
            d.clear()
        bot_ads._running.clear()
        self._old_gap = bot_ads.SEND_GAP_SEC
        bot_ads.SEND_GAP_SEC = 0

        async def account_client(idx=None):
            if self.client_error:
                raise self.client_error
            return self.clients[int(idx)]

        async def resolve(client, ref):
            return ("entity", client.idx, ref)

        async def inline_send(client, entity, key, chat_id):
            err = self.errors.get((client.idx, chat_id))
            if err:
                raise err
            self.sent.append((client.idx, chat_id, key, self.clock.t))

        async def account_info(idx, timeout=20.0):
            telegram_mtproto._account_info_cache[idx] = {"name": NAMES.get(idx, f"Akkaunt{idx}")}
            return {}
        telegram_mtproto._account_info_cache.clear()
        self._p = [
            patch.object(config, "SUBSCRIBER_ACCOUNTS", SUBS), patch.object(config, "ADMIN_IDS", {1}),
            patch.object(storage, "_save", lambda: None),
            patch.object(ads, "_account_client", account_client),
            patch.object(ads, "_resolve_entity", resolve),
            patch.object(ads, "_inline_send", inline_send),
            patch.object(telegram_mtproto, "accounts", lambda: [
                {"idx": 1, "api_id": "1", "api_hash": "h", "session": "s"},
                {"idx": 2, "api_id": "1", "api_hash": "h", "session": "s"}]),
            patch.object(telegram_mtproto, "primary_index", lambda: 1),
            patch.object(telegram_mtproto, "account_info", account_info),
            patch.object(bot_ads, "_now", self.clock.now),
            patch.object(bot_ads, "_sleep", self.clock.sleep),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        bot_ads.SEND_GAP_SEC = self._old_gap
        for task in list(bot_ads._tasks.values()):
            task.cancel()
        bot_ads._tasks.clear()
        storage._data["ads"], storage._data["bot_ads"], storage._data["bot_ad"] = (
            self._saved[0], self._saved[1], self._saved[2] or {})

    # ---- yordamchilar ----
    def ordinary(self, owner, chat, title="G", paused=False):
        idx = SUBS.get(owner, {}).get("client_idx", 1)
        ad = storage.add_ad(chat, title, "x", 3, owner, account_idx=idx)
        if paused:
            storage.update_ad(ad["id"], paused=True)
        return ad

    def bot_ad(self, idx=1001, targets=((-1001, "A"),), start="12:30", end="14:30", interval=60, **kw):
        return storage.add_bot_ad({
            "account_idx": idx, "text": "<b>Reklama</b>", "interval_sec": interval, "start": start, "end": end,
            "created_by": 1, "targets": [{"chat_id": c, "chat_title": t} for c, t in targets], **kw})

    async def advance(self, until):
        """Fon vazifalari ishlashi uchun virtual vaqtni `until` gacha siljitadi."""
        await self.clock.run_until(until)

    def sends(self, ad_id=None, lo=None, hi=None):
        key = f"bot_{ad_id}" if ad_id else None
        return [t for _, _, k, t in self.sent if (key is None or k == key)
                and (lo is None or t >= lo) and (hi is None or t < hi)]


# ============================================================
# Akkauntlar, guruhlar, obuna ustuvorligi
# ============================================================

class Accounts(Base):
    def test_account_list_is_dynamic(self):
        opts = bot_ads.account_options()
        self.assertEqual([(o["idx"], o["kind"]) for o in opts],
                         [(1, "admin"), (2, "admin"), (1001, "obuna"), (1002, "obuna")])
        with patch.object(config, "SUBSCRIBER_ACCOUNTS",
                          {**SUBS, 333: {"number": 3, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1003}}):
            self.assertEqual(bot_ads.account_options()[-1]["idx"], 1003)  # yangi OBUNA3 kodga tegmasdan paydo bo'ladi

    def test_names_resolved_from_telegram_not_hardcoded(self):
        opts = bot_ads.account_options()
        run(bot_ads._warm_names(opts))
        labels = [bot_ads.option_label(o) for o in opts]
        self.assertIn("Davron (Obuna1)", labels)
        self.assertIn("Sevinch (Obuna2)", labels)

    def test_non_primary_account_1_is_not_listed_as_it_is_unreachable(self):
        with patch.object(telegram_mtproto, "primary_index", lambda: 2):
            self.assertEqual([o["idx"] for o in bot_ads.account_options() if o["kind"] == "admin"], [1])  # asosiy(2) -> 1


class Gate(Base):
    def test_active_ordinary_ad_gates_only_its_own_subscriber(self):
        self.ordinary(111, -1001)                       # obuna1: faol
        self.ordinary(222, -1003, paused=True)          # obuna2: pauzada
        a1, a2 = self.bot_ad(1001), self.bot_ad(1002, targets=((-1003, "C"),))
        self.assertEqual(len(bot_ads.gate_blockers(a1)), 1)
        self.assertEqual(bot_ads.gate_blockers(a2), [])  # Sevinch odatdagidek ishlaydi

    def test_released_when_all_ordinary_ads_paused_or_removed(self):
        o1, o2 = self.ordinary(111, -1001), self.ordinary(111, -1002)
        ad = self.bot_ad(1001)
        self.assertEqual(len(bot_ads.gate_blockers(ad)), 2)
        storage.update_ad(o1["id"], paused=True)
        self.assertEqual(len(bot_ads.gate_blockers(ad)), 1)   # bittasi hali faol — pauza davom etadi
        storage.remove_ad(o2["id"])
        self.assertEqual(bot_ads.gate_blockers(ad), [])

    def test_no_ordinary_ads_means_no_gate(self):
        self.assertEqual(bot_ads.gate_blockers(self.bot_ad(1001)), [])

    def test_admin_account_never_gated(self):
        self.ordinary(999, -1004)  # admin reklamasi faol
        self.assertEqual(bot_ads.gate_blockers(self.bot_ad(1, targets=((-1004, "X"),))), [])

    def test_all_accounts_of_one_subscription_are_covered(self):
        multi = {111: {"number": 1, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1001}}
        with patch.object(config, "SUBSCRIBER_ACCOUNTS", multi):
            self.assertEqual(bot_ads._owner_account_idxs(111), {1001})
            ad = storage.add_ad(-1, "t", "x", 3, 111, account_idx=1001)
            self.assertEqual(len(bot_ads.gate_blockers(self.bot_ad(1001))), 1)
            storage.remove_ad(ad["id"])


# ============================================================
# Yuborish davri
# ============================================================

class Cycle(Base):
    def test_sends_from_own_account_with_own_key(self):
        ad = self.bot_ad(1001, targets=((-1001, "A"), (-1002, "B")), start="00:00", end="23:59")
        self.clock.t = ts(13)
        rep = run(bot_ads.run_cycle(self.app, ad["id"]))
        self.assertEqual([(i, c, k) for i, c, k, _ in self.sent],
                         [(1001, -1001, f"bot_{ad['id']}"), (1001, -1002, f"bot_{ad['id']}")])
        self.assertEqual((len(rep["ok"]), rep["failed"]), (2, []))
        self.assertEqual(storage.get_bot_ad(ad["id"])["last_sent_ts"], self.clock.t)

    def test_outside_window_or_paused_sends_nothing(self):
        ad = self.bot_ad()
        run(bot_ads.run_cycle(self.app, ad["id"]))                    # 12:00 — oynadan tashqari
        self.clock.t = ts(13)
        storage.update_bot_ad(ad["id"], paused=True)
        run(bot_ads.run_cycle(self.app, ad["id"]))
        self.assertEqual(self.sent, [])

    def test_permanent_error_removes_only_that_group(self):
        ad = self.bot_ad(targets=((-1001, "A"), (-1002, "B")))
        self.clock.t = ts(13)
        self.errors[(1001, -1002)] = ChatWriteForbiddenError()
        rep = run(bot_ads.run_cycle(self.app, ad["id"]))
        self.assertEqual(len(rep["ok"]), 1)
        self.assertEqual([t["chat_id"] for t in storage.get_bot_ad(ad["id"])["targets"]], [-1001])
        self.assertTrue(any("chiqarildi" in m for _, m in self.app.bot.messages))

    def test_last_group_removed_autostops_but_keeps_settings(self):
        ad = self.bot_ad()
        self.clock.t = ts(13)
        self.errors[(1001, -1001)] = ChatWriteForbiddenError()
        run(bot_ads.run_cycle(self.app, ad["id"]))
        kept = storage.get_bot_ad(ad["id"])
        self.assertIsNotNone(kept)                       # reklama o'chib ketmaydi
        self.assertTrue(kept["paused"])
        self.assertIn("guruh qolmadi", kept["stop_reason"])

    def test_flood_wait_defers_and_does_not_stop_system(self):
        a1, a2 = self.bot_ad(1001), self.bot_ad(1002, targets=((-1003, "C"),))
        self.clock.t = ts(13)
        self.errors[(1001, -1001)] = FloodWaitError()
        rep1 = run(bot_ads.run_cycle(self.app, a1["id"]))
        rep2 = run(bot_ads.run_cycle(self.app, a2["id"]))
        self.assertEqual(rep1["deferred"], 1)
        self.assertEqual([(i, c) for i, c, _, _ in self.sent], [(1002, -1003)])   # boshqa akkaunt ta'sirlanmadi
        self.assertEqual(len(rep2["ok"]), 1)
        self.assertGreaterEqual(bot_ads._not_before[a1["id"]], self.clock.t + 9)   # FloodWait tugamaguncha kutadi
        self.assertIn(1001, bot_ads._wait_until)

    def test_repeated_unknown_errors_eventually_remove_group(self):
        ad = self.bot_ad()
        self.clock.t = ts(13)
        self.errors[(1001, -1001)] = RuntimeError("net")
        flags = []
        for _ in range(bot_ads.MAX_FAILURES):
            rep = run(bot_ads.run_cycle(self.app, ad["id"]))
            flags.append([p for _, _, p, _ in rep["failed"]])
        self.assertEqual(flags[:-1], [[False]] * (bot_ads.MAX_FAILURES - 1))
        self.assertEqual(flags[-1], [True])

    def test_session_error_does_not_remove_groups(self):
        ad = self.bot_ad()
        self.clock.t = ts(13)
        self.client_error = ads.AdAccountError("Akkaunt ulanmagan")
        rep = run(bot_ads.run_cycle(self.app, ad["id"]))
        self.assertIsNotNone(rep["client_error"])
        self.assertEqual(len(storage.get_bot_ad(ad["id"])["targets"]), 1)
        self.assertGreaterEqual(bot_ads._not_before[ad["id"]], self.clock.t + 60)

    def test_same_ad_never_sent_twice_in_parallel(self):
        ad = self.bot_ad(targets=((-1001, "A"), (-1002, "B")))
        self.clock.t = ts(13)

        async def go():
            return await asyncio.gather(*(bot_ads.run_cycle(self.app, ad["id"]) for _ in range(5)))
        results = run(go())
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(len(self.sent), 2)                         # 2 guruh, har biriga FAQAT bir marta

    def test_different_ads_do_not_block_each_other(self):
        a1 = self.bot_ad(1001, targets=((-1001, "A"),))
        a2 = self.bot_ad(1001, targets=((-1002, "B"),))
        self.clock.t = ts(13)

        async def go():
            return await asyncio.gather(bot_ads.run_cycle(self.app, a1["id"]), bot_ads.run_cycle(self.app, a2["id"]))
        run(go())
        self.assertEqual(sorted(c for _, c, _, _ in self.sent), [-1002, -1001])

    def test_gate_closing_mid_cycle_stops_remaining_sends(self):
        ad = self.bot_ad(targets=((-1001, "A"), (-1002, "B"), (-1003, "C")))
        self.clock.t = ts(13)
        orig = ads._inline_send

        async def send_then_activate(client, entity, key, chat_id):
            await orig(client, entity, key, chat_id)
            if chat_id == -1001:
                self.ordinary(111, -1001)  # obuna reklamasi yoqildi
        with patch.object(ads, "_inline_send", send_then_activate):
            run(bot_ads.run_cycle(self.app, ad["id"]))
        self.assertEqual([c for _, c, _, _ in self.sent], [-1001])

    def test_last_sent_persisted_rarely(self):
        ad = self.bot_ad(start="00:00", end="23:59")
        saves = []
        self.clock.t = ts(13)
        with patch.object(storage, "_save", lambda: saves.append(1)):
            for _ in range(5):
                run(bot_ads.run_cycle(self.app, ad["id"]))
                self.clock.t += 60
            self.assertEqual(len(saves), 1)                       # 5 yuborish — bitta tashqi yozuv
            self.clock.t += bot_ads.PERSIST_EVERY_SEC
            run(bot_ads.run_cycle(self.app, ad["id"]))
            self.assertEqual(len(saves), 2)


# ============================================================
# Taymer (virtual soat): kunlik faollashish, yarim tun, obuna pauzasi, tiklanish
# ============================================================

class Timer(Base):
    def test_daily_activation_and_deactivation(self):
        ad = self.bot_ad(start="12:30", end="14:30", interval=600)

        async def go():
            bot_ads.start(self.app, ad["id"])
            await self.advance(ts(12, 29))
            self.assertEqual(self.sends(), [])                                      # oynadan oldin — jim
            self.assertFalse(storage.get_bot_ad(ad["id"])["window_active"])
            await self.advance(ts(12, 31))
            self.assertTrue(storage.get_bot_ad(ad["id"])["window_active"])          # 12:30 — faollashdi
            await self.advance(ts(14, 31))
            self.assertFalse(storage.get_bot_ad(ad["id"])["window_active"])         # 14:30 — nofaol
            await self.advance(ts(23, 59))
            await self.advance(ts(12, 31, day=23))                                  # ertasi kuni yana
            await self.advance(ts(14, 31, day=23))
        run(go())
        day1 = self.sends(lo=ts(0), hi=ts(0, day=23))
        day2 = self.sends(lo=ts(0, day=23))
        self.assertGreater(len(day1), 5)
        self.assertGreater(len(day2), 5)
        for t in day1 + day2:
            self.assertTrue(12.5 * 3600 <= (t - ts(0, day=22 if t < ts(0, day=23) else 23)) < 14.5 * 3600, t)
        self.assertAlmostEqual(day1[0], ts(12, 30), delta=1)                        # birinchi xabar 12:30 da
        self.assertAlmostEqual(day2[0], ts(12, 30, day=23), delta=1)
        self.assertLess(day1[-1], ts(14, 30))
        for a, b in zip(day1, day1[1:]):
            self.assertAlmostEqual(b - a, 600, delta=1)                             # interval buzilmagan

    def test_midnight_crossing_window(self):
        ad = self.bot_ad(start="22:00", end="02:00", interval=1800)
        self.clock.t = ts(21, 0)

        async def go():
            bot_ads.start(self.app, ad["id"])
            await self.advance(ts(3, 0, day=23))
        run(go())
        times = self.sends()
        self.assertTrue(times)
        self.assertAlmostEqual(times[0], ts(22, 0), delta=1)
        self.assertAlmostEqual(times[-1], ts(1, 30, day=23), delta=1)               # 02:00 dan keyin yuborilmadi
        self.assertTrue(all(ts(22, 0) <= t < ts(2, 0, day=23) for t in times))

    def test_subscription_ad_pauses_and_resumes_bot_ad_without_breaking_interval(self):
        ad = self.bot_ad(1001, start="12:00", end="18:00", interval=600)
        other = self.bot_ad(1002, targets=((-1003, "C"),), start="12:00", end="18:00", interval=600)
        self.clock.t = ts(12, 0)
        ordinary = {}

        async def go():
            bot_ads.start(self.app, ad["id"])
            bot_ads.start(self.app, other["id"])
            await self.advance(ts(13, 0))
            ordinary["ad"] = self.ordinary(111, -1001)                              # obuna1 da oddiy reklama faol
            await self.advance(ts(15, 0))
            storage.update_ad(ordinary["ad"]["id"], paused=True)                    # oddiy reklama tugadi
            await self.advance(ts(16, 0))
        run(go())
        mine = self.sends(ad["id"])
        theirs = self.sends(other["id"])
        paused_window = [t for t in mine if ts(13, 0, 30) <= t < ts(15, 0)]
        self.assertEqual(paused_window, [])                                         # Davron pauzada edi
        self.assertTrue([t for t in mine if t < ts(13, 0, 10)])                     # oldin ishladi
        resumed = [t for t in mine if t >= ts(15, 0)]
        self.assertTrue(resumed)                                                    # avtomatik davom etdi
        self.assertLessEqual(resumed[0] - ts(15, 0), 6)                             # ~ darhol (poll 5s)
        self.assertEqual([b - a for a, b in zip(resumed, resumed[1:])], [600.0] * (len(resumed) - 1))
        # davom etgach "qarz" yuborishlar yo'q: pauza paytidagi barcha oraliqlar bir martada yuborilmadi
        self.assertEqual(sum(1 for t in mine if ts(15, 0) <= t < ts(15, 0, 30)), 1)
        mid = [t for t in theirs if ts(13, 0, 30) <= t < ts(15, 0)]
        self.assertEqual(len(mid), 11)                                              # Sevinch to'xtamadi: 13:10 … 14:50, har 10 daq
        self.assertEqual([b - a for a, b in zip(mid, mid[1:])], [600.0] * 10)

    def test_ordinary_ad_deleted_also_releases_bot_ad(self):
        ordinary = self.ordinary(111, -1001)
        ad = self.bot_ad(1001, start="00:00", end="23:59", interval=300)
        self.clock.t = ts(10, 0)

        async def go():
            bot_ads.start(self.app, ad["id"])
            await self.advance(ts(11, 0))
            self.assertEqual(self.sends(), [])
            storage.remove_ad(ordinary["id"])
            await self.advance(ts(11, 30))
        run(go())
        self.assertTrue(self.sends(lo=ts(11, 0)))

    def test_manual_pause_stops_task_and_resume_restarts(self):
        ad = self.bot_ad(start="00:00", end="23:59", interval=300)
        self.clock.t = ts(10, 0)

        async def go():
            bot_ads.start(self.app, ad["id"])
            await self.advance(ts(10, 20))
            bot_ads.pause_ad(ad["id"])
            self.assertNotIn(ad["id"], bot_ads._tasks)
            n = len(self.sent)
            await self.advance(ts(11, 0))
            self.assertEqual(len(self.sent), n)                                     # pauzada yuborilmaydi
            bot_ads.resume_ad(self.app, ad["id"])
            await self.advance(ts(11, 10))
        run(go())
        self.assertTrue(self.sends(lo=ts(11, 0)))

    def test_delete_stops_task_and_keeps_others(self):
        a1 = self.bot_ad(1001, start="00:00", end="23:59", interval=300)
        a2 = self.bot_ad(1002, targets=((-1003, "C"),), start="00:00", end="23:59", interval=300)
        self.clock.t = ts(10, 0)

        async def go():
            bot_ads.start(self.app, a1["id"])
            bot_ads.start(self.app, a2["id"])
            await self.advance(ts(10, 30))
            task = bot_ads._tasks[a1["id"]]
            self.assertTrue(bot_ads.delete_ad(a1["id"]))
            await asyncio.sleep(0)
            self.assertTrue(task.cancelled() or task.done())
            self.assertNotIn(a1["id"], bot_ads._tasks)
            n1 = len(self.sends(a1["id"]))
            await self.advance(ts(12, 0))
            self.assertEqual(len(self.sends(a1["id"])), n1)                         # o'chirilgan boshqa yubormaydi
        run(go())
        self.assertIsNone(storage.get_bot_ad(a1["id"]))
        self.assertIsNotNone(storage.get_bot_ad(a2["id"]))
        self.assertGreater(len(self.sends(a2["id"], lo=ts(10, 40))), 3)            # ikkinchisi davom etadi

    def test_loop_survives_unexpected_error(self):
        ad = self.bot_ad(start="00:00", end="23:59", interval=300)
        self.clock.t = ts(10, 0)
        calls = {"n": 0}
        orig = bot_ads.run_cycle

        async def flaky(app, ad_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("kutilmagan")
            return await orig(app, ad_id)

        async def go():
            with patch.object(bot_ads, "run_cycle", flaky):
                bot_ads.start(self.app, ad["id"])
                await self.advance(ts(10, 30))
        run(go())
        self.assertTrue(self.sends())                                               # xatodan keyin ham ishladi

    def test_restart_restores_schedule_from_persistent_storage(self):
        a_run = self.bot_ad(1001, start="00:00", end="23:59", interval=300, last_sent_ts=ts(9, 50))
        a_paused = self.bot_ad(1002, targets=((-1003, "C"),), start="00:00", end="23:59", interval=300, paused=True)
        snapshot = storage._snapshot()                                              # Render qayta ishga tushishi
        storage._data["bot_ads"] = {}
        with patch.object(config, "persist_read", lambda *a, **k: (snapshot, "test")):
            storage._data = storage._load()
        self.assertEqual({a["id"] for a in storage.get_bot_ads()}, {a_run["id"], a_paused["id"]})
        self.clock.t = ts(10, 0)

        async def go():
            bot_ads.reschedule(self.app)
            self.assertEqual(set(bot_ads._tasks), {a_run["id"]})                    # pauzadagi tiklanmaydi
            await self.advance(ts(10, 5))
        run(go())
        first = self.sends(a_run["id"])[0]
        self.assertGreaterEqual(first, ts(10, 0) + 1)                               # qayta ishga tushgach darhol yog'ilib ketmaydi
        self.assertLessEqual(first, ts(10, 0) + bot_ads.RESTART_FIRST_DELAY_SEC + 1)
        self.assertEqual(self.sends(a_paused["id"]), [])


# ============================================================
# Saqlash va eski ma'lumotlarni ko'chirish
# ============================================================

class Persistence(Base):
    def test_roundtrip_keeps_all_fields_and_multiple_ads(self):
        a = self.bot_ad(1001, last_sent_ts=123.0)
        b = self.bot_ad(1002, targets=((-5, "Z"),), start="22:00", end="02:00")
        raw = storage._snapshot()
        with patch.object(config, "persist_read", lambda *a_, **k: (raw, "test")):
            loaded = storage._load()
        got = loaded["bot_ads"]
        self.assertEqual(set(got), {a["id"], b["id"]})
        for key in ("id", "account_idx", "text", "interval_sec", "start", "end", "paused", "window_active",
                    "last_sent_ts", "targets"):
            self.assertIn(key, got[a["id"]])
        self.assertEqual((got[b["id"]]["start"], got[b["id"]]["end"]), ("22:00", "02:00"))

    def test_no_artificial_ad_limit(self):
        for i in range(storage.MAX_ADS + 30):
            self.bot_ad(1001, targets=((-i - 1, f"G{i}"),))
        self.assertEqual(len(storage.get_bot_ads()), storage.MAX_ADS + 30)

    def test_update_of_removed_ad_does_not_resurrect_it(self):
        ad = self.bot_ad()
        storage.remove_bot_ad(ad["id"])
        self.assertIsNone(storage.update_bot_ad(ad["id"], last_sent_ts=5.0))
        self.assertEqual(storage.get_bot_ads(), [])

    def test_legacy_single_campaign_migrated_without_data_loss(self):
        legacy = {"bot_ad": {"id": "old1", "text": "<b>Eski</b>", "interval_min": 3, "interval_sec": None,
                             "created_by": 1, "created_ts": 5.0,
                             "targets": [{"owner": 111, "account_idx": 1001, "chat_id": -1, "chat_title": "A"},
                                         {"owner": 111, "account_idx": 1001, "chat_id": -2, "chat_title": "B"},
                                         {"owner": 222, "account_idx": 1002, "chat_id": -3, "chat_title": "C"}]},
                  "ads": {}, "group_jobs": {}, "group_settings": {}, "render_pending_deploys": []}
        with patch.object(config, "persist_read", lambda *a, **k: (json.dumps(legacy), "test")):
            data = storage._load()
        self.assertEqual(data["bot_ad"], {})
        migrated = sorted(data["bot_ads"].values(), key=lambda r: r["account_idx"])
        self.assertEqual([(m["account_idx"], [t["chat_id"] for t in m["targets"]]) for m in migrated],
                         [(1001, [-1, -2]), (1002, [-3])])
        for m in migrated:
            self.assertEqual((m["text"], m["interval_sec"], m["paused"]), ("<b>Eski</b>", 180, False))
            self.assertTrue(sched.valid_window(m["start"], m["end"]))
        with patch.object(config, "persist_read", lambda *a, **k: (json.dumps(data), "test")):
            again = storage._load()                                                 # ikkinchi yuklash takrorlamaydi
        self.assertEqual(len(again["bot_ads"]), 2)

    def test_corrupt_legacy_record_does_not_break_loading(self):
        broken = {"bot_ad": {"id": "x", "targets": [{"oops": 1}]}, "ads": {}}
        with patch.object(config, "persist_read", lambda *a, **k: (json.dumps(broken), "test")):
            data = storage._load()
        self.assertEqual(data["bot_ads"], {})
        self.assertEqual(data["bot_ad"]["id"], "x")                                 # eski yozuv yo'qolmaydi


# ============================================================
# /developer oqimi (UI): yaratish, bir nechta, tahrirlash, o'chirish, bekor/orqaga
# ============================================================

class Flow(Base):
    def setUp(self):
        super().setUp()
        import handlers
        self.screens = []

        async def edit_menu(context, text, keyboard):
            self.screens.append((text, keyboard))

        async def safe_edit(query, text, reply_markup=None, parse_mode=None):
            self.screens.append((text, reply_markup))
        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._edit_menu, fake_dev._safe_edit_query = edit_menu, safe_edit
        self._old = (sys.modules.get("handlers.developer"), getattr(handlers, "developer", None))
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev
        async def check_group(raw, account_idx=None):
            if "bad" in raw:
                return None, "Akkaunt bu guruhni topa olmadi"
            return types.SimpleNamespace(id=int(raw), title=f"Guruh {raw}"), None
        self._cg = patch.object(ads, "check_group", check_group)
        self._cg.start()
        self.ctx = types.SimpleNamespace(user_data={}, application=self.app)
        self.q = types.SimpleNamespace(message=types.SimpleNamespace(chat_id=1, message_id=2))
        self.admin = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1))

    def tearDown(self):
        import handlers
        self._cg.stop()
        old, old_attr = self._old
        if old is None:
            sys.modules.pop("handlers.developer", None)
        else:
            sys.modules["handlers.developer"] = old
        if old_attr is None:
            if hasattr(handlers, "developer"):
                del handlers.developer
        else:
            handlers.developer = old_attr
        super().tearDown()

    def cb(self, action, *args, update=None):
        parts = ["dev", action, *map(str, args)]
        return run(self._cb(action, parts, update or self.admin))

    async def _cb(self, action, parts, update):
        r = await bot_ads.handle_dev_callback(action, parts, update, self.ctx, self.q, "MENU", "TEXT")
        await asyncio.sleep(0)
        for t in list(bot_ads._tasks.values()):   # fon vazifalarini keyingi chaqiruvlarda qoldirmaymiz
            t.cancel()
        bot_ads._tasks.clear()
        return r

    def say(self, text, html=None, update=None):
        m = types.SimpleNamespace(text=text, text_html=html or text)
        u = types.SimpleNamespace(message=m, effective_user=(update or self.admin).effective_user)
        return run(bot_ads.handle_dev_text(self.ctx.user_data["dev_action"], u, self.ctx, "MENU", "TEXT"))

    def buttons(self):
        kb = self.screens[-1][1]
        return [b.callback_data for row in kb.inline_keyboard for b in row] if kb else []

    def labels(self):
        kb = self.screens[-1][1]
        return [b.text for row in kb.inline_keyboard for b in row] if kb else []

    def create(self, idx=1001, text="Salom", interval="60", window="12:30 - 14:30", groups=("-1001",)):
        self.cb("botnew")
        self.cb("botacc", idx)
        self.say(text, html=f"<b>{text}</b>")
        self.say(interval)
        self.say(window)
        self.cb("botgadd")
        self.say("\n".join(groups))
        self.cb("botgdone")
        self.cb("botok")
        return storage.get_bot_ads()[-1]

    def test_full_creation_flow_with_every_step(self):
        self.ordinary(111, -1001, "Guruh A")
        self.ordinary(222, -1003, "Guruh C")
        self.assertEqual(self.cb("botads"), "MENU")
        self.assertIn("dev:botnew", self.buttons())
        # 1-bosqich: akkauntlar ro'yxati dinamik, ismlar Telegramdan
        self.assertEqual(self.cb("botnew"), "MENU")
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "account")
        text, _ = self.screens[-1]
        self.assertIn("dev:botacc:1001", self.buttons())
        self.assertIn("dev:botacc:1002", self.buttons())
        self.assertTrue(any("Davron" in l for l in self.labels()))
        self.assertTrue(any("Sevinch" in l for l in self.labels()))
        self.assertEqual(self.cb("botacc", 1001), "TEXT")                           # 2-bosqich: matn
        self.assertEqual(self.say("Salom", html="<b>Salom</b>"), "TEXT")           # 3-bosqich: interval
        self.assertEqual(self.say("0"), "TEXT")                                     # nol qabul qilinmaydi
        self.assertIn("noto'g'ri", self.screens[-1][0])
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "interval")
        self.assertEqual(self.say("abc"), "TEXT")
        self.assertEqual(self.say("60"), "TEXT")                                    # 4-bosqich: vaqt
        self.assertEqual(self.say("25:00 - 14:30"), "TEXT")                         # noto'g'ri vaqt
        self.assertEqual(self.say("12:30 - 12:30"), "TEXT")
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "window")
        self.assertEqual(self.say("12:30 - 14:30"), "MENU")                         # 5-bosqich: guruhlar (avto olinmaydi)
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "groups")
        self.assertIn("Hali guruh qo'shilmagan", self.screens[-1][0])
        self.assertNotIn("dev:botgdone", self.buttons())                            # guruhsiz davom etib bo'lmaydi
        self.assertEqual(self.cb("botgdone"), "MENU")
        self.assertIn("Kamida bitta guruh", self.screens[-1][0])
        self.assertEqual(self.cb("botgadd"), "TEXT")
        self.assertEqual(self.say("bad-ref"), "MENU")                               # xato: ro'yxat bo'sh qoladi
        self.assertIn("topa olmadi", self.screens[-1][0])
        self.cb("botgadd")
        self.say("1259373999")
        screen = self.screens[-1][0]
        for must in ("Guruh 1259373999", "1259373999", "Ak:", "Davron"):            # Nomi · ID · Ak
            self.assertIn(must, screen)
        self.assertEqual(self.cb("botgdone"), "MENU")                               # 6-bosqich: tasdiqlash
        text = self.screens[-1][0]
        for must in ("Davron", "Salom", "60 soniyada", "12:30", "14:30", "Guruh 1259373999", "dev:botok"):
            self.assertIn(must, text + " ".join(self.buttons()))
        self.assertEqual(storage.get_bot_ads(), [])                                 # tasdiqlanmaguncha SAQLANMAYDI
        self.cb("botok")
        (ad,) = storage.get_bot_ads()
        self.assertEqual((ad["account_idx"], ad["text"], ad["interval_sec"], ad["start"], ad["end"]),
                         (1001, "<b>Salom</b>", 60, "12:30", "14:30"))
        self.assertEqual(ad["targets"], [{"chat_id": 1259373999, "chat_title": "Guruh 1259373999"}])
        self.assertFalse(ad["paused"])
        self.assertEqual(ad["last_sent_ts"], 0.0)
        self.assertNotIn("dev_action", self.ctx.user_data)

    def test_unknown_account_rejected_and_groups_never_taken_from_ordinary_ads(self):
        self.ordinary(111, -1001, "Oddiy reklama guruhi")                          # avtomatik olinmasligi kerak
        self.cb("botnew")
        self.cb("botacc", 424242)
        self.assertIn("Noto'g'ri akkaunt", self.screens[-1][0])
        self.cb("botacc", 1001)
        self.say("x")
        self.say("60")
        self.say("12:30 - 14:30")
        self.assertIn("Hali guruh qo'shilmagan", self.screens[-1][0])
        self.assertEqual(self.ctx.user_data["dev_action"]["values"]["targets"], [])
        self.assertEqual(storage.get_bot_ads(), [])

    def test_confirm_requires_at_least_one_group(self):
        err = bot_ads._validate_values({"account_idx": 1001, "text": "x", "interval_sec": 60,
                                        "start": "12:30", "end": "14:30", "targets": []})
        self.assertIn("guruh", err)

    def test_group_list_add_pick_remove_in_wizard_and_ordinary_ads_untouched(self):
        ordinary = self.ordinary(111, -1001, "Oddiy")
        self.cb("botnew")
        self.cb("botacc", 1001)
        self.say("x")
        self.say("60")
        self.say("12:30 - 14:30")
        # akkaunt guruhlaridan tanlash (kanallar ko'rsatilmaydi)
        self.cb("botgpick", 0)
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "groups_pick")
        self.assertIn("dev:botgsel:-1001", self.buttons())
        self.assertIn("dev:botgsel:-1002", self.buttons())
        self.assertNotIn("dev:botgsel:-1009", self.buttons())
        self.cb("botgsel", -1001)
        self.cb("botgsel", -1002)
        self.assertTrue(any(l.startswith("✅ Qarindoshlar") for l in self.labels()))
        self.cb("botgsel", -1002)                                                   # yana bosilsa — olib tashlanadi
        self.assertTrue(any(l.startswith("➕ Do'stlar") for l in self.labels()))
        self.cb("botback")                                                          # guruhlar ro'yxatiga qaytish
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "groups")
        self.assertIn("Qarindoshlar", self.screens[-1][0])
        self.assertIn("-1001", self.screens[-1][0])
        # ko'p qatorli qo'shish: dublikat va xato e'tibordan chetda
        self.cb("botgadd")
        self.say("-1001\n555\nbad\n555")
        self.assertEqual([t["chat_id"] for t in self.ctx.user_data["dev_action"]["values"]["targets"]], [-1001, 555])
        # olib tashlash
        self.cb("botgrm", 555)
        self.assertEqual([t["chat_id"] for t in self.ctx.user_data["dev_action"]["values"]["targets"]], [-1001])
        self.cb("botgdone")
        self.cb("botok")
        (ad,) = storage.get_bot_ads()
        self.assertEqual([t["chat_title"] for t in ad["targets"]], ["Qarindoshlar"])
        self.assertIsNotNone(storage.get_ad(ordinary["id"]))                        # oddiy reklama o'zgarmadi

    def test_group_edit_on_existing_ad_saves_immediately_and_only_for_that_ad(self):
        self.ordinary(111, -1001, "Oddiy")
        a = self.create(1001, groups=("-1001",))
        b = self.create(1001, groups=("-1001", "-1002"))
        self.cb("botef", a["id"], "groups")
        self.assertEqual(self.ctx.user_data["dev_action"]["single"], "groups")
        self.cb("botgadd")
        self.say("777")
        self.assertEqual([t["chat_id"] for t in storage.get_bot_ad(a["id"])["targets"]], [-1001, 777])   # darhol saqlandi
        self.cb("botgrm", -1001)
        self.assertEqual([t["chat_id"] for t in storage.get_bot_ad(a["id"])["targets"]], [777])
        self.assertEqual([t["chat_id"] for t in storage.get_bot_ad(b["id"])["targets"]], [-1001, -1002])  # boshqasi o'zgarmadi
        self.assertEqual(len(storage.get_ads()), 1)                                 # oddiy reklama o'chmadi
        self.assertEqual(storage.get_ads()[0]["chat_id"], -1001)
        self.cb("botgdone")
        self.assertIn("Guruhlar yangilandi", self.screens[-1][0])
        self.assertNotIn("dev_action", self.ctx.user_data)

    def test_group_pick_errors_are_reported_not_raised(self):
        self.cb("botnew")
        self.cb("botacc", 1001)
        self.say("x")
        self.say("60")
        self.say("12:30 - 14:30")
        self.dialogs_error = RuntimeError("tarmoq")
        self.cb("botgpick", 0)
        self.assertIn("olib bo'lmadi", self.screens[-1][0])
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "groups")

    def test_group_list_pagination_within_telegram_limits(self):
        self.cb("botnew")
        self.cb("botacc", 1001)
        self.say("x")
        self.say("60")
        self.say("12:30 - 14:30")
        self.cb("botgadd")
        self.say("\n".join(str(1000 + i) for i in range(bot_ads.MAX_REFS_PER_MESSAGE)))
        for _ in range(2):
            self.assertLessEqual(len(self.buttons()), 100)
            self.assertLessEqual(len(self.screens[-1][0]), 4096)
            self.cb("botgpg", 1)
        self.assertEqual(len(self.ctx.user_data["dev_action"]["values"]["targets"]), bot_ads.MAX_REFS_PER_MESSAGE)

    def test_confirm_without_session_or_replayed_confirm_creates_nothing(self):
        self.cb("botok")
        self.assertIn("Sessiya topilmadi", self.screens[-1][0])
        self.ordinary(111, -1001)
        self.create()
        self.assertEqual(len(storage.get_bot_ads()), 1)
        self.cb("botok")                                                            # qayta bosish ikkinchi reklama yaratmaydi
        self.assertEqual(len(storage.get_bot_ads()), 1)

    def test_back_and_cancel_buttons(self):
        self.ordinary(111, -1001)
        self.cb("botnew")
        self.cb("botacc", 1001)                                                     # matn bosqichi
        self.assertIn("dev:botback", self.buttons())
        self.cb("botback")
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "account")
        self.cb("botacc", 1001)
        self.say("Matn")
        self.say("30")                                                              # vaqt bosqichi
        self.cb("botback")
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "interval")
        self.cb("botback")
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "text")
        self.assertIn("dev:botads", self.buttons())                                 # ❌ Bekor qilish
        self.cb("botads")                                                           # bekor: hech narsa saqlanmaydi, holat tozalanadi
        self.assertEqual(storage.get_bot_ads(), [])
        self.assertNotIn("dev_action", self.ctx.user_data)

    def test_interval_preset_buttons(self):
        self.ordinary(111, -1001)
        self.cb("botnew")
        self.cb("botacc", 1001)
        self.say("x")
        self.assertIn("dev:botint:60", self.buttons())
        self.cb("botint", 60)
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "window")
        self.cb("botint", 60)                                                       # noto'g'ri bosqichda e'tiborsiz
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "window")

    def test_multiple_ads_independent_edit_and_delete(self):
        self.ordinary(111, -1001, "A")
        self.ordinary(222, -1003, "C")
        a = self.create(1001, "Birinchi", "60", "12:30 - 14:30")
        b = self.create(1002, "Ikkinchi", "120", "22:00 - 02:00", groups=("-1003",))
        c = self.create(1001, "Uchinchi", "30", "09:00 - 10:00")                    # bir akkauntga yana
        self.assertEqual(len(storage.get_bot_ads()), 3)
        self.assertEqual(len({a["id"], b["id"], c["id"]}), 3)
        # alohida maydonlarni tahrirlash
        self.cb("botef", b["id"], "interval")
        self.say("90")
        self.cb("botef", b["id"], "window")
        self.say("23:00 - 01:00")
        self.cb("botef", b["id"], "text")
        self.say("Yangi", html="<i>Yangi</i>")
        b2 = storage.get_bot_ad(b["id"])
        self.assertEqual((b2["interval_sec"], b2["start"], b2["end"], b2["text"]), (90, "23:00", "01:00", "<i>Yangi</i>"))
        self.assertEqual(storage.get_bot_ad(a["id"])["interval_sec"], 60)           # boshqalar o'zgarmadi
        self.assertEqual(storage.get_bot_ad(c["id"])["start"], "09:00")
        # xato tahrir saqlanmaydi
        self.cb("botef", a["id"], "window")
        self.say("12:30 - 99:99")
        self.assertEqual(storage.get_bot_ad(a["id"])["end"], "14:30")
        self.cb("botads")                                                           # tahrirni bekor qilish
        # akkauntni o'zgartirish guruhlarni ham yangilaydi
        self.cb("botef", a["id"], "account")
        self.cb("botacc", 1002)
        a2 = storage.get_bot_ad(a["id"])
        self.assertEqual((a2["account_idx"], [t["chat_id"] for t in a2["targets"]]), (1002, [-1001]))  # guruhlar o'zgarmaydi
        # o'chirish — boshqalarga ta'sir qilmaydi
        self.cb("botdel", b["id"])
        self.assertIn(f"dev:botdelyes:{b['id']}", self.buttons())
        self.assertIsNotNone(storage.get_bot_ad(b["id"]))                           # tasdiqlanmaguncha o'chmaydi
        self.cb("botdelyes", b["id"])
        self.assertIsNone(storage.get_bot_ad(b["id"]))
        self.assertEqual({x["id"] for x in storage.get_bot_ads()}, {a["id"], c["id"]})

    def test_edit_all_with_keep_button_changes_only_chosen_parts(self):
        self.ordinary(111, -1001)
        a = self.create(1001, "Salom", "60", "12:30 - 14:30")
        self.cb("botall", a["id"])
        self.cb("botkeep")                                                          # akkaunt qoladi
        self.cb("botkeep")                                                          # matn qoladi
        self.say("45")                                                              # interval o'zgardi
        self.cb("botkeep")                                                          # vaqt qoladi
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "groups")
        self.cb("botgdone")                                                         # guruhlar o'zgarmaydi
        self.assertEqual(self.ctx.user_data["dev_action"]["step"], "confirm")
        self.cb("botok")
        got = storage.get_bot_ad(a["id"])
        self.assertEqual((got["interval_sec"], got["text"], got["start"], got["end"], got["account_idx"]),
                         (45, "<b>Salom</b>", "12:30", "14:30", 1001))
        self.assertEqual([t["chat_id"] for t in got["targets"]], [-1001])
        self.assertEqual(len(storage.get_bot_ads()), 1)                             # yangi nusxa yaratilmadi

    def test_edit_preserves_last_sent_so_interval_is_not_reset(self):
        self.ordinary(111, -1001)
        a = self.create()
        storage.update_bot_ad(a["id"], last_sent_ts=ts(13, 0))
        self.cb("botef", a["id"], "text")
        self.say("Boshqa matn")
        self.assertEqual(storage.get_bot_ad(a["id"])["last_sent_ts"], ts(13, 0))

    def test_pause_resume_buttons_and_status(self):
        self.ordinary(111, -1001)
        a = self.create()
        self.cb("botpause", a["id"])
        self.assertTrue(storage.get_bot_ad(a["id"])["paused"])
        self.assertIn("Qo'lda to'xtatilgan", self.screens[-1][0])
        self.assertIn(f"dev:botplay:{a['id']}", self.buttons())
        self.cb("botplay", a["id"])
        self.assertFalse(storage.get_bot_ad(a["id"])["paused"])

    def test_status_shows_gate_window_and_manual_pause(self):
        self.ordinary(111, -1001)
        a = self.create()
        self.assertIn("Kutmoqda", bot_ads.status_of(storage.get_bot_ad(a["id"])))   # 12:00 < 12:30
        self.clock.t = ts(13)
        self.assertIn("obunaning oddiy reklamasi faol", bot_ads.status_of(storage.get_bot_ad(a["id"])))
        storage.update_ad(storage.get_ads()[0]["id"], paused=True)
        self.assertEqual(bot_ads.status_of(storage.get_bot_ad(a["id"])), "▶️ Yuborilmoqda")

    def test_missing_ad_is_handled(self):
        for action in ("botview", "botpause", "botplay", "botedit", "botdel", "botdelyes"):
            self.cb(action, "yoq")
            self.assertIn("topilmadi", self.screens[-1][0], action)
        self.cb("botef", "yoq", "text")
        self.assertIn("topilmadi", self.screens[-1][0])

    def test_non_admin_cannot_use_any_action(self):
        self.ordinary(111, -1001)
        a = self.create()
        stranger = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=777))
        for action in ("botads", "botnew", "botview", "botdelyes", "botpause", "botok"):
            r = self.cb(action, a["id"], update=stranger)
            self.assertEqual(r, "MENU")
            self.assertIn("Ruxsat yo'q", self.screens[-1][0])
        self.assertIsNotNone(storage.get_bot_ad(a["id"]))
        self.assertFalse(storage.get_bot_ad(a["id"])["paused"])
        self.ctx.user_data["dev_action"] = {"type": "bot_wiz", "step": "text", "mode": "new", "ad_id": None,
                                            "single": None, "values": {}}
        m = types.SimpleNamespace(text="hack", text_html="hack")
        u = types.SimpleNamespace(message=m, effective_user=stranger.effective_user)
        run(bot_ads.handle_dev_text(self.ctx.user_data["dev_action"], u, self.ctx, "MENU", "TEXT"))
        self.assertNotIn("dev_action", self.ctx.user_data)

    def test_subscribers_cannot_reach_bot_ads_via_subscriber_conversation_pattern(self):
        import re
        pattern = re.compile(r"^dev:(?:ads.*|menu)$")  # bot.py > build_subscriber_ads_conv
        for action in bot_ads.ACTIONS:
            self.assertIsNone(pattern.match(f"dev:{action}:abc"), action)

    def test_list_pagination_keeps_keyboard_within_telegram_limits(self):
        for i in range(bot_ads.PAGE_SIZE * 3 + 2):
            self.bot_ad(1001, targets=((-i - 1, f"G{i}"),))
        self.cb("botads")
        total = len(storage.get_bot_ads())
        pages = -(-total // bot_ads.PAGE_SIZE)
        seen = set()
        for page in range(pages):
            self.cb("botads", page)
            btns = self.buttons()
            self.assertLessEqual(len(btns), 100)
            seen |= {b.split(":")[2] for b in btns if b.startswith("dev:botview:")}
            self.assertLessEqual(len(self.screens[-1][0]), 4096)
        self.assertEqual(len(seen), total)                                          # hammasiga yetib boriladi

    def test_created_ad_actually_starts_timer_task(self):
        self.ordinary(111, -1001)
        self.cb("botnew")
        self.cb("botacc", 1001)
        self.say("Salom")
        self.say("60")
        self.say("12:30 - 14:30")
        self.cb("botgadd")
        self.say("-1001")
        self.cb("botgdone")

        async def go():
            await bot_ads.handle_dev_callback("botok", ["dev", "botok"], self.admin, self.ctx, self.q, "MENU", "TEXT")
            ad = storage.get_bot_ads()[0]
            alive = ad["id"] in bot_ads._tasks and not bot_ads._tasks[ad["id"]].done()
            for t in bot_ads._tasks.values():
                t.cancel()
            return alive
        self.assertTrue(run(go()))


# ============================================================
# Inline: har BOT reklamasi faqat o'z akkauntiga beriladi
# ============================================================

class Inline(Base):
    def test_inline_query_serves_each_ad_only_to_its_own_account(self):
        a1 = self.bot_ad(1001)
        a2 = self.bot_ad(1002, targets=((-3, "C"),))
        answers = []

        async def answer(results, **kw):
            answers.append(results)

        def upd(uid, ad_id):
            return types.SimpleNamespace(inline_query=types.SimpleNamespace(
                query=f"ad:bot_{ad_id}", from_user=types.SimpleNamespace(id=uid), answer=answer))
        ads._session_users[555], ads._session_users[666] = 1001, 1002
        try:
            run(ads.on_inline_ad_query(upd(555, a1["id"]), None))     # Davron o'z reklamasini oladi
            run(ads.on_inline_ad_query(upd(555, a2["id"]), None))     # boshqa akkaunt reklamasini — yo'q
            run(ads.on_inline_ad_query(upd(666, a2["id"]), None))
            run(ads.on_inline_ad_query(upd(777, a1["id"]), None))     # noma'lum odam — yo'q
            run(ads.on_inline_ad_query(upd(555, "yoq"), None))        # mavjud bo'lmagan reklama — yo'q
        finally:
            ads._session_users.pop(555, None)
            ads._session_users.pop(666, None)
        self.assertEqual([len(a) for a in answers], [1, 0, 1, 0, 0])


if __name__ == "__main__":
    unittest.main()
