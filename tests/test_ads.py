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
import telegram_mtproto  # noqa: E402
from telegram import InlineKeyboardMarkup, InlineKeyboardButton  # noqa: E402
from handlers import ads  # noqa: E402


# --- Telethon entity / xato klasslarining nomlari haqiqiysi bilan bir xil ---
class Channel:
    def __init__(self, id, title="Guruh A", username=None):
        self.id, self.title, self.username = id, title, username


class Chat(Channel):
    pass


class User:
    def __init__(self, id):
        self.id, self.username = id, None


class ChatWriteForbiddenError(Exception):
    pass


class FloodWaitError(Exception):
    seconds = 7


class FakeResult:
    def __init__(self, client):
        self.client = client

    async def click(self, entity):
        self.client.clicked.append(entity)


class FakeClient:
    """Telethon client o'rnini bosadi (faqat ads.py ishlatadigan metodlar)."""

    def __init__(self, entities=None, need_warm=False, send_errors=None, inline_empty=False):
        self.entities = entities or {}
        self.need_warm = need_warm
        self.warmed = False
        self.send_errors = list(send_errors or [])
        self.inline_empty = inline_empty
        self.queries, self.clicked = [], []

    async def get_me(self):
        return types.SimpleNamespace(id=555)

    async def get_dialogs(self, limit=None):
        self.warmed = True

    async def get_entity(self, ref):
        if self.need_warm and not self.warmed:
            raise ValueError("Could not find the input entity")
        if ref in self.entities:
            return self.entities[ref]
        raise ValueError("Could not find the input entity")

    async def inline_query(self, bot, query, entity=None):
        if self.send_errors:
            err = self.send_errors.pop(0)
            if err:
                raise err
        self.queries.append((bot, query, entity))
        return [] if self.inline_empty else [FakeResult(self)]


class JoinClient(FakeClient):
    """Guruhga a'zo emas: dastlab entity topilmaydi (yoki left=True); qo'shilgach topiladi."""

    def __init__(self, entities=None, **kw):
        super().__init__(entities, **kw)
        self.requests = []
        self.joined_chat = None

    async def get_input_entity(self, ref):
        return ("input", ref)

    async def __call__(self, request):
        self.requests.append(request)
        if request[0] == "check" :
            return types.SimpleNamespace(chat=Channel(77, "Already"))
        if self.join_error:
            raise self.join_error
        return types.SimpleNamespace(chats=[self.joined_chat])

    join_error = None


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)


def fake_markup():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Talaba AI", url="https://t.me/TestBot")]])


class AdsBase(unittest.IsolatedAsyncioTestCase):
    client = None

    def setUp(self):
        self._saved = dict(storage._data["ads"])
        storage._data["ads"] = {}
        ads._session_user_id = None
        self._patches = [
            patch.object(storage, "_save", lambda: None),
            patch.object(ads, "build_markup", fake_markup),
            patch.object(telegram_mtproto, "is_configured", lambda: True),
            patch.object(telegram_mtproto, "get_client", self._get_client),
            patch("handlers.mention_dispatch.get_bot_username", lambda: "TestBot"),
        ]
        for p in self._patches:
            p.start()

    async def _get_client(self):
        return self.client

    def tearDown(self):
        for t in list(ads._tasks.values()):
            t.cancel()
        ads._tasks.clear()
        for p in self._patches:
            p.stop()
        storage._data["ads"] = self._saved
        ads._session_user_id = None

    def app(self):
        return types.SimpleNamespace(bot=FakeBot())


class StorageAndParsing(AdsBase):
    def test_storage_crud(self):
        self.assertEqual(storage.get_ads(), [])
        ad = storage.add_ad(-1001, "G", "salom", 3, 1)
        self.assertEqual(storage.get_ad(ad["id"])["interval_min"], 3)
        self.assertTrue(storage.remove_ad(ad["id"]))
        self.assertFalse(storage.remove_ad(ad["id"]))

    def test_parse_chat_ref(self):
        self.assertEqual(ads.parse_chat_ref("-1001234567890"), -1001234567890)
        self.assertEqual(ads.parse_chat_ref("1276198486"), 1276198486)
        self.assertEqual(ads.parse_chat_ref("@my_group"), "@my_group")
        self.assertIsNone(ads.parse_chat_ref("salom"))

    def test_positive_id_tries_supergroup_prefix_first(self):
        self.assertEqual(ads._candidates(1276198486), [-1001276198486, -1276198486, 1276198486])
        self.assertEqual(ads._candidates(-1001276198486), [-1001276198486])

    def test_menu(self):
        self.assertIn("faol reklama yo'q", ads.menu_text())
        ad = storage.add_ad(-1001, "Guruh <A>", "<b>Salom</b> dunyo", 2, 1)
        text = ads.menu_text()
        self.assertIn("Guruh &lt;A&gt;", text)
        self.assertIn("Salom dunyo", text)
        callbacks = [b.callback_data for row in ads.menu_keyboard().inline_keyboard for b in row]
        self.assertIn(f"dev:adsview:{ad['id']}", callbacks)
        self.assertIn("dev:adsadd", callbacks)

    def test_minutes_keyboard_1_to_10(self):
        nums = [b.callback_data for row in ads.minutes_keyboard().inline_keyboard for b in row
                if b.callback_data.startswith("dev:adsmin:")]
        self.assertEqual(nums, [f"dev:adsmin:{n}" for n in range(1, 11)])


