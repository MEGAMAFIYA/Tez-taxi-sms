"""👥 Guruh: KO'P AKKAUNT (TG_SESSION, TG_SESSION_2, ...) — parallel ishlash, xato izolyatsiyasi,
👑 asosiy akkaunt va faolsizlantirish."""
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
import telegram_mtproto as mt  # noqa: E402
from handlers import groups  # noqa: E402
from tests.test_groups import FakeClient, U, _mk  # noqa: E402

ACCS = {2: {"session": "s2", "api_id": "", "api_hash": ""}, 3: {"session": "s3", "api_id": "", "api_hash": ""}}


class _Env:
    """Config + sozlamalar (storage) ni vaqtincha almashtiradi."""

    def __enter__(self):
        self.patches = [
            patch.object(config, "TG_API_ID", "1"), patch.object(config, "TG_API_HASH", "h"),
            patch.object(config, "TG_SESSION", "s1"), patch.object(config, "TG_EXTRA_ACCOUNTS", dict(ACCS)),
            patch.object(storage, "_save", lambda: None),
        ]
        for p in self.patches:
            p.start()
        self.old = dict(storage._data["group_settings"]), dict(storage._data["group_jobs"])
        storage._data["group_settings"] = {}
        storage._data["group_jobs"] = {}
        mt._account_info_cache.clear()
        return self

    def __exit__(self, *a):
        storage._data["group_settings"], storage._data["group_jobs"] = self.old
        for p in reversed(self.patches):
            p.stop()


class AccountsConfigTest(unittest.TestCase):
    def test_env_parsing(self):
        env = {"TG_SESSION_2": "aaa", "TG_SESSION3": "bbb", "TELEGRAM_SESSION_4": "ccc", "TG_SESSION_1": "x",
               "TG_SESSION_5": "  ", "TG_API_ID_3": "77", "TG_API_HASH_3": "hh"}
        with patch.dict(os.environ, env, clear=False):
            extra = config._collect_extra_tg_accounts()
        self.assertEqual(sorted(extra), [2, 3, 4])            # 1 (asosiy env) va bo'sh qiymat kirmaydi
        self.assertEqual(extra[3], {"session": "bbb", "api_id": "77", "api_hash": "hh"})
        self.assertEqual(extra[2]["api_id"], "")              # berilmasa 1-akkauntnikidan olinadi

    def test_accounts_inherit_api_keys_and_skip_incomplete(self):
        with _Env():
            accs = mt.accounts()
            self.assertEqual([a["idx"] for a in accs], [1, 2, 3])
            self.assertEqual((accs[1]["api_id"], accs[1]["api_hash"]), ("1", "h"))
        with _Env(), patch.object(config, "TG_API_ID", ""):
            self.assertEqual(mt.accounts(), [])               # API kalitsiz hech narsa ulanmaydi

    def test_primary_default_choose_and_disable_rules(self):
        with _Env():
            self.assertEqual(mt.primary_index(), 1)
            self.assertEqual(mt.active_indices(), [1, 2, 3])
            mt.set_active(2, False)
            self.assertEqual(mt.active_indices(), [1, 3])
            with self.assertRaises(ValueError):
                mt.set_active(1, False)                       # asosiy akkauntni o'chirib bo'lmaydi
            mt.set_primary(2)                                 # faolsiz akkaunt asosiy bo'lsa — faollashadi
            self.assertEqual(mt.primary_index(), 2)
            self.assertTrue(mt.is_active(2))
            mt.set_active(1, False)                           # endi 1-akkauntni o'chirsa bo'ladi
            self.assertEqual(mt.active_indices(), [2, 3])
            with self.assertRaises(ValueError):
                mt.set_primary(9)
            storage._data["group_settings"]["tg_primary"] = 9  # yaroqsiz qiymat -> birinchisiga qaytadi
            self.assertEqual(mt.primary_index(), 1)


