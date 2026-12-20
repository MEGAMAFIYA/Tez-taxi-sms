"""
🤖 Student AI — LITE versiya.

Bu botda faqat quyidagilar qoldirilgan:
  • /developer > 📢 Reklama     (handlers/ads.py)
  • /developer > 👥 Guruh       (handlers/groups.py)
  • /developer > ☁️ RENDER      (render_api.py, render_env_pdf.py)
  • 🌐 HTTP health-server       (UptimeRobot uchun; bot tayyor bo'lganda GET/HEAD -> 200)

Render'da Web Service sifatida ishga tushiriladi (Start Command: `python bot.py`).
UptimeRobot botning shu Web Service URL manzilidagi /health endpointiga so'rov yuboradi.
Alohida keep-alive tsikli yo'q: kiruvchi HTTP so'rovi Render Free Web Service uxlagan bo'lsa
uni uyg'otishi mumkin. Bot tayyor bo'lmaguncha endpoint 503 qaytaradi.
"""

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from threading import Event, Thread, Lock

import telegram.error
from telegram import Update, BotCommand, BotCommandScopeChat, BotCommandScopeDefault
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ConversationHandler,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

import cancel_registry
import config
import telegram_mtproto
import storage
import health_status
from config import TELEGRAM_TOKEN
from handlers import ads, bot_ads, developer, mention_dispatch

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx/telegram kutubxonalari har 10 soniyada "getUpdates" ni INFO darajasida yozib,
# logni to'ldirib yuboradi — faqat haqiqiy xatoliklar ko'rinsin.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Render stdout loglaridan tashqari lokal aylanuvchi diagnostika fayli.
try:
    _file_handler = RotatingFileHandler(
        "runtime_diagnostics.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    _file_handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    logging.getLogger().addHandler(_file_handler)
except Exception:
    logger.exception("DIAGNOSTICS_FILE_HANDLER_FAILED")


# ============================================================
# 🌐 HTTP HEALTH SERVER (Render port + UptimeRobot)
# ============================================================

BOT_READY = Event()
BOT_APPLICATION = None
WATCHDOG_ACTIVE = Event()
WATCHDOG_HEARTBEAT_LOCK = Lock()
WATCHDOG_LAST_HEARTBEAT = time.monotonic()


def bot_is_ready() -> bool:
    return health_status.is_bot_ready(BOT_READY, BOT_APPLICATION)


class HealthHandler(BaseHTTPRequestHandler):
    """/health — Render/UptimeRobot uyg'otishi uchun liveness (doim 200).
    /ready — Telegram polling tayyorligini ko'rsatadi (tayyor bo'lmasa 503)."""

    server_version = "TezTaxiHealth"
    sys_version = ""

    def _respond(self, with_body: bool) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        ready, reason = health_status.readiness_details(BOT_READY, BOT_APPLICATION)
        if path in ("/health", "/healthz", "/", "/ping"):
            status_code = 200
            payload = {"status": "alive", "bot_ready": ready, "reason": reason}
        elif path in ("/ready", "/status"):
            status_code = 200 if ready else 503
            payload = {"status": "ready" if ready else "not_ready", "bot_ready": ready, "reason": reason}
        else:
            status_code = 404
            payload = {"status": "not_found", "path": path}

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        forwarded = self.headers.get("X-Forwarded-For", "")
        client_ip = forwarded.split(",", 1)[0].strip() if forwarded else self.client_address[0]
        user_agent = self.headers.get("User-Agent", "-")[:160]
        log_method = logger.warning if status_code >= 500 else logger.info
        log_method(
            "UPTIMEROBOT_HTTP method=%s path=%s status=%s bot_ready=%s reason=%s client=%s ua=%r",
            self.command, path, status_code, ready, reason, client_ip, user_agent
        )
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if with_body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                logger.warning("HEALTH_CLIENT_DISCONNECTED path=%s client=%s", path, client_ip)

    def do_GET(self):
        self._respond(True)

    def do_HEAD(self):
        self._respond(False)

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
        server.daemon_threads = True
        logger.info("HTTP_HEALTH_SERVER_STARTED host=0.0.0.0 port=%s render_service_id=%s instance_id=%s",
                    port, os.getenv("RENDER_SERVICE_ID", "unknown"), os.getenv("RENDER_INSTANCE_ID", "unknown"))
        server.serve_forever()
    except Exception:
        logger.exception("HTTP_HEALTH_SERVER_FATAL")
        raise


# ============================================================
# 🤖 BOT
# ============================================================

BOT_COMMANDS = [
    BotCommand("start", "Botni ishga tushirish"),
]


async def _polling_watchdog(application):
    """Polling va asyncio event-loop holatini kuzatadi."""
    global WATCHDOG_LAST_HEARTBEAT
    startup_deadline = asyncio.get_running_loop().time() + 180
    with WATCHDOG_HEARTBEAT_LOCK:
        WATCHDOG_LAST_HEARTBEAT = time.monotonic()
    WATCHDOG_ACTIVE.set()
    logger.info("POLLING_WATCHDOG_STARTED startup_timeout_seconds=180 check_interval_seconds=15")

    while asyncio.get_running_loop().time() < startup_deadline:
        updater = getattr(application, "updater", None)
        with WATCHDOG_HEARTBEAT_LOCK:
            WATCHDOG_LAST_HEARTBEAT = time.monotonic()
        if application.running and updater is not None and updater.running:
            BOT_READY.set()
            logger.info("BOT_READY: Telegram polling ishga tushdi")
            break
        await asyncio.sleep(5)
    else:
        BOT_READY.clear()
        logger.critical("POLLING_STARTUP_TIMEOUT: 180 soniyada Telegram polling ishga tushmadi; process restart so'raladi")
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        os._exit(1)

    consecutive_failures = 0
    while application.running:
        await asyncio.sleep(10)
        with WATCHDOG_HEARTBEAT_LOCK:
            WATCHDOG_LAST_HEARTBEAT = time.monotonic()
        updater = getattr(application, "updater", None)
        polling_running = bool(updater is not None and updater.running)
        if polling_running:
            consecutive_failures = 0
            continue
        consecutive_failures += 1
        BOT_READY.clear()
        logger.critical(
            "POLLING_WATCHDOG_FAILURE count=%s application_running=%s updater_present=%s updater_running=%s",
            consecutive_failures, application.running, updater is not None, polling_running
        )
        if consecutive_failures >= 2:
            logger.critical("POLLING_STOPPED: 2 tekshiruvda polling qaytmadi; Render restart uchun process exit qilinadi")
            for handler in logging.getLogger().handlers:
                try:
                    handler.flush()
                except Exception:
                    pass
            os._exit(1)


def _event_loop_watchdog_thread() -> None:
    """Asyncio loop qotib qolsa, boshqa thread buni aniqlab processni restartga beradi."""
    while True:
        time.sleep(15)
        if not WATCHDOG_ACTIVE.is_set():
            continue
        with WATCHDOG_HEARTBEAT_LOCK:
            age = time.monotonic() - WATCHDOG_LAST_HEARTBEAT
        if age > 75:
            logger.critical(
                "EVENT_LOOP_STALLED: watchdog heartbeat %.1f sekund yangilanmadi; process restart so'raladi",
                age
            )
            for handler in logging.getLogger().handlers:
                try:
                    handler.flush()
                except Exception:
                    pass
            os._exit(1)


async def _post_init(application):
    """Bot ishga tushganda Telegram sozlamalari va saqlangan vazifalarni tiklaydi."""
    try:
        await application.bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeDefault())
    except Exception:
        logger.exception("BOT_DEFAULT_COMMANDS_SET_FAILED")

    # Reklama tugmasi va "@Bot ad:<id>" inline so'rovi uchun HAQIQIY bot username.
    try:
        me = await application.bot.get_me()
        if me and me.username:
            mention_dispatch.set_bot_username(me.username)
    except Exception as e:
        logger.warning("Bot username'ni get_me() orqali olishda xato (fallback ishlatiladi): %s", e)

    # /developer faqat adminlarning shaxsiy "/" menyusida ko'rinadi.
    for admin_id in config.ADMIN_IDS:
        try:
            await application.bot.set_my_commands(
                BOT_COMMANDS + [BotCommand("developer", "🔧 Developer (faqat admin)")],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as e:
            logger.warning("/developer buyrug'ini admin (%s) uchun o'rnatishda xato: %s", admin_id, e)

    # Obunachilarga faqat /reklama ko'rsatiladi; adminlar /developer menyusini oladi.
    for subscriber_id in config.SUBSCRIBER_IDS:
        try:
            await application.bot.set_my_commands(
                BOT_COMMANDS + [BotCommand("reklama", "📢 Reklama boshqaruvi")],
                scope=BotCommandScopeChat(chat_id=subscriber_id),
            )
        except Exception as e:
            logger.warning("/reklama buyrug'ini obunachi (%s) uchun o'rnatishda xato: %s", subscriber_id, e)

    # ☁️ Deploy xabarnomasi: tugamagan deploy kuzatuvlarini qayta tiklaymiz.
    try:
        developer.resume_render_deploy_notifications(application)
    except Exception as e:
        logger.error("☁️ Deploy kuzatuvini tiklashda xato: %s", e, exc_info=True)

    # Akkaunt guruhda bo'lmasa, bot orqali taklif havolasi olib avtomatik qo'shilishi uchun.
    ads.set_bot(application.bot)

    # 📢 Saqlangan reklamalarni qayta rejalashtirish.
    try:
        ads.reschedule_all(application)
    except Exception as e:
        logger.error("📢 Reklamalarni qayta rejalashtirishda xato: %s: %s", type(e).__name__, e, exc_info=True)

    # 🤖 BOT reklamasi kampaniyasini tiklash.
    try:
        bot_ads.reschedule(application)
    except Exception as e:
        logger.error("🤖 BOT reklamasini qayta rejalashtirishda xato: %s: %s", type(e).__name__, e, exc_info=True)

    # post_init polling start'dan oldin chaqiriladi. Readiness'ni watchdog
    # updater.running=True bo'lganidan keyingina yoqadi.
    asyncio.create_task(_polling_watchdog(application), name="telegram-polling-watchdog")
    logger.info("BOT_INITIALIZED: Telegram sozlamalari tayyor; polling start kutilmoqda")


async def _post_shutdown(application):
    BOT_READY.clear()
    logger.info("BOT_STOPPING: /health liveness 200, /ready readiness 503 qaytaradi")


async def _start_cmd(update: Update, context):
    user = update.effective_user
    if user and user.id in config.ADMIN_IDS:
        await update.message.reply_text("👋 Salom! To'liq boshqaruv paneli uchun /developer ni yuboring.")
    elif user and user.id in config.SUBSCRIBER_IDS:
        if storage.get_subscription(user.id).get("status") == "active":
            await update.message.reply_text("👋 Salom! Reklama xizmatidan foydalanish uchun /reklama ni yuboring.")
        else:
            await update.message.reply_text("👋 Salom! Obunangiz hali faol emas. Bot egasi ruxsat bergach /reklama ishlaydi.")
    else:
        await update.message.reply_text(
            "👋 Salom!\n\n"
            "🚕 TEZ TAXI SMS xizmatidan foydalanish uchun obuna bo'ling.\n"
            "💬 <b>Obuna bo'lish uchun adminga bog'laning.</b>",
            parse_mode="HTML",
            reply_markup=telegram.InlineKeyboardMarkup([[
                telegram.InlineKeyboardButton("👨‍💻 Adminga bog'lanish", url="https://t.me/UZARMYDavron")
            ]]),
        )


async def _cancel_cmd(update: Update, context):
    cancel_registry.cancel_user_jobs(
        update.effective_chat.id if update.effective_chat else None,
        update.effective_user.id if update.effective_user else None,
    )
    context.user_data.clear()
    await update.message.reply_text("❌ Bekor qilindi.")
    return ConversationHandler.END


async def _cancel_cb(update: Update, context):
    """Har qanday xabar ostidagi '❌ Bekor qilish' tugmasi (callback_data="cancel:all")."""
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    cancel_registry.cancel_user_jobs(chat.id if chat else None, user.id if user else None)
    context.user_data.pop("dev_action", None)
    try:
        await query.answer("❌ Bekor qilindi")
    except Exception:
        pass
    try:
        await query.edit_message_text("❌ Bekor qilindi.")
    except Exception:
        try:
            await query.message.reply_text("❌ Bekor qilindi.")
        except Exception as exc:
            logger.info("❌ Bekor qilish xabarini yuborib bo'lmadi: %s: %s", type(exc).__name__, exc)
    return ConversationHandler.END


async def _on_inline_query(update: Update, context):
    """Faqat reklama uchun: akkaunt "@Bot ad:<id>" so'raganda reklama natijasi qaytariladi.
    Boshqa har qanday inline so'rovga bo'sh javob beriladi."""
    q = (update.inline_query.query or "").strip()
    if q.lower().startswith("ad:"):
        await ads.on_inline_ad_query(update, context)
        return
    await update.inline_query.answer([], cache_time=5, is_personal=True)


async def _on_chosen_inline(update: Update, context):
    """Reklama natijasi tanlanganda hech narsa qilinmaydi (faqat log)."""
    chosen = update.chosen_inline_result
    if chosen and (chosen.result_id or "").startswith("ads_"):
        logger.info("📢 [CHOSEN_INLINE] reklama natijasi yuborildi (user_id=%s)", getattr(chosen.from_user, "id", "?"))


async def _error_handler(update, context):
    err = context.error
    if isinstance(err, telegram.error.Conflict):
        logger.critical("TELEGRAM_POLLING_CONFLICT: token boshqa instance'da ishlatilmoqda: %s", err)
        return
    if isinstance(err, (telegram.error.NetworkError, telegram.error.TimedOut)):
        logger.warning("TELEGRAM_NETWORK_TRANSIENT: vaqtinchalik tarmoq xatosi: %s", err)
        return
    logger.error("Kutilmagan xato: %s", err, exc_info=err)


class CancellableApplication(Application):
    """Har bir update'ni qayta ishlayotgan vazifani (asyncio.Task) cancel_registry'da qayd etadi —
    '❌ Bekor qilish' ishlab turgan jarayonning o'zini to'xtata oladi va Render deploy
    foydalanuvchi topshirig'i bajarilayotganda bloklanadi (qarang: developer.py > rdeploy)."""

    async def process_update(self, update):
        chat_id = user_id = None
        try:
            chat = getattr(update, "effective_chat", None)
            user = getattr(update, "effective_user", None)
            chat_id = chat.id if chat else None
            user_id = user.id if user else None
        except Exception:
            pass
        task = asyncio.current_task() if user_id is not None else None
        if task is not None:
            cancel_registry.track(chat_id, user_id, task)
        try:
            await super().process_update(update)
        finally:
            if task is not None:
                cancel_registry.untrack(chat_id, user_id, task)


async def _subscriber_ads_entry(update, context):
    user = update.effective_user
    subscriber = config.subscriber_for_user(user.id) if user else None
    if not subscriber:
        await update.message.reply_text("🚫 Siz OBUNA(n) ro'yxatida emassiz.")
        return ConversationHandler.END
    if storage.get_subscription(user.id).get("status") != "active":
        await update.message.reply_text("⛔ Obunangiz faol emas. Bot egasi obunani faollashtirishi kerak.")
        return ConversationHandler.END
    context.user_data.clear()
    context.user_data["subscriber_ads_mode"] = True
    context.user_data["ad_account_idx"] = int(subscriber["client_idx"])
    # Akkaunt mavjudligini va egasini tekshirish; boshqa sessiyaga fallback yo'q.
    from handlers import ads as ads_ui
    try:
        client = await telegram_mtproto.get_client(int(subscriber["client_idx"]))
        me = await client.get_me()
        if int(me.id) != int(user.id):
            raise RuntimeError("ENV OBUNA ID ushbu TELEGRAM_SESSION egasiga mos emas.")
    except Exception as exc:
        logger.warning("SUBSCRIBER_SESSION_CHECK_FAILED user_id=%s account=%s error=%s: %s",
                       user.id, subscriber["number"], type(exc).__name__, exc)
        await update.message.reply_text(
            "⛔ Sizga biriktirilgan Telegram akkaunt ulanmagan yoki ID mos emas. "
            "Yordam olish uchun admin bilan bog'laning.",
            reply_markup=telegram.InlineKeyboardMarkup([[
                telegram.InlineKeyboardButton("👨‍💻 Adminga bog'lanish", url="https://t.me/UZARMYDavron")
            ]]),
        )
        return ConversationHandler.END
    msg = await update.message.reply_text(
        ads_ui.menu_text(user.id), reply_markup=ads_ui.menu_keyboard(user.id), parse_mode="HTML"
    )
    context.user_data["dev_msg"] = (msg.chat_id, msg.message_id)
    return developer.DEV_MENU


async def _subscriber_ads_callback(update, context):
    query = update.callback_query
    await query.answer()
    user = update.effective_user
    subscriber = config.subscriber_for_user(user.id) if user else None
    if (not subscriber or context.user_data.get("ad_account_idx") != int(subscriber["client_idx"])
            or storage.get_subscription(user.id).get("status") != "active"):
        await query.edit_message_text("⛔ Obuna faol emas yoki ruxsat yo'q. /reklama buyrug'ini qayta yuboring.")
        return ConversationHandler.END
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "menu":
        action = "ads"
        parts[1] = "ads"
    if action not in ("adsmin", "adssec", "adsok", "adsskipphoto"):
        context.user_data.pop("dev_action", None)
    return await ads.handle_dev_callback(action, parts, update, context, query,
                                         developer.DEV_MENU, developer.DEV_WAIT_TEXT)


async def _subscriber_ads_text(update, context):
    user = update.effective_user
    subscriber = config.subscriber_for_user(user.id) if user else None
    if (not subscriber or context.user_data.get("ad_account_idx") != int(subscriber["client_idx"])
            or storage.get_subscription(user.id).get("status") != "active"):
        return ConversationHandler.END
    action = context.user_data.get("dev_action") or {}
    if not str(action.get("type", "")).startswith("ads_"):
        return developer.DEV_MENU
    try:
        await update.message.delete()
    except Exception:
        pass
    return await ads.handle_dev_text(action, update, context, developer.DEV_MENU, developer.DEV_WAIT_TEXT)


def build_subscriber_ads_conv():
    """Obunachilar uchun izolyatsiyalangan reklama suhbat oqimi."""
    return ConversationHandler(
        entry_points=[CommandHandler("reklama", _subscriber_ads_entry)],
        states={
            developer.DEV_MENU: [CallbackQueryHandler(_subscriber_ads_callback, pattern=r"^dev:(?:ads.*|menu)$")],
            developer.DEV_WAIT_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, _subscriber_ads_text),
                CallbackQueryHandler(_subscriber_ads_callback, pattern=r"^dev:(?:ads.*|menu)$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", developer.cancel)],
        name="subscriber_ads_conv",
        allow_reentry=True,
    )