class CheckGroup(AdsBase):
    async def test_positive_id_resolved_as_supergroup(self):
        # Foydalanuvchi aynan shunday ID yubordi: 1276198486 ('-100' siz)
        self.client = FakeClient({-1001276198486: Channel(1276198486, "Mening guruhim")})
        chat, err = await ads.check_group("1276198486")
        self.assertIsNone(err)
        self.assertEqual((chat.id, chat.title), (-1001276198486, "Mening guruhim"))

    async def test_username(self):
        self.client = FakeClient({"@my_group": Channel(42, "G")})
        chat, err = await ads.check_group("@my_group")
        self.assertEqual(chat.id, -10042)

    async def test_dialogs_are_warmed_when_entity_not_cached(self):
        self.client = FakeClient({-1001234567890: Channel(1234567890)}, need_warm=True)
        chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(err)
        self.assertTrue(self.client.warmed)

    async def test_user_id_is_rejected(self):
        self.client = FakeClient({123456789: User(123456789)})
        chat, err = await ads.check_group("123456789")
        self.assertIsNone(chat)
        self.assertIn("guruh emas", err)

    async def test_not_found(self):
        self.client = FakeClient({})
        chat, err = await ads.check_group("-1009999999999")
        self.assertIsNone(chat)
        self.assertIn("topa olmadi", err)

    async def test_bad_format(self):
        self.client = FakeClient({})
        chat, err = await ads.check_group("abc")
        self.assertIsNone(chat)

    async def test_not_configured(self):
        self.client = FakeClient({})
        with patch.object(telegram_mtproto, "is_configured", lambda: False):
            chat, err = await ads.check_group("-1001234567890")
            self.assertIn("ulanmagan", err)
            self.assertIn("ulanmagan", ads.menu_text())


class Activation(AdsBase):
    async def test_activate_sends_from_account_via_inline(self):
        self.client = FakeClient({-1001: Channel(1)})
        ad = await ads.activate(self.app(), chat_id=-1001, chat_title="G", text="<b>Reklama</b>",
                                interval_min=1, created_by=5)
        self.assertEqual(self.client.queries[0][:2], ("TestBot", f"ad:{ad['id']}"))
        self.assertEqual(len(self.client.clicked), 1)
        self.assertEqual(len(storage.get_ads()), 1)
        self.assertIn(ad["id"], ads._tasks)

    async def test_failed_first_send_removes_ad(self):
        self.client = FakeClient({-1001: Channel(1)}, send_errors=[ChatWriteForbiddenError("no")])
        with self.assertRaises(ChatWriteForbiddenError):
            await ads.activate(self.app(), chat_id=-1001, chat_title="G", text="x",
                               interval_min=1, created_by=5)
        self.assertEqual(storage.get_ads(), [])
        self.assertEqual(ads._tasks, {})

    async def test_bot_returns_no_result(self):
        self.client = FakeClient({-1001: Channel(1)}, inline_empty=True)
        with self.assertRaises(RuntimeError):
            await ads.activate(self.app(), chat_id=-1001, chat_title="G", text="x",
                               interval_min=1, created_by=5)
        self.assertEqual(storage.get_ads(), [])


