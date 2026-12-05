"""
👨‍💻 /developer — FAQAT adminlarga (config.ADMIN_IDS) ko'rinadigan buyruq.

Qisqartirilgan (lite) versiya — faqat 3 bo'lim qoldirilgan:

  📢 Reklama   — handlers/ads.py     (guruhlarga takroriy reklama)
  👥 Guruh     — handlers/groups.py  (kontakt yig'ish / qo'shish / ko'chirish, ko'p akkaunt)
  ☁️ RENDER    — Render API paneli: servislar, deploy, loglar, ENV, 😴 Uxlamaslik

Boshqa barcha bo'limlar (AI kalitlari, moliya, GitHub, testlar, statistika...) olib tashlangan.

MUHIM: bu yerda parse_mode="HTML" ishlatiladi, Markdown EMAS — API kalit, URL kabi
qiymatlarda "*", "_", "`" bo'lishi mumkin. HTML rejimida faqat &, <, > ni escape qilish
kifoya (_esc()).
"""

import asyncio
import html
import io
import logging
import re
import time

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import ContextTypes, ConversationHandler

import config
import render_api
import render_env_pdf
import render_keepalive
import storage

logger = logging.getLogger(__name__)

DEV_MENU, DEV_WAIT_TEXT, DEV_WAIT_ENVPDF = range(3)


# ============================================================
# Yordamchi funksiyalar
# ============================================================
def _esc(value) -> str:
    """HTML rejimida xavfsiz ko'rsatish uchun &, <, > belgilarini escape qiladi.
    Foydalanuvchi kiritgan HAR QANDAY qiymat (API kalit, model nomi, URL)
    ekranga chiqarilishidan oldin albatta shu orqali o'tishi kerak."""
    return html.escape(str(value), quote=False)


def _is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in config.ADMIN_IDS)



def _back_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    """Matn yuborishni kutayotgan HAR BIR ekranga qo'shiladigan yagona
    '⬅️ Orqaga' tugmasi. Bosilganda callback sifatida keladi va
    ConversationHandler shu holatda ham CallbackQueryHandler'ni tekshiradi
    (DEV_WAIT_TEXT/DEV_WAIT_BULK_MODEL holatlarida ham "^dev:" ro'yxatdan
    o'tgan), shuning uchun foydalanuvchi matn yozish o'rniga istalgan
    vaqtda bosib chiqib keta oladi — hech qachon "qotib qolmaydi"."""
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Orqaga", callback_data=callback_data)]])


# Telegram bitta xabar uchun 4096 belgilik limit qo'yadi. Developer menyusida
# AI kalitlari ko'payganda aynan shu limitga urilmaslik uchun matnni bir nechta
# xabarga bo'lamiz. 3900 — HTML entity/emoji va Telegram hisoblashidagi kichik
# farqlar uchun xavfsiz zaxira.
_TELEGRAM_MENU_CHUNK_SIZE = 3900
_MENU_OVERFLOW_MESSAGES: dict[tuple[int, int], list[tuple[int, int]]] = {}


def _split_telegram_text(text: str, limit: int = _TELEGRAM_MENU_CHUNK_SIZE) -> list[str]:
    """Matnni imkon qadar satr chegaralarida, limitdan oshirmasdan bo'ladi."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        line_len = len(line)
        if current and current_len + line_len > limit:
            chunks.append("".join(current).rstrip("\n"))
            current = []
            current_len = 0

        if line_len <= limit:
            current.append(line)
            current_len += line_len
            continue

        # Juda uzun bitta satr bo'lsa, uni ham majburan bo'lamiz.
        start = 0
        while start < len(line):
            piece = line[start:start + limit]
            if current:
                chunks.append("".join(current).rstrip("\n"))
                current = []
                current_len = 0
            chunks.append(piece.rstrip("\n"))
            start += limit

    if current:
        chunks.append("".join(current).rstrip("\n"))

    return [chunk for chunk in chunks if chunk]


async def _delete_menu_overflow(bot, anchor: tuple[int, int]):
    """Oldingi menyu uchun yuborilgan qo'shimcha xabarlarni tozalaydi."""
    overflow = _MENU_OVERFLOW_MESSAGES.pop(anchor, [])
    for chat_id, message_id in overflow:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except BadRequest:
            # Xabar allaqachon o'chirilgan yoki Telegramda mavjud emas.
            pass


async def _safe_edit_query(query, text: str, reply_markup=None, parse_mode=None):
    """Menyu xabarini xavfsiz yangilaydi va 4096 limitidan oshsa bo'lib yuboradi."""
    message = query.message
    if not message:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return

    chunks = _split_telegram_text(text)
    anchor = (message.chat_id, message.message_id)
    await _delete_menu_overflow(query.get_bot(), anchor)

    try:
        # Asosiy xabar tugmalar bilan qoladi; davomiy qismlar uning reply'lari.
        await query.edit_message_text(
            chunks[0], reply_markup=reply_markup if len(chunks) == 1 else reply_markup,
            parse_mode=parse_mode,
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise

    if len(chunks) > 1:
        sent_overflow: list[tuple[int, int]] = []
        for chunk in chunks[1:]:
            sent = await message.reply_text(chunk, parse_mode=parse_mode)
            sent_overflow.append((sent.chat_id, sent.message_id))
        _MENU_OVERFLOW_MESSAGES[anchor] = sent_overflow


async def _safe_edit_bot(bot, chat_id, message_id, text: str, reply_markup=None, parse_mode=None):
    """_edit_menu() uchun xuddi shu limitdan himoyalangan yangilash."""
    chunks = _split_telegram_text(text)
    anchor = (chat_id, message_id)
    await _delete_menu_overflow(bot, anchor)

    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=chunks[0],
            reply_markup=reply_markup, parse_mode=parse_mode,
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise

    if len(chunks) > 1:
        sent_overflow: list[tuple[int, int]] = []
        for chunk in chunks[1:]:
            sent = await bot.send_message(chat_id=chat_id, text=chunk, parse_mode=parse_mode)
            sent_overflow.append((sent.chat_id, sent.message_id))
        _MENU_OVERFLOW_MESSAGES[anchor] = sent_overflow


async def _edit_menu(context: ContextTypes.DEFAULT_TYPE, text: str, keyboard: InlineKeyboardMarkup):
    """Saqlangan developer menyu xabarini yangilaydi.

    Conversation tiklangan yoki callback xabari boshqa oqimdan kelgan bo'lsa,
    ``dev_msg`` yo'qolgan bo'lishi mumkin. Bunday holatda KeyError bilan
    yiqilmaslik uchun caller tomonidan o'rnatilgan fallback xabar ishlatiladi.
    """
    dev_msg = context.user_data.get("dev_msg")
    if not dev_msg:
        raise RuntimeError("Developer menyu xabari topilmadi. /developer menyusini qayta oching.")
    chat_id, message_id = dev_msg
    await _safe_edit_bot(context.bot, chat_id, message_id, text, reply_markup=keyboard, parse_mode="HTML")


# ============================================================
# Asosiy menyu
# ============================================================


# ============================================================
# Asosiy menyu
# ============================================================

def _persistence_status_line() -> str:
    if config.USE_UPSTASH:
        return "💾 Doimiy saqlash: ✅ Upstash Redis (deployda yo'qolmaydi)"
    if config.USE_NEON:
        return "💾 Doimiy saqlash: ✅ Neon (Postgres) (deployda yo'qolmaydi)"
    if config.USE_GITHUB:
        return f"💾 Doimiy saqlash: ✅ GitHub repo ({_esc(config.GITHUB_REPO)}, avto-commit)"
    return (
        "💾 Doimiy saqlash: ⚠️ SOZLANMAGAN — reklama/guruh/uxlamaslik sozlamalari faqat MAHALLIY "
        "faylda, qayta deployda YO'QOLADI! (DATABASE_URL, Upstash yoki GITHUB_TOKEN/GITHUB_REPO sozlang)"
    )


def _main_menu_text() -> str:
    return (
        "🔧 <b>Developer</b>\n\n"
        f"{_persistence_status_line()}\n\n"
        "Bo'limni tanlang:"
    )


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Reklama", callback_data="dev:ads"),
         InlineKeyboardButton("👥 Guruh", callback_data="dev:grp")],
        [InlineKeyboardButton("☁️ RENDER", callback_data="dev:render")],
        [InlineKeyboardButton("👤 OBUNA boshqaruvi", callback_data="dev:obuna")],
        [InlineKeyboardButton("❌ Yopish", callback_data="dev:close")],
    ])