class MultiRunTest(unittest.TestCase):
    def setUp(self):
        groups.COLLECT_DELAY_SEC = groups.ADD_DELAY_SEC = 0
        groups._add_contact_request = lambda u: ("contact", u)
        groups._invite_request = lambda e, u: ("invite", u)
        groups._invite_many_request = lambda e, us: ("invite_many", list(us))
        groups._is_channel = lambda e: False

    def _run(self, job, clients):
        """clients: {idx: FakeClient | Exception}"""
        import handlers
        screens = []

        async def safe_edit_bot(bot, chat_id, message_id, text, reply_markup=None, parse_mode=None):
            screens.append((text, reply_markup))
        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._safe_edit_bot = safe_edit_bot
        old, old_attr = sys.modules.get("handlers.developer"), getattr(handlers, "developer", None)
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev

        async def acc_for(idx):
            c = clients[idx]
            if isinstance(c, Exception):
                raise c
            return c, 100 + idx

        async def res(c, ref):
            return types.SimpleNamespace(id=ref)
        try:
            with patch.object(groups, "_account_client_for", acc_for), \
                 patch.object(groups.ads, "_resolve_entity", res):
                asyncio.run(groups._run_job(object(), 1, 2, job))
        finally:
            if old is None:
                sys.modules.pop("handlers.developer", None)
            else:
                sys.modules["handlers.developer"] = old
            if old_attr is None:
                handlers.__dict__.pop("developer", None)
            else:
                handlers.developer = old_attr
        return screens

    def _job(self, kind, idxs, **extra):
        accs = groups._new_accounts(idxs)
        job = {"kind": kind, "title": "Guruh", "group_chat_id": 500, "state": accs[0]["state"],
               "accounts": accs, "acc_order": list(idxs), "created_ts": 1.0}
        job.update(extra)
        return job

    def test_collect_all_accounts_and_one_failure_does_not_block_others(self):
        with _Env():
            mt._account_info_cache[1] = {"name": "Ali"}
            mt._account_info_cache[2] = {"name": "Vali"}
            c1 = FakeClient([U(10), U(11, contact=True), U(12), U(13, bot=True)])
            c3 = FakeClient([U(10), U(20), U(21)])
            broken = _mk("AuthKeyUnregisteredError", {})
            job = self._job("collect", [1, 2, 3])
            screens = self._run(job, {1: c1, 2: broken, 3: c3})
            s = {a["idx"]: a["state"] for a in job["accounts"]}
            self.assertEqual((s[1]["ok"], s[1]["skipped"]), (2, 2))           # 10,12 saqlandi; kontakt va bot o'tkazildi
            self.assertEqual((s[3]["ok"], s[3]["skipped"]), (3, 0))           # 2-akkaunt yiqilgani 3-ga halaqit bermadi
            self.assertTrue(s[2]["error"])
            self.assertTrue(s[1].get("finished") and s[3].get("finished"))
            self.assertFalse(s[2].get("finished"))
            text, markup = screens[-1]
            self.assertIn("1-akkaunt: Ali", text)
            self.assertIn("2-akkaunt: Vali", text)
            self.assertIn("Jami: 4", text)
            self.assertIn("Qo'shildi: 2", text)
            self.assertIn("O'tkazib yuborildi: 2", text)
            self.assertIn("Ba'zi akkauntlar to'xtadi", text)
            self.assertIn("👑", text)                                          # asosiy akkaunt belgisi
            cbs = [b.callback_data for r in markup.inline_keyboard for b in r]
            self.assertIn("dev:grpres:collect", cbs)
            rec = storage.get_group_job("collect")                            # saqlandi (davom ettirish uchun)
            self.assertEqual(rec["status"], "paused")
            self.assertEqual(rec["ok"], 5)
            self.assertTrue(rec["accounts"]["1"]["finished"])
            self.assertFalse(rec["accounts"]["2"]["finished"])

    def test_resume_runs_only_unfinished_accounts(self):
        with _Env():
            c1 = FakeClient([U(10)])
            c2 = FakeClient([U(30), U(31)])
            job = self._job("collect", [1, 2])
            self._run(job, {1: c1, 2: _mk("SessionRevokedError", {})})
            rec = storage.get_group_job("collect")
            accs, order = groups._accounts_from_record(rec)
            self.assertEqual(order, [1, 2])
            job2 = self._job("collect", [1, 2])
            job2["accounts"], job2["state"] = accs, accs[0]["state"]
            c1.calls.clear()
            screens = self._run(job2, {1: c1, 2: c2})
            self.assertEqual(c1.calls, [])                                    # 1-akkaunt qayta ishlamadi
            self.assertEqual(job2["accounts"][1]["state"]["ok"], 2)
            self.assertIn("Tugadi", screens[-1][0])
            self.assertIsNone(storage.get_group_job("collect"))

    def test_transfer_splits_members_between_accounts(self):
        with _Env():
            people = [U(i) for i in range(1, 9)]
            ca, cb = FakeClient(), FakeClient()
            for c in (ca, cb):
                c.by_entity = {500: people, 600: []}
            job = self._job("transfer", [1, 2], target_id=600, target_title="B")
            self._run(job, {1: ca, 2: cb})
            added_a = sorted(r[1].id for r in ca.calls if r[0] == "invite")
            added_b = sorted(r[1].id for r in cb.calls if r[0] == "invite")
            self.assertEqual(sorted(added_a + added_b), list(range(1, 9)))   # hamma qo'shildi
            self.assertFalse(set(added_a) & set(added_b))                    # hech kim ikki marta emas
            self.assertEqual(added_a, [2, 4, 6, 8])                          # user_id % 2 == position(1)=0
            self.assertEqual(added_b, [1, 3, 5, 7])
            self.assertEqual(job["accounts"][0]["state"]["total"], 4)

    def test_add_uses_each_accounts_own_contacts(self):
        with _Env():
            ca, cb = FakeClient(), FakeClient()
            job = self._job("add", [1, 2])

            async def contacts(client):
                return [U(1), U(2)] if client is ca else [U(2), U(3), U(4)]
            with patch.object(groups, "_get_contacts", contacts):
                screens = self._run(job, {1: ca, 2: cb})
            self.assertEqual(sorted(r[1].id for r in ca.calls if r[0] == "invite"), [1, 2])
            self.assertEqual(sorted(r[1].id for r in cb.calls if r[0] == "invite"), [2, 3, 4])
            self.assertEqual([a["state"]["total"] for a in job["accounts"]], [2, 3])
            self.assertIn("Tugadi", screens[-1][0])

    def test_primary_deletes_service_messages_of_other_accounts(self):
        with _Env():
            ca, cb = FakeClient(), FakeClient()
            act = type("MessageActionChatAddUser", (), {})()
            mk = lambda i, sender: types.SimpleNamespace(id=i, sender_id=sender, action=act)
            ca.messages = [mk(1, 102), mk(2, 101), mk(3, 555), types.SimpleNamespace(id=4, sender_id=102, action=None)]
            cb.messages = []
            job = self._job("add", [1, 2])

            async def contacts(client):
                return [U(7)]

            async def primary():
                return ca
            with patch.object(groups, "_get_contacts", contacts), patch.object(groups.ads, "_account_client", primary):
                screens = self._run(job, {1: ca, 2: cb})
            self.assertEqual(sorted(set(ca.deleted)), [1, 2])  # 2-akkaunt (102) va 1-akkaunt (101) xabarlari; begona 555 tegilmaydi
            self.assertIn("xabarlarini o'chirdi: 1", screens[-1][0])  # primary faqat 2-akkaunt (102) ni tozaladi

    def test_stop_flag_reaches_all_accounts(self):
        with _Env():
            job = self._job("collect", [1, 2, 3])
            groups._stop_job(job)
            self.assertTrue(all(a["state"]["stop"] for a in job["accounts"]))

    def test_long_report_is_trimmed_to_telegram_limit(self):
        with _Env():
            idxs = list(range(1, 40))
            job = self._job("collect", idxs)
            for a in job["accounts"]:
                a["state"].update(ok=5, skipped=1, error="X" * 80)
            self.assertLessEqual(len(groups._multi_text(job, final=True)), 3900)

    def test_legacy_single_account_path_still_works(self):
        job = {"kind": "collect", "title": "G", "group_chat_id": 5, "state": groups._new_state()}
        self.assertFalse(groups._is_multi(job))
        self.assertIn("Jarayon", groups._progress_view(job))
        self.assertEqual(groups._record(job, "running")["ok"], 0)