class InlineHandler(AdsBase):
    def _update(self, query, user_id):
        answers = []

        async def answer(results, **kw):
            answers.append(results)

        inline = types.SimpleNamespace(query=query, from_user=types.SimpleNamespace(id=user_id), answer=answer)
        return types.SimpleNamespace(inline_query=inline), answers

    async def test_admin_gets_ad_with_bot_button(self):
        ad = storage.add_ad(-1001, "G", "<b>Salom</b>", 1, 5)
        with patch.object(config, "ADMIN_IDS", {99}):
            update, answers = self._update(f"ad:{ad['id']}", 99)
            await ads.on_inline_ad_query(update, None)
        result = answers[0][0]
        self.assertEqual(result.input_message_content.message_text, "<b>Salom</b>")
        self.assertEqual(result.input_message_content.parse_mode, "HTML")
        self.assertEqual(result.reply_markup.inline_keyboard[0][0].url, "https://t.me/TestBot")

    async def test_session_account_allowed_others_denied(self):
        ad = storage.add_ad(-1001, "G", "x", 1, 5)
        ads._session_user_id = 555
        with patch.object(config, "ADMIN_IDS", set()):
            update, answers = self._update(f"ad:{ad['id']}", 555)
            await ads.on_inline_ad_query(update, None)
            self.assertEqual(len(answers[0]), 1)
            update, answers = self._update(f"ad:{ad['id']}", 1)
            await ads.on_inline_ad_query(update, None)
            self.assertEqual(answers[0], [])

    async def test_unknown_ad_gets_nothing(self):
        with patch.object(config, "ADMIN_IDS", {99}):
            update, answers = self._update("ad:nope", 99)
            await ads.on_inline_ad_query(update, None)
        self.assertEqual(answers[0], [])


class Loop(AdsBase):
    async def _run(self, app, ad, until, timeout=3):
        real_sleep = asyncio.sleep

        async def fast_sleep(_):
            await real_sleep(0)

        with patch.object(ads.asyncio, "sleep", fast_sleep):
            ads.start_ad(app, ad, first_delay=0)
            for _ in range(int(timeout * 100)):
                if until():
                    break
                await real_sleep(0.01)

    async def test_repeats_and_stops_when_deleted(self):
        self.client = FakeClient({-1001: Channel(1)})
        ad = storage.add_ad(-1001, "G", "salom", 1, 5)
        await self._run(self.app(), ad, lambda: len(self.client.clicked) >= 3)
        self.assertGreaterEqual(len(self.client.clicked), 3)
        storage.remove_ad(ad["id"])
        ads.stop_task(ad["id"])
        count = len(self.client.clicked)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.client.clicked), count)

    async def test_permanent_error_stops_ad_and_notifies_admin(self):
        self.client = FakeClient({-1001: Channel(1)}, send_errors=[ChatWriteForbiddenError("x")])
        app = self.app()
        ad = storage.add_ad(-1001, "G", "salom", 1, 42)
        await self._run(app, ad, lambda: storage.get_ads() == [] and app.bot.sent)
        self.assertEqual(storage.get_ads(), [])
        self.assertTrue(any(m["chat_id"] == 42 and "to'xtatildi" in m["text"] for m in app.bot.sent))

    async def test_floodwait_retries_not_stops(self):
        self.client = FakeClient({-1001: Channel(1)}, send_errors=[FloodWaitError("wait")])
        ad = storage.add_ad(-1001, "G", "salom", 1, 5)
        await self._run(self.app(), ad, lambda: len(self.client.clicked) >= 1)
        self.assertGreaterEqual(len(self.client.clicked), 1)
        self.assertEqual(len(storage.get_ads()), 1)

    async def test_repeated_transient_errors_stop_ad(self):
        self.client = FakeClient({-1001: Channel(1)}, send_errors=[RuntimeError("net")] * ads.MAX_FAILURES)
        ad = storage.add_ad(-1001, "G", "salom", 1, 5)
        await self._run(self.app(), ad, lambda: storage.get_ads() == [])
        self.assertEqual(storage.get_ads(), [])