_RENDER_TERMINAL_SUCCESS = {"live"}
_RENDER_TERMINAL_FAILURE = {"build_failed", "update_failed", "canceled", "deactivated"}

async def _watch_render_deploy(application, api_key: str, service_id: str, deploy_id: str, service_name: str = "Render service"):
    """Deploy yakunlanguncha kuzatadi; bot restart bo'lsa storage'dan davom etadi."""
    try:
        for _ in range(180):  # ko'pi bilan 60 daqiqa
            await asyncio.sleep(20)
            try:
                deploy = await render_api.get_deploy(api_key, service_id, deploy_id)
            except Exception as poll_exc:
                logger.warning("Render deploy holatini tekshirishda vaqtinchalik xato (%s): %s", deploy_id, poll_exc)
                continue
            status = str(deploy.get("status") or "").lower()
            if status in _RENDER_TERMINAL_SUCCESS:
                for admin_id in config.ADMIN_IDS:
                    try:
                        await application.bot.send_message(admin_id,
                            f"✅ <b>Deploy amalga oshdi</b>\n\nServis: <b>{_esc(service_name)}</b>\nDeploy ID: <code>{_esc(deploy_id)}</code>", parse_mode="HTML")
                    except Exception as exc:
                        logger.warning("Deploy xabari admin %s ga yuborilmadi: %s", admin_id, exc)
                storage.finish_render_pending_deploy(deploy_id)
                return
            if status in _RENDER_TERMINAL_FAILURE:
                for admin_id in config.ADMIN_IDS:
                    try:
                        await application.bot.send_message(admin_id,
                            f"❌ <b>Deploy muvaffaqiyatsiz yakunlandi</b>\n\nServis: <b>{_esc(service_name)}</b>\nHolat: <code>{_esc(status)}</code>\nDeploy ID: <code>{_esc(deploy_id)}</code>", parse_mode="HTML")
                    except Exception:
                        pass
                storage.finish_render_pending_deploy(deploy_id)
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Render deploy monitoring xatosi: %s", deploy_id)

def resume_render_deploy_notifications(application):
    """Bot qayta ishga tushganda hali yakunlanmagan deploy kuzatuvini tiklaydi."""
    for item in storage.get_render_pending_deploys():
        sid = str(item.get("service_id") or "")
        account = next((a for a in config.RENDER_ACCOUNTS if a.get("service_id") == sid), None)
        if not account:
            account = config.RENDER_ACCOUNTS[0] if config.RENDER_ACCOUNTS else None
        if account and sid and item.get("deploy_id"):
            application.create_task(_watch_render_deploy(application, account["key"], sid,
                str(item["deploy_id"]), str(item.get("service_name") or "Render service")))

# ☁️ RENDER — Render API boshqaruv paneli
# ============================================================

_RENDER_LEVEL_FILTERS = {
    "all": None,
    "error": ["error", "critical", "alert", "emergency"],
    "medium": ["notice", "warning"],
}
_RENDER_LEVEL_LABELS = {
    "all": "📋 Barcha log",
    "error": "❌ Hato log",
    "medium": "🟡 O'rta log",
}


def _render_status_icon(status: str | None) -> str:
    return {
        "live": "🟢",
        "build_in_progress": "🔵",
        "update_in_progress": "🔵",
        "created": "⚪",
        "deactivated": "⚫",
        "suspended": "⏸️",
    }.get(str(status or "").lower(), "⚪")


def _render_service_name(service: dict) -> str:
    name = service.get("name") or service.get("slug") or service.get("id") or "Noma'lum servis"
    return str(name)


def _render_service_keyboard(services: list[dict], multi_account: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for service in services[:30]:
        sid = str(service.get("id", ""))
        if not sid:
            continue
        status = service.get("suspended") or service.get("status")
        label = f"{_render_status_icon(status)} {_render_service_name(service)}"
        if multi_account:
            acc_label = service.get("_render_account_label")
            if acc_label:
                label = f"{label} · {acc_label}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"dev:rsvc:{sid}")])
    rows.append([InlineKeyboardButton("🔄 Yangilash", callback_data="dev:render")])
    rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:menu")])
    return InlineKeyboardMarkup(rows)


def _render_menu_text(services: list[dict], accounts: list[dict]) -> str:
    if not services:
        workspaces = ", ".join(_esc(a.get("owner_id") or "avtomatik") for a in accounts) or "avtomatik"
        return (
            "☁️ <b>RENDER</b>\n\n"
            "Servis topilmadi. Render API kalit(lar)i yoki workspace sozlamasini tekshiring.\n\n"
            f"Ulangan hisoblar: <b>{len(accounts)}</b>\n"
            f"Workspace(lar): <code>{workspaces}</code>"
        )
    lines = [
        "☁️ <b>RENDER boshqaruv paneli</b>",
        f"👤 Ulangan hisoblar: <b>{len(accounts)}</b>",
        f"📦 Servislar: <b>{len(services)}</b>",
        "",
        "Render API orqali servis, deploy va loglarni boshqarishingiz mumkin.",
        "Servisni tanlang:",
    ]
    return "\n".join(lines)


def _keepalive_status_line(service_id: str) -> str:
    """😴 Uxlamaslik holati (yoqilgan/o'chiq + oxirgi ping natijasi)."""
    if not storage.get_keepalive(service_id):
        return "😴 Uxlamaslik: <code>o'chiq</code>\n"
    last = render_keepalive.get_last_ping(service_id)
    if not last:
        return "😴 Uxlamaslik: ✅ <code>yoqilgan</code> (har 5 daqiqada ping)\n"
    ago = max(0, int(time.time() - last["ts"]) // 60)
    icon = "✅" if last["ok"] else "⚠️"
    return (f"😴 Uxlamaslik: ✅ <code>yoqilgan</code>\n"
            f"   oxirgi ping: {icon} <code>{_esc(last['detail'])}</code>, {ago} daq oldin\n")


def _render_service_text(service: dict) -> str:
    sid = str(service.get("id", ""))
    status = service.get("suspended") or service.get("status") or "—"
    service_type = service.get("type") or "—"
    repo = service.get("repo") or "—"
    branch = service.get("branch") or "—"
    auto = service.get("autoDeploy")
    url = service.get("serviceDetails", {}).get("url") if isinstance(service.get("serviceDetails"), dict) else None
    if not url:
        url = service.get("url") or "—"
    acc_label = service.get("_render_account_label")
    acc_line = f"👤 Hisob: <code>{_esc(acc_label)}</code>\n" if acc_label else ""
    return (
        f"☁️ <b>{_esc(_render_service_name(service))}</b>\n\n"
        f"{acc_line}"
        f"🆔 ID: <code>{_esc(sid)}</code>\n"
        f"📦 Turi: <code>{_esc(service_type)}</code>\n"
        f"📡 Holat: {_render_status_icon(str(status))} <code>{_esc(status)}</code>\n"
        f"🌿 Branch: <code>{_esc(branch)}</code>\n"
        f"🔄 Auto Deploy: <code>{_esc(auto if auto is not None else '—')}</code>\n"
        f"🔗 Repo: <code>{_esc(repo)}</code>\n"
        f"🌐 URL: <code>{_esc(url)}</code>\n"
        f"{_keepalive_status_line(sid)}\n"
        "Kerakli amalni tanlang:"
    )


def _render_service_keyboard_for(service: dict) -> InlineKeyboardMarkup:
    sid = str(service.get("id", ""))
    suspended = str(service.get("suspended", "")).lower() == "suspended"
    rows = [
        [
            InlineKeyboardButton("🚀 Deploy", callback_data=f"dev:rdeploy:{sid}"),
            InlineKeyboardButton("🔄 Restart", callback_data=f"dev:rrestart:{sid}"),
        ],
        [
            InlineKeyboardButton("📋 Deploylar", callback_data=f"dev:rdeploys:{sid}"),
            InlineKeyboardButton("⚙️ Sozlamalar", callback_data=f"dev:rsettings:{sid}"),
        ],
        [
            InlineKeyboardButton("📋 Barcha log", callback_data=f"dev:rlogs:{sid}:all"),
            InlineKeyboardButton("❌ Hato log", callback_data=f"dev:rlogs:{sid}:error"),
        ],
        [InlineKeyboardButton("🟡 O'rta log", callback_data=f"dev:rlogs:{sid}:medium")],
        [InlineKeyboardButton("📄 Loglarni ko'chirish (PDF)", callback_data=f"dev:rpdf:{sid}")],
        [InlineKeyboardButton(
            "😴 Uxlamaslikni o'chirish" if storage.get_keepalive(sid) else "😴 Uxlamaslikni yoqish",
            callback_data=f"dev:rkeep:{sid}",
        )],
        [
            InlineKeyboardButton("⏸️ Resume" if suspended else "⏸️ Suspend", callback_data=f"dev:r{'resume' if suspended else 'suspend'}:{sid}"),
            InlineKeyboardButton("🔄 Yangilash", callback_data=f"dev:rsvc:{sid}"),
        ],
        [InlineKeyboardButton("⬅️ RENDER", callback_data="dev:render")],
    ]
    return InlineKeyboardMarkup(rows)


def _render_settings_text(service: dict, env_vars: list[dict]) -> str:
    auto = service.get("autoDeploy")
    branch = service.get("branch") or "—"
    repo = service.get("repo") or "—"
    lines = [
        f"⚙️ <b>{_esc(_render_service_name(service))} — Render sozlamalari</b>",
        "",
        f"🔄 Auto Deploy: <code>{_esc(auto if auto is not None else '—')}</code>",
        f"🌿 Branch: <code>{_esc(branch)}</code>",
        f"🔗 Repo: <code>{_esc(repo)}</code>",
        "",
        f"🔐 Environment variables: <b>{len(env_vars)}</b>",
        "<i>Maxfiy qiymatlar Telegramda ko'rsatilmaydi.</i>",
    ]
    if env_vars:
        for item in env_vars[:30]:
            key = item.get("key") or item.get("name") or item.get("envVarKey") or "?"
            lines.append(f"• <code>{_esc(key)}</code>")
        if len(env_vars) > 30:
            lines.append(f"• … yana {len(env_vars) - 30} ta")
    return "\n".join(lines)[:3900]


def _render_settings_keyboard(service: dict) -> InlineKeyboardMarkup:
    sid = str(service.get("id", ""))
    auto = str(service.get("autoDeploy", "")).lower() in {"true", "yes"}
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕/✏️ ENV qo'shish/o'zgartirish", callback_data=f"dev:renvadd:{sid}")],
        [InlineKeyboardButton("🗑 ENV o'chirish", callback_data=f"dev:renvdel:{sid}")],
        [
            InlineKeyboardButton("📄 ENV'larni PDF qilish", callback_data=f"dev:renvpdf:{sid}"),
            InlineKeyboardButton("📥 ENV PDF yuklash", callback_data=f"dev:renvpdfup:{sid}"),
        ],
        [InlineKeyboardButton(
            "🔴 Auto Deploy o'chirish" if auto else "🟢 Auto Deploy yoqish",
            callback_data=f"dev:rautodeploy:{sid}:{'no' if auto else 'yes'}",
        )],
        [InlineKeyboardButton("🔄 Yangilash", callback_data=f"dev:rsettings:{sid}")],
        [InlineKeyboardButton("⬅️ Servis", callback_data=f"dev:rsvc:{sid}")],
    ])


