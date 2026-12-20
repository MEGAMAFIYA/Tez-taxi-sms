"""🔎 Guruh qidirish: ID -> barcha akkauntlardan qidirish va qo'shilish havolasi."""
import asyncio
import os
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests._stub_telegram import install_stubs
install_stubs()

import telegram_mtproto as mt  # noqa: E402
from handlers import groups, ads  # noqa: E402
from tests.test_groups_multi import _Env  # noqa: E402


class Channel:
    def __init__(self, id, title="Guruh", username=None, left=False):
        self.id, self.title, self.username, self.left = id, title, username, left


class FC:
    """Telethon client o'rnini bosadi."""

    def __init__(self, entity=None, invite=None, full_link=None, boom=None):
        self.entity, self.invite, self.full_link, self.boom = entity, invite, full_link, boom

    async def get_me(self):
        return types.SimpleNamespace(id=1, first_name="Akk", last_name="", username=None)

    async def __call__(self, request):
        if request[0] == "export":
            if self.invite is None:
                raise RuntimeError("ChatAdminRequired")
            return types.SimpleNamespace(link=self.invite)
        if request[0] == "full":
            return types.SimpleNamespace(full_chat=types.SimpleNamespace(
                exported_invite=types.SimpleNamespace(link=self.full_link) if self.full_link else None))


def run(coro):
    return asyncio.run(coro)


class GroupFind(unittest.TestCase):
    def setUp(self):
        self.clients = {}
        self._p = [
            patch.object(groups, "_export_invite_request", lambda e: ("export", e)),
            patch.object(groups, "_full_chat_request", lambda e: ("full", e)),
        ]
        for p in self._p:
            p.start()

        async def get_client(idx=None):
            c = self.clients[idx]
            if isinstance(c, Exception):
                raise c
            return c

        async def find_entity(client, ref):
            return client.entity
        self._p += [patch.object(mt, "get_client", get_client),
                    patch.object(ads, "_find_entity", find_entity)]
        self._p[-2].start()
        self._p[-1].start()
        ads._bot = None

    def tearDown(self):
        for p in self._p:
            p.stop()
        ads._bot = None

    def test_public_group_gives_username_link(self):
        with _Env():
            self.clients = {1: FC(Channel(5, "Ommabop", "pub_g")), 2: FC(None), 3: FC(Channel(5, left=True))}
            res = run(groups.find_group(-1005))
            self.assertEqual(res["link"], "https://t.me/pub_g")
            self.assertEqual([a["found"] for a in res["accounts"]], [True, False, False])
            text = groups._find_result_text("-1005", res)
            self.assertIn("Ommabop", text)
            self.assertIn("a'zo emas", text)
            kb = groups._find_result_keyboard(res)
            self.assertEqual(kb.inline_keyboard[0][0].url, "https://t.me/pub_g")

    def test_private_group_other_account_exports_invite(self):
        with _Env():
            self.clients = {1: FC(None), 2: FC(Channel(5, "Yopiq"), invite="https://t.me/+AbCdEfGh1234"), 3: FC(None)}
            res = run(groups.find_group(-1005))
            self.assertEqual(res["link"], "https://t.me/+AbCdEfGh1234")
            self.assertIn("a'zo", groups._find_result_text("-1005", res))

    def test_non_admin_member_uses_existing_link(self):
        with _Env():
            self.clients = {1: FC(Channel(5, "Yopiq"), invite=None, full_link="https://t.me/+Existing123"),
                            2: FC(None), 3: FC(None)}
            res = run(groups.find_group(-1005))
            self.assertEqual(res["link"], "https://t.me/+Existing123")

    def test_public_link_preferred_over_invite(self):
        with _Env():
            self.clients = {1: FC(Channel(5, "G"), invite="https://t.me/+AbCdEfGh1234"),
                            2: FC(Channel(5, "G", "pub_g")), 3: FC(None)}
            self.assertEqual(run(groups.find_group(-1005))["link"], "https://t.me/pub_g")

    def test_bad_account_does_not_break_others(self):
        with _Env():
            self.clients = {1: RuntimeError("session yaroqsiz"), 2: FC(Channel(5, "G", "pub_g")), 3: FC(None)}
            res = run(groups.find_group(-1005))
            self.assertEqual(res["link"], "https://t.me/pub_g")
            self.assertTrue(res["accounts"][0]["error"])
            self.assertIn("xato", groups._find_result_text("-1005", res))

    def test_nobody_found_falls_back_to_bot(self):
        class Bot:
            async def get_chat(self, cid):
                return types.SimpleNamespace(username=None, invite_link=None)

            async def create_chat_invite_link(self, cid, name=None):
                return types.SimpleNamespace(invite_link="https://t.me/+BotLink12345")
        ads.set_bot(Bot())
        with _Env():
            self.clients = {1: FC(None), 2: FC(None), 3: FC(None)}
            res = run(groups.find_group(-1001234567890))
            self.assertEqual((res["link"], res["link_by"]), ("https://t.me/+BotLink12345", "bot"))

    def test_nobody_found_no_link(self):
        with _Env():
            self.clients = {1: FC(None), 2: FC(None), 3: FC(None)}
            res = run(groups.find_group(-1005))
            self.assertIsNone(res["link"])
            self.assertIn("topilmadi", groups._find_result_text("-1005", res))
            self.assertEqual(len(groups._find_result_keyboard(res).inline_keyboard), 2)  # havola tugmasi yo'q

    def test_menu_has_find_button_and_action(self):
        self.assertIn("grpfind", groups.ACTIONS)
        cbs = [b.callback_data for r in groups.menu_keyboard().inline_keyboard for b in r]
        self.assertIn("dev:grpfind", cbs)


if __name__ == "__main__":
    unittest.main()