class DevFlow(AdsBase):
    """handlers.developer o'rniga fake modul bilan butun oqim: guruh -> matn -> daqiqa -> tasdiq."""

    def setUp(self):
        super().setUp()
        self.screens = []

        async def safe_edit(query, text, reply_markup=None, parse_mode=None):
            self.screens.append(text)

        async def edit_menu(context, text, keyboard):
            self.screens.append(text)

        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._safe_edit_query = safe_edit
        fake_dev._edit_menu = edit_menu
        import handlers
        self._old = sys.modules.get("handlers.developer")
        self._old_attr = getattr(handlers, "developer", None)
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev

    def tearDown(self):
        import handlers
        if self._old is None:
            sys.modules.pop("handlers.developer", None)
        else:
            sys.modules["handlers.developer"] = self._old
        if self._old_attr is None:
            handlers.__dict__.pop("developer", None)
        else:
            handlers.developer = self._old_attr
        super().tearDown()

    async def test_wrong_id_shows_changing_error_then_flow_continues(self):
        self.client = FakeClient({-1001276198486: Channel(1276198486, "Mening guruhim")})
        ctx = types.SimpleNamespace(user_data={"dev_action": {"type": "ads_group"}})
        for bad in ("1111111111", "2222222222"):
            msg = types.SimpleNamespace(text=bad, text_html=bad)
            r = await ads.handle_dev_text(ctx.user_data["dev_action"], types.SimpleNamespace(message=msg), ctx, "MENU", "TEXT")
            self.assertEqual((r, ctx.user_data["dev_action"]["type"]), ("TEXT", "ads_group"))
        self.assertNotEqual(self.screens[-1], self.screens[-2])  # matn har safar o'zgaradi

        msg = types.SimpleNamespace(text="1276198486", text_html="1276198486")
        r = await ads.handle_dev_text(ctx.user_data["dev_action"], types.SimpleNamespace(message=msg), ctx, "MENU", "TEXT")
        self.assertEqual(ctx.user_data["dev_action"]["type"], "ads_text")
        self.assertEqual(ctx.user_data["dev_action"]["chat_id"], -1001276198486)

    async def test_photo_with_caption_and_photo_only(self):
        ctx = types.SimpleNamespace(user_data={}, application=None)
        photo = [types.SimpleNamespace(file_id="small"), types.SimpleNamespace(file_id="BIG")]
        upd = lambda m: types.SimpleNamespace(message=m, effective_user=None)

        # rasm + izoh bitta xabarda -> matn va rasm qabul qilinadi, daqiqa so'raladi
        act = {"type": "ads_text", "chat_id": 1, "chat_title": "G"}
        msg = types.SimpleNamespace(text=None, caption="Salom", caption_html="<b>Salom</b>", photo=photo, document=None)
        await ads.handle_dev_text(act, upd(msg), ctx, "MENU", "TEXT")
        d = ctx.user_data["dev_action"]
        self.assertEqual((d["type"], d["photo_file_id"], d["text"]), ("ads_minutes", "BIG", "<b>Salom</b>"))

        # avval faqat rasm, keyin matn
        act = {"type": "ads_text", "chat_id": 1, "chat_title": "G"}
        msg = types.SimpleNamespace(text=None, caption=None, caption_html=None, photo=photo, document=None)
        await ads.handle_dev_text(act, upd(msg), ctx, "MENU", "TEXT")
        self.assertEqual(ctx.user_data["dev_action"]["photo_file_id"], "BIG")
        msg2 = types.SimpleNamespace(text="Matn", text_html="Matn", photo=None, document=None)
        await ads.handle_dev_text(ctx.user_data["dev_action"], upd(msg2), ctx, "MENU", "TEXT")
        d = ctx.user_data["dev_action"]
        self.assertEqual((d["type"], d["photo_file_id"]), ("ads_minutes", "BIG"))

    async def test_full_flow(self):
        self.client = FakeClient({-1001234567890: Channel(1234567890, "G")})
        app = self.app()
        ctx = types.SimpleNamespace(user_data={}, bot=app.bot, application=app)
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=9))

        r = await ads.handle_dev_callback("adsadd", ["dev", "adsadd"], upd, ctx, None, "MENU", "TEXT")
        self.assertEqual((r, ctx.user_data["dev_action"]["type"]), ("TEXT", "ads_group"))

        async def say(text):
            msg = types.SimpleNamespace(text=text, text_html=text)
            return await ads.handle_dev_text(ctx.user_data["dev_action"], types.SimpleNamespace(message=msg), ctx, "MENU", "TEXT")

        await say("-1001234567890")
        self.assertEqual(ctx.user_data["dev_action"]["type"], "ads_text")
        msg = types.SimpleNamespace(text="Salom <dunyo>", text_html="<b>Salom</b> &lt;dunyo&gt;")
        await ads.handle_dev_text(ctx.user_data["dev_action"], types.SimpleNamespace(message=msg), ctx, "MENU", "TEXT")
        self.assertEqual(ctx.user_data["dev_action"]["type"], "ads_photo")
        await ads.handle_dev_callback("adsskipphoto", ["dev", "adsskipphoto"], upd, ctx, None, "MENU", "TEXT")
        self.assertEqual(ctx.user_data["dev_action"]["type"], "ads_minutes")

        r = await say("11")  # noto'g'ri daqiqa
        self.assertEqual((r, ctx.user_data["dev_action"]["type"]), ("TEXT", "ads_minutes"))

        await ads.handle_dev_callback("adsmin", ["dev", "adsmin", "5"], upd, ctx, None, "MENU", "TEXT")
        self.assertEqual(ctx.user_data["dev_action"]["interval_min"], 5)
        self.assertEqual(storage.get_ads(), [])  # tasdiqlanmaguncha saqlanmaydi

        await ads.handle_dev_callback("adsok", ["dev", "adsok"], upd, ctx, None, "MENU", "TEXT")
        saved = storage.get_ads()
        self.assertEqual(len(saved), 1)
        self.assertEqual((saved[0]["interval_min"], saved[0]["chat_id"], saved[0]["created_by"]), (5, -1001234567890, 9))
        self.assertEqual(len(self.client.clicked), 1)
        self.assertEqual(saved[0]["text"], "<b>Salom</b> &lt;dunyo&gt;")

        await ads.handle_dev_callback("adsok", ["dev", "adsok"], upd, ctx, None, "MENU", "TEXT")  # dublikat yo'q
        self.assertEqual(len(storage.get_ads()), 1)

        ad_id = saved[0]["id"]
        await ads.handle_dev_callback("adsdelyes", ["dev", "adsdelyes", ad_id], upd, ctx, None, "MENU", "TEXT")
        self.assertEqual(storage.get_ads(), [])
        self.assertNotIn(ad_id, ads._tasks)

    async def test_activation_failure_shows_reason_and_saves_nothing(self):
        self.client = FakeClient({-1001: Channel(1)}, send_errors=[ChatWriteForbiddenError("x")])
        app = self.app()
        ctx = types.SimpleNamespace(user_data={"dev_action": {
            "type": "ads_confirm", "chat_id": -1001, "chat_title": "G", "text": "x", "interval_min": 1}},
            bot=app.bot, application=app)
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=9))
        await ads.handle_dev_callback("adsok", ["dev", "adsok"], upd, ctx, None, "MENU", "TEXT")
        self.assertEqual(storage.get_ads(), [])
        self.assertIn("faollashtirilmadi", self.screens[-1])
        self.assertIn("yozish huquqi", self.screens[-1])


