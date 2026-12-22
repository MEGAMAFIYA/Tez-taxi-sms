"""
📢 Reklama — /developer > 📢 Reklama (FAQAT adminlar).

Oqim:
  1. 📢 Reklama bosiladi → FAOL reklamalar ro'yxati chiqadi (yo'q bo'lsa — bo'sh).
  2. ➕ Reklama qo'shish → guruh ID → matn → interval (1..10 daqiqa yoki 1..5 soniya) → tasdiqlash.
  2b. Mavjud reklamani ⏸ pauzaga qo'yish / ▶️ qayta yoqish (o'chirmasdan).
  3. Tasdiqlangach BIRINCHI xabar darhol yuboriladi, so'ng har N daqiqada
     shu matn qayta-qayta yuboriladi.

Xabar BOT nomidan emas, ulangan Telegram AKKAUNT (Telethon StringSession:
TG_API_ID / TG_API_HASH / TG_SESSION — telegram_mtproto.py) nomidan yuboriladi.
Oddiy akkaunt xabar ostiga tugma qo'sha olmaydi, shuning uchun yuborish INLINE
orqali amalga oshadi: akkaunt "@Bot ad:<id>" inline so'rovini bajaradi, bot
(handlers/inline_query.py > on_inline_ad_query) reklama matni va "🤖 Talaba AI"
tugmasi bilan natija qaytaradi, akkaunt uni guruhga yuboradi. Natijada xabar
akkauntdan ("via @Bot" belgisi bilan) chiqadi va ostida botga o'tish tugmasi bo'ladi.

Saqlash: storage.py (ads) — deployda yo'qolmaydi (Neon/Upstash/GitHub bo'lsa).
Rejalashtirish: handlers/reminders.py dagi kabi asyncio.create_task; bot qayta
ishga tushganda bot.py > _post_init > reschedule_all() hammasini tiklaydi.

Matn HTML sifatida saqlanadi (Telegram'da yozilgan qalin/kursiv/havola
formatlari saqlanadi); parse_mode="HTML" bilan yuboriladi.

Guruhga yuborib bo'lmay qolsa (bot chiqarib yuborilgan, guruh o'chirilgan,
yozish huquqi olingan) reklama AVTOMATIK to'xtatiladi va uni qo'shgan admin
xabardor qilinadi — bot behuda har daqiqada xato olib turmaydi.
"""

import asyncio
import html
import io
import logging
import re
import uuid
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import config
import storage
import telegram_mtproto

logger = logging.getLogger(__name__)

MIN_INTERVAL = 1
MAX_INTERVAL = 10            # daqiqa
MIN_SEC = 1
MAX_SEC = 5                  # soniya (1..5) — "tez" rejim
MAX_TEXT_LEN = 4096          # Telegram bitta xabar chegarasi
MAX_FAILURES = 5             # ketma-ket shuncha xatodan keyin reklama to'xtatiladi
RESTART_FIRST_DELAY_SEC = 60  # qayta ishga tushgandan keyin birinchi yuborishgacha (maks.)
BUTTON_LABEL = "🚕 TEZ TAXI"
BOT_AD_PREFIX = "bot_"        # 🤖 BOT reklamasi inline kaliti: "ad:bot_<id>"

ACTIONS = {"ads", "adsadd", "adsview", "adsdel", "adsdelyes", "adsmin", "adssec", "adsok",
           "adsedit", "adseditf", "adseditmin", "adseditsec", "adspause", "adsplay", "adsskipphoto",
           "adspeople", "adspeopleoff", "adspeopleset"}

# Bu xatolar takrorlanmaydi — yuborishning o'zi imkonsiz bo'lib qolgan (Telethon
# xato klasslari nomi bo'yicha tekshiriladi: Telethon testlarda bo'lmasligi mumkin).
_PERMANENT_ERRORS = {
    "AdAccountError", "ChatWriteForbiddenError", "UserBannedInChannelError", "ChannelPrivateError",
    "ChatAdminRequiredError", "UserNotParticipantError", "ChannelBannedError", "ChatRestrictedError",
    "PeerIdInvalidError", "BotInlineDisabledError", "AuthKeyUnregisteredError", "SessionRevokedError",
    "SessionExpiredError", "UserDeactivatedError", "UserDeactivatedBanError", "ChatIdInvalidError",
    "ChannelsTooMuchError", "InviteHashExpiredError", "InviteHashInvalidError", "InviteRequestSentError",
    "UsernameNotOccupiedError", "UsernameInvalidError",
}
_WAIT_ERRORS = {"FloodWaitError", "SlowModeWaitError"}

# Hozirgi ulangan akkaunt ID si (inline so'rovni faqat shu akkaunt/adminlar bajara olsin).
_session_user_id: int | None = None
_session_user_idx: int | None = None
_session_users: dict[int, int] = {}  # _session_user_id qaysi akkauntga tegishli (asosiy akkaunt almashsa yangilanadi)

_tasks: dict[str, asyncio.Task] = {}


class AdAccountError(Exception):
    """Akkaunt sozlanmagan / guruh topilmadi — qayta urinish foydasiz."""




# ============================================================
# Yordamchilar
# ============================================================

def _esc(value) -> str:
    return html.escape(str(value), quote=False)


def _plain(text_html: str) -> str:
    """HTML matndan teglarni olib tashlab, oddiy ko'rinishini qaytaradi (preview uchun)."""
    return html.unescape(re.sub(r"<[^>]+>", "", text_html or ""))


def _preview(text_html: str, limit: int = 300) -> str:
    plain = _plain(text_html).strip()
    return plain if len(plain) <= limit else plain[:limit].rstrip() + "…"


def interval_seconds(ad: dict) -> int:
    """Reklama intervali soniyada: interval_sec berilgan bo'lsa shu, aks holda daqiqa*60."""
    sec = ad.get("interval_sec")
    if sec:
        return int(sec)
    return int(ad["interval_min"]) * 60


def interval_label(ad: dict) -> str:
    """'har 5 soniyada' / 'har 3 daqiqada' (ad ham, tasdiqlash holati ham bo'ladi)."""
    sec = ad.get("interval_sec")
    return f"har {int(sec)} soniyada" if sec else f"har {ad['interval_min']} daqiqada"


def interval_short(ad: dict) -> str:
    sec = ad.get("interval_sec")
    return f"{int(sec)} sek" if sec else f"{ad['interval_min']} daq"


def interval_fields(unit: str, n: int) -> dict:
    """Tanlangan birlikdan saqlanadigan maydonlar. unit: 'min' yoki 'sec'."""
    if unit == "sec":
        return {"interval_min": 0, "interval_sec": int(n)}
    return {"interval_min": int(n), "interval_sec": None}


_INTERVAL_RE = re.compile(r"^(\d{1,3})\s*(s|sek|sec|soniya)?$", re.IGNORECASE)


def parse_interval(raw: str):
    """Matndan interval: '5' → ('min', 5), '3s' / '3 sek' / '3 soniya' → ('sec', 3). Noto'g'ri bo'lsa None."""
    m = _INTERVAL_RE.match((raw or "").strip())
    if not m:
        return None
    n = int(m.group(1))
    if m.group(2):
        return ("sec", n) if MIN_SEC <= n <= MAX_SEC else None
    return ("min", n) if MIN_INTERVAL <= n <= MAX_INTERVAL else None


def _status(ad: dict) -> str:
    return "⏸ Pauzada" if ad.get("paused") else "▶️ Ishlayapti"


def _back(callback_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Orqaga", callback_data=callback_data)]])


def build_markup() -> InlineKeyboardMarkup:
    """Guruhga yuborilgan reklama ostidagi 'botga o'tish' tugmasi."""
    from handlers import mention_dispatch  # kech import: haqiqiy username post_init'da o'rnatiladi
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(BUTTON_LABEL, url=f"https://t.me/{mention_dispatch.get_bot_username()}")
    ]])