def _render_deploys_text(service: dict, deploys: list[dict]) -> str:
    lines = [f"🚀 <b>{_esc(_render_service_name(service))} — deploylar</b>", ""]
    if not deploys:
        lines.append("<i>Deploy tarixi topilmadi.</i>")
    else:
        for d in deploys[:15]:
            status = d.get("status") or "—"
            created = str(d.get("createdAt") or d.get("created_at") or "")[:19].replace("T", " ")
            commit = d.get("commit", {}) if isinstance(d.get("commit"), dict) else {}
            commit_id = commit.get("id") or d.get("commitId") or "—"
            commit_id = str(commit_id)
            lines.append(
                f"{_render_status_icon(status)} <b>{_esc(status)}</b> | {_esc(created)}\n"
                f"   commit: <code>{_esc(commit_id[:12])}</code>"
            )
    lines.append("")
    lines.append("Faol deploy bo'lsa, uni bekor qilish uchun pastdagi tugmadan foydalaning.")
    return "\n".join(lines)[:3900]


def _render_deploy_keyboard(service_id: str, deploys: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("🚀 Yangi deploy", callback_data=f"dev:rdeploy:{service_id}"),
            InlineKeyboardButton("🧹 Cache bilan", callback_data=f"dev:rdeployclear:{service_id}"),
        ],
        [InlineKeyboardButton("📋 Loglar", callback_data=f"dev:rlogs:{service_id}:all")],
    ]
    for deploy in deploys[:10]:
        status = str(deploy.get("status") or "").lower()
        deploy_id = str(deploy.get("id") or "")
        if deploy_id and status in {"created", "build_in_progress", "update_in_progress", "queued"}:
            rows.append([InlineKeyboardButton(f"🛑 Bekor qilish: {deploy_id[:10]}", callback_data=f"dev:rcancel:{service_id}:{deploy_id}")])
    rows.append([InlineKeyboardButton("🔄 Yangilash", callback_data=f"dev:rdeploys:{service_id}")])
    rows.append([InlineKeyboardButton("⬅️ Servis", callback_data=f"dev:rsvc:{service_id}")])
    return InlineKeyboardMarkup(rows)


def _render_logs_text(service: dict, logs: list[dict], category: str) -> str:
    label = _RENDER_LEVEL_LABELS.get(category, category)
    lines = [
        f"{label} — <b>{_esc(_render_service_name(service))}</b>",
        f"📊 Ko'rsatilgan: <b>{len(logs)}</b>",
        "",
    ]
    if not logs:
        lines.append("<i>Tanlangan turdagi log topilmadi.</i>")
        return "\n".join(lines)
    for log in logs[:24]:
        ts = str(log.get("timestamp") or log.get("time") or log.get("createdAt") or "")[:19].replace("T", " ")
        level = str(log.get("level") or "info").upper()
        message = str(log.get("message") or log.get("text") or log.get("msg") or "")
        message = message.replace("\x00", "")
        if len(message) > 230:
            message = message[:230] + "…"
        instance = log.get("instance") or log.get("instanceId") or ""
        suffix = f" | {_esc(str(instance)[:16])}" if instance else ""
        lines.append(f"<code>{_esc(ts)}</code> <b>{_esc(level)}</b>{suffix}\n{_esc(message)}")
    if len(logs) > 24:
        lines.append(f"\n<i>… yana {len(logs) - 24} ta log bor. PDF orqali to'liq nusxa olinadi.</i>")
    return "\n\n".join(lines)[:3950]


async def _latest_render_deploy_start(api_key: str, service_id: str):
    """Eng so'nggi deploy vaqtini topadi; Render log oynasi shu vaqtdan boshlanadi."""
    try:
        deploys = await render_api.list_deploys(api_key, service_id, limit=20)
    except Exception as exc:
        logger.warning(
            "☁️ Eng so'nggi deployni aniqlab bo'lmadi: %s: %s",
            type(exc).__name__, exc,
        )
        return None

    if not deploys:
        return None

    from datetime import datetime, timezone

    def deploy_time(deploy):
        for key in ("createdAt", "created_at", "updatedAt", "updated_at"):
            value = deploy.get(key)
            if value:
                try:
                    raw = str(value).replace("Z", "+00:00")
                    dt = datetime.fromisoformat(raw)
                    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
        return datetime.min.replace(tzinfo=timezone.utc)

    latest = max(deploys, key=deploy_time)
    return latest.get("createdAt") or latest.get("created_at") or latest.get("updatedAt") or latest.get("updated_at")

def _render_log_keyboard(service_id: str, category: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📋 Barchasi", callback_data=f"dev:rlogs:{service_id}:all"),
            InlineKeyboardButton("❌ Hato", callback_data=f"dev:rlogs:{service_id}:error"),
        ],
        [InlineKeyboardButton("🟡 O'rta", callback_data=f"dev:rlogs:{service_id}:medium")],
        [InlineKeyboardButton("🔄 Yangilash", callback_data=f"dev:rlogs:{service_id}:{category}")],
        [InlineKeyboardButton("📄 PDF — barcha log", callback_data=f"dev:rpdf:{service_id}")],
        [InlineKeyboardButton("⬅️ Servis", callback_data=f"dev:rsvc:{service_id}")],
    ]
    return InlineKeyboardMarkup(rows)


async def _render_api_error(query, exc: Exception, back_callback: str = "dev:render"):
    logger.exception("☁️ Render API xatosi")
    message = render_api.human_error(exc)
    await _safe_edit_query(
        query,
        "❌ <b>Render API xatosi</b>\n\n" + _esc(message),
        reply_markup=_back_keyboard(back_callback),
        parse_mode="HTML",
    )