if __name__ == "__main__":
    unittest.main()


class EditAd(AdsBase):
    """✏️ Reklamani o'chirmasdan tahrirlash."""

    def _ad(self):
        return storage.add_ad(-1001, "Guruh A", "Eski matn", 3, 1)

    def test_view_keyboard_has_edit_button(self):
        ad = self._ad()
        cbs = [b.callback_data for row in ads.view_keyboard(ad["id"]).inline_keyboard for b in row]
        self.assertIn(f"dev:adsedit:{ad['id']}", cbs)
        self.assertIn("adsedit", ads.ACTIONS)

    def test_edit_menu_has_three_fields(self):
        ad = self._ad()
        cbs = [b.callback_data for row in ads.edit_menu_keyboard(ad["id"]).inline_keyboard for b in row]
        for f in ("text", "group", "min"):
            self.assertIn(f"dev:adseditf:{ad['id']}:{f}", cbs)

    async def test_edit_text_keeps_ad_and_id(self):
        ad = self._ad()
        new = ads.apply_edit(self.app(), ad["id"], text="Yangi matn")
        self.assertEqual(new["text"], "Yangi matn")
        self.assertEqual(new["id"], ad["id"])
        self.assertEqual(len(storage.get_ads()), 1)

    async def test_edit_interval_reschedules_task(self):
        ad = self._ad()
        app = self.app()
        ads.start_ad(app, ad)
        old_task = ads._tasks[ad["id"]]
        new = ads.apply_edit(app, ad["id"], interval_min=7)
        await asyncio.sleep(0)
        self.assertEqual(new["interval_min"], 7)
        self.assertIsNot(ads._tasks[ad["id"]], old_task)

    async def test_edit_unknown_ad_returns_none(self):
        self.assertIsNone(ads.apply_edit(self.app(), "yoq", text="x"))