def describe_error(exc: Exception) -> str:
    """Adminga ko'rsatiladigan tushunarli xato matni."""
    name = type(exc).__name__
    if name == "AdAccountError":
        return str(exc)
    if name in ("ChatWriteForbiddenError", "ChatRestrictedError", "UserBannedInChannelError", "ChannelBannedError"):
        return "Akkauntning bu guruhga xabar yozish huquqi yo'q (yoki guruhdan cheklangan)."
    if name in ("ChannelPrivateError", "UserNotParticipantError", "PeerIdInvalidError", "ChatIdInvalidError"):
        return "Akkaunt bu guruhda a'zo emas yoki guruhga kira olmaydi."
    if name == "ChannelsTooMuchError":
        return "Akkaunt juda ko'p guruh/kanalga a'zo (limit) — yangi guruhga qo'shila olmadi. Keraksiz guruhlardan chiqing."
    if name in ("InviteHashExpiredError", "InviteHashInvalidError"):
        return "Taklif havolasi eskirgan yoki noto'g'ri. Yangi havola yuboring."
    if name == "InviteRequestSentError":
        return "Guruhga qo'shilish so'rovi yuborildi — guruh admini tasdiqlashi kerak. Tasdiqlangach qayta urinib ko'ring."
    if name in ("UsernameNotOccupiedError", "UsernameInvalidError"):
        return "Bunday @username topilmadi."
    if name == "ChatAdminRequiredError":
        return "Bu yerga yozish uchun akkaunt administrator bo'lishi kerak (kanal bo'lishi mumkin)."
    if name == "BotInlineDisabledError":
        return "Bot uchun inline rejim o'chirilgan (@BotFather > Bot Settings > Inline Mode)."
    if name in ("AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError",
                "UserDeactivatedError", "UserDeactivatedBanError"):
        return "Akkaunt sessiyasi yaroqsiz — TG_SESSION ni qaytadan yarating."
    if name in _WAIT_ERRORS:
        return f"Telegram vaqtincha cheklov qo'ydi ({getattr(exc, 'seconds', '?')} soniya)."
    return f"{name}: {exc}"


# ============================================================
# Ekranlar
# ============================================================

def _visible_ads(user_id: int | None):
    if user_id is None or user_id in config.ADMIN_IDS:
        return storage.get_ads()
    return [a for a in storage.get_ads() if int(a.get("created_by", 0)) == int(user_id or 0)]


def _owns_ad(user_id: int | None, ad: dict | None) -> bool:
    return bool(ad and (user_id is None or user_id in config.ADMIN_IDS or int(ad.get("created_by", 0)) == int(user_id or 0)))


def menu_text(user_id: int | None = None) -> str:
    ads = _visible_ads(user_id)
    lines = ["📢 <b>Reklama</b>\n"]
    if not telegram_mtproto.is_configured():
        lines.append(
            "⚠️ <i>Akkaunt ulanmagan: TG_API_ID, TG_API_HASH va TG_SESSION sozlanmaguncha "
            "reklama yuborib bo'lmaydi.</i>\n"
        )
    else:
        lines.append("👤 <i>Xabarlar ulangan Telegram akkaunt nomidan yuboriladi.</i>\n")
    if not ads:
        lines.append("<i>Hozircha faol reklama yo'q.</i>")
    else:
        paused = sum(1 for a in ads if a.get("paused"))
        head = f"Reklamalar: <b>{len(ads)}</b>"
        if paused:
            head += f" (⏸ pauzada: {paused})"
        lines.append(head + "\n")
        for i, ad in enumerate(ads, start=1):
            title = _esc(ad.get("chat_title") or ad["chat_id"])
            lines.append(
                f"{i}. 📍 <b>{title}</b> (<code>{ad['chat_id']}</code>)\n"
                f"   ⏱ {interval_label(ad)} · {_status(ad)}\n"
                f"   💬 {_esc(_preview(ad['text'], 80))}"
            )
    return "\n".join(lines)


def _people_setting_key(account_idx: int | None) -> str:
    return f"ads_people_{int(account_idx or 1)}"


def _people_count(account_idx: int | None) -> int | None:
    value = storage.get_group_setting(_people_setting_key(account_idx))
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= 10 else None


def menu_keyboard(user_id: int | None = None, account_idx: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    for ad in _visible_ads(user_id):
        paused = bool(ad.get("paused"))
        label = f"{'⏸' if paused else '📍'} {ad.get('chat_title') or ad['chat_id']} · {interval_short(ad)}"
        toggle = (InlineKeyboardButton("▶️", callback_data=f"dev:adsplay:{ad['id']}") if paused
                  else InlineKeyboardButton("⏸", callback_data=f"dev:adspause:{ad['id']}"))
        rows.append([InlineKeyboardButton(label[:50], callback_data=f"dev:adsview:{ad['id']}"), toggle])
    people = _people_count(account_idx)
    if people is None:
        rows.append([InlineKeyboardButton("👥 Odam soni belgilash", callback_data="dev:adspeople")])
    else:
        rows.append([
            InlineKeyboardButton(f"👥 Odam soni ({people})", callback_data="dev:adspeople"),
            InlineKeyboardButton("🗑 O'chirish", callback_data="dev:adspeopleoff"),
        ])
    rows.append([InlineKeyboardButton("➕ Reklama qo'shish", callback_data="dev:adsadd")])
    rows.append([InlineKeyboardButton("🔄 Yangilash", callback_data="dev:ads")])
    rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:menu")])
    return InlineKeyboardMarkup(rows)


def view_text(ad: dict) -> str:
    return (
        "📢 <b>Reklama</b>\n\n"
        f"📍 Guruh: <b>{_esc(ad.get('chat_title') or '—')}</b> (<code>{ad['chat_id']}</code>)\n"
        f"⏱ Interval: <b>{interval_label(ad)}</b>\n"
        f"📶 Holat: <b>{_status(ad)}</b>\n\n"
        f"💬 Matn:\n{_esc(_preview(ad['text'], 800))}"
    )


def view_keyboard(ad_id: str, paused: bool = False) -> InlineKeyboardMarkup:
    toggle = (InlineKeyboardButton("▶️ Davom ettirish (play)", callback_data=f"dev:adsplay:{ad_id}:v") if paused
              else InlineKeyboardButton("⏸ Pauza", callback_data=f"dev:adspause:{ad_id}:v"))
    return InlineKeyboardMarkup([
        [toggle],
        [InlineKeyboardButton("✏️ Tahrirlash", callback_data=f"dev:adsedit:{ad_id}")],
        [InlineKeyboardButton("🗑 To'xtatish va o'chirish", callback_data=f"dev:adsdel:{ad_id}")],
        [InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:ads")],
    ])


def group_prompt_text() -> str:
    return (
        "➕ <b>Reklama qo'shish</b> — 1/3\n\n"
        "Reklama yuboriladigan <b>guruh ID</b> raqamini yuboring.\n"
        "Masalan: <code>-1001234567890</code>\n\n"
        "Ulangan <b>akkaunt</b> shu guruhda a'zo bo'lishi va yozish huquqiga ega bo'lishi kerak "
        "(xabar akkaunt nomidan yuboriladi). Ochiq guruh bo'lsa, <code>@username</code> ham bo'ladi."
    )


def text_prompt_text(chat_title: str) -> str:
    return (
        "➕ <b>Reklama qo'shish</b> — 2/3\n\n"
        f"✅ Guruh: <b>{_esc(chat_title)}</b>\n\n"
        "Endi <b>reklama matnini</b> yuboring.\n"
        "Qalin, kursiv, havola kabi formatlar saqlanadi. "
        f"Matn ostiga avtomatik <b>{_esc(BUTTON_LABEL)}</b> tugmasi qo'shiladi."
    )


def photo_prompt_text() -> str:
    return (
        "🖼 <b>Reklama rasmi</b>\n\n"
        "Matn bilan birga yuboriladigan rasmni jo'nating. "
        "Agar rasm kerak bo'lmasa, <b>Rasmsiz davom etish</b> tugmasini bosing."
    )


def photo_prompt_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➡️ Rasmsiz davom etish", callback_data="dev:adsskipphoto")],
        [InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:ads")],
    ])


def minutes_prompt_text() -> str:
    return (
        "➕ <b>Reklama qo'shish</b> — 3/3\n\n"
        f"Qancha vaqtda bir marta yuborilsin?\n"
        f"• <b>Daqiqa</b>: {MIN_INTERVAL}–{MAX_INTERVAL} (raqam tugmalari yoki raqam yozing)\n"
        f"• <b>Soniya</b>: {MIN_SEC}–{MAX_SEC} (\"sek\" tugmalari yoki <code>3s</code> deb yozing)"
    )


def minutes_keyboard() -> InlineKeyboardMarkup:
    nums = list(range(MIN_INTERVAL, MAX_INTERVAL + 1))
    rows = [
        [InlineKeyboardButton(str(n), callback_data=f"dev:adsmin:{n}") for n in nums[i:i + 5]]
        for i in range(0, len(nums), 5)
    ]
    rows.append([InlineKeyboardButton(f"{n} sek", callback_data=f"dev:adssec:{n}")
                 for n in range(MIN_SEC, MAX_SEC + 1)])
    rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:ads")])
    return InlineKeyboardMarkup(rows)


def confirm_text(action: dict) -> str:
    return (
        "✅ <b>Tasdiqlang</b>\n\n"
        f"📍 Guruh: <b>{_esc(action['chat_title'])}</b> (<code>{action['chat_id']}</code>)\n"
        f"⏱ Interval: <b>{interval_label(action)}</b>\n\n"
        f"💬 Matn:\n{_esc(_preview(action['text'], 600))}\n"
        + ("🖼 Rasm: biriktirilgan\n" if action.get("photo_file_id") else "🖼 Rasm: yo'q\n") + "\n"
        "Tasdiqlasangiz, birinchi xabar <b>darhol</b> yuboriladi, keyin "
        f"{interval_label(action)} takrorlanadi."
    )


def confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Tasdiqlash", callback_data="dev:adsok")],
        [InlineKeyboardButton("❌ Bekor qilish", callback_data="dev:ads")],
    ])