class AccountUiTest(unittest.TestCase):
    def _call(self, action, parts, store):
        import handlers
        screens = store

        async def safe_edit(query, text, reply_markup=None, parse_mode=None):
            screens.append((text, reply_markup))
        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._safe_edit_query = safe_edit
        old, old_attr = sys.modules.get("handlers.developer"), getattr(handlers, "developer", None)
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev

        async def status():
            return [{"idx": 1, "ok": True, "name": "Ali", "username": "ali", "id": 1, "error": None},
                    {"idx": 2, "ok": True, "name": "Vali", "username": None, "id": 2, "error": None},
                    {"idx": 3, "ok": False, "name": "3-akkaunt", "username": None, "id": None,
                     "error": "SessionRevokedError"}]

        async def info(idx, timeout=20.0):
            return next(i for i in await status() if i["idx"] == idx)
        try:
            with patch.object(mt, "accounts_status", status), patch.object(mt, "account_info", info):
                ctx = types.SimpleNamespace(user_data={})
                asyncio.run(groups.handle_dev_callback(action, parts, None, ctx, None, "M", "T"))
        finally:
            if old is None:
                sys.modules.pop("handlers.developer", None)
            else:
                sys.modules["handlers.developer"] = old
            if old_attr is None:
                handlers.__dict__.pop("developer", None)
            else:
                handlers.developer = old_attr

    @staticmethod
    def _cbs(markup):
        return [b.callback_data for r in markup.inline_keyboard for b in r]

    def test_settings_has_primary_button_and_account_flow(self):
        with _Env():
            self.assertIn("dev:grpacc", self._cbs(groups.settings_keyboard()))
            for a in ("grpacc", "grpaccsel", "grpaccprim", "grpacctog"):
                self.assertIn(a, groups.ACTIONS)
            screens = []
            self._call("grpacc", ["dev", "grpacc"], screens)
            text, kb = screens[-1]
            self.assertIn("👑 <b>1-akkaunt</b>: Ali", text)             # asosiy — toj bilan
            self.assertIn("ishlamayapti", text)                         # 3-akkaunt sessiyasi buzuq
            self.assertEqual([c for c in self._cbs(kb) if c.startswith("dev:grpaccsel")],
                             ["dev:grpaccsel:1", "dev:grpaccsel:2", "dev:grpaccsel:3"])
            # asosiy akkaunt: tayinlash/faolsizlantirish tugmalari yo'q
            screens.clear()
            self._call("grpaccsel", ["dev", "grpaccsel", "1"], screens)
            cbs = self._cbs(screens[-1][1])
            self.assertFalse([c for c in cbs if "grpaccprim" in c or "grpacctog" in c])
            # boshqa akkaunt: ikkala tugma bor
            screens.clear()
            self._call("grpaccsel", ["dev", "grpaccsel", "2"], screens)
            cbs = self._cbs(screens[-1][1])
            self.assertIn("dev:grpaccprim:2", cbs)
            self.assertIn("dev:grpacctog:2", cbs)
            # faolsizlantirish
            screens.clear()
            self._call("grpacctog", ["dev", "grpacctog", "2"], screens)
            self.assertFalse(mt.is_active(2))
            self.assertIn("faolsizlantirildi", screens[-1][0])
            self.assertIn("✅ Faollashtirish", [b.text for r in screens[-1][1].inline_keyboard for b in r])
            # asosiy qilib tayinlash (faolsiz bo'lsa ham) -> faollashadi, 👑 ko'chadi
            screens.clear()
            self._call("grpaccprim", ["dev", "grpaccprim", "2"], screens)
            self.assertEqual(mt.primary_index(), 2)
            self.assertTrue(mt.is_active(2))
            self.assertIn("tayinlandi", screens[-1][0])
            # endi 1-akkaunt oddiy — uni faolsizlantirsa bo'ladi
            screens.clear()
            self._call("grpacctog", ["dev", "grpacctog", "1"], screens)
            self.assertFalse(mt.is_active(1))
            # yaroqsiz raqam
            screens.clear()
            self._call("grpaccsel", ["dev", "grpaccsel", "42"], screens)
            self.assertIn("topilmadi", screens[-1][0])

    def test_menu_summary_and_confirm_note(self):
        with _Env():
            mt.set_active(3, False)
            self.assertIn("2</b> faol / 3 ta", groups.menu_text())
            pending = {"kind": "transfer", "title": "A", "target_title": "B", "count": 8}
            self.assertIn("2</b> ta", groups._confirm_text(pending))
            self.assertIn("teng bo'linadi", groups._confirm_text(pending))


if __name__ == "__main__":
    unittest.main()