class PauseAndSeconds(AdsBase):
    def _cb(self, kb):
        return [b.callback_data for row in kb.inline_keyboard for b in row]

    def test_parse_interval(self):
        self.assertEqual(ads.parse_interval("5"), ("min", 5))
        self.assertEqual(ads.parse_interval("10"), ("min", 10))
        self.assertEqual(ads.parse_interval("3s"), ("sec", 3))
        self.assertEqual(ads.parse_interval("2 sek"), ("sec", 2))
        self.assertEqual(ads.parse_interval("5 soniya"), ("sec", 5))
        for bad in ("0", "11", "6s", "0s", "abc", "", "-1"):
            self.assertIsNone(ads.parse_interval(bad), bad)

    def test_keyboards_have_seconds_1_to_5(self):
        self.assertEqual([c for c in self._cb(ads.minutes_keyboard()) if c.startswith("dev:adssec:")],
                         [f"dev:adssec:{n}" for n in range(1, 6)])
        cbs = self._cb(ads.edit_minutes_keyboard("abc"))
        self.assertEqual([c for c in cbs if c.startswith("dev:adseditsec:abc:")],
                         [f"dev:adseditsec:abc:{n}" for n in range(1, 6)])
        for a in ("adssec", "adseditsec", "adspause", "adsplay"):
            self.assertIn(a, ads.ACTIONS)

    def test_interval_seconds_and_labels(self):
        m = storage.add_ad(-1, "G", "x", 3, 1)
        s = storage.add_ad(-2, "G", "x", 0, 1, interval_sec=4)
        self.assertEqual((ads.interval_seconds(m), ads.interval_seconds(s)), (180, 4))
        self.assertEqual((ads.interval_label(m), ads.interval_label(s)), ("har 3 daqiqada", "har 4 soniyada"))
        self.assertIn("4 sek", ads.menu_text() + str([b.text for r in ads.menu_keyboard().inline_keyboard for b in r]))

    def test_menu_has_pause_and_play_buttons(self):
        ad = storage.add_ad(-1, "G", "x", 1, 1)
        self.assertIn(f"dev:adspause:{ad['id']}", self._cb(ads.menu_keyboard()))
        storage.update_ad(ad["id"], paused=True)
        cbs = self._cb(ads.menu_keyboard())
        self.assertIn(f"dev:adsplay:{ad['id']}", cbs)
        self.assertNotIn(f"dev:adspause:{ad['id']}", cbs)
        self.assertIn("Pauzada", ads.menu_text())
        self.assertIn(f"dev:adsplay:{ad['id']}:v", self._cb(ads.view_keyboard(ad["id"], paused=True)))
        self.assertIn(f"dev:adspause:{ad['id']}:v", self._cb(ads.view_keyboard(ad["id"])))

    async def test_pause_cancels_task_keeps_ad_and_resume_restarts(self):
        self.client = FakeClient({-1001: Channel(1)})
        app = self.app()
        ad = storage.add_ad(-1001, "G", "salom", 1, 5)
        ads.start_ad(app, ad)
        task = ads._tasks[ad["id"]]
        res = ads.pause_ad(ad["id"])
        await asyncio.sleep(0)
        self.assertTrue(res["paused"])
        self.assertTrue(task.cancelled() or task.done())
        self.assertNotIn(ad["id"], ads._tasks)
        self.assertEqual(len(storage.get_ads()), 1)  # o'chirilmaydi
        res = ads.resume_ad(app, ad["id"])
        self.assertFalse(res["paused"])
        self.assertIn(ad["id"], ads._tasks)

    async def test_paused_ad_is_never_sent_and_not_rescheduled(self):
        self.client = FakeClient({-1001: Channel(1)})
        app = self.app()
        ad = storage.add_ad(-1001, "G", "salom", 1, 5)
        storage.update_ad(ad["id"], paused=True)
        ads.reschedule_all(app)
        self.assertEqual(ads._tasks, {})
        ads.start_ad(app, storage.get_ad(ad["id"]), first_delay=0)  # himoya: loopning o'zi ham yubormaydi
        await asyncio.sleep(0.05)
        self.assertEqual(self.client.clicked, [])

    async def test_edit_interval_on_paused_ad_does_not_start_it(self):
        ad = storage.add_ad(-1001, "G", "x", 1, 5)
        ads.pause_ad(ad["id"])
        new = ads.apply_edit(self.app(), ad["id"], **ads.interval_fields("sec", 2))
        self.assertEqual((new["interval_sec"], new["interval_min"], new["paused"]), (2, 0, True))
        self.assertNotIn(ad["id"], ads._tasks)

    async def test_loop_uses_seconds_as_delay(self):
        self.client = FakeClient({-1001: Channel(1)})
        ad = storage.add_ad(-1001, "G", "salom", 0, 5, interval_sec=3)
        delays = []
        real_sleep = asyncio.sleep

        async def fake_sleep(d):
            delays.append(d)
            await real_sleep(0)

        with patch.object(ads.asyncio, "sleep", fake_sleep):
            ads.start_ad(self.app(), ad, first_delay=0)
            for _ in range(200):
                if len(delays) >= 3:
                    break
                await real_sleep(0.01)
        self.assertEqual(delays[0], 0)
        self.assertIn(3, delays[1:])
        self.assertNotIn(0 * 60, delays[1:])

    async def test_dev_flow_seconds_and_pause_callbacks(self):
        # developer modulini almashtirish uchun DevFlow dagi usul
        self.client = FakeClient({-1001234567890: Channel(1234567890, "G")})
        app = self.app()
        ctx = types.SimpleNamespace(user_data={}, bot=app.bot, application=app)
        upd = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=9))
        screens = []

        async def safe_edit(query, text, reply_markup=None, parse_mode=None):
            screens.append(text)

        import handlers
        fake_dev = types.ModuleType("handlers.developer")
        fake_dev._safe_edit_query = safe_edit
        fake_dev._edit_menu = None
        old, old_attr = sys.modules.get("handlers.developer"), getattr(handlers, "developer", None)
        sys.modules["handlers.developer"] = fake_dev
        handlers.developer = fake_dev
        try:
            ctx.user_data["dev_action"] = {"type": "ads_minutes", "chat_id": -1001234567890,
                                           "chat_title": "G", "text": "salom"}
            await ads.handle_dev_callback("adssec", ["dev", "adssec", "6"], upd, ctx, None, "MENU", "TEXT")
            self.assertEqual(ctx.user_data["dev_action"]["type"], "ads_minutes")  # 6 sek — noto'g'ri
            await ads.handle_dev_callback("adssec", ["dev", "adssec", "3"], upd, ctx, None, "MENU", "TEXT")
            self.assertEqual((ctx.user_data["dev_action"]["interval_sec"], ctx.user_data["dev_action"]["interval_min"]), (3, 0))
            self.assertIn("har 3 soniyada", screens[-1])
            await ads.handle_dev_callback("adsok", ["dev", "adsok"], upd, ctx, None, "MENU", "TEXT")
            ad = storage.get_ads()[0]
            self.assertEqual(ad["interval_sec"], 3)
            self.assertEqual(ads.interval_seconds(ad), 3)

            await ads.handle_dev_callback("adspause", ["dev", "adspause", ad["id"]], upd, ctx, None, "MENU", "TEXT")
            self.assertTrue(storage.get_ad(ad["id"])["paused"])
            self.assertNotIn(ad["id"], ads._tasks)
            await ads.handle_dev_callback("adsplay", ["dev", "adsplay", ad["id"], "v"], upd, ctx, None, "MENU", "TEXT")
            self.assertFalse(storage.get_ad(ad["id"])["paused"])
            self.assertIn(ad["id"], ads._tasks)

            # tahrirlash: soniyadan daqiqaga qaytish
            await ads.handle_dev_callback("adseditmin", ["dev", "adseditmin", ad["id"], "2"], upd, ctx, None, "MENU", "TEXT")
            a2 = storage.get_ad(ad["id"])
            self.assertEqual((a2["interval_min"], a2["interval_sec"]), (2, None))
            await ads.handle_dev_callback("adseditsec", ["dev", "adseditsec", ad["id"], "5"], upd, ctx, None, "MENU", "TEXT")
            a3 = storage.get_ad(ad["id"])
            self.assertEqual((a3["interval_min"], a3["interval_sec"]), (0, 5))
        finally:
            if old is None:
                sys.modules.pop("handlers.developer", None)
            else:
                sys.modules["handlers.developer"] = old
            if old_attr is None:
                handlers.__dict__.pop("developer", None)
            else:
                handlers.developer = old_attr


class CancelRegistryTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_stops_running_task(self):
        import cancel_registry
        started = asyncio.Event()
        done = []

        async def job():
            started.set()
            try:
                await asyncio.sleep(30)
                done.append("finished")
            finally:
                cancel_registry.untrack(1, 2, asyncio.current_task())

        task = asyncio.create_task(job())
        cancel_registry.track(1, 2, task)
        await started.wait()
        self.assertEqual(cancel_registry.cancel_user_jobs(1, 2), 1)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(done, [])
        self.assertEqual(cancel_registry.active_count(1, 2), 0)

    async def test_other_users_not_cancelled(self):
        import cancel_registry
        task = asyncio.create_task(asyncio.sleep(5))
        cancel_registry.track(1, 3, task)
        self.assertEqual(cancel_registry.cancel_user_jobs(1, 2), 0)
        self.assertFalse(task.cancelled())
        task.cancel()
        cancel_registry.untrack(1, 3, task)

    async def test_current_task_is_excluded(self):
        import cancel_registry
        cancel_registry.track(5, 5, asyncio.current_task())
        self.assertEqual(cancel_registry.cancel_user_jobs(5, 5), 0)
        cancel_registry.untrack(5, 5, asyncio.current_task())



class AutoJoin(AdsBase):
    def setUp(self):
        super().setUp()
        self._p = [
            patch.object(ads, "_join_channel_request", lambda e: ("join", e)),
            patch.object(ads, "_import_invite_request", lambda h: ("import", h)),
            patch.object(ads, "_check_invite_request", lambda h: ("check", h)),
        ]
        for p in self._p:
            p.start()
        ads._bot = None

    def tearDown(self):
        for p in self._p:
            p.stop()
        ads._bot = None
        super().tearDown()

    def test_parse_links(self):
        self.assertEqual(ads.parse_chat_ref("https://t.me/my_group"), "@my_group")
        self.assertEqual(ads.parse_chat_ref("t.me/my_group/123"), "@my_group")
        self.assertEqual(ads.parse_chat_ref("https://t.me/+AbCdEfGh12345"), "+AbCdEfGh12345")
        self.assertEqual(ads.parse_chat_ref("t.me/joinchat/AbCdEfGh12345"), "+AbCdEfGh12345")
        self.assertEqual(ads.parse_chat_ref("tg://join?invite=AbCdEfGh12345"), "+AbCdEfGh12345")
        self.assertIsNone(ads.parse_chat_ref("t.me/ab"))

    async def test_public_group_left_account_joins(self):
        self.client = JoinClient({"@my_group": types.SimpleNamespace(id=42, title="G", username="my_group", left=True)})
        self.client.joined_chat = Channel(42, "G", "my_group")
        type(self.client.joined_chat).__name__  # Channel
        chat, err = await ads.check_group("@my_group")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [("join", ("input", "my_group"))])
        self.assertEqual(chat.id, -10042)

    async def test_member_group_is_not_joined_again(self):
        self.client = JoinClient({"@my_group": Channel(42, "G", "my_group")})
        chat, err = await ads.check_group("@my_group")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [])

    async def test_invite_link_joins(self):
        self.client = JoinClient({})
        self.client.joined_chat = Channel(55, "Private")
        chat, err = await ads.check_group("https://t.me/+AbCdEfGh12345")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [("import", "AbCdEfGh12345")])
        self.assertEqual((chat.id, chat.title), (-10055, "Private"))

    async def test_invite_already_participant_uses_check(self):
        class UserAlreadyParticipantError(Exception):
            pass
        self.client = JoinClient({})
        self.client.join_error = UserAlreadyParticipantError()
        chat, err = await ads.check_group("t.me/+AbCdEfGh12345")
        self.assertIsNone(err)
        self.assertEqual(chat.id, -10077)

    async def test_numeric_id_bot_gives_invite_link(self):
        class Bot:
            calls = []
            async def get_chat(self, cid):
                if cid != -1001234567890:
                    raise ValueError("no")
                return types.SimpleNamespace(username=None, invite_link=None)
            async def create_chat_invite_link(self, cid, name=None):
                return types.SimpleNamespace(invite_link="https://t.me/+ZzYyXxWw9999")
        ads.set_bot(Bot())
        self.client = JoinClient({})
        self.client.joined_chat = Channel(1234567890, "Private")
        chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [("import", "ZzYyXxWw9999")])
        self.assertEqual(chat.id, -1001234567890)

    async def test_numeric_id_bot_public_username(self):
        class Bot:
            async def get_chat(self, cid):
                return types.SimpleNamespace(username="pub_group", invite_link=None)
        ads.set_bot(Bot())
        self.client = JoinClient({})
        self.client.joined_chat = Channel(9, "Pub", "pub_group")
        chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [("join", ("input", "pub_group"))])

    async def test_numeric_id_without_bot_access_fails_clearly(self):
        self.client = JoinClient({})
        chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(chat)
        self.assertIn("avtomatik qo'shila olmadi", err)

    async def test_join_error_is_reported(self):
        class InviteHashExpiredError(Exception):
            pass
        self.client = JoinClient({})
        self.client.join_error = InviteHashExpiredError()
        chat, err = await ads.check_group("t.me/+AbCdEfGh12345")
        self.assertIsNone(chat)
        self.assertIn("eskirgan", err)

    async def test_send_ad_joins_when_account_not_member(self):
        self.client = JoinClient({-1001: types.SimpleNamespace(id=1, title="G", username="my_group", left=True)})
        self.client.joined_chat = Channel(1, "G", "my_group")
        ad = storage.add_ad(-1001, "G", "salom", 3, 1)
        await ads.send_ad(ad, self.app())
        self.assertEqual(self.client.requests, [("join", ("input", "my_group"))])
        self.assertEqual(len(self.client.queries), 1)

    async def test_numeric_id_joins_via_link_from_other_accounts(self):
        from handlers import groups

        async def find_group(ref):
            return {"link": "https://t.me/+OtherAcc12345", "link_by": "2-akkaunt", "accounts": []}
        self.client = JoinClient({})
        self.client.joined_chat = Channel(1234567890, "Private")
        with patch.object(groups, "find_group", find_group):
            chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(err)
        self.assertEqual(self.client.requests, [("import", "OtherAcc12345")])
        self.assertEqual(chat.id, -1001234567890)

    async def test_link_found_but_join_fails_shows_link(self):
        from handlers import groups

        class ChannelsTooMuchError(Exception):
            pass

        async def find_group(ref):
            return {"link": "https://t.me/+OtherAcc12345", "link_by": "2-akkaunt", "accounts": []}
        self.client = JoinClient({})
        self.client.join_error = ChannelsTooMuchError()
        with patch.object(groups, "find_group", find_group):
            chat, err = await ads.check_group("-1001234567890")
        self.assertIsNone(chat)
        self.assertIn("https://t.me/+OtherAcc12345", err)
        self.assertIn("limit", err)