# ============================================================
# ✏️ Tahrirlash (reklamani o'chirmasdan ma'lumotini o'zgartirish)
# ============================================================

def edit_menu_text(ad: dict) -> str:
    return (
        "✏️ <b>Reklamani tahrirlash</b>\n\n"
        f"📍 Guruh: <b>{_esc(ad.get('chat_title') or '—')}</b> (<code>{ad['chat_id']}</code>)\n"
        f"⏱ Interval: <b>{interval_label(ad)}</b>\n\n"
        f"💬 Matn:\n{_esc(_preview(ad['text'], 600))}\n\n"
        "Qaysi ma'lumotni o'zgartirmoqchisiz?"
    )


def edit_menu_keyboard(ad_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Matnni o'zgartirish", callback_data=f"dev:adseditf:{ad_id}:text")],
        [InlineKeyboardButton("📍 Guruhni o'zgartirish", callback_data=f"dev:adseditf:{ad_id}:group")],
        [InlineKeyboardButton("⏱ Intervalni o'zgartirish", callback_data=f"dev:adseditf:{ad_id}:min")],
        [InlineKeyboardButton("⬅️ Orqaga", callback_data=f"dev:adsview:{ad_id}")],
    ])


def _edit_cancel(ad_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Bekor qilish", callback_data=f"dev:adsedit:{ad_id}")]])


def edit_text_prompt(ad: dict) -> str:
    return (
        "✏️ <b>Matnni o'zgartirish</b>\n\n"
        f"Hozirgi matn:\n{_esc(_preview(ad['text'], 600))}\n\n"
        "Yangi <b>reklama matnini</b> yuboring (qalin, kursiv, havola formatlari saqlanadi)."
    )


def edit_group_prompt(ad: dict) -> str:
    return (
        "✏️ <b>Guruhni o'zgartirish</b>\n\n"
        f"Hozirgi guruh: <b>{_esc(ad.get('chat_title') or '—')}</b> (<code>{ad['chat_id']}</code>)\n\n"
        "Yangi <b>guruh ID</b> raqamini (yoki <code>@username</code>) yuboring."
    )


def edit_minutes_prompt(ad: dict) -> str:
    return (
        "✏️ <b>Intervalni o'zgartirish</b>\n\n"
        f"Hozir: <b>{interval_label(ad)}</b>.\n"
        f"Yangi qiymatni tanlang: daqiqa {MIN_INTERVAL}–{MAX_INTERVAL}, soniya {MIN_SEC}–{MAX_SEC} "
        "(yozsangiz: <code>5</code> = daqiqa, <code>3s</code> = soniya)."
    )


def edit_minutes_keyboard(ad_id: str) -> InlineKeyboardMarkup:
    nums = list(range(MIN_INTERVAL, MAX_INTERVAL + 1))
    rows = [
        [InlineKeyboardButton(str(n), callback_data=f"dev:adseditmin:{ad_id}:{n}") for n in nums[i:i + 5]]
        for i in range(0, len(nums), 5)
    ]
    rows.append([InlineKeyboardButton(f"{n} sek", callback_data=f"dev:adseditsec:{ad_id}:{n}")
                 for n in range(MIN_SEC, MAX_SEC + 1)])
    rows.append([InlineKeyboardButton("❌ Bekor qilish", callback_data=f"dev:adsedit:{ad_id}")])
    return InlineKeyboardMarkup(rows)


def apply_edit(application, ad_id: str, **fields) -> dict | None:
    """Reklamani saqlangan holda yangilaydi. Interval yoki guruh o'zgarsa, fon vazifasi
    yangi sozlama bilan qayta rejalashtiriladi (matn har yuborishda storage'dan o'qiladi)."""
    ad = storage.update_ad(ad_id, **fields)
    if ad and not ad.get("paused") and (
            "interval_min" in fields or "interval_sec" in fields or "chat_id" in fields):
        start_ad(application, ad)
    return ad

# ============================================================
# Guruhni tekshirish
# ============================================================

_LINK_RE = re.compile(r"^(?:https?://)?(?:t|telegram)\.me/(.+?)/?$", re.I)
_INVITE_RE = re.compile(r"^(?:\+|joinchat/)([A-Za-z0-9_-]{8,})$")
_USERNAME_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)*$")


def is_invite_ref(ref) -> bool:
    return isinstance(ref, str) and ref.startswith("+")


def parse_chat_ref(raw: str):
    """'-1001234567890' -> int, '@guruh' / 't.me/guruh' -> '@guruh',
    't.me/+HASH' / 't.me/joinchat/HASH' / 'tg://join?invite=HASH' -> '+HASH', aks holda None."""
    raw = (raw or "").strip()
    if re.fullmatch(r"-?\d{5,20}", raw):
        return int(raw)
    if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", raw):
        return raw
    m = re.match(r"^tg://join\?invite=([A-Za-z0-9_-]{8,})$", raw, re.I)
    if m:
        return "+" + m.group(1)
    m = _LINK_RE.match(raw)
    if m:
        tail = m.group(1).split("?")[0]
        inv = _INVITE_RE.match(tail)
        if inv:
            return "+" + inv.group(1)
        um = _USERNAME_RE.match(tail)
        if um and not tail.startswith("+"):
            return "@" + um.group(1)
    return None


def _peer_id(entity) -> int:
    """Telethon entity -> '-100...' (kanal/superguruh), '-...' (oddiy guruh) yoki user ID."""
    name = type(entity).__name__
    if name in ("Channel", "ChannelForbidden"):
        return int(f"-100{entity.id}")
    if name in ("Chat", "ChatForbidden"):
        return -int(entity.id)
    return int(entity.id)


def _candidates(ref) -> list:
    """Admin ko'pincha '-100' siz ID yuboradi (masalan 1276198486) — shuning uchun
    musbat son uchun superguruh (-100...), oddiy guruh (-...) va oxirida user variantlari sinaladi."""
    if isinstance(ref, str):
        return [ref]
    if ref < 0:
        return [ref]
    return [int(f"-100{ref}"), -ref, ref]


_DIALOGS_REWARM_SEC = 300


async def _account_client(account_idx: int | None = None):
    """Admin uchun asosiy, obunachi uchun faqat o'ziga biriktirilgan client."""
    global _session_user_id, _session_user_idx
    idx = int(account_idx or 1)
    if idx == 1 and not telegram_mtproto.is_configured():
        raise AdAccountError("Akkaunt ulanmagan: TELEGRAM_API_ID, TELEGRAM_API_HASH va TELEGRAM_SESSION sozlang.")
    try:
        client = await (telegram_mtproto.get_client() if idx == 1 else telegram_mtproto.get_client(idx))
    except RuntimeError as exc:
        raise AdAccountError(str(exc)) from exc
    me = await client.get_me()
    _session_users[int(me.id)] = idx
    if idx == (telegram_mtproto.primary_index() or 1):
        _session_user_id, _session_user_idx = int(me.id), idx
    return client


async def _find_entity(client, ref):
    """Akkaunt HOZIR ko'ra oladigan guruhni topadi; topilmasa None. StringSession entity keshini
    saqlamaydi, shuning uchun topilmasa dialoglar bir marta yuklanib, qayta uriniladi."""
    import time
    if is_invite_ref(ref):
        return None  # taklif havolasi — faqat qo'shilish orqali ochiladi
    warmed = False
    for candidate in _candidates(ref):
        for attempt in (0, 1):
            try:
                return await client.get_entity(candidate)
            except (ValueError, KeyError):
                if attempt == 0 and not warmed and not isinstance(candidate, str):
                    last = getattr(client, "_ads_dialogs_warm_at", None)
                    now = time.monotonic()
                    if last is None or now - last > _DIALOGS_REWARM_SEC:
                        client._ads_dialogs_warm_at = now
                        try:
                            await client.get_dialogs(limit=1000)
                        except Exception as exc:
                            logger.warning("📢 get_dialogs xato: %s: %s", type(exc).__name__, exc)
                    warmed = True
                    continue
                break
            except Exception as exc:
                logger.info("📢 get_entity(%r) xato: %s: %s", candidate, type(exc).__name__, exc)
                break
    return None


