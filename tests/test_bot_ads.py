"""🤖 BOT reklamasi: obunachilar guruhlariga, har biri o'z akkaunti nomidan."""
import asyncio
import os
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._stub_telegram import install_stubs
install_stubs()

import config  # noqa: E402
import storage  # noqa: E402
from handlers import ads, bot_ads  # noqa: E402

SUBS = {
    111: {"number": 1, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1001},
    222: {"number": 2, "api_id": "1", "api_hash": "h", "session": "s", "client_idx": 1002},
}


class FloodWaitError(Exception):
    seconds = 9


class ChatWriteForbiddenError(Exception):
    pass


def run(c):
    return asyncio.run(c)


class Entity:
    def __init__(self, username=None, title="G", left=False):
        self.username, self.title, self.left = username, title, left


class Client:
    def __init__(self, idx, admin_for=(), entities=None):
        self.idx, self.admin_for, self.entities = idx, set(admin_for), entities or {}

    async def get_permissions(self, entity, who):
        return types.SimpleNamespace(is_admin=entity in self.admin_for, is_creator=False)


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(storage._data["ads"]), storage._data.get("bot_ad"))
        storage._data["ads"] = {}
        storage._data["bot_ad"] = {}
        self.sent, self.errors = [], {}
        self.clients = {1001: Client(1001), 1002: Client(1002)}
        bot_ads._failures.clear()
        bot_ads._wait_until.clear()
        bot_ads.SEND_GAP_SEC = 0

        async def account_client(idx=None):
            return self.clients[int(idx)]

        async def resolve(client, ref):
            return ("entity", client.idx, ref)

        async def inline_send(client, entity, key, chat_id):
            err = self.errors.get((client.idx, chat_id))
            if err:
                raise err
            self.sent.append((client.idx, chat_id, key))
        self._p = [
            patch.object(config, "SUBSCRIBER_ACCOUNTS", SUBS), patch.object(config, "ADMIN_IDS", {1}),
            patch.object(storage, "_save", lambda: None),
            patch.object(ads, "_account_client", account_client),
            patch.object(ads, "_resolve_entity", resolve),
            patch.object(ads, "_inline_send", inline_send),
        ]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        storage._data["ads"], storage._data["bot_ad"] = self._saved[0], self._saved[1] or {}

    def add(self, owner, chat, title="G", paused=False):
        idx = SUBS.get(owner, {}).get("client_idx", 1)
        ad = storage.add_ad(chat, title, "x", 3, owner, account_idx=idx)
        if paused:
            storage.update_ad(ad["id"], paused=True)
        return ad


class Targets(Base):
    def test_only_subscriber_ads_paused_included_deduped(self):
        self.add(111, -1001, "A")
        self.add(111, -1001, "A dup")
        self.add(111, -1002, "B", paused=True)
        self.add(222, -1003, "C")
        self.add(999, -1004, "Admin guruhi")  # obunachi emas
        per = bot_ads.subscriber_ads()
        self.assertEqual(sorted(per), [111, 222])
        t = bot_ads.build_targets(per)
        self.assertEqual([(x["owner"], x["account_idx"], x["chat_id"]) for x in t],
                         [(111, 1001, -1001), (111, 1001, -1002), (222, 1002, -1003)])
        # reklamaning o'zi tegilmaydi: pauzada qoladi
        self.assertTrue(any(a["paused"] for a in storage.get_ads()))
        self.assertIn("o'z holicha qoladi", bot_ads.groups_report(per, {}))

    def test_report_shows_admin_rights_per_subscriber(self):
        a1 = self.add(111, -1001, "A")
        a2 = self.add(111, -1002, "B")
        a3 = self.add(222, -1003, "C")
        e_admin, e_plain = Entity("guruh_a"), Entity("guruh_b")
        self.clients[1001] = Client(1001, admin_for=[e_admin])

        async def find(client, ref):
            return {-1001: e_admin, -1002: e_plain, -1003: None}[ref]
        with patch.object(ads, "_find_entity", find):
            per = bot_ads.subscriber_ads()
            info = run(bot_ads.inspect_groups(per))
        text = bot_ads.groups_report(per, info)
        self.assertIn("Obuna1", text)
        self.assertIn("Obuna2", text)
        self.assertIn("@guruh_a", text)
        self.assertIn("admin huquqi bor", text)
        self.assertIn("admin huquqi yo'q", text)
        self.assertIn("a'zo emas", text)
        self.assertEqual((info[a1["id"]]["admin"], info[a2["id"]]["admin"], info[a3["id"]]["member"]),
                         (True, False, False))