def build_developer_conv():
    """👨‍💻 /developer — faqat adminlar uchun (ruxsat handlers/developer.py ichida tekshiriladi)."""
    return ConversationHandler(
        entry_points=[CommandHandler("developer", developer.entry)],
        states={
            developer.DEV_MENU: [
                CallbackQueryHandler(developer.on_callback, pattern="^dev:"),
            ],
            developer.DEV_WAIT_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, developer.on_text),
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, developer.on_text),
                CallbackQueryHandler(developer.on_callback, pattern="^dev:"),
            ],
            developer.DEV_WAIT_ENVPDF: [
                MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.Document.ALL, developer.on_env_pdf_input),
                CallbackQueryHandler(developer.on_callback, pattern="^dev:"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", developer.cancel),
            CallbackQueryHandler(_cancel_cb, pattern=r"^cancel:all$"),
        ],
        name="developer_conv",
        # /developer istalgan bosqichda qayta yuborilsa, conversation qotib qolmay qayta boshlanadi.
        allow_reentry=True,
    )


def main():
    global BOT_APPLICATION
    if not TELEGRAM_TOKEN:
        print("❌ TELEGRAM_TOKEN o'rnatilmagan!")
        return

    logger.info("PROCESS_BOOT: python=%s pid=%s render_service_id=%s instance_id=%s commit=%s",
                os.sys.version.split()[0], os.getpid(), os.getenv("RENDER_SERVICE_ID", "unknown"),
                os.getenv("RENDER_INSTANCE_ID", "unknown"), os.getenv("RENDER_GIT_COMMIT", "unknown"))
    print("🤖 Bot ishga tushmoqda...")

    # Render porti darhol ochiladi; bot tayyor bo'lguncha /health 503 qaytaradi.
    BOT_READY.clear()
    Thread(target=start_health_server, daemon=True, name="health-http-server").start()
    Thread(target=_event_loop_watchdog_thread, daemon=True, name="event-loop-watchdog").start()

    CONCURRENT_UPDATES = 32

    app = (
        ApplicationBuilder()
        .application_class(CancellableApplication)
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(CONCURRENT_UPDATES)
        .connect_timeout(60)
        .read_timeout(60)
        .write_timeout(60)
        .pool_timeout(60)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    BOT_APPLICATION = app

    # Python 3.13+ da main thread uchun implicit event loop har doim ham yaratilmaydi.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    loop.set_default_executor(ThreadPoolExecutor(max_workers=CONCURRENT_UPDATES))

    app.add_handler(CommandHandler("start", _start_cmd))
    app.add_handler(CommandHandler("cancel", _cancel_cmd))
    app.add_handler(CallbackQueryHandler(_cancel_cb, pattern=r"^cancel:all$"))
    app.add_handler(build_subscriber_ads_conv())
    app.add_handler(build_developer_conv())

    # Reklama: akkaunt "@Bot ad:<id>" inline so'rovini bajaradi.
    app.add_handler(InlineQueryHandler(_on_inline_query))
    app.add_handler(ChosenInlineResultHandler(_on_chosen_inline))

    app.add_error_handler(_error_handler)

    print("✅ Bot tayyor! /developer yuboring.")
    try:
        # Render rolling deploy paytida eski process hali polling qilayotgan bo'lishi mumkin:
        # GitHub lease-lock (agar GITHUB_TOKEN/GITHUB_REPO sozlangan bo'lsa) yangi processni
        # eskisi to'xtaguncha kutdiradi; sozlanmagan bo'lsa lock talab qilinmaydi.
        with config.github_distributed_lock(
            "telegram_polling", lease_seconds=180, wait_timeout=600, heartbeat=True
        ) as polling_lock_acquired:
            if not polling_lock_acquired:
                raise RuntimeError(
                    "Telegram polling uchun yagona instance lock olinmadi. "
                    "Eski instance to'xtaganini va GitHub ulanishini tekshiring."
                )
            logger.info("BOT_POLLING_LOCK_ACQUIRED; allowed_updates=ALL_TYPES")
            app.run_polling(
                drop_pending_updates=True,
                bootstrap_retries=config.POLLING_BOOTSTRAP_RETRIES,
                allowed_updates=Update.ALL_TYPES,
            )
    except telegram.error.Conflict as e:
        logger.critical(
            "TELEGRAM_POLLING_CONFLICT: shu token bilan boshqa instance/process ishlayapti "
            "yoki webhook/polling aralashuvi. Sabab=%s", e
        )
        raise


if __name__ == "__main__":
    main()