# ------------------------------------------------------------
# Guruhga avtomatik qo'shilish
#
# Akkaunt guruhda a'zo bo'lmasa, reklama/kontakt amallari to'xtab qolmasin:
#   1) @username (yoki t.me/username)      -> akkaunt ommaviy guruhga o'zi qo'shiladi;
#   2) taklif havolasi (t.me/+HASH)        -> akkaunt havola orqali qo'shiladi;
#   3) raqamli ID                          -> BOT guruhdan username yoki yangi taklif havolasi
#      oladi (bot guruhda admin bo'lib, "foydalanuvchilarni taklif qilish" huquqi bo'lsa),
#      akkaunt shu orqali qo'shiladi.
# ------------------------------------------------------------

_bot = None  # python-telegram-bot Bot (bot.py > _post_init > set_bot)


def set_bot(bot) -> None:
    global _bot
    _bot = bot


def _join_channel_request(input_entity):
    from telethon.tl.functions.channels import JoinChannelRequest
    return JoinChannelRequest(input_entity)


def _import_invite_request(invite_hash: str):
    from telethon.tl.functions.messages import ImportChatInviteRequest
    return ImportChatInviteRequest(invite_hash)


def _check_invite_request(invite_hash: str):
    from telethon.tl.functions.messages import CheckChatInviteRequest
    return CheckChatInviteRequest(invite_hash)


def _first_chat(result):
    for chat in (getattr(result, "chats", None) or []):
        if type(chat).__name__ in ("Channel", "Chat"):
            return chat
    return None


async def _join_public(client, username: str):
    username = username.lstrip("@")
    input_entity = await client.get_input_entity(username)
    result = await client(_join_channel_request(input_entity))
    logger.info("AD_AUTO_JOIN ok via=username target=@%s", username)
    return _first_chat(result) or await client.get_entity(username)


async def _join_invite(client, invite_hash: str):
    invite_hash = invite_hash.lstrip("+")
    try:
        result = await client(_import_invite_request(invite_hash))
    except Exception as exc:
        if type(exc).__name__ != "UserAlreadyParticipantError":
            raise
        info = await client(_check_invite_request(invite_hash))  # allaqachon a'zo — guruhni havoladan olamiz
        chat = getattr(info, "chat", None)
        if chat is None:
            raise
        return chat
    logger.info("AD_AUTO_JOIN ok via=invite")
    chat = _first_chat(result)
    if chat is None:
        raise AdAccountError("Guruhga qo'shilindi, lekin guruh ma'lumotini olib bo'lmadi. Qayta urinib ko'ring.")
    return chat


async def _bot_join_target(chat_id: int):
    """Raqamli ID uchun BOT tomonidan: ('username', 'name') yoki ('invite', 'HASH'); topilmasa None."""
    if _bot is None:
        return None
    for candidate in _candidates(chat_id):
        if isinstance(candidate, int) and candidate >= 0:
            continue
        try:
            chat = await _bot.get_chat(candidate)
        except Exception as exc:
            logger.info("AD_AUTO_JOIN bot.get_chat(%s) xato: %s: %s", candidate, type(exc).__name__, exc)
            continue
        username = getattr(chat, "username", None)
        if username:
            return ("username", username)
        link = None
        try:
            created = await _bot.create_chat_invite_link(candidate, name="Tez Taxi akkaunt")
            link = getattr(created, "invite_link", None)
        except Exception as exc:
            logger.info("AD_AUTO_JOIN bot taklif havolasi yarata olmadi (%s): %s: %s",
                        candidate, type(exc).__name__, exc)
            link = getattr(chat, "invite_link", None)
        link_m = _LINK_RE.match(link or "")
        inv = _INVITE_RE.match(link_m.group(1)) if link_m else None
        if inv:
            return ("invite", inv.group(1))
    return None


async def _join_from_link(client, link: str):
    """t.me/username yoki t.me/+HASH havolasi orqali qo'shiladi."""
    ref = parse_chat_ref(link)
    if ref is None:
        return None
    return await (_join_invite(client, ref) if is_invite_ref(ref) else _join_public(client, ref))


async def _link_from_other_accounts(ref, hint: dict | None):
    """Barcha akkauntlar (va bot) orasidan shu guruhni qidirib, qo'shilish havolasini topadi
    (handlers/groups.py > find_group — «🔎 Guruh qidirish» bilan bir xil funksiya)."""
    try:
        from handlers import groups
        result = await groups.find_group(ref)
    except Exception as exc:
        logger.info("AD_AUTO_JOIN akkauntlardan qidirish xato: %s: %s", type(exc).__name__, exc)
        return None
    link = result.get("link")
    if hint is not None and link:
        hint["link"], hint["link_by"] = link, result.get("link_by")
    return link


async def _auto_join(client, ref, known=None, hint: dict | None = None):
    """Akkauntni guruhga qo'shadi va guruh entity'sini qaytaradi; imkoni bo'lmasa None.
    known — akkaunt ko'rgan, lekin a'zo bo'lmagan guruh (ma'lum bo'lsa, username'i ishlatiladi)."""
    if known is not None and getattr(known, "username", None):
        return await _join_public(client, known.username)
    if is_invite_ref(ref):
        return await _join_invite(client, ref)
    if isinstance(ref, str):
        return await _join_public(client, ref)
    target = await _bot_join_target(int(ref))
    if not target:
        # Bot guruhda emas — boshqa akkauntlardan qidirib, ulardan havola olamiz.
        link = await _link_from_other_accounts(int(ref), hint)
        if not link:
            return None
        try:
            return await _join_from_link(client, link)
        except Exception as exc:
            if hint is not None:
                hint["join_error"] = describe_error(exc)
            logger.info("AD_AUTO_JOIN havola orqali qo'shilmadi: %s: %s", type(exc).__name__, exc)
            return None
    kind, value = target
    return await (_join_public(client, value) if kind == "username" else _join_invite(client, value))


async def _resolve_entity(client, ref):
    """Akkaunt ko'ra oladigan guruhni topadi. Akkaunt guruhda a'zo bo'lmasa — avtomatik qo'shiladi
    (_auto_join). Qo'shilib bo'lmasa AdAccountError ko'tariladi."""
    entity = await _find_entity(client, ref)
    # @username orqali topilgan guruh akkaunt a'zo bo'lmasa ham "topilgan" bo'ladi — `left` shuni bildiradi.
    if entity is not None and getattr(entity, "left", False) is not True:
        return entity
    logger.info("AD_AUTO_JOIN try ref=%r", ref)
    hint: dict = {}
    joined = await _auto_join(client, ref, entity, hint)
    if joined is not None:
        return joined
    if entity is not None:
        return entity  # qo'shilib bo'lmadi — yuborishda aniq xato chiqadi
    if hint.get("link"):
        why = f" ({hint['join_error']})" if hint.get("join_error") else ""
        raise AdAccountError(
            f"Akkaunt bu guruhga avtomatik qo'shila olmadi{why}. Guruh boshqa akkaunt/bot orqali topildi — "
            f"qo'shilish havolasi: {hint['link']} (akkaunt shu havola orqali qo'shilgach, qayta urinib ko'ring)."
        )
    raise AdAccountError(
        "Akkaunt bu guruhni topa olmadi va avtomatik qo'shila olmadi. Guruhning @username "
        "yoki taklif havolasini (t.me/+...) yuboring, yoki botni guruhga admin qiling "
        "(\"foydalanuvchilarni taklif qilish\" huquqi bilan) — shunda akkaunt o'zi qo'shiladi. "
        "Guruh ID lari odatda -100 bilan boshlanadi."
    )