class Cycle(Base):
    def camp(self):
        self.add(111, -1001, "A")
        self.add(111, -1002, "B")
        self.add(222, -1003, "C")
        return {"id": "c1", "text": "t", "interval_min": 3, "created_by": 1,
                "targets": bot_ads.build_targets(bot_ads.subscriber_ads())}

    def test_each_subscriber_sends_from_own_account(self):
        rep = run(bot_ads.run_cycle(None, self.camp()))
        self.assertTrue(all(key == "bot_c1" for _, _, key in self.sent))
        self.assertEqual(sorted((i, c) for i, c, _ in self.sent),
                         sorted([(1001, -1001), (1001, -1002), (1002, -1003)]))  # obuna1 -> 1001, obuna2 -> 1002
        self.assertEqual(len(rep["ok"]), 3)
        self.assertEqual(rep["failed"], [])

    def test_permanent_error_marks_target_for_removal(self):
        self.errors[(1001, -1002)] = ChatWriteForbiddenError()
        rep = run(bot_ads.run_cycle(None, self.camp()))
        self.assertEqual(len(rep["ok"]), 2)
        (t, why, permanent), = rep["failed"]
        self.assertEqual((t["chat_id"], permanent), (-1002, True))

    def test_flood_wait_defers_rest_of_account_only(self):
        self.errors[(1001, -1001)] = FloodWaitError()
        rep = run(bot_ads.run_cycle(None, self.camp()))
        self.assertEqual(rep["deferred"], 2)                       # obuna1 ning ikkala guruhi kechikdi
        self.assertEqual([(i, c) for i, c, _ in self.sent], [(1002, -1003)])  # obuna2 ta'sirlanmadi

    def test_repeated_unknown_errors_eventually_removed(self):
        self.errors[(1002, -1003)] = RuntimeError("net")
        camp = self.camp()
        flags = []
        for _ in range(bot_ads.MAX_FAILURES):
            rep = run(bot_ads.run_cycle(None, camp))
            flags.append([p for t, w, p in rep["failed"]])
        self.assertEqual(flags[:-1], [[False]] * (bot_ads.MAX_FAILURES - 1))
        self.assertEqual(flags[-1], [True])