def _render_account_for_service(context, service_id: str) -> dict[str, str] | None:
    """RENDER menyusida ro'yxatlanganda saqlangan xaritadan (service_id ->
    hisob) shu servisga tegishli Render hisobini topadi. Bir nechta
    RENDER_API_KEY* ulangan bo'lsa, har bir servis o'zi topilgan hisob
    kaliti bilan boshqariladi — noto'g'ri kalit bilan so'rov yuborilmasligi
    uchun shart.
    """
    accounts_map: dict[str, str] = context.user_data.get("render_service_accounts") or {}
    account_id = accounts_map.get(str(service_id))
    if account_id:
        account = config.get_render_account(account_id)
        if account:
            return account
    # Zaxira variant: xarita topilmasa (masalan bot qayta ishga tushgan bo'lsa),
    # birinchi ulangan hisobga qaytadi.
    return config.RENDER_ACCOUNTS[0] if config.RENDER_ACCOUNTS else None


def _render_api_key_for_service(context, service_id: str) -> str:
    account = _render_account_for_service(context, service_id)
    if not account:
        raise render_api.RenderAPIError(401, "Render API kaliti sozlanmagan (RENDER_API_KEY).")
    return account["key"]




# ============================================================
# OBUNA boshqaruvi
# ============================================================
def _obuna_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Obuna qo'shish", callback_data="dev:obadd")],
        [InlineKeyboardButton("🔐 Obunaga ruxsat / obunachilar", callback_data="dev:oblist")],
        [InlineKeyboardButton("📊 Obunalar hisobi", callback_data="dev:obreport")],
        [InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:menu")],
    ])


def _obuna_status(uid):
    rec = storage.get_subscription(uid)
    status = rec.get("status", "inactive")
    return status, storage.subscription_days_left(uid)