async def check_group(raw: str, account_idx: int | None = None):
    """Guruhni AKKAUNT orqali tekshiradi. Qaytaradi: (chat, None) yoki (None, xato_matni)."""
    ref = parse_chat_ref(raw)
    if ref is None:
        return None, (
            "Guruh ID noto'g'ri. Raqam (masalan <code>-1001234567890</code>), "
            "<code>@username</code> yoki taklif havolasi (<code>t.me/+...</code>) yuboring."
        )
    try:
        client = await (_account_client() if account_idx is None or int(account_idx) == 1
                        else _account_client(account_idx))
        entity = await _resolve_entity(client, ref)
    except Exception as exc:
        logger.info("📢 Guruhni tekshirishda xato: ref=%s, %s: %s", ref, type(exc).__name__, exc)
        return None, _esc(describe_error(exc))

    if type(entity).__name__ == "User":
        return None, "Bu guruh emas, shaxsiy chat (foydalanuvchi) ID si. Guruh ID sini yuboring."
    title = getattr(entity, "title", None) or (
        f"@{entity.username}" if getattr(entity, "username", None) else str(_peer_id(entity))
    )
    return SimpleNamespace(id=_peer_id(entity), title=title), None


# ============================================================
# Yuborish va fon rejasi
# ============================================================

async def send_ad(ad: dict, application=None):
    """Rasm bo'lsa avval Telegram user akkaunti orqali rasmni guruhga yuklaydi,
    so'ng matn + bot tugmasini inline natija orqali yuboradi. Rasmsiz eski oqim saqlanadi."""
    from handlers import mention_dispatch
    ad_account_idx = int(ad.get("account_idx", 1))
    client = await (_account_client() if ad_account_idx == 1 else _account_client(ad_account_idx))
    entity = await _resolve_entity(client, int(ad["chat_id"]))
    if ad.get("photo_file_id"):
        if application is None:
            raise RuntimeError("Rasmni yuklash uchun bot application konteksti topilmadi.")
        tg_file = await application.bot.get_file(ad["photo_file_id"])
        photo_bytes = await tg_file.download_as_bytearray()
        photo_bytes = bytes(photo_bytes)
        # Telethon BytesIO'ni rasm deb faqat .name atributi (kengaytma) orqali taniydi;
        # nomsiz bo'lsa "unnamed" fayl (document) bo'lib ketadi. Shuning uchun haqiqiy
        # formatni baytlardan aniqlab, nom beramiz va force_document=False qilamiz.
        if photo_bytes[:3] == b"\xff\xd8\xff":
            _ext = "jpg"
        elif photo_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            _ext = "png"
        elif photo_bytes[:4] == b"RIFF" and photo_bytes[8:12] == b"WEBP":
            _ext = "webp"
        elif photo_bytes[:6] in (b"GIF87a", b"GIF89a"):
            _ext = "gif"
        else:
            _ext = "jpg"
        photo_io = io.BytesIO(photo_bytes)
        photo_io.name = f"tez_taxi_reklama.{_ext}"
        await client.send_file(entity, file=photo_io, force_document=False)
    await _inline_send(client, entity, ad['id'], ad['chat_id'])


async def _inline_send(client, entity, ad_key: str, chat_id) -> None:
    """Akkaunt nomidan "@Bot ad:<ad_key>" inline natijasini guruhga yuboradi
    (avval botga o'tish tugmasi bilan, bo'lmasa tugmasiz)."""
    from handlers import mention_dispatch
    # Avval botga o'tish tugmasi bilan yuboramiz. Guruh URL tugmasini taqiqlagan
    # bo'lsa, ayni reklamani tugmasiz ko'rinishda qayta urinib ko'ramiz.
    results = await client.inline_query(mention_dispatch.get_bot_username(), f"ad:{ad_key}", entity=entity)
    if not results:
        raise RuntimeError("Bot reklama uchun inline natija qaytarmadi (bot ishlayaptimi / inline yoqilganmi?).")
    try:
        await results[0].click(entity)
        logger.info("AD_SEND_OK id=%s chat_id=%s button=present", ad_key, chat_id)
    except Exception as first_exc:
        name = type(first_exc).__name__
        if name in _WAIT_ERRORS or _is_permanent(first_exc):
            raise
        logger.warning("AD_SEND_BUTTON_FAILED id=%s chat_id=%s error=%s: %s; retry_without_button=1",
                       ad_key, chat_id, name, first_exc)
        plain_results = await client.inline_query(mention_dispatch.get_bot_username(), f"ad:{ad_key}:plain", entity=entity)
        if not plain_results:
            raise RuntimeError(f"Botga o'tish tugmasi bilan yuborilmadi ({name}: {first_exc}); tugmasiz inline natija ham kelmadi.") from first_exc
        try:
            await plain_results[0].click(entity)
            logger.info("AD_SEND_OK id=%s chat_id=%s button=removed fallback=1", ad_key, chat_id)
        except Exception as second_exc:
            logger.error("AD_SEND_FAILED id=%s chat_id=%s button_retry_error=%s: %s; plain_retry_error=%s: %s",
                         ad_key, chat_id, name, first_exc, type(second_exc).__name__, second_exc)
            raise RuntimeError(
                "Reklama tugma bilan ham, tugmasiz ham yuborilmadi. "
                f"Tugmali urinish: {describe_error(first_exc)}. "
                f"Tugmasiz urinish: {describe_error(second_exc)}"
            ) from second_exc


async def on_inline_ad_query(update, context):
    """Akkaunt "@Bot ad:<id>" so'raganda: reklama matni + botga o'tish tugmasi bilan natija."""
    from telegram import InlineQueryResultArticle, InputTextMessageContent
    inline = update.inline_query
    query_value = inline.query.strip()[3:].strip()
    plain_mode = query_value.endswith(":plain")
    ad_id = query_value[:-6] if plain_mode else query_value
    uid = getattr(inline.from_user, "id", None)
    if ad_id.startswith(BOT_AD_PREFIX):  # 🤖 BOT reklamasi (handlers/bot_ads.py): har biri o'z ID si bilan
        camp = storage.get_bot_ad(ad_id[len(BOT_AD_PREFIX):])
        # So'rovni faqat shu BOT reklamasiga biriktirilgan akkauntning o'zi bajara oladi.
        allowed = bool(camp and uid is not None and _session_users.get(int(uid)) == int(camp.get("account_idx", 1)))
        if not allowed:
            await inline.answer([], cache_time=0, is_personal=True)
            return
        result = InlineQueryResultArticle(
            id=f"botads_{camp['id']}_{uuid.uuid4().hex[:8]}",
            title="🤖 BOT reklamasi",
            description=_preview(camp["text"], 100),
            input_message_content=InputTextMessageContent(camp["text"], parse_mode="HTML"),
            reply_markup=None if plain_mode else build_markup(),
        )
        await inline.answer([result], cache_time=0, is_personal=True)
        return
    ad = storage.get_ad(ad_id)
    expected_idx = int(ad.get("account_idx", 1)) if ad else None
    allowed_idx = _session_users.get(int(uid)) if uid is not None else None
    if uid is not None and _session_user_id == int(uid):
        allowed_idx = _session_user_idx or expected_idx
    legacy_session_owner = (uid is not None and _session_user_id == int(uid)
                            and expected_idx == (_session_user_idx or 1))
    allowed = (uid in config.ADMIN_IDS and ad and expected_idx == 1) or legacy_session_owner or (
        allowed_idx is not None and allowed_idx == expected_idx and ad and int(ad.get("created_by", 0)) == int(uid)
    )
    if not ad or not allowed:
        await inline.answer([], cache_time=0, is_personal=True)
        return
    people = _people_count(expected_idx)
    message_text = ad["text"]
    if people:
        message_text = message_text.rstrip() + f"\n\n<b>({people} kishi srochna ketamiz)</b>"
    result = InlineQueryResultArticle(
        id=f"ads_{ad['id']}_{uuid.uuid4().hex[:8]}",
        title="📢 Reklama",
        description=_preview(message_text, 100),
        input_message_content=InputTextMessageContent(message_text, parse_mode="HTML"),
        reply_markup=None if plain_mode else build_markup(),
    )
    await inline.answer([result], cache_time=0, is_personal=True)


def _is_permanent(exc: Exception) -> bool:
    return type(exc).__name__ in _PERMANENT_ERRORS