class Flow(Base):
    def test_text_then_interval_then_confirm_then_start(self):
        import handlers
        screens = []

        async def edit_menu(context, text, keyboard):
            screens.append((text, keyboard))

        async def safe_edit(query, text, reply_markup=None, parse_mode=None):
            screens.append((text, reply_markup))
        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._edit_menu, fake_dev._safe_edit_query = edit_menu, safe_edit
        old, old_attr = sys.modules.get("handlers.developer"), getattr(handlers, "developer", None)
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev
        self.add(111, -1001, "A")
        self.add(222, -1003, "C")
        e = Entity("guruh_a")
        self.clients[1001] = Client(1001, admin_for=[e])

        async def find(client, ref):
            return e if ref == -1001 else None
        ctx = types.SimpleNamespace(user_data={}, application=object())
        started = []
        q = types.SimpleNamespace(message=types.SimpleNamespace(chat_id=1, message_id=2))
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1))

        def say(text):
            m = types.SimpleNamespace(text=text, text_html=f"<b>{text}</b>" if text == "Salom" else text)
            u = types.SimpleNamespace(message=m)
            return run(bot_ads.handle_dev_text(ctx.user_data["dev_action"], u, ctx, "MENU", "TEXT"))
        try:
            with patch.object(ads, "_find_entity", find), \
                 patch.object(bot_ads, "start", lambda app, camp, first_delay=0: started.append((camp, first_delay))):
                r = run(bot_ads.handle_dev_callback("botads", ["dev", "botads"], upd, ctx, q, "MENU", "TEXT"))
                self.assertEqual((r, ctx.user_data["dev_action"]["type"]), ("TEXT", "bot_text"))
                self.assertEqual(say("Salom"), "TEXT")
                self.assertEqual(ctx.user_data["dev_action"]["type"], "bot_minutes")
                self.assertEqual(say("99"), "TEXT")                      # noto'g'ri interval — qayta so'raydi
                self.assertEqual(say("3"), "MENU")
                text, kb = screens[-1]
                self.assertIn("Obuna1", text)
                self.assertIn("Obuna2", text)
                self.assertIn("admin huquqi bor", text)
                self.assertIn("Jami yuboriladigan guruhlar: <b>2</b>", text)
                self.assertIn("dev:botok", [b.callback_data for r_ in kb.inline_keyboard for b in r_])
                r = run(bot_ads.handle_dev_callback("botok", ["dev", "botok"], upd, ctx, q, "MENU", "TEXT"))
                camp = storage.get_bot_ad()
                self.assertEqual(camp["text"], "<b>Salom</b>")
                self.assertEqual((camp["interval_min"], len(camp["targets"]), camp["created_by"]), (3, 2, 1))
                self.assertEqual((started[0][0]["id"], started[0][1]), (camp["id"], 0))
                # holat ekrani va to'xtatish
                run(bot_ads.handle_dev_callback("botads", ["dev", "botads"], upd, ctx, q, "MENU", "TEXT"))
                self.assertIn("ishlayapti", screens[-1][0])
                run(bot_ads.handle_dev_callback("botstop", ["dev", "botstop"], upd, ctx, q, "MENU", "TEXT"))
                self.assertIsNone(storage.get_bot_ad())
        finally:
            if old is None:
                sys.modules.pop("handlers.developer", None)
            else:
                sys.modules["handlers.developer"] = old
            if old_attr is None:
                if hasattr(handlers, "developer"):
                    del handlers.developer
            else:
                handlers.developer = old_attr

    def test_no_subscriber_ads_blocks_confirm(self):
        text = bot_ads.confirm_text({"text": "t", "interval_min": 2, "targets": []},
                                    bot_ads.groups_report(bot_ads.subscriber_ads(), {}))
        kb = bot_ads.confirm_keyboard(False)
        self.assertNotIn("dev:botok", [b.callback_data for r in kb.inline_keyboard for b in r])
        self.assertIn("Reklamalari yo'q", text)

    def test_inline_query_serves_campaign_only_to_known_accounts(self):
        camp = storage.set_bot_ad({"id": "c9", "text": "<b>Reklama</b>", "interval_min": 3, "targets": [],
                                   "created_by": 1})
        answers = []

        async def answer(results, **kw):
            answers.append(results)

        def upd(uid):
            return types.SimpleNamespace(inline_query=types.SimpleNamespace(
                query="ad:bot_c9", from_user=types.SimpleNamespace(id=uid), answer=answer))
        ads._session_users[555] = 1001
        try:
            run(ads.on_inline_ad_query(upd(555), None))
            run(ads.on_inline_ad_query(upd(777), None))   # noma'lum odam — bo'sh
        finally:
            ads._session_users.pop(555, None)
        self.assertEqual(len(answers[0]), 1)
        self.assertEqual(answers[1], [])


if __name__ == "__main__":
    unittest.main()