def _obuna_list():
    accounts = sorted(config.SUBSCRIBER_ACCOUNTS.items(), key=lambda x: x[1].get("number", 0))
    lines = ["👤 <b>OBUNA(n) ro'yxati</b>\n"]
    rows = []
    for uid, acc in accounts:
        status, days = _obuna_status(uid)
        icon = "🟢" if status == "active" else ("⏸" if status == "paused" else "🔴")
        state = {"active": "Faol", "paused": "To'xtatilgan"}.get(status, "Faol emas")
        lines.append(f"{icon} <b>OBUNA{acc['number']}</b> · <code>{uid}</code> · {state} · {days} kun")
        rows.append([InlineKeyboardButton(f"{icon} OBUNA{acc['number']} · {uid}", callback_data=f"dev:obuser:{uid}")])
    if not accounts:
        lines.append("Render ENV'da to'liq sozlangan OBUNA(n) topilmadi.")
    rows += [[InlineKeyboardButton("➕ Obuna qo'shish", callback_data="dev:obadd")],
             [InlineKeyboardButton("🔄 Yangilash", callback_data="dev:oblist")],
             [InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:obuna")]]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _obuna_detail(uid):
    acc = config.SUBSCRIBER_ACCOUNTS.get(int(uid), {})
    status, days = _obuna_status(uid)
    state = {"active": "🟢 FAOL", "paused": "⏸ TO'XTATILGAN"}.get(status, "🔴 FAOL EMAS")
    text = (f"👤 <b>OBUNA{acc.get('number', '?')}</b>\n🆔 ID: <code>{uid}</code>\n"
            f"📶 Holat: <b>{state}</b>\n⏳ Qolgan muddat: <b>{days} kun</b>")
    if status == "active":
        rows = [[InlineKeyboardButton("🔴 Faolsizlantirish (0 kun)", callback_data=f"dev:obdeact:{uid}")],
                [InlineKeyboardButton("⏸ Obunani to'xtatish", callback_data=f"dev:obpause:{uid}")]]
    elif status == "paused":
        rows = [[InlineKeyboardButton("▶️ Davom ettirish", callback_data=f"dev:obresume:{uid}")],
                [InlineKeyboardButton("🔴 Faolsizlantirish (0 kun)", callback_data=f"dev:obdeact:{uid}")]]
    else:
        rows = [[InlineKeyboardButton("🟢 Obunani faollashtirish (30 kun)", callback_data=f"dev:obact:{uid}")]]
    rows.append([InlineKeyboardButton("⬅️ Obunachilar", callback_data="dev:oblist")])
    return text, InlineKeyboardMarkup(rows)


async def _obuna_add_start(query, context):
    services, mapping = [], {}
    for account in config.RENDER_ACCOUNTS:
        try:
            for svc in await render_api.list_services(account["key"], owner_id=account.get("owner_id", "")):
                sid = str(svc.get("id") or "")
                if sid:
                    services.append(svc)
                    mapping[sid] = account["id"]
        except Exception as exc:
            logger.warning("OBUNA_RENDER_SERVICE_LIST_FAILED: %s", render_api.human_error(exc))
    context.user_data["obuna_service_accounts"] = mapping
    if not services:
        await _safe_edit_query(query, "❌ Render servisi topilmadi yoki RENDER_API_KEY ishlamayapti.",
                               reply_markup=_back_keyboard("dev:obuna"))
        return DEV_MENU
    rows = [[InlineKeyboardButton(_render_service_name(x)[:60], callback_data=f"dev:obsvc:{x['id']}")]
            for x in services[:30]]
    rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:obuna")])
    await _safe_edit_query(query, "☁️ ENV qo'shiladigan Render servisni tanlang:",
                           reply_markup=InlineKeyboardMarkup(rows))
    return DEV_MENU


async def _obuna_text_input(action, update, context, raw):
    stage = action.get("stage")
    vals = action.setdefault("values", {})
    if stage == "user_id":
        if not raw.isdigit() or int(raw) <= 0 or int(raw) in config.ADMIN_IDS:
            await update.message.reply_text("❌ To'g'ri Telegram ID kiriting.")
            return DEV_WAIT_TEXT
        vals["user_id"] = str(int(raw))
        action["stage"] = "api_id"
        prompt = "2/4 — TELEGRAM_API_ID raqamini yuboring."
    elif stage == "api_id":
        if not raw.isdigit():
            await update.message.reply_text("❌ API ID faqat raqam bo'lishi kerak.")
            return DEV_WAIT_TEXT
        vals["api_id"] = raw
        action["stage"] = "api_hash"
        prompt = "3/4 — TELEGRAM_API_HASH qiymatini yuboring."
    elif stage == "api_hash":
        if len(raw) < 20:
            await update.message.reply_text("❌ API HASH noto'g'ri yoki juda qisqa.")
            return DEV_WAIT_TEXT
        vals["api_hash"] = raw
        action["stage"] = "session"
        prompt = "4/4 — TELEGRAM_SESSION (StringSession) qiymatini yuboring."
    elif stage == "session":
        if len(raw) < 30:
            await update.message.reply_text("❌ SESSION noto'g'ri yoki juda qisqa.")
            return DEV_WAIT_TEXT
        vals["session"] = raw
        account = config.get_render_account(action["account_id"])
        service_id = action["service_id"]
        added_keys = []
        try:
            envs = await render_api.list_env_vars_all(account["key"], service_id)
            nums = []
            for item in envs:
                key = str(item.get("key") or item.get("name") or "")
                m = re.fullmatch(r"OBUNA(\d+)", key)
                if m:
                    nums.append(int(m.group(1)))
                    if str(item.get("value") or "").strip() == vals["user_id"]:
                        raise ValueError("Bu Telegram ID Render ENV'da allaqachon OBUNA sifatida mavjud.")
            n = max(nums, default=0) + 1
            pairs = [(f"OBUNA{n}", vals["user_id"]),
                     (f"TELEGRAM_API_ID{n}", vals["api_id"]),
                     (f"TELEGRAM_API_HASH{n}", vals["api_hash"]),
                     (f"TELEGRAM_SESSION{n}", vals["session"])]
            for key, value in pairs:
                await render_api.upsert_env_var(account["key"], service_id, key, value)
                added_keys.append(key)
            deploy = await render_api.trigger_deploy(account["key"], service_id)
            await update.message.reply_text(
                f"✅ <b>OBUNA{n}</b> Render ENV'ga qo'shildi.\n"
                f"🆔 ID: <code>{vals['user_id']}</code>\n"
                "🔄 Deploy ishga tushirildi. Deploy tugagach obunani alohida faollashtiring.\n"
                "🔐 Maxfiy qiymatlar chatda qayta ko'rsatilmaydi.", parse_mode="HTML")
            logger.info("OBUNA_ENV_ADDED number=%s user_id=%s service_id=%s", n, vals["user_id"], service_id)
        except Exception as exc:
            for key in added_keys:
                try:
                    await render_api.delete_env_var(account["key"], service_id, key)
                except Exception:
                    logger.error("OBUNA_ENV_ROLLBACK_FAILED key=%s service_id=%s", key, service_id)
            logger.exception("OBUNA_ENV_ADD_FAILED")
            await update.message.reply_text("❌ Render ENV qo'shishda xato: " + _esc(render_api.human_error(exc)))
        context.user_data.pop("dev_action", None)
        return DEV_MENU
    else:
        return DEV_MENU
    await update.message.reply_text("🔐 " + prompt)
    return DEV_WAIT_TEXT


# ============================================================
# /developer kirish nuqtasi va callback'lar
# ============================================================

async def entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        await update.message.reply_text("🚫 Bu buyruq faqat administratorlar uchun.")
        return ConversationHandler.END

    context.user_data.clear()
    msg = await update.message.reply_text(
        _main_menu_text(), reply_markup=_main_menu_keyboard(), parse_mode="HTML"
    )
    context.user_data["dev_msg"] = (msg.chat_id, msg.message_id)
    return DEV_MENU


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not _is_admin(update):
        await _safe_edit_query(query, "🚫 Ruxsat yo'q.")
        return ConversationHandler.END

    # Callback xabari — developer menyusining eng ishonchli joriy xabari.
    if query.message:
        context.user_data["dev_msg"] = (query.message.chat_id, query.message.message_id)

    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    # Har qanday navigatsiya oldingi "kutilayotgan matn kiritish" holatini tozalaydi;
    # reklama/guruh tasdiqlash tugmalari esa holatni saqlab qoladi.
    if action not in ("adsmin", "adssec", "adsok", "adsskipphoto", "grpok"):
        context.user_data.pop("dev_action", None)

    # ---------- Asosiy menyu ----------
    if action == "close":
        await _safe_edit_query(query, "✅ Yopildi.")
        context.user_data.clear()
        return ConversationHandler.END

    if action == "menu":
        await _safe_edit_query(query, _main_menu_text(), reply_markup=_main_menu_keyboard(), parse_mode="HTML")
        return DEV_MENU

    # ---------- 👤 OBUNA ----------
    if action == "obuna":
        await _safe_edit_query(query, "👤 <b>OBUNA boshqaruvi</b>\n\nBo'limni tanlang:",
                               reply_markup=_obuna_keyboard(), parse_mode="HTML")
        return DEV_MENU
    if action == "obadd":
        return await _obuna_add_start(query, context)
    if action == "obsvc":
        sid = parts[2]
        account_id = (context.user_data.get("obuna_service_accounts") or {}).get(sid)
        if not account_id:
            await _safe_edit_query(query, "❌ Render servis hisobi topilmadi.",
                                   reply_markup=_back_keyboard("dev:obadd"))
            return DEV_MENU
        context.user_data["dev_action"] = {"type": "obuna_add_user", "stage": "user_id",
                                           "service_id": sid, "account_id": account_id, "values": {}}
        await _safe_edit_query(query, "➕ <b>Obuna qo'shish</b> — 1/4\n\nTelegram foydalanuvchi ID raqamini yuboring.",
                               reply_markup=_back_keyboard("dev:obuna"), parse_mode="HTML")
        return DEV_WAIT_TEXT
    if action in ("oblist", "obreport"):
        text, keyboard = _obuna_list()
        if action == "obreport":
            text = "📊 <b>Obunalar hisobi</b>\n\n" + text
        await _safe_edit_query(query, text, reply_markup=keyboard, parse_mode="HTML")
        return DEV_MENU
    if action == "obuser":
        text, keyboard = _obuna_detail(int(parts[2]))
        await _safe_edit_query(query, text, reply_markup=keyboard, parse_mode="HTML")
        return DEV_MENU
    if action in ("obact", "obdeact", "obpause", "obresume"):
        uid = int(parts[2])
        if uid not in config.SUBSCRIBER_IDS:
            await _safe_edit_query(query, "❌ OBUNA(n) topilmadi.", reply_markup=_back_keyboard("dev:oblist"))
            return DEV_MENU
        if action == "obact": storage.activate_subscription(uid)
        elif action == "obdeact": storage.deactivate_subscription(uid)
        elif action == "obpause": storage.pause_subscription(uid)
        else: storage.resume_subscription(uid)
        text, keyboard = _obuna_detail(uid)
        await _safe_edit_query(query, "✅ Holat yangilandi.\n\n" + text, reply_markup=keyboard, parse_mode="HTML")
        return DEV_MENU

    # ---------- 📢 Reklama ----------
    from handlers import ads as ads_ui
    if action in ads_ui.ACTIONS:
        return await ads_ui.handle_dev_callback(action, parts, update, context, query, DEV_MENU, DEV_WAIT_TEXT)

    # ---------- 👥 Guruh (kontakt yig'ish / qo'shish) ----------
    from handlers import groups as groups_ui
    if action in groups_ui.ACTIONS:
        return await groups_ui.handle_dev_callback(action, parts, update, context, query, DEV_MENU, DEV_WAIT_TEXT)

    # ---------- ☁️ RENDER ----------
    if action == "render":
        accounts = config.RENDER_ACCOUNTS
        if not accounts:
            await _safe_edit_query(
                query,
                "☁️ <b>RENDER</b>\n\n❌ Hech qanday Render API kaliti sozlanmagan.\n\n"
                "Render Dashboard → Account Settings → API Keys orqali API Key yarating "
                "va Render Environment Variables'ga <code>RENDER_API_KEY</code> nomi bilan qo'ying.\n\n"
                "Yana bir nechta hisob ulash uchun <code>RENDER_API_KEY2</code>, "
                "<code>RENDER_API_KEY3</code>, ... kabi ketma-ket raqamlangan nomlar bilan "
                "qo'shimcha kalitlar qo'shishingiz mumkin.",
                reply_markup=_back_keyboard("dev:menu"), parse_mode="HTML",
            )
            return DEV_MENU
        await _safe_edit_query(query, "☁️ Render servislar olinmoqda...", parse_mode="HTML")
        try:
            services: list[dict] = []
            accounts_map: dict[str, str] = {}
            errors: list[str] = []
            for account in accounts:
                try:
                    acc_services = await render_api.list_services(account["key"], owner_id=account.get("owner_id", ""))
                except Exception as exc:
                    errors.append(f"{account['label']}: {render_api.human_error(exc)}")
                    continue
                for svc in acc_services:
                    svc["_render_account_label"] = account["label"]
                    sid = str(svc.get("id", ""))
                    if sid:
                        accounts_map[sid] = account["id"]
                    services.append(svc)
            context.user_data["render_service_accounts"] = accounts_map
            default_ids = {a["service_id"] for a in accounts if a.get("service_id")}
            if default_ids:
                services.sort(key=lambda item: str(item.get("id", "")) not in default_ids)
            menu_text = _render_menu_text(services, accounts)
            if errors:
                menu_text += "\n\n⚠️ " + "\n⚠️ ".join(_esc(e) for e in errors)
            await _safe_edit_query(
                query, menu_text,
                reply_markup=_render_service_keyboard(services, multi_account=len(accounts) > 1), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc)
        return DEV_MENU

    if action == "rsvc":
        service_id = parts[2]
        await _safe_edit_query(query, "☁️ Servis ma'lumotlari olinmoqda...", parse_mode="HTML")
        try:
            account = _render_account_for_service(context, service_id)
            api_key = _render_api_key_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            if account:
                service["_render_account_label"] = account["label"]
            context.user_data["render_service"] = service
            await _safe_edit_query(
                query, _render_service_text(service),
                reply_markup=_render_service_keyboard_for(service), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc)
        return DEV_MENU

    if action == "rkeep":
        service_id = parts[2]
        try:
            service = context.user_data.get("render_service")
            if not isinstance(service, dict) or str(service.get("id", "")) != service_id:
                api_key = _render_api_key_for_service(context, service_id)
                service = await render_api.get_service(api_key, service_id)
                account = _render_account_for_service(context, service_id)
                if account:
                    service["_render_account_label"] = account["label"]
                context.user_data["render_service"] = service
            if storage.get_keepalive(service_id):
                storage.remove_keepalive(service_id)
                render_keepalive.forget(service_id)
                note = "😴 <b>Uxlamaslik o'chirildi.</b>"
            else:
                url = render_api.get_public_url(service)
                if not url:
                    await _safe_edit_query(
                        query,
                        "❌ Bu servisning ochiq (public) URL manzili yo'q (worker/cron/private servis), "
                        "shuning uchun ping yuborib bo'lmaydi.",
                        reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML",
                    )
                    return DEV_MENU
                storage.set_keepalive(service_id, _render_service_name(service), url)
                render_keepalive.start()  # allaqachon ishlayotgan bo'lsa e'tiborsiz qoldiriladi
                # Birinchi pingni darhol yuboramiz (menyuni kutdirmasdan, fonda).
                context.application.create_task(render_keepalive.ping_now(service_id))
                note = "😴 <b>Uxlamaslik yoqildi.</b> Servisga har 5 daqiqada ping yuboriladi."
            await _safe_edit_query(
                query, note + "\n\n" + _render_service_text(service),
                reply_markup=_render_service_keyboard_for(service), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rdeploy":
        service_id = parts[2]
        import cancel_registry
        running = cancel_registry.active_jobs(exclude=asyncio.current_task())
        if running:
            unique_users = sorted({uid for _, uid in running})
            await _safe_edit_query(query,
                "⛔ <b>Deploy to'xtatildi.</b>\n\nHozir bot foydalanuvchi topshirig'ini bajaryapti. "
                f"Faol topshiriqlar: <b>{len(running)}</b> ta.\n"
                "Topshiriqlar tugagach deployni qayta bosing.",
                reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML")
            logger.info("Render deploy bloklandi: %d faol user update", len(running))
            return DEV_MENU
        await _safe_edit_query(query, "🚀 Deploy ishga tushirilmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            deploy = await render_api.trigger_deploy(api_key, service_id)
            deploy_id = str(deploy.get("id") or "")
            if deploy_id:
                service = context.user_data.get("render_service") or {}
                service_name = str(service.get("name") or service.get("serviceDetails", {}).get("name") or service_id)
                storage.add_render_pending_deploy(service_id, deploy_id, service_name)
                context.application.create_task(_watch_render_deploy(context.application, api_key, service_id, deploy_id, service_name))
            status = deploy.get("status") or "queued"
            await _safe_edit_query(
                query,
                f"✅ <b>Deploy ishga tushdi.</b>\n\nHolat: <code>{_esc(status)}</code>\n"
                f"Deploy ID: <code>{_esc(deploy.get('id') or '—')}</code>",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📋 Deploylar", callback_data=f"dev:rdeploys:{service_id}"),
                     InlineKeyboardButton("📋 Loglar", callback_data=f"dev:rlogs:{service_id}:all")],
                    [InlineKeyboardButton("⬅️ Servis", callback_data=f"dev:rsvc:{service_id}")],
                ]), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rdeployclear":
        service_id = parts[2]
        import cancel_registry
        running = cancel_registry.active_jobs(exclude=asyncio.current_task())
        if running:
            await _safe_edit_query(query,
                "⛔ <b>Deploy to'xtatildi.</b>\n\nBot hozir foydalanuvchi topshirig'ini bajaryapti. "
                f"Faol topshiriqlar: <b>{len(running)}</b> ta. Tugagach qayta urinib ko'ring.",
                reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML")
            return DEV_MENU
        await _safe_edit_query(query, "🧹🚀 Cache tozalanib deploy qilinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            deploy = await render_api.trigger_deploy(api_key, service_id, clear_cache=True)
            deploy_id = str(deploy.get("id") or "")
            if deploy_id:
                service = context.user_data.get("render_service") or {}
                service_name = str(service.get("name") or service_id)
                storage.add_render_pending_deploy(service_id, deploy_id, service_name)
                context.application.create_task(_watch_render_deploy(context.application, api_key, service_id, deploy_id, service_name))
            await _safe_edit_query(
                query,
                "✅ <b>Cache tozalangan deploy ishga tushdi.</b>\n\n"
                f"Holat: <code>{_esc(deploy.get('status') or 'queued')}</code>\n"
                f"Deploy ID: <code>{_esc(deploy.get('id') or '—')}</code>",
                reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rcancel":
        service_id, deploy_id = parts[2], parts[3]
        await _safe_edit_query(query, "🛑 Deploy bekor qilinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            await render_api.cancel_deploy(api_key, service_id, deploy_id)
            await _safe_edit_query(
                query, f"✅ <b>Deploy bekor qilindi.</b>\n\nID: <code>{_esc(deploy_id)}</code>",
                reply_markup=_back_keyboard(f"dev:rdeploys:{service_id}"), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rdeploys:{service_id}")
        return DEV_MENU

    if action == "rrestart":
        service_id = parts[2]
        await _safe_edit_query(query, "🔄 Servis restart qilinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            await render_api.restart_service(api_key, service_id)
            await _safe_edit_query(
                query, "✅ <b>Restart buyrug'i Render'ga yuborildi.</b>",
                reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rsuspend":
        service_id = parts[2]
        await _safe_edit_query(query, "⏸️ Servis to'xtatilmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            await render_api.suspend_service(api_key, service_id)
            await _safe_edit_query(query, "✅ <b>Servis suspend qilindi.</b>", reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML")
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rresume":
        service_id = parts[2]
        await _safe_edit_query(query, "▶️ Servis tiklanmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            await render_api.resume_service(api_key, service_id)
            await _safe_edit_query(query, "✅ <b>Servis resume qilindi.</b>", reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML")
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rsettings":
        service_id = parts[2]
        await _safe_edit_query(query, "⚙️ Render sozlamalari olinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            env_vars = await render_api.list_env_vars(api_key, service_id)
            await _safe_edit_query(
                query, _render_settings_text(service, env_vars),
                reply_markup=_render_settings_keyboard(service), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "renvadd":
        service_id = parts[2]
        account = _render_account_for_service(context, service_id)
        context.user_data["dev_action"] = {
            "type": "render_env_upsert",
            "service_id": service_id,
            "account_id": account["id"] if account else "",
        }
        await _safe_edit_query(
            query,
            "🔐 <b>Environment variable qo'shish/o'zgartirish</b>\n\n"
            "Shu formatda yuboring:\n<code>KEY=VALUE</code>\n\n"
            "Masalan: <code>RENDER_LOG_PDF_HOURS=24</code>\n"
            "Xabar qayta ishlangach Telegramdan o'chiriladi.",
            reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
        )
        return DEV_WAIT_TEXT

    if action == "renvdel":
        service_id = parts[2]
        account = _render_account_for_service(context, service_id)
        context.user_data["dev_action"] = {
            "type": "render_env_delete",
            "service_id": service_id,
            "account_id": account["id"] if account else "",
        }
        await _safe_edit_query(
            query,
            "🗑 <b>Environment variable o'chirish</b>\n\n"
            "O'chiriladigan KEY nomini yuboring.\nMasalan: <code>TEST_KEY</code>\n\n"
            "⚠️ Bu amal Render'dagi qiymatni darhol o'chiradi; keyin deploy qilish kerak bo'lishi mumkin.",
            reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
        )
        return DEV_WAIT_TEXT

    if action == "renvpdf":
        service_id = parts[2]
        await _safe_edit_query(query, "📄 <b>ENV PDF tayyorlanmoqda...</b>\nRender'dan barcha o'zgaruvchilar olinmoqda.", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            env_items = await render_api.list_env_vars_all(api_key, service_id)
            if not env_items:
                await _safe_edit_query(
                    query, "ℹ️ Bu servisda environment variable yo'q — PDF qilinadigan narsa topilmadi.",
                    reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
                )
                return DEV_MENU
            pdf_bytes, info = await asyncio.to_thread(render_env_pdf.build_env_pdf, service, env_items)
            missing_note = (
                f"\n⚠️ Qiymati berilmagani uchun tushib qolgan: {', '.join(info['missing'][:10])}"
                if info["missing"] else ""
            )
            settings_note = (
                "\n⚙️ Render sozlamalari: " + ", ".join(render_env_pdf.SETTING_LABELS[k] for k in info["settings"])
                if info.get("settings") else ""
            )
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=io.BytesIO(pdf_bytes),
                filename=render_env_pdf.safe_filename(service),
                caption=(
                    f"🔐 {_render_service_name(service)} — ENV PDF\n"
                    f"🧾 Jami: {info['count']} ta{settings_note}\n"
                    "⚠️ Ichida MAXFIY kalitlar bor. Begonaga bermang, ishlatib bo'lgach Telegramdan o'chiring."
                    f"{missing_note}"
                )[:1000],
            )
            await _safe_edit_query(
                query, "✅ <b>ENV PDF tayyor va yuborildi.</b>",
                reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsettings:{service_id}")
        return DEV_MENU

    if action == "renvpdfup":
        service_id = parts[2]
        account = _render_account_for_service(context, service_id)
        context.user_data["dev_action"] = {
            "type": "render_env_pdf_import",
            "service_id": service_id,
            "account_id": account["id"] if account else "",
        }
        await _safe_edit_query(
            query,
            "📥 <b>ENV PDF yuklash</b>\n\n"
            "«📄 ENV'larni PDF qilish» orqali olingan <b>PDF faylni</b> shu yerga yuboring.\n"
            "PDF'dagi barcha environment variable'lar shu servisga o'rnatiladi "
            "(mavjud bo'lsa qiymati almashtiriladi; PDF'da yo'q o'zgaruvchilar o'chirilmaydi). "
            "PDF'da <b>Build Command</b> / <b>Start Command</b> bo'lsa, ular ham servisga o'rnatiladi.\n\n"
            "Xavfsizlik uchun yuborilgan PDF xabari chatdan o'chiriladi.",
            reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
        )
        return DEV_WAIT_ENVPDF

    if action == "renvpdfgo":
        service_id, mode = parts[2], (parts[3] if len(parts) > 3 else "all")
        pending = context.user_data.pop("env_pdf_pending", None)
        if not pending or pending.get("service_id") != service_id:
            await _safe_edit_query(
                query, "⚠️ Kutilayotgan import topilmadi. PDF'ni qaytadan yuklang.",
                reply_markup=_back_keyboard(f"dev:rsettings:{service_id}"), parse_mode="HTML",
            )
            return DEV_MENU
        entries = pending["entries"]
        skipped_creds: list[str] = []
        if mode == "skip":
            skipped_creds = render_env_pdf.render_credential_keys(entries)
            entries = [(k, v) for k, v in entries if k not in set(skipped_creds)]
        await _apply_env_import(
            context, service_id, pending.get("account_id", ""), entries,
            pending.get("invalid", []), skipped_creds, pending.get("settings") or {},
        )
        return DEV_MENU

    if action == "rautodeploy":
        service_id, value = parts[2], parts[3]
        await _safe_edit_query(query, "⚙️ Auto Deploy sozlanmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            await render_api.update_service(api_key, service_id, {"autoDeploy": value})
            service = await render_api.get_service(api_key, service_id)
            env_vars = await render_api.list_env_vars(api_key, service_id)
            await _safe_edit_query(
                query, "✅ <b>Auto Deploy yangilandi.</b>\n\n" + _render_settings_text(service, env_vars),
                reply_markup=_render_settings_keyboard(service), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsettings:{service_id}")
        return DEV_MENU

    if action == "rdeploys":
        service_id = parts[2]
        await _safe_edit_query(query, "📋 Deploylar olinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            deploys = await render_api.list_deploys(api_key, service_id, limit=30)
            await _safe_edit_query(
                query, _render_deploys_text(service, deploys),
                reply_markup=_render_deploy_keyboard(service_id, deploys), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rlogs":
        service_id = parts[2]
        category = parts[3] if len(parts) > 3 else "all"
        if category not in _RENDER_LEVEL_FILTERS:
            category = "all"
        await _safe_edit_query(query, f"☁️ {_RENDER_LEVEL_LABELS[category]} olinmoqda...", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            account = _render_account_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            latest_deploy_raw = await _latest_render_deploy_start(api_key, service_id)
            latest_deploy = render_api._parse_dt(latest_deploy_raw) if latest_deploy_raw else None
            logs = await render_api.list_logs_for_service(
                api_key=api_key,
                service_id=service_id,
                owner_id=str(service.get("ownerId") or service.get("owner_id") or (account.get("owner_id") if account else "") or ""),
                levels=_RENDER_LEVEL_FILTERS[category],
                limit=100,
                start_time=latest_deploy,
            )
            await _safe_edit_query(
                query, _render_logs_text(service, logs, category),
                reply_markup=_render_log_keyboard(service_id, category), parse_mode="HTML",
            )
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    if action == "rpdf":
        service_id = parts[2]
        await _safe_edit_query(query, "📄 <b>PDF tayyorlanmoqda...</b>\nRender'dan mavjud loglar olinmoqda, biroz kuting.", parse_mode="HTML")
        try:
            api_key = _render_api_key_for_service(context, service_id)
            account = _render_account_for_service(context, service_id)
            service = await render_api.get_service(api_key, service_id)
            owner_id = str(service.get("ownerId") or service.get("owner_id") or (account.get("owner_id") if account else "") or "")
            latest_deploy_raw = await _latest_render_deploy_start(api_key, service_id)
            latest_deploy = render_api._parse_dt(latest_deploy_raw) if latest_deploy_raw else None
            logs = await render_api.list_logs_for_service(
                api_key=api_key, service_id=service_id, owner_id=owner_id, levels=None, limit=5000,
                hours=config.RENDER_LOG_PDF_HOURS, start_time=latest_deploy,
            )
            pdf_path = render_api.create_logs_pdf(service, logs)
            try:
                await context.bot.send_document(
                    chat_id=update.effective_chat.id,
                    document=pdf_path,
                    caption=(
                        f"📄 {_render_service_name(service)} — barcha Render loglari\n"
                        f"🧾 Jami: {len(logs)} ta\n"
                        f"⏱ Oxirgi {config.RENDER_LOG_PDF_HOURS} soat"
                    ),
                )
            finally:
                render_api.remove_temp_file(pdf_path)
            await _safe_edit_query(query, "✅ <b>PDF tayyor va yuborildi.</b>", reply_markup=_back_keyboard(f"dev:rsvc:{service_id}"), parse_mode="HTML")
        except Exception as exc:
            await _render_api_error(query, exc, f"dev:rsvc:{service_id}")
        return DEV_MENU

    return DEV_MENU


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return ConversationHandler.END

    action = context.user_data.get("dev_action") or {}
    action_type = action.get("type")
    raw_value = (update.message.text or "").strip()

    if action_type == "obuna_add_user":
        try:
            await update.message.delete()
        except Exception:
            pass
        return await _obuna_text_input(action, update, context, raw_value)

    # Xavfsizlik uchun: maxfiy qiymat (ENV, sessiya...) chatda uzoq turmasin.
    try:
        await update.message.delete()
    except Exception:
        pass

    if action_type is None:
        return DEV_MENU

    if str(action_type).startswith("ads_"):
        from handlers import ads as ads_ui
        return await ads_ui.handle_dev_text(action, update, context, DEV_MENU, DEV_WAIT_TEXT)

    if str(action_type).startswith("grp_"):
        from handlers import groups as groups_ui
        return await groups_ui.handle_dev_text(action, update, context, DEV_MENU, DEV_WAIT_TEXT)

    if action_type == "render_env_upsert":
        service_id = action.get("service_id")
        if not service_id:
            return DEV_MENU
        if "=" not in raw_value:
            await update.message.reply_text("❌ Format noto'g'ri. <code>KEY=VALUE</code> ko'rinishida yuboring.", parse_mode="HTML")
            return DEV_WAIT_TEXT
        key, value = raw_value.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not key.replace("_", "").isalnum() or key[0].isdigit():
            await update.message.reply_text("❌ KEY nomi noto'g'ri. Faqat harf, raqam va _ ishlating; raqam bilan boshlamang.")
            return DEV_WAIT_TEXT
        try:
            account = config.get_render_account(action.get("account_id", "")) or _render_account_for_service(context, service_id)
            if not account:
                raise render_api.RenderAPIError(401, "Render API kaliti sozlanmagan (RENDER_API_KEY).")
            await render_api.upsert_env_var(account["key"], service_id, key, value)
            await update.message.reply_text(
                f"✅ <code>{_esc(key)}</code> Render Environment Variables'ga saqlandi.\n"
                "Qiymat xavfsizlik sababli ko'rsatilmaydi. Deploy qilish uchun RENDER → 🚀 Deploy ni bosing.",
            )
        except Exception as exc:
            await update.message.reply_text("❌ " + _esc(render_api.human_error(exc)), parse_mode="HTML")
        context.user_data.pop("dev_action", None)
        return DEV_MENU

    if action_type == "render_env_delete":
        service_id = action.get("service_id")
        key = raw_value.strip()
        if not service_id or not key:
            return DEV_MENU
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            await update.message.reply_text("❌ KEY nomi noto'g'ri.")
            return DEV_WAIT_TEXT
        try:
            account = config.get_render_account(action.get("account_id", "")) or _render_account_for_service(context, service_id)
            if not account:
                raise render_api.RenderAPIError(401, "Render API kaliti sozlanmagan (RENDER_API_KEY).")
            await render_api.delete_env_var(account["key"], service_id, key)
            await update.message.reply_text(f"✅ <code>{_esc(key)}</code> o'chirildi. Deploy qilish kerak bo'lishi mumkin.", parse_mode="HTML")
        except Exception as exc:
            await update.message.reply_text("❌ " + _esc(render_api.human_error(exc)), parse_mode="HTML")
        context.user_data.pop("dev_action", None)
        return DEV_MENU

    return DEV_MENU


_ENV_PDF_MAX_BYTES = 10 * 1024 * 1024


async def _apply_env_import(
    context: ContextTypes.DEFAULT_TYPE,
    service_id: str,
    account_id: str,
    entries: list[tuple[str, str]],
    invalid_keys: list[str],
    skipped_creds: list[str] | None = None,
    settings: dict[str, str] | None = None,
):
    """PDF'dan olingan ENV'larni (va Build/Start Command ni) Render servisiga o'rnatadi.

    Qiymatlar hech qayerda ko'rsatilmaydi va logga yozilmaydi.
    """
    skipped_creds = skipped_creds or []
    back = _back_keyboard(f"dev:rsettings:{service_id}")
    account = config.get_render_account(account_id) or _render_account_for_service(context, service_id)
    if not account:
        await _edit_menu(context, "❌ Render API kaliti sozlanmagan (RENDER_API_KEY).", back)
        return

    ok = 0
    failed: list[tuple[str, str]] = []
    aborted = False
    total = len(entries)
    for i, (key, value) in enumerate(entries, 1):
        try:
            await render_api.upsert_env_var(account["key"], service_id, key, value)
            ok += 1
        except Exception as exc:
            failed.append((key, render_api.human_error(exc)))
            # Kalit/ruxsat/servis xatosi qolgan hammasiga ham tegishli — to'xtatamiz.
            if isinstance(exc, render_api.RenderAPIError) and exc.status_code in (401, 403, 404):
                aborted = True
                break
        if i % 5 == 0 and i < total:
            try:
                await _edit_menu(context, f"📥 <b>ENV'lar o'rnatilmoqda...</b> {i}/{total}", back)
            except Exception:
                pass

    settings = settings or {}
    settings_ok = None
    settings_err = ""
    if settings and not aborted:
        try:
            await render_api.update_service_commands(account["key"], service_id, settings)
            settings_ok = True
        except Exception as exc:
            settings_ok = False
            settings_err = render_api.human_error(exc)

    lines = [
        ("⚠️" if (failed or settings_ok is False) else "✅")
        + f" <b>ENV PDF import tugadi:</b> {ok}/{total} ta o'rnatildi.",
    ]
    if settings_ok:
        lines.append("\n⚙️ <b>Render sozlamalari o'rnatildi:</b>")
        for skey, label in render_env_pdf.SETTING_LABELS.items():
            if skey in settings:
                lines.append(f"• {label}: <code>{_esc(settings[skey][:300])}</code>")
    elif settings_ok is False:
        lines.append(f"\n❌ <b>Build/Start Command o'rnatilmadi:</b> {_esc(settings_err)}")
    elif settings and aborted:
        lines.append("\n⏭ Build/Start Command o'rnatilmadi (jarayon to'xtatilgan).")
    if failed:
        lines.append("\n❌ <b>O'rnatilmadi:</b>")
        for key, reason in failed[:15]:
            lines.append(f"• <code>{_esc(key)}</code> — {_esc(reason)}")
        if len(failed) > 15:
            lines.append(f"• … yana {len(failed) - 15} ta")
        if aborted:
            lines.append("<i>Xato hamma o'zgaruvchiga tegishli bo'lgani uchun jarayon to'xtatildi.</i>")
    if skipped_creds:
        lines.append("\n⏭ O'tkazib yuborildi (Render ulanish kalitlari): " + ", ".join(f"<code>{_esc(k)}</code>" for k in skipped_creds))
    if invalid_keys:
        lines.append("\n⏭ Noto'g'ri nomli, o'tkazib yuborildi: " + ", ".join(f"<code>{_esc(k)}</code>" for k in invalid_keys[:10]))
    if ok or settings_ok:
        lines.append("\nO'zgarishlar kuchga kirishi uchun 🚀 Deploy qiling.")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Deploy", callback_data=f"dev:rdeploy:{service_id}")],
        [InlineKeyboardButton("⚙️ Sozlamalar", callback_data=f"dev:rsettings:{service_id}")],
    ])
    await _edit_menu(context, "\n".join(lines)[:3900], keyboard)


async def on_env_pdf_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin yuborgan ENV PDF'ni o'qib, shu servisga o'rnatadi."""
    if not _is_admin(update) or not update.message:
        return ConversationHandler.END
    action = context.user_data.get("dev_action") or {}
    if action.get("type") != "render_env_pdf_import":
        return DEV_MENU
    service_id = str(action.get("service_id") or "")
    back = _back_keyboard(f"dev:rsettings:{service_id}")

    if "dev_msg" not in context.user_data:
        msg = await update.message.reply_text("⏳ Amal bajarilmoqda...")
        context.user_data["dev_msg"] = (msg.chat_id, msg.message_id)

    async def _drop_user_message():
        try:
            await update.message.delete()
        except Exception:
            pass

    doc = update.message.document
    is_pdf = bool(doc) and (
        (doc.file_name or "").lower().endswith(".pdf") or (doc.mime_type or "").lower() == "application/pdf"
    )
    if not is_pdf:
        await _drop_user_message()
        await _edit_menu(context, "⚠️ Iltimos, «ENV'larni PDF qilish» orqali olingan <b>.pdf</b> faylni yuboring.", back)
        return DEV_WAIT_ENVPDF
    if doc.file_size and doc.file_size > _ENV_PDF_MAX_BYTES:
        await _drop_user_message()
        await _edit_menu(context, "⚠️ PDF juda katta (10 MB dan oshmasligi kerak).", back)
        return DEV_WAIT_ENVPDF

    try:
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
    except Exception as exc:
        await _edit_menu(context, f"❌ PDF'ni yuklab bo'lmadi: {_esc(exc)}", back)
        return DEV_WAIT_ENVPDF
    await _drop_user_message()  # ichida maxfiy kalitlar bor — chatda qolmasin

    try:
        payload = await asyncio.to_thread(render_env_pdf.parse_env_pdf, data)
    except render_env_pdf.EnvPdfError as exc:
        await _edit_menu(context, f"❌ {_esc(exc)}", back)
        return DEV_WAIT_ENVPDF
    except Exception as exc:
        logger.error("ENV PDF o'qishda kutilmagan xato: %s", type(exc).__name__)
        await _edit_menu(context, "❌ PDF'ni o'qishda kutilmagan xato yuz berdi.", back)
        return DEV_WAIT_ENVPDF

    entries, invalid = render_env_pdf.split_valid(payload["vars"])
    settings = render_env_pdf.clean_settings(payload.get("settings"))
    if not entries and not settings:
        await _edit_menu(context, "⚠️ PDF'da o'rnatiladigan o'zgaruvchi yoki sozlama topilmadi.", back)
        return DEV_WAIT_ENVPDF

    context.user_data.pop("dev_action", None)
    creds = render_env_pdf.render_credential_keys(entries)
    if creds:
        # Boshqa Render hisobiga ko'chirishda eski RENDER_API_KEY yangisining
        # ustiga yozilsa, panel noto'g'ri hisobni boshqarib qoladi — so'raymiz.
        context.user_data["env_pdf_pending"] = {
            "service_id": service_id,
            "account_id": action.get("account_id", ""),
            "entries": entries,
            "invalid": invalid,
            "settings": settings,
        }
        await _edit_menu(
            context,
            f"📥 PDF o'qildi: <b>{len(entries)}</b> ta o'zgaruvchi.\n\n"
            "⚠️ PDF'da Render ulanish kalitlari bor:\n"
            + "\n".join(f"• <code>{_esc(k)}</code>" for k in creds[:10])
            + "\n\nAgar loyihani <b>boshqa Render hisobiga</b> ko'chirayotgan bo'lsangiz, bularni o'rnatsangiz "
            "yangi servis eski hisobni boshqarib qoladi. Qanday davom etamiz?",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Hammasini o'rnatish", callback_data=f"dev:renvpdfgo:{service_id}:all")],
                [InlineKeyboardButton("⏭ RENDER_* kalitlarsiz o'rnatish", callback_data=f"dev:renvpdfgo:{service_id}:skip")],
                [InlineKeyboardButton("⬅️ Bekor qilish", callback_data=f"dev:rsettings:{service_id}")],
            ]),
        )
        return DEV_MENU

    await _edit_menu(context, f"📥 <b>ENV'lar o'rnatilmoqda...</b> 0/{len(entries)}", back)
    await _apply_env_import(context, service_id, action.get("account_id", ""), entries, invalid, None, settings)
    return DEV_MENU



async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Bekor qilindi.")
    context.user_data.clear()
    return ConversationHandler.END