async def _stop_with_notice(application, ad: dict, reason: str):
    storage.remove_ad(ad["id"])
    _tasks.pop(ad["id"], None)
    logger.warning("📢 Reklama avtomatik to'xtatildi: id=%s chat_id=%s sabab=%s", ad["id"], ad["chat_id"], reason)
    try:
        await application.bot.send_message(
            chat_id=ad["created_by"],
            text=(
                "⛔ <b>Reklama avtomatik to'xtatildi</b>\n\n"
                f"📍 Guruh: <b>{_esc(ad.get('chat_title') or '—')}</b> (<code>{ad['chat_id']}</code>)\n"
                f"Sabab: {_esc(reason)}\n\n"
                "Muammo hal bo'lgach, /reklama yoki /developer → 📢 Reklama orqali qaytadan qo'shing."
            ),
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.info("📢 Adminni xabardor qilib bo'lmadi: %s: %s", type(exc).__name__, exc)


async def _ad_loop(application, ad_id: str, first_delay: float):
    delay = first_delay
    failures = 0
    while True:
        await asyncio.sleep(max(0.0, delay))
        ad = storage.get_ad(ad_id)
        if not ad:
            return  # admin o'chirgan
        if ad.get("paused"):
            return  # ⏸ pauzaga qo'yilgan — ▶️ bosilganda qayta ishga tushiriladi
        try:
            await send_ad(ad, application)
            if delay > interval_seconds(ad):
                logger.info("AD_SEND_RESUMED_OK id=%s chat_id=%s after_wait=%.1fs", ad_id, ad.get("chat_id"), delay)
                try:
                    await application.bot.send_message(
                        chat_id=ad["created_by"],
                        text=f"✅ Kechiktirilgan reklama yuborildi: { _esc(ad.get('chat_title') or ad['chat_id']) }",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            failures = 0
            delay = interval_seconds(ad)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            name = type(exc).__name__
            if name in _WAIT_ERRORS or getattr(exc, "retry_after", None) is not None:
                # FloodWait/SlowMode — vaqtinchalik cheklov. Reklamani to'xtatmaymiz:
                # Telegram ruxsat bergan vaqtda aynan shu xabar qayta yuboriladi.
                wait_for = float(getattr(exc, "seconds", None) or getattr(exc, "retry_after", None) or 30) + 1
                delay = wait_for
                logger.warning("AD_SEND_DEFERRED_RATE_LIMIT id=%s chat_id=%s wait_seconds=%.1f reason=%s",
                               ad_id, ad.get("chat_id"), wait_for, describe_error(exc))
                try:
                    await application.bot.send_message(
                        chat_id=ad["created_by"],
                        text=(f"⏳ Reklama vaqtincha kechiktirildi. Guruh: { _esc(ad.get('chat_title') or ad['chat_id']) }\n"
                              f"Sabab: {_esc(describe_error(exc))}\n"
                              f"Taxminan {int(wait_for)} soniyadan keyin avtomatik qayta yuboraman."),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
                continue
            if _is_permanent(exc):
                await _stop_with_notice(application, ad, describe_error(exc))
                return
            failures += 1
            logger.error("📢 Reklamani yuborishda xato (%d/%d): id=%s %s: %s",
                         failures, MAX_FAILURES, ad_id, name, exc)
            if failures >= MAX_FAILURES:
                await _stop_with_notice(
                    application, ad,
                    f"{MAX_FAILURES} marta ketma-ket yuborib bo'lmadi ({describe_error(exc)})",
                )
                return
            delay = interval_seconds(ad)


def start_ad(application, ad: dict, first_delay: float | None = None) -> None:
    stop_task(ad["id"])
    if first_delay is None:
        first_delay = interval_seconds(ad)
    _tasks[ad["id"]] = asyncio.create_task(_ad_loop(application, ad["id"], first_delay))


def stop_task(ad_id: str) -> None:
    task = _tasks.pop(ad_id, None)
    if task and not task.done():
        task.cancel()


def reschedule_all(application) -> None:
    """Bot ishga tushganda (post_init) chaqiriladi — saqlangan barcha reklamalar tiklanadi."""
    ads = [a for a in storage.get_ads() if not a.get("paused")]
    for ad in ads:
        start_ad(application, ad, first_delay=min(interval_seconds(ad), RESTART_FIRST_DELAY_SEC))
    logger.info("📢 Reklamalar qayta rejalashtirildi: %d ta (pauzadagilar o'tkazib yuborildi).", len(ads))


def pause_ad(ad_id: str) -> dict | None:
    """⏸ Reklamani to'xtatib turadi (o'chirmaydi): fon vazifasi bekor qilinadi, holat saqlanadi
    (bot qayta ishga tushsa ham pauzada qoladi)."""
    ad = storage.update_ad(ad_id, paused=True)
    stop_task(ad_id)
    return ad


def resume_ad(application, ad_id: str) -> dict | None:
    """▶️ Pauzadagi reklamani qayta ishga tushiradi: birinchi xabar darhol, keyingilari intervalda."""
    ad = storage.update_ad(ad_id, paused=False)
    if ad:
        start_ad(application, ad, first_delay=0)
    return ad


async def activate(application, *, chat_id: int, chat_title: str, text: str,
                   interval_min: int, created_by: int, interval_sec: int | None = None,
                   account_idx: int | None = None, photo_file_id: str | None = None) -> dict:
    """Reklamani saqlaydi, birinchi xabarni DARHOL yuboradi (shu bilan guruh/huquq ham
    tekshiriladi) va takroriy yuborishni boshlaydi. Birinchi yuborish muvaffaqiyatsiz
    bo'lsa — reklama o'chiriladi (hech narsa qolmaydi) va xato ko'tariladi.
    (Inline handler reklamani storage'dan o'qiydi, shuning uchun avval saqlanadi.)"""
    if len([a for a in storage.get_ads() if int(a.get("created_by", 0)) == int(created_by)]) >= storage.MAX_ADS:
        raise ValueError(f"Faol reklamalar soni chegarasi ({storage.MAX_ADS}) to'lgan.")
    ad = storage.add_ad(chat_id, chat_title, text, interval_min, created_by,
                        interval_sec=interval_sec, account_idx=account_idx, photo_file_id=photo_file_id)
    try:
        await send_ad(ad, application)
    except BaseException:
        storage.remove_ad(ad["id"])
        raise
    start_ad(application, ad)
    return ad


# ============================================================
# /developer ga ulanish (handlers/developer.py shu funksiyalarni chaqiradi)
# ============================================================

async def handle_dev_callback(action, parts, update, context, query, DEV_MENU, DEV_WAIT_TEXT):
    from handlers import developer as dev

    edit = dev._safe_edit_query
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    account_idx = context.user_data.get("ad_account_idx")

    if action == "ads":
        context.user_data.pop("dev_action", None)
        await edit(query, menu_text(user_id), reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
        return DEV_MENU

    if action == "adspeople":
        rows = [[InlineKeyboardButton(str(n), callback_data=f"dev:adspeopleset:{n}") for n in range(i, min(i + 5, 11))]
                for i in (1, 6)]
        rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:ads")])
        current = _people_count(account_idx)
        label = f"\n\nHozirgi tanlov: {current}" if current else ""
        await edit(query, "👥 <b>Odam sonini belgilang</b>\n\nTanlangan son barcha reklamalaringiz matni ostiga qo'shiladi." + label,
                   reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")
        return DEV_MENU

    if action == "adspeopleset":
        try:
            count = int(parts[2])
        except (IndexError, TypeError, ValueError):
            count = 0
        if not 1 <= count <= 10:
            await edit(query, "⚠️ Noto'g'ri odam soni.", reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        storage.set_group_setting(_people_setting_key(account_idx), count)
        await edit(query, f"✅ Odam soni {count} qilib belgilandi.\n\n" + menu_text(user_id),
                   reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
        return DEV_MENU

    if action == "adspeopleoff":
        storage.set_group_setting(_people_setting_key(account_idx), None)
        await edit(query, "✅ Odam soni qo'shish o'chirildi.\n\n" + menu_text(user_id),
                   reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
        return DEV_MENU

    if action == "adsadd":
        if len(_visible_ads(user_id)) >= storage.MAX_ADS:
            await edit(
                query, f"⚠️ Faol reklamalar soni chegarasi ({storage.MAX_ADS}) to'lgan.",
                reply_markup=_back("dev:ads"), parse_mode="HTML",
            )
            return DEV_MENU
        context.user_data["dev_action"] = {"type": "ads_group"}
        await edit(query, group_prompt_text(), reply_markup=_back("dev:ads"), parse_mode="HTML")
        return DEV_WAIT_TEXT

    if action == "adsedit":
        context.user_data.pop("dev_action", None)
        ad = storage.get_ad(parts[2]) if len(parts) > 2 else None
        if not _owns_ad(user_id, ad):
            ad = None
        if not ad:
            await edit(query, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        await edit(query, edit_menu_text(ad), reply_markup=edit_menu_keyboard(ad["id"]), parse_mode="HTML")
        return DEV_MENU

    if action == "adseditf":
        ad_id = parts[2] if len(parts) > 2 else ""
        field = parts[3] if len(parts) > 3 else ""
        ad = storage.get_ad(ad_id)
        if not _owns_ad(user_id, ad):
            ad = None
        if not ad or field not in ("text", "group", "min"):
            await edit(query, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        context.user_data["dev_action"] = {"type": f"ads_edit_{field}", "ad_id": ad_id}
        if field == "text":
            await edit(query, edit_text_prompt(ad), reply_markup=_edit_cancel(ad_id), parse_mode="HTML")
        elif field == "group":
            await edit(query, edit_group_prompt(ad), reply_markup=_edit_cancel(ad_id), parse_mode="HTML")
        else:
            await edit(query, edit_minutes_prompt(ad), reply_markup=edit_minutes_keyboard(ad_id), parse_mode="HTML")
        return DEV_WAIT_TEXT

    if action in ("adseditmin", "adseditsec"):
        unit = "sec" if action == "adseditsec" else "min"
        lo, hi = (MIN_SEC, MAX_SEC) if unit == "sec" else (MIN_INTERVAL, MAX_INTERVAL)
        ad_id = parts[2] if len(parts) > 2 else ""
        try:
            minutes = int(parts[3])
        except (IndexError, ValueError):
            minutes = 0
        ad = storage.get_ad(ad_id)
        if not _owns_ad(user_id, ad):
            ad = None
        if not ad:
            await edit(query, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        if not (lo <= minutes <= hi):
            await edit(query, "⚠️ Qiymat noto'g'ri.\n\n" + edit_minutes_prompt(ad),
                       reply_markup=edit_minutes_keyboard(ad_id), parse_mode="HTML")
            return DEV_WAIT_TEXT
        context.user_data.pop("dev_action", None)
        ad = apply_edit(context.application, ad_id, **interval_fields(unit, minutes))
        await edit(query, "✅ Interval yangilandi.\n\n" + edit_menu_text(ad),
                   reply_markup=edit_menu_keyboard(ad_id), parse_mode="HTML")
        return DEV_MENU

    if action == "adsview":
        context.user_data.pop("dev_action", None)
        ad = storage.get_ad(parts[2]) if len(parts) > 2 else None
        if not _owns_ad(user_id, ad):
            ad = None
        if not ad:
            await edit(query, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        await edit(query, view_text(ad), reply_markup=view_keyboard(ad["id"], bool(ad.get("paused"))),
                   parse_mode="HTML")
        return DEV_MENU

    if action in ("adspause", "adsplay"):
        context.user_data.pop("dev_action", None)
        ad_id = parts[2] if len(parts) > 2 else ""
        from_view = len(parts) > 3 and parts[3] == "v"
        existing = storage.get_ad(ad_id)
        if not _owns_ad(user_id, existing):
            existing = None
        if not existing:
            await edit(query, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        if action == "adspause":
            ad = pause_ad(ad_id)
            note = "⏸ Reklama pauzaga qo'yildi. Qayta yoqish uchun ▶️ bosing."
        else:
            ad = resume_ad(context.application, ad_id)
            note = "▶️ Reklama qayta ishga tushirildi (birinchi xabar hozir yuboriladi)."
        if from_view:
            await edit(query, note + "\n\n" + view_text(ad),
                       reply_markup=view_keyboard(ad_id, bool(ad.get("paused"))), parse_mode="HTML")
        else:
            await edit(query, note + "\n\n" + menu_text(user_id), reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
        return DEV_MENU

    if action == "adsdel":
        ad_id = parts[2] if len(parts) > 2 else ""
        if not _owns_ad(user_id, storage.get_ad(ad_id)):
            await edit(query, "🚫 Bu reklamga ruxsatingiz yo'q.", reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        await edit(
            query,
            "🗑 <b>Reklamani to'xtatish</b>\n\nReklama o'chiriladi va guruhga boshqa yuborilmaydi. Davom etasizmi?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚠️ Ha, o'chirish", callback_data=f"dev:adsdelyes:{ad_id}")],
                [InlineKeyboardButton("⬅️ Bekor qilish", callback_data=f"dev:adsview:{ad_id}")],
            ]),
            parse_mode="HTML",
        )
        return DEV_MENU

    if action == "adsdelyes":
        ad_id = parts[2] if len(parts) > 2 else ""
        if not _owns_ad(user_id, storage.get_ad(ad_id)):
            await edit(query, "🚫 Bu reklamga ruxsatingiz yo'q.", reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        stop_task(ad_id)
        storage.remove_ad(ad_id)
        await edit(query, "✅ Reklama to'xtatildi va o'chirildi.\n\n" + menu_text(user_id),
                   reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
        return DEV_MENU

    if action == "adsskipphoto":
        pending = context.user_data.get("dev_action") or {}
        if pending.get("type") != "ads_photo":
            await edit(query, "⚠️ Reklama sessiyasi topilmadi. Qaytadan boshlang.",
                       reply_markup=_back("dev:ads"), parse_mode="HTML")
            return DEV_MENU
        pending["type"] = "ads_minutes"
        pending.pop("photo_file_id", None)
        context.user_data["dev_action"] = pending
        await edit(query, minutes_prompt_text(), reply_markup=minutes_keyboard(), parse_mode="HTML")
        return DEV_WAIT_TEXT

    if action in ("adsmin", "adssec"):
        unit = "sec" if action == "adssec" else "min"
        lo, hi = (MIN_SEC, MAX_SEC) if unit == "sec" else (MIN_INTERVAL, MAX_INTERVAL)
        pending = context.user_data.get("dev_action") or {}
        if pending.get("type") != "ads_minutes":
            await edit(query, "⚠️ Reklama sessiyasi topilmadi. Qaytadan boshlang.\n\n" + menu_text(user_id),
                       reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
            return DEV_MENU
        try:
            minutes = int(parts[2])
        except (IndexError, ValueError):
            minutes = 0
        if not (lo <= minutes <= hi):
            await edit(query, "⚠️ Qiymat noto'g'ri.\n\n" + minutes_prompt_text(),
                       reply_markup=minutes_keyboard(), parse_mode="HTML")
            return DEV_WAIT_TEXT
        confirm = {**pending, "type": "ads_confirm", **interval_fields(unit, minutes)}
        context.user_data["dev_action"] = confirm
        await edit(query, confirm_text(confirm), reply_markup=confirm_keyboard(), parse_mode="HTML")
        return DEV_MENU

    if action == "adsok":
        pending = context.user_data.pop("dev_action", None) or {}
        if pending.get("type") != "ads_confirm":
            await edit(query, "⚠️ Reklama sessiyasi topilmadi (allaqachon tasdiqlangan bo'lishi mumkin).\n\n"
                       + menu_text(user_id), reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML")
            return DEV_MENU
        import cancel_registry
        await edit(query, "⏳ Guruh tekshirilmoqda va birinchi xabar yuborilmoqda...",
                   reply_markup=cancel_registry.cancel_markup(), parse_mode="HTML")
        try:
            ad = await activate(
                context.application,
                chat_id=pending["chat_id"], chat_title=pending["chat_title"],
                text=pending["text"], interval_min=pending["interval_min"],
                interval_sec=pending.get("interval_sec"),
                created_by=update.effective_user.id,
                account_idx=account_idx or 1,
                photo_file_id=pending.get("photo_file_id"),
            )
        except Exception as exc:
            logger.warning("📢 Reklamani faollashtirib bo'lmadi: %s: %s", type(exc).__name__, exc)
            await edit(
                query,
                "❌ <b>Reklama faollashtirilmadi.</b>\n\n" + _esc(describe_error(exc))
                + "\n\nHech narsa saqlanmadi.",
                reply_markup=_back("dev:ads"), parse_mode="HTML",
            )
            return DEV_MENU
        await edit(
            query,
            "✅ <b>Reklama faollashtirildi.</b>\n\n"
            f"Birinchi xabar <b>{_esc(ad['chat_title'])}</b> guruhiga yuborildi. "
            f"Keyingilari {interval_label(ad)} yuboriladi.\n\n" + menu_text(user_id),
            reply_markup=menu_keyboard(user_id, account_idx), parse_mode="HTML",
        )
        return DEV_MENU

    return DEV_MENU


def _msg_text(message) -> str:
    """Oddiy matn yoki rasm tagidagi izoh (caption)."""
    return (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()


def _msg_html(message) -> str:
    return getattr(message, "text_html", None) or getattr(message, "caption_html", None) or ""


def _msg_photo_id(message):
    """Rasm file_id: oddiy rasm yoki rasm sifatida yuborilgan fayl (document)."""
    photos = getattr(message, "photo", None)
    if photos:
        return photos[-1].file_id
    doc = getattr(message, "document", None)
    if doc and str(getattr(doc, "mime_type", "") or "").startswith("image/"):
        return doc.file_id
    return None


async def handle_dev_text(action, update, context, DEV_MENU, DEV_WAIT_TEXT):
    """Reklama qo'shish oqimidagi matnli javoblar (guruh ID, matn, daqiqa)."""
    from handlers import developer as dev

    edit_menu = dev._edit_menu
    kind = action.get("type")
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    account_idx = context.user_data.get("ad_account_idx")
    if action.get("ad_id") and not _owns_ad(user_id, storage.get_ad(action.get("ad_id"))):
        context.user_data.pop("dev_action", None)
        await edit_menu(context, "🚫 Bu reklamga ruxsatingiz yo'q.", menu_keyboard(user_id, account_idx))
        return DEV_MENU
    message = update.message
    raw = _msg_text(message)
    photo_id = _msg_photo_id(message)

    if kind == "ads_edit_text":
        ad = storage.get_ad(action.get("ad_id"))
        if not ad:
            await edit_menu(context, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).\n\n" + menu_text(user_id), menu_keyboard(user_id, account_idx))
            return DEV_MENU
        if not raw:
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        if len(raw) > MAX_TEXT_LEN:
            await edit_menu(
                context,
                f"⚠️ Matn juda uzun ({len(raw)} belgi). Telegram chegarasi — {MAX_TEXT_LEN} belgi.\n\n" + edit_text_prompt(ad),
                _edit_cancel(ad["id"]),
            )
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        context.user_data.pop("dev_action", None)
        ad = apply_edit(context.application, ad["id"], text=_msg_html(message))
        await edit_menu(context, "✅ Matn yangilandi.\n\n" + edit_menu_text(ad), edit_menu_keyboard(ad["id"]))
        return DEV_MENU

    if kind == "ads_edit_group":
        ad = storage.get_ad(action.get("ad_id"))
        if not ad:
            await edit_menu(context, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).\n\n" + menu_text(user_id), menu_keyboard(user_id, account_idx))
            return DEV_MENU
        chat, error = await check_group(raw, account_idx)
        if error:
            await edit_menu(context, f"⚠️ <code>{_esc(raw[:40])}</code>: {error}\n\n" + edit_group_prompt(ad),
                            _edit_cancel(ad["id"]))
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        title = chat.title or str(chat.id)
        context.user_data.pop("dev_action", None)
        ad = apply_edit(context.application, ad["id"], chat_id=int(chat.id), chat_title=str(title)[:120])
        await edit_menu(context, "✅ Guruh yangilandi.\n\n" + edit_menu_text(ad), edit_menu_keyboard(ad["id"]))
        return DEV_MENU

    if kind == "ads_edit_min":
        ad = storage.get_ad(action.get("ad_id"))
        if not ad:
            await edit_menu(context, "⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).\n\n" + menu_text(user_id), menu_keyboard(user_id, account_idx))
            return DEV_MENU
        parsed = parse_interval(raw)
        if not parsed:
            await edit_menu(
                context,
                f"⚠️ Daqiqa uchun {MIN_INTERVAL}–{MAX_INTERVAL}, soniya uchun {MIN_SEC}–{MAX_SEC} "
                "(masalan <code>3s</code>) kiriting.\n\n" + edit_minutes_prompt(ad),
                edit_minutes_keyboard(ad["id"]),
            )
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        context.user_data.pop("dev_action", None)
        ad = apply_edit(context.application, ad["id"], **interval_fields(*parsed))
        await edit_menu(context, "✅ Interval yangilandi.\n\n" + edit_menu_text(ad), edit_menu_keyboard(ad["id"]))
        return DEV_MENU

    if kind == "ads_group":
        chat, error = await check_group(raw, account_idx)
        if error:
            # Kiritilgan qiymat ham ko'rsatiladi: xato matni avvalgisi bilan bir xil bo'lsa,
            # Telegram "message is not modified" deb xabarni yangilamay qo'yadi (qotib qolgandek ko'rinadi).
            await edit_menu(
                context, f"⚠️ <code>{_esc(raw[:40])}</code>: {error}\n\n" + group_prompt_text(), _back("dev:ads")
            )
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        title = chat.title or (f"@{chat.username}" if chat.username else str(chat.id))
        context.user_data["dev_action"] = {"type": "ads_text", "chat_id": chat.id, "chat_title": title}
        await edit_menu(context, text_prompt_text(title), _back("dev:ads"))
        return DEV_WAIT_TEXT

    if kind == "ads_text":
        if not raw:
            # Faqat rasm yuborilgan bo'lsa — saqlab qo'yamiz, matnni so'raymiz.
            if photo_id:
                action["photo_file_id"] = photo_id
                context.user_data["dev_action"] = action
                await edit_menu(context, "✅ Rasm qabul qilindi. Endi reklama <b>matnini</b> yuboring.\n\n"
                                + text_prompt_text(action["chat_title"]), _back("dev:ads"))
                return DEV_WAIT_TEXT
            await edit_menu(context, "⚠️ Iltimos, reklama matnini yuboring (yoki rasm + izoh).\n\n"
                            + text_prompt_text(action["chat_title"]), _back("dev:ads"))
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        if len(raw) > MAX_TEXT_LEN:
            await edit_menu(
                context,
                f"⚠️ Matn juda uzun ({len(raw)} belgi). Telegram chegarasi — {MAX_TEXT_LEN} belgi.\n\n"
                + text_prompt_text(action["chat_title"]),
                _back("dev:ads"),
            )
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        # text_html: admin yozgan qalin/kursiv/havola formatlarini HTML ko'rinishida saqlaydi
        # (<, >, & belgilari o'zi escape qilinadi, shuning uchun parse_mode="HTML" xavfsiz).
        photo_id = photo_id or action.get("photo_file_id")
        subscriber_mode = bool(context.user_data.get("subscriber_ads_mode"))
        nxt = {
            "type": "ads_minutes" if subscriber_mode else "ads_photo",
            "chat_id": action["chat_id"],
            "chat_title": action["chat_title"],
            "text": _msg_html(message),
        }
        if photo_id:  # rasm allaqachon bor (rasm+izoh yoki avval yuborilgan) — rasm bosqichi o'tkaziladi
            nxt["photo_file_id"] = photo_id
            nxt["type"] = "ads_minutes"
            context.user_data["dev_action"] = nxt
            await edit_menu(context, "✅ Matn va rasm qabul qilindi.\n\n" + minutes_prompt_text(), minutes_keyboard())
            return DEV_WAIT_TEXT
        context.user_data["dev_action"] = nxt
        if subscriber_mode:
            await edit_menu(context, "✅ Reklama matni qabul qilindi.\n\n" + minutes_prompt_text(), minutes_keyboard())
            return DEV_WAIT_TEXT
        await edit_menu(context, photo_prompt_text(), photo_prompt_keyboard())
        return DEV_WAIT_TEXT

    if kind == "ads_photo":
        if not photo_id:
            context.user_data["dev_action"] = action
            await edit_menu(context, "⚠️ Iltimos, rasmni Telegram orqali yuboring yoki rasmsiz davom etish tugmasini bosing.\n\n" + photo_prompt_text(), photo_prompt_keyboard())
            return DEV_WAIT_TEXT
        action["photo_file_id"] = photo_id
        action["type"] = "ads_minutes"
        context.user_data["dev_action"] = action
        await edit_menu(context, "✅ Rasm qabul qilindi.\n\n" + minutes_prompt_text(), minutes_keyboard())
        return DEV_WAIT_TEXT

    if kind == "ads_minutes":
        parsed = parse_interval(raw)
        if not parsed:
            await edit_menu(
                context,
                f"⚠️ Daqiqa uchun {MIN_INTERVAL}–{MAX_INTERVAL}, soniya uchun {MIN_SEC}–{MAX_SEC} "
                "(masalan <code>3s</code>) kiriting.\n\n" + minutes_prompt_text(),
                minutes_keyboard(),
            )
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        confirm = {**action, "type": "ads_confirm", **interval_fields(*parsed)}
        context.user_data["dev_action"] = confirm
        await edit_menu(context, confirm_text(confirm), confirm_keyboard())
        return DEV_MENU

    # ads_confirm holatida matn yozilsa — e'tiborsiz, tugmalar kutiladi
    context.user_data["dev_action"] = action
    return DEV_MENU
