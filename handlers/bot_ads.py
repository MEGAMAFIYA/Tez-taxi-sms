"""
🤖 BOT reklamasi — /developer > 🤖 BOT reklamasi (FAQAT adminlar).

Bir nechta MUSTAQIL reklama (soni cheklanmagan). Har bir reklama alohida ID bilan saqlanadi:
  akkaunt · matn · yuborish oralig'i (soniya) · kunlik vaqt oynasi (HH:MM–HH:MM, Asia/Tashkent) ·
  qo'lda to'xtatish holati · taymer holati · oxirgi yuborilgan vaqt · guruhlar.

Yaratish: 1) akkaunt (dinamik ro'yxat) → 2) matn → 3) interval → 4) faollashish vaqti → 5) guruhlar → 6) tasdiqlash.
Tasdiqlangandan keyingina saqlanadi va ishga tushadi. Har bosqichda ⬅️ Orqaga / ❌ Bekor qilish bor.

Har kuni avtomatik taymer: oyna boshida reklama faollashadi, oxirida nofaollashadi, ertasi kuni yana
(yarim tundan o'tadigan 22:00–02:00 ham to'g'ri ishlaydi). Hisob-kitob: bot_ad_schedule.py.

OBUNA USTUVORLIGI: tanlangan akkaunt OBUNA(n) ga tegishli bo'lsa va shu obunaning oddiy 📢 reklamalaridan
biri FAOL (pauzada emas) bo'lsa — shu akkauntning BOT reklamasi vaqtincha PAUZA bo'ladi; oddiy reklamalar
to'xtagach (pauza/o'chirish) avtomatik davom etadi, oraliq jadvali buzilmaydi (oxirgi yuborishdan boshlab
hisoblanadi, "qarz" yuborishlar yo'q). Boshqa obunalar/akkauntlarga ta'sir qilmaydi.

Guruhlar: AVTOMATIK olinmaydi. Har bir BOT reklamasining o'z guruhlar ro'yxati bor (Nomi · ID · Akkaunt);
admin guruhni ID/@username/havola bilan yoki akkauntning guruhlari ro'yxatidan tanlab qo'shadi va olib tashlaydi.
Bu faqat shu BOT reklamasiga tegishli — oddiy 📢 reklamalarga ta'sir qilmaydi. Yuborish usuli 📢 Reklama bilan
bir xil: akkaunt nomidan inline orqali (ads._inline_send), sessiya/ruxsatlar ads._account_client orqali.
"""

import asyncio
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import bot_ad_schedule as sched
import config
import storage
import telegram_mtproto
from handlers import ads

logger = logging.getLogger(__name__)

ACTIONS = {
    "botads", "botnew", "botview", "botpause", "botplay", "botedit", "botef", "botall",
    "botdel", "botdelyes", "botacc", "botint", "botkeep", "botback", "botok",
    "botgadd", "botgrm", "botgpick", "botgsel", "botgpg", "botgdone",
}
# Bu tugmalar "kutilayotgan kiritish" (dev_action) holatini saqlab qoladi (developer.py > on_callback).
KEEP_STATE_ACTIONS = {"botacc", "botint", "botkeep", "botback", "botok",
                      "botgadd", "botgrm", "botgpick", "botgsel", "botgpg", "botgdone"}

SEND_GAP_SEC = 1.0              # bitta akkauntning ketma-ket yuborishlari orasidagi pauza
RESTART_FIRST_DELAY_SEC = 60    # qayta ishga tushgandan keyin birinchi yuborishgacha (maks.)
MAX_FAILURES = 5                # bitta guruhga ketma-ket shuncha xatodan keyin guruh reklamadan chiqariladi
PERSIST_EVERY_SEC = 300         # last_sent_ts tashqi saqlashga eng kami shuncha soniyada bir yoziladi
ERROR_RETRY_SEC = 5.0           # kutilmagan xatodan keyin tsikl qayta urinadi (butun tizim to'xtamaydi)
PAGE_SIZE = 8
NAME_LOOKUP_TIMEOUT_SEC = 8.0
# Interval tugmalari: (soniyalar, bir qatordagi tugmalar soni)
INTERVAL_PRESETS = (
    (tuple(range(1, 11)) + (20, 30), 4),             # 1–10, 20, 30 soniya
    (tuple(m * 60 for m in range(1, 11)), 5),        # 1–10 daqiqa
)
STEPS = ("account", "text", "interval", "window", "groups", "confirm")
SUBSTEPS = {"groups_add": "groups", "groups_pick": "groups"}   # guruhlar bosqichining ichki ekranlari
TEXT_STEPS = {"text", "interval", "window", "groups_add"}
FIELDS = {"account": "Akkaunt", "text": "Matn", "interval": "Interval", "window": "Faollashish vaqti",
          "groups": "Guruhlar"}
DIALOGS_LIMIT = 500
DIALOGS_TIMEOUT_SEC = 30.0
MAX_REFS_PER_MESSAGE = 20

_tasks: dict[str, asyncio.Task] = {}               # ad_id -> fon vazifasi (har reklamaga bittadan)
_running: set[str] = set()                         # hozir yuborish davri ketayotgan reklamalar (ikki marta yuborilmasin)
_failures: dict[tuple, int] = {}                   # (ad_id, chat_id) -> ketma-ket xatolar
_wait_until: dict[int, float] = {}                 # account_idx -> FloodWait tugaydigan vaqt (monotonic)
_not_before: dict[str, float] = {}                 # ad_id -> eng erta keyingi yuborish (epoch)
_last_persist: dict[str, float] = {}               # ad_id -> last_sent_ts oxirgi marta saqlangan vaqt
_account_locks: dict[int, asyncio.Lock] = {}       # bitta akkaunt bir vaqtda bitta reklamani yuboradi
_locks_loop = None


def _esc(value) -> str:
    return ads._esc(value)


def _now() -> float:
    """Hozirgi epoch. Alohida funksiya: testlarda virtual vaqt bilan almashtiriladi."""
    return time.time()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# ============================================================
# Akkauntlar, guruhlar va obuna ustuvorligi (ma'lumot qatlami)
# ============================================================

def account_options() -> list[dict]:
    """Botda mavjud BARCHA akkauntlar (dinamik; kodda nomlar yozilmagan). Tarmoqsiz.

    idx — reklamada saqlanadigan akkaunt raqami (ads._account_client bilan bir xil ma'noda):
    adminning 👑 asosiy akkaunti 1 sifatida, boshqa admin akkauntlari o'z raqami bilan,
    obunachilar client_idx (1000+n) bilan."""
    options: list[dict] = []
    primary = telegram_mtproto.primary_index()
    for acc in telegram_mtproto.accounts():
        real = int(acc["idx"])
        if real == primary:
            stored, tag = 1, f"{real}-akkaunt, asosiy"
        elif real == 1:
            continue  # asosiy bo'lmagan 1-akkauntga ads._account_client(1) orqali chiqib bo'lmaydi
        else:
            stored, tag = real, f"{real}-akkaunt"
        options.append({"idx": stored, "real_idx": real, "kind": "admin", "tag": tag})
    for uid, acc in sorted(config.SUBSCRIBER_ACCOUNTS.items(), key=lambda kv: kv[1]["number"]):
        idx = int(acc["client_idx"])
        options.append({"idx": idx, "real_idx": idx, "kind": "obuna", "uid": int(uid),
                        "tag": f"Obuna{acc['number']}"})
    return options


def option_label(opt: dict) -> str:
    name = telegram_mtproto.account_name(opt["real_idx"])
    return f"{name} ({opt['tag']})" if name else opt["tag"]


def account_label(idx) -> str:
    for opt in account_options():
        if opt["idx"] == int(idx):
            return option_label(opt)
    return f"{idx}-akkaunt (topilmadi)"


def is_valid_account(idx) -> bool:
    try:
        return int(idx) in {o["idx"] for o in account_options()}
    except (TypeError, ValueError):
        return False


async def _warm_names(options: list[dict]) -> None:
    """Ismi hali noma'lum akkauntlarning ismini (parallel, vaqt chegarasi bilan) oladi. Xato bo'lsa — jim."""
    missing = [o for o in options if not telegram_mtproto.account_name(o["real_idx"])]
    if not missing:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(*(telegram_mtproto.account_info(o["real_idx"], timeout=NAME_LOOKUP_TIMEOUT_SEC)
                             for o in missing), return_exceptions=True),
            NAME_LOOKUP_TIMEOUT_SEC + 2,
        )
    except Exception as exc:
        logger.info("🤖 Akkaunt nomlarini olib bo'lmadi: %s: %s", type(exc).__name__, exc)


def subscriber_uid(idx) -> int | None:
    """Akkaunt qaysi OBUNA(n) ga tegishli (obunachi bo'lmasa None)."""
    for uid, acc in config.SUBSCRIBER_ACCOUNTS.items():
        if int(acc["client_idx"]) == int(idx):
            return int(uid)
    return None


def _owner_account_idxs(uid: int) -> set[int]:
    """Bitta obunaga tegishli barcha akkaunt raqamlari (qoida shularning barchasiga qo'llanadi)."""
    return {int(a["client_idx"]) for u, a in config.SUBSCRIBER_ACCOUNTS.items() if int(u) == int(uid)}


def ordinary_ads_for_account(idx) -> list[dict]:
    """Akkauntga tegishli oddiy 📢 reklamalar (har qanday holatda)."""
    uid = subscriber_uid(idx)
    all_ads = storage.get_ads()
    if uid is None:  # admin akkaunti: obunachilarga tegishli bo'lmagan reklamalar
        return [a for a in all_ads if int(a.get("created_by", 0)) not in config.SUBSCRIBER_ACCOUNTS]
    owned = _owner_account_idxs(uid)
    return [a for a in all_ads if int(a.get("created_by", 0)) == uid or int(a.get("account_idx", 1)) in owned]


def gate_blockers(ad: dict) -> list[dict]:
    """OBUNA USTUVORLIGI: shu BOT reklamasi akkauntining obunasida FAOL (pauzada bo'lmagan) oddiy reklamalar.
    Bo'sh emas bo'lsa — BOT reklamasi pauzada. Faqat OBUNA akkauntlari uchun; boshqa obunalarga tegmaydi."""
    idx = int(ad.get("account_idx", 1))
    if subscriber_uid(idx) is None:
        return []
    return [a for a in ordinary_ads_for_account(idx) if not a.get("paused")]


async def account_dialogs(idx) -> list[dict]:
    """Akkaunt a'zo bo'lgan guruhlar (tanlash uchun): [{"id": ..., "title": ...}]. Xato bo'lsa exception ko'tariladi."""
    client = await ads._account_client(idx)
    dialogs = await asyncio.wait_for(client.get_dialogs(limit=DIALOGS_LIMIT), DIALOGS_TIMEOUT_SEC)
    groups = [{"id": int(d.id), "title": str(getattr(d, "name", None) or d.id)[:120]}
              for d in dialogs if getattr(d, "is_group", False) and getattr(d, "id", None) is not None]
    return sorted(groups, key=lambda g: g["title"].lower())


def status_of(ad: dict) -> str:
    if ad.get("paused"):
        reason = ad.get("stop_reason")
        return f"⛔ Avtomatik to'xtatilgan: {_esc(reason)}" if reason else "⏸ Qo'lda to'xtatilgan"
    if not sched.in_window(ad["start"], ad["end"], sched.now_local(_now())):
        return f"🕒 Kutmoqda — {ad['start']} da faollashadi"
    blockers = gate_blockers(ad)
    if blockers:
        return f"⏸ Pauza — obunaning oddiy reklamasi faol ({len(blockers)} ta)"
    return "▶️ Yuborilmoqda"


def _status_icon(ad: dict) -> str:
    return status_of(ad).split(" ", 1)[0]


# ============================================================
# Yuborish va fon rejasi (taymer)
# ============================================================

def _account_lock(idx: int) -> asyncio.Lock:
    """Akkaunt bo'yicha qulf (event-loop'ga bog'langan: testlarda har asyncio.run yangi loop)."""
    global _locks_loop
    loop = asyncio.get_running_loop()
    if _locks_loop is not loop:
        _account_locks.clear()
        _locks_loop = loop
    lock = _account_locks.get(idx)
    if lock is None:
        lock = _account_locks[idx] = asyncio.Lock()
    return lock


def _may_send(ad_id: str) -> bool:
    """Yuborishdan oldingi oxirgi tekshiruv: reklama bor, pauzada emas, oyna ichida, obuna reklamasi to'smagan."""
    ad = storage.get_bot_ad(ad_id)
    if not ad or ad.get("paused"):
        return False
    if not sched.in_window(ad["start"], ad["end"], sched.now_local(_now())):
        return False
    return not gate_blockers(ad)


async def _notify(application, ad: dict, text: str) -> None:
    if application is None:
        return
    try:
        await application.bot.send_message(chat_id=ad["created_by"], text=text, parse_mode="HTML")
    except Exception as exc:
        logger.info("🤖 Adminni xabardor qilib bo'lmadi: %s: %s", type(exc).__name__, exc)


def _title(ad: dict) -> str:
    return f"{_esc(account_label(ad['account_idx']))} · {ad['start']}–{ad['end']}"


async def _auto_stop(application, ad: dict, reason: str) -> None:
    """Reklamani O'CHIRMAYDI (sozlamalar saqlanadi) — to'xtatib, sababini ko'rsatadi; admin tuzatib ▶️ bosadi."""
    if storage.update_bot_ad(ad["id"], paused=True, window_active=False, stop_reason=reason) is None:
        return
    logger.warning("BOT_AD_AUTO_STOPPED id=%s account=%s sabab=%s", ad["id"], ad.get("account_idx"), reason)
    await _notify(application, ad, f"⛔ <b>BOT reklamasi to'xtatildi</b> — {_title(ad)}\nSabab: {_esc(reason)}\n"
                  "Muammoni hal qilgach, /developer → 🤖 BOT reklamasi orqali ▶️ davom ettiring.")


async def run_cycle(application, ad_id: str) -> dict | None:
    """Bitta reklama uchun bitta yuborish davri. Bir reklama bir vaqtda ikki marta ishlamaydi:
    allaqachon ishlayotgan bo'lsa None qaytadi. Hech qachon exception ko'tarmaydi (CancelledError dan tashqari)."""
    if ad_id in _running:
        return None
    _running.add(ad_id)  # tekshirish va qo'shish orasida await yo'q — asyncio'da bu atomik
    try:
        return await _run_cycle(application, ad_id)
    finally:
        _running.discard(ad_id)


async def _run_cycle(application, ad_id: str) -> dict:
    report = {"ok": [], "failed": [], "deferred": 0, "attempted": False, "client_error": None}
    ad = storage.get_bot_ad(ad_id)
    if not ad or not _may_send(ad_id):
        return report
    targets = list(ad.get("targets") or [])
    if not targets:
        await _auto_stop(application, ad, "yuboriladigan guruh qolmadi")
        return report
    idx = int(ad["account_idx"])
    ad_key = f"{ads.BOT_AD_PREFIX}{ad_id}"
    async with _account_lock(idx):
        wait = _wait_until.get(idx, 0) - time.monotonic()
        if wait > 0:
            report["deferred"] = len(targets)
            _not_before[ad_id] = max(_not_before.get(ad_id, 0.0), _now() + wait)
            return report
        try:
            client = await ads._account_client(idx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            report["client_error"] = ads.describe_error(exc)
            logger.error("BOT_AD_CLIENT_FAILED id=%s account=%s %s", ad_id, idx, type(exc).__name__)
        else:
            for i, t in enumerate(targets):
                if not _may_send(ad_id):  # pauza/oyna tugashi/obuna reklamasi/o'chirish — qolganlari yuborilmaydi
                    break
                if i:
                    await _sleep(SEND_GAP_SEC)
                key = (ad_id, t["chat_id"])
                report["attempted"] = True
                try:
                    entity = await ads._resolve_entity(client, t["chat_id"])
                    await ads._inline_send(client, entity, ad_key, t["chat_id"])
                    _failures.pop(key, None)
                    report["ok"].append(t)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    name = type(exc).__name__
                    if name in ads._WAIT_ERRORS:
                        secs = float(getattr(exc, "seconds", None) or 30) + 1
                        _wait_until[idx] = time.monotonic() + secs
                        report["deferred"] = len(targets) - i
                        logger.warning("BOT_AD_RATE_LIMIT id=%s account=%s wait=%.0fs", ad_id, idx, secs)
                        break
                    permanent = ads._is_permanent(exc)
                    if not permanent:
                        _failures[key] = _failures.get(key, 0) + 1
                        permanent = _failures[key] >= MAX_FAILURES
                    report["failed"].append((t, ads.describe_error(exc), permanent, _failures.get(key, 0)))
                    logger.error("BOT_AD_SEND_FAILED id=%s account=%s chat=%s %s", ad_id, idx, t["chat_id"], name)
    await _finish_cycle(application, ad, report)
    return report


async def _finish_cycle(application, ad: dict, report: dict) -> None:
    ad_id, now = ad["id"], _now()
    floor = 1.0  # bo'sh davr tezkor aylanib ketmasligi uchun
    if report["ok"]:
        persist = now - _last_persist.get(ad_id, 0.0) >= PERSIST_EVERY_SEC
        if storage.update_bot_ad(ad_id, persist=persist, last_sent_ts=now) is not None and persist:
            _last_persist[ad_id] = now
    elif report["failed"] or report["client_error"]:
        floor = float(ad.get("interval_sec") or 1)
    if report["deferred"]:
        floor = max(floor, _wait_until.get(int(ad["account_idx"]), 0) - time.monotonic())
    if not report["ok"]:
        _not_before[ad_id] = max(_not_before.get(ad_id, 0.0), now + floor)

    removed = {t["chat_id"] for t, _, permanent, _ in report["failed"] if permanent}
    if removed:
        fresh = storage.get_bot_ad(ad_id)
        if fresh is not None:
            left = [t for t in fresh.get("targets", []) if t["chat_id"] not in removed]
            storage.update_bot_ad(ad_id, targets=left)
            for t, why, permanent, _ in report["failed"]:
                if permanent:
                    await _notify(application, ad, f"⛔ <b>Guruh BOT reklamasidan chiqarildi</b> — {_title(ad)}\n"
                                  f"{_esc(t.get('chat_title'))}: {_esc(why)}")
            if not left:
                await _auto_stop(application, fresh, "yuboriladigan guruh qolmadi")
    for t, why, permanent, count in report["failed"]:
        if not permanent and count == 1:  # xato seriyasining birinchisi haqida bir marta xabar beriladi
            await _notify(application, ad, f"⚠️ BOT reklamasi yuborilmadi — {_title(ad)}\n"
                          f"{_esc(t.get('chat_title'))}: {_esc(why)}")
    if report["client_error"] and _failures.get((ad_id, "client"), 0) == 0:
        _failures[(ad_id, "client")] = 1
        await _notify(application, ad, f"⚠️ BOT reklamasi: akkauntga ulanib bo'lmadi — {_title(ad)}\n"
                      f"{_esc(report['client_error'])}")
    elif not report["client_error"]:
        _failures.pop((ad_id, "client"), None)
    if report["deferred"]:
        await _notify_flood_once(application, ad)


_flood_notified: dict[str, float] = {}


async def _notify_flood_once(application, ad: dict) -> None:
    last = _flood_notified.get(ad["id"], 0.0)
    if time.monotonic() - last < 600:
        return
    _flood_notified[ad["id"]] = time.monotonic()
    await _notify(application, ad, f"⏳ BOT reklamasi Telegram cheklovi tufayli kechiktirildi — {_title(ad)}. "
                  "Cheklov tugagach avtomatik davom etadi.")


def _sync_window_flag(ad: dict, action: str) -> None:
    """Taymer holatini (window_active) saqlaydi: faqat o'zgarganda yoziladi (kuniga ikki marta)."""
    active = action != "outside"
    if bool(ad.get("window_active")) != active:
        storage.update_bot_ad(ad["id"], window_active=active)
        logger.info("BOT_AD_WINDOW %s id=%s account=%s", "OPEN" if active else "CLOSED", ad["id"], ad.get("account_idx"))


async def _ad_loop(application, ad_id: str) -> None:
    me = asyncio.current_task()
    try:
        while True:
            try:
                ad = storage.get_bot_ad(ad_id)
                if not ad or ad.get("paused"):
                    return  # o'chirilgan yoki to'xtatilgan: vazifa tugaydi
                action, delay = sched.decide(ad, _now(), bool(gate_blockers(ad)), _not_before.get(ad_id, 0.0))
                _sync_window_flag(ad, action)
                if action == "send":
                    if await run_cycle(application, ad_id) is None:
                        await _sleep(1.0)
                    else:
                        await _sleep(0)
                    continue
                await _sleep(max(0.05, delay))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # bitta xato butun taymerni o'ldirmasin
                logger.error("BOT_AD_LOOP_ERROR id=%s %s: %s", ad_id, type(exc).__name__, exc, exc_info=True)
                await _sleep(ERROR_RETRY_SEC)
    finally:
        if _tasks.get(ad_id) is me:
            _tasks.pop(ad_id, None)


def start(application, ad_id: str, not_before: float = 0.0) -> None:
    """Reklamaning fon vazifasini (qayta) ishga tushiradi; eskisi bo'lsa to'xtatiladi — har reklamaga bitta."""
    stop_task(ad_id)
    if not_before:
        _not_before[ad_id] = not_before
    else:
        _not_before.pop(ad_id, None)
    _tasks[ad_id] = asyncio.create_task(_ad_loop(application, ad_id), name=f"bot-ad-{ad_id}")


def stop_task(ad_id: str) -> None:
    task = _tasks.pop(ad_id, None)
    if task and not task.done():
        task.cancel()


def _forget(ad_id: str) -> None:
    _not_before.pop(ad_id, None)
    _last_persist.pop(ad_id, None)
    _flood_notified.pop(ad_id, None)
    for key in [k for k in _failures if k[0] == ad_id]:
        _failures.pop(key, None)


def reschedule(application) -> None:
    """Bot ishga tushganda (bot.py > _post_init): saqlangan faol reklamalarning jadvali tiklanadi."""
    count = 0
    for ad in storage.get_bot_ads():
        if ad.get("paused"):
            continue
        interval = int(ad.get("interval_sec") or 1)
        start(application, ad["id"], not_before=_now() + min(interval, RESTART_FIRST_DELAY_SEC))
        count += 1
    logger.info("🤖 BOT reklamalari qayta rejalashtirildi: %d ta faol (jami %d).", count, len(storage.get_bot_ads()))


def pause_ad(ad_id: str) -> dict | None:
    ad = storage.update_bot_ad(ad_id, paused=True, window_active=False, stop_reason=None)
    stop_task(ad_id)
    return ad


def resume_ad(application, ad_id: str) -> dict | None:
    ad = storage.update_bot_ad(ad_id, paused=False, stop_reason=None)
    if ad:
        start(application, ad_id)
    return ad


def delete_ad(ad_id: str) -> bool:
    """O'chirish: fon vazifasi va taymer ham to'xtatiladi; boshqa reklamalarga ta'sir qilmaydi."""
    stop_task(ad_id)
    removed = storage.remove_bot_ad(ad_id)
    _forget(ad_id)
    return removed


def apply_edit(application, ad_id: str, **fields) -> dict | None:
    """Maydonlarni yangilaydi va (to'xtatilmagan bo'lsa) vazifani yangi sozlama bilan qayta rejalashtiradi.
    last_sent_ts saqlanadi, shuning uchun tahrir yuborish oralig'ini buzmaydi."""
    ad = storage.update_bot_ad(ad_id, **fields)
    if ad and not ad.get("paused"):
        start(application, ad_id)
    return ad


def create_ad(application, *, account_idx: int, text: str, interval_sec: int, start_hhmm: str, end_hhmm: str,
              created_by: int, targets: list[dict]) -> dict:
    ad = storage.add_bot_ad({
        "account_idx": int(account_idx), "text": text, "interval_sec": int(interval_sec),
        "start": start_hhmm, "end": end_hhmm, "created_by": int(created_by), "targets": targets,
        "paused": False, "window_active": False, "last_sent_ts": 0.0,
    })
    start(application, ad["id"])
    return ad


# ============================================================
# Ekranlar
# ============================================================

def _kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def _btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=data)


def _back(cb: str = "dev:botads") -> InlineKeyboardMarkup:
    return _kb([[_btn("⬅️ Orqaga", cb)]])


def _ad_summary(ad: dict, preview: int = 60) -> str:
    return (f"👤 <b>{_esc(account_label(ad['account_idx']))}</b>\n"
            f"   🕒 {sched.window_label(ad['start'], ad['end'])} · ⏱ {sched.interval_label(ad['interval_sec'])}\n"
            f"   {status_of(ad)}\n"
            f"   💬 {_esc(ads._preview(ad['text'], preview))}")


def list_screen(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    all_ads = storage.get_bot_ads()
    pages = max(1, -(-len(all_ads) // PAGE_SIZE))
    page = min(max(0, page), pages - 1)
    chunk = all_ads[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = ["🤖 <b>BOT reklamasi</b>", f"<i>Vaqt zonasi: {sched.TZ_NAME}. Reklamalar soni cheklanmagan.</i>\n"]
    if not all_ads:
        lines.append("<i>Hozircha reklama yo'q. ➕ tugmasi bilan yarating.</i>")
    else:
        lines.append(f"Reklamalar: <b>{len(all_ads)}</b>" + (f" · sahifa {page + 1}/{pages}" if pages > 1 else "") + "\n")
        for n, ad in enumerate(chunk, start=page * PAGE_SIZE + 1):
            lines.append(f"{n}. {_ad_summary(ad)}")
    rows = []
    for n, ad in enumerate(chunk, start=page * PAGE_SIZE + 1):
        label = f"{_status_icon(ad)} {n}. {account_label(ad['account_idx'])} · {ad['start']}–{ad['end']}"
        rows.append([_btn(label[:60], f"dev:botview:{ad['id']}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("◀️", f"dev:botads:{page - 1}"))
        if page < pages - 1:
            nav.append(_btn("▶️", f"dev:botads:{page + 1}"))
        rows.append(nav)
    rows.append([_btn("➕ Yangi reklama qo'shish", "dev:botnew")])
    rows.append([_btn("🔄 Yangilash", f"dev:botads:{page}")])
    rows.append([_btn("⬅️ Orqaga", "dev:menu")])
    return "\n".join(lines), _kb(rows)


def group_lines(targets: list[dict], idx, start: int = 1, limit: int | None = None) -> str:
    """Guruhlar ro'yxati: Nomi · ID · Ak (guruhga ega akkaunt)."""
    label = _esc(account_label(idx))
    shown = targets if limit is None else targets[:limit]
    lines = [f"{n}. 📍 <b>{_esc(t.get('chat_title') or t['chat_id'])}</b>\n   🆔 <code>{t['chat_id']}</code>\n   👤 Ak: {label}"
             for n, t in enumerate(shown, start=start)]
    if limit is not None and len(targets) > limit:
        lines.append(f"… yana {len(targets) - limit} ta")
    return "\n".join(lines)


def _targets_block(ad: dict) -> str:
    targets = ad.get("targets", [])
    return f"📨 Guruhlar: <b>{len(targets)}</b>" + ("\n" + group_lines(targets, ad["account_idx"], limit=10) if targets else "")


def view_screen(ad: dict) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🤖 <b>BOT reklamasi</b>\n\n"
        f"🆔 <code>{ad['id']}</code>\n"
        f"👤 Akkaunt: <b>{_esc(account_label(ad['account_idx']))}</b> (<code>{ad['account_idx']}</code>)\n"
        f"🕒 Faol vaqt: <b>{sched.window_label(ad['start'], ad['end'])}</b> ({sched.TZ_NAME}, har kuni)\n"
        f"⏱ Interval: <b>{sched.interval_label(ad['interval_sec'])}</b>\n"
        f"📶 Holat: <b>{status_of(ad)}</b>\n"
        f"📤 Oxirgi yuborilgan: <b>{sched.format_ts(ad.get('last_sent_ts'))}</b>\n"
        f"{_targets_block(ad)}\n\n"
        f"💬 Matn:\n{_esc(ads._preview(ad['text'], 700))}"
    )
    toggle = (_btn("▶️ Davom ettirish", f"dev:botplay:{ad['id']}") if ad.get("paused")
              else _btn("⏸ Vaqtincha to'xtatish", f"dev:botpause:{ad['id']}"))
    return text, _kb([
        [toggle],
        [_btn("✏️ Tahrirlash", f"dev:botedit:{ad['id']}"), _btn("📨 Guruhlar", f"dev:botef:{ad['id']}:groups")],
        [_btn("🗑 O'chirish", f"dev:botdel:{ad['id']}")],
        [_btn("🔄 Yangilash", f"dev:botview:{ad['id']}"), _btn("⬅️ Orqaga", "dev:botads")],
    ])


def edit_screen(ad: dict, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    i = ad["id"]
    text = (note + "\n\n" if note else "") + "✏️ <b>Tahrirlash</b> — nimani o'zgartirmoqchisiz?\n\n" + _ad_summary(ad, 120)
    return text, _kb([
        [_btn("👤 Akkaunt", f"dev:botef:{i}:account"), _btn("💬 Matn", f"dev:botef:{i}:text")],
        [_btn("⏱ Interval", f"dev:botef:{i}:interval"), _btn("🕒 Vaqt", f"dev:botef:{i}:window")],
        [_btn("📨 Guruhlar", f"dev:botef:{i}:groups")],
        [_btn("🔁 Hammasini qayta kiritish", f"dev:botall:{i}")],
        [_btn("⬅️ Orqaga", f"dev:botview:{i}")],
    ])


# ----- bosqichli oqim (yaratish / hammasini tahrirlash / bitta maydonni tahrirlash) -----

def _new_pending(mode: str, ad: dict | None = None, single: str | None = None) -> dict:
    if ad:
        values = {"account_idx": ad["account_idx"], "text": ad["text"], "interval_sec": ad["interval_sec"],
                  "start": ad["start"], "end": ad["end"], "targets": list(ad.get("targets") or [])}
    else:
        values = {"targets": []}
    return {"type": "bot_wiz", "mode": mode, "ad_id": ad["id"] if ad else None, "single": single,
            "step": single or "account", "values": values}


def _nav_row(pending: dict, step: str) -> list:
    if step in SUBSTEPS:
        return [_btn("⬅️ Guruhlarga qaytish", "dev:botback")]
    if pending.get("single"):
        return [_btn("⬅️ Orqaga", f"dev:botedit:{pending['ad_id']}")]
    cancel_cb = f"dev:botview:{pending['ad_id']}" if pending["mode"] == "edit" else "dev:botads"
    row = [_btn("❌ Bekor qilish", cancel_cb)]
    if step != "account":
        row.insert(0, _btn("⬅️ Orqaga", "dev:botback"))
    return row


def _step_title(pending: dict, step: str) -> str:
    if pending.get("single"):
        return f"✏️ <b>{FIELDS[pending['single']]}ni o'zgartirish</b>"
    n = STEPS.index(SUBSTEPS.get(step, step)) + 1
    head = "➕ <b>Yangi BOT reklamasi</b>" if pending["mode"] == "new" else "✏️ <b>Reklamani qayta kiritish</b>"
    return f"{head} — {n}/{len(STEPS)}"


def _keep_row(pending: dict) -> list:
    if pending["mode"] == "edit" and not pending.get("single"):
        return [[_btn("⏭ Hozirgisi qoladi", "dev:botkeep")]]
    return []


def confirm_text(pending: dict) -> str:
    v = pending["values"]
    targets = v.get("targets") or []
    lines = [
        _step_title(pending, "confirm"), "",
        "Barcha sozlamalarni tekshiring:\n",
        f"👤 Akkaunt: <b>{_esc(account_label(v['account_idx']))}</b>",
        f"💬 Matn:\n{_esc(ads._preview(v['text'], 500))}\n",
        f"⏱ Yuborish oralig'i: <b>{sched.interval_label(v['interval_sec'])}</b>",
        f"🕒 Boshlanish: <b>{v['start']}</b>",
        f"🕓 Tugash: <b>{v['end']}</b>" + (" <i>(yarim tundan o'tadi)</i>" if v["start"] > v["end"] else ""),
        f"🌍 Vaqt zonasi: {sched.TZ_NAME} · har kuni takrorlanadi",
        f"📨 Guruhlar: <b>{len(targets)}</b>",
        group_lines(targets, v["account_idx"], limit=10),
    ]
    uid = subscriber_uid(v["account_idx"])
    if uid is not None:
        lines.append("\nℹ️ <i>Bu akkaunt obunaga tegishli: obunaning oddiy reklamasi faol bo'lsa, BOT reklamasi "
                     "avtomatik pauzada turadi va oddiy reklama tugagach davom etadi.</i>")
    lines.append("\nTasdiqlasangiz saqlanadi va ishga tushadi.")
    return "\n".join(lines)


def _groups_screen(pending: dict, head: str) -> tuple[str, InlineKeyboardMarkup]:
    v = pending["values"]
    targets = v.get("targets") or []
    pages = max(1, -(-len(targets) // PAGE_SIZE))
    page = min(max(0, int(pending.get("gpage", 0))), pages - 1)
    pending["gpage"] = page
    first = page * PAGE_SIZE
    chunk = targets[first:first + PAGE_SIZE]
    body = (f"Guruhlar: <b>{len(targets)}</b>" + (f" · sahifa {page + 1}/{pages}" if pages > 1 else "") + "\n\n"
            + group_lines(chunk, v["account_idx"], start=first + 1)) if targets else \
        "<i>Hali guruh qo'shilmagan.</i>"
    rows = [[_btn(f"➖ {t.get('chat_title') or t['chat_id']}"[:60], f"dev:botgrm:{t['chat_id']}")] for t in chunk]
    if pages > 1:
        nav_pages = []
        if page > 0:
            nav_pages.append(_btn("◀️", f"dev:botgpg:{page - 1}"))
        if page < pages - 1:
            nav_pages.append(_btn("▶️", f"dev:botgpg:{page + 1}"))
        rows.append(nav_pages)
    rows.append([_btn("📋 Akkaunt guruhlaridan tanlash", "dev:botgpick:0")])
    rows.append([_btn("✍️ ID / @username / havola bilan qo'shish", "dev:botgadd")])
    if targets:
        rows.append([_btn("✅ Tayyor" if pending.get("single") else "✅ Tayyor — davom etish", "dev:botgdone")])
    rows.append(_nav_row(pending, "groups"))
    note = ("Guruhni ➖ bilan olib tashlaysiz. <i>Bu faqat shu BOT reklamasi ro'yxatiga ta'sir qiladi — "
            "oddiy 📢 reklamalar o'zgarmaydi.</i>")
    return head + body + "\n\n" + note, _kb(rows)


def _pick_screen(pending: dict, head: str, nav: list) -> tuple[str, InlineKeyboardMarkup]:
    dialogs = pending.get("dialogs") or []
    have = {t["chat_id"] for t in pending["values"].get("targets") or []}
    pages = max(1, -(-len(dialogs) // PAGE_SIZE))
    page = min(max(0, int(pending.get("dpage", 0))), pages - 1)
    pending["dpage"] = page
    chunk = dialogs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    if not dialogs:
        return head + "Akkaunt a'zo bo'lgan guruh topilmadi.", _kb([[_btn("🔄 Qayta yuklash", "dev:botgpick:0:1")], nav])
    rows = [[_btn(f"{'✅' if d['id'] in have else '➕'} {d['title']}"[:60], f"dev:botgsel:{d['id']}")] for d in chunk]
    if pages > 1:
        nav_pages = []
        if page > 0:
            nav_pages.append(_btn("◀️", f"dev:botgpick:{page - 1}"))
        if page < pages - 1:
            nav_pages.append(_btn("▶️", f"dev:botgpick:{page + 1}"))
        rows.append(nav_pages)
    rows.append([_btn("🔄 Qayta yuklash", f"dev:botgpick:{page}:1")])
    text = (head + f"<b>{_esc(account_label(pending['values']['account_idx']))}</b> akkauntidagi guruhlar: "
            f"<b>{len(dialogs)}</b>" + (f" · sahifa {page + 1}/{pages}" if pages > 1 else "") +
            "\nBosib qo'shing (➕) yoki olib tashlang (✅).")
    return text, _kb(rows + [nav])


async def _step_screen(pending: dict, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    step, v = pending["step"], pending["values"]
    head = (note + "\n\n" if note else "") + _step_title(pending, step) + "\n\n"
    nav = _nav_row(pending, step)
    if step == "account":
        options = account_options()
        await _warm_names(options)
        if not options:
            return head + "⚠️ Hech qanday akkaunt sozlanmagan.", _kb([nav])
        rows = [[_btn(f"{n}. {option_label(o)}", f"dev:botacc:{o['idx']}")] for n, o in enumerate(options, start=1)]
        return head + "Qaysi akkaunt nomidan reklama yuborilsin?", _kb(rows + _keep_row(pending) + [nav])
    if step == "text":
        return (head + "Reklama <b>matnini</b> yuboring.\nQalin, kursiv, havola kabi Telegram formatlari saqlanadi; "
                "matn ostiga botga o'tish tugmasi qo'shiladi.", _kb(_keep_row(pending) + [nav]))
    if step == "interval":
        rows = []
        for values, per_row in INTERVAL_PRESETS:
            buttons = [_btn(f"{s} sek" if s < 60 else f"{s // 60} daq", f"dev:botint:{s}") for s in values]
            rows += [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]
        return (head + "Reklama qancha vaqtda bir marta yuborilsin?\nTugmani bosing yoki istalgan vaqtni yozib "
                "yuboring:\n<code>45</code> (soniya), <code>15 daqiqa</code>, <code>2 soat</code>, "
                "<code>1 daqiqa 30 soniya</code>\nEng ko'pi — 24 soat.",
                _kb(rows + _keep_row(pending) + [nav]))
    if step == "window":
        return (head + "Reklama <b>faol bo'ladigan vaqt</b> (har kuni, 24 soatlik format, Toshkent vaqti):\n"
                "<code>12:30 - 14:30</code>\nYarim tundan o'tishi mumkin: <code>22:00 - 02:00</code>",
                _kb(_keep_row(pending) + [nav]))
    if step == "groups":
        return _groups_screen(pending, head)
    if step == "groups_add":
        return (head + "Qo'shiladigan guruhlarni yuboring: <b>ID</b> (<code>-1001234567890</code>), "
                "<code>@username</code> yoki taklif havolasi (<code>t.me/+...</code>). Bir nechtasini "
                "alohida qatorlarga yozishingiz mumkin.\nGuruh tanlangan akkaunt orqali tekshiriladi.",
                _kb([nav]))
    if step == "groups_pick":
        return _pick_screen(pending, head, nav)
    ok_label = "✅ Tasdiqlash va ishga tushirish" if pending["mode"] == "new" else "✅ Tasdiqlash va saqlash"
    return confirm_text(pending), _kb([[_btn(ok_label, "dev:botok")], nav])


# ============================================================
# /developer ga ulanish
# ============================================================

def _is_admin(update) -> bool:
    user = getattr(update, "effective_user", None)
    return bool(user and user.id in config.ADMIN_IDS)


def _pending(context, step: str | None = None) -> dict | None:
    pending = context.user_data.get("dev_action") or {}
    if pending.get("type") != "bot_wiz" or (step and pending.get("step") != step):
        return None
    return pending


async def _show_step(step: str, pending: dict, context, edit, states, note: str = ""):
    pending["step"] = step
    context.user_data["dev_action"] = pending
    text, kb = await _step_screen(pending, note)
    await edit(text, kb)
    return states[1] if step in TEXT_STEPS else states[0]


async def _after_value(pending: dict, field: str, value_fields: dict, context, edit, states):
    """Qiymat qabul qilingach: bitta maydon tahririda — darhol saqlash; aks holda — keyingi bosqich."""
    if pending.get("single"):
        return await _commit_single(pending, field, value_fields, context, edit, states)
    pending["values"].update(value_fields)
    step = STEPS[STEPS.index(pending["step"]) + 1]
    return await _show_step(step, pending, context, edit, states)


async def _commit_single(pending: dict, field: str, value_fields: dict, context, edit, states):
    ad_id = pending["ad_id"]
    ad = storage.get_bot_ad(ad_id)
    context.user_data.pop("dev_action", None)
    if not ad:
        await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
        return states[0]
    ad = apply_edit(context.application, ad_id, **value_fields)
    note = f"✅ {FIELDS[field]} yangilandi."
    if field == "account":
        note += " Guruhlar ro'yxati o'zgarmadi — yangi akkaunt guruhga a'zo bo'lmasa, avtomatik qo'shilishga urinadi."
    text, kb = edit_screen(ad, note)
    await edit(text, kb)
    return states[0]


NO_GROUPS = "⚠️ Kamida bitta guruh qo'shing."
SESSION_LOST = "⚠️ Sessiya topilmadi (allaqachon tasdiqlangan yoki bekor qilingan bo'lishi mumkin)."


async def handle_dev_callback(action, parts, update, context, query, DEV_MENU, DEV_WAIT_TEXT):
    from handlers import developer as dev
    states = (DEV_MENU, DEV_WAIT_TEXT)

    async def edit(text, markup):
        await dev._safe_edit_query(query, text, reply_markup=markup, parse_mode="HTML")

    if not _is_admin(update):  # qo'shimcha himoya: oddiy foydalanuvchi/obunachi bu bo'limga kira olmaydi
        await edit("🚫 Ruxsat yo'q.", None)
        return DEV_MENU

    def arg(i: int) -> str:
        return parts[i] if len(parts) > i else ""

    async def missing():
        await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
        return DEV_MENU

    # ---------- ro'yxat ----------
    if action == "botads":
        context.user_data.pop("dev_action", None)
        try:
            page = int(arg(2) or 0)
        except ValueError:
            page = 0
        text, kb = list_screen(page)
        await edit(text, kb)
        return DEV_MENU

    # ---------- yaratish / qayta kiritish ----------
    if action == "botnew":
        return await _show_step("account", _new_pending("new"), context, edit, states)

    if action == "botall":
        ad = storage.get_bot_ad(arg(2))
        if not ad:
            return await missing()
        return await _show_step("account", _new_pending("edit", ad), context, edit, states)

    if action == "botacc":
        pending = _pending(context, "account")
        if not pending:
            await edit(SESSION_LOST, _back())
            return DEV_MENU
        try:
            idx = int(arg(2))
        except ValueError:
            idx = -1
        if not is_valid_account(idx):
            return await _show_step("account", pending, context, edit, states, "⚠️ Noto'g'ri akkaunt tanlandi.")
        return await _after_value(pending, "account", {"account_idx": idx}, context, edit, states)

    if action == "botint":
        pending = _pending(context, "interval")
        if not pending:
            await edit(SESSION_LOST, _back())
            return DEV_MENU
        seconds = sched.parse_interval(arg(2))
        if seconds is None:
            return await _show_step("interval", pending, context, edit, states, "⚠️ Interval noto'g'ri.")
        return await _after_value(pending, "interval", {"interval_sec": seconds}, context, edit, states)

    if action == "botkeep":
        pending = _pending(context)
        if (not pending or pending.get("mode") != "edit" or pending.get("single")
                or pending.get("step") not in STEPS[:-1]):
            await edit(SESSION_LOST, _back())
            return DEV_MENU
        step = STEPS[STEPS.index(pending["step"]) + 1]
        return await _show_step(step, pending, context, edit, states)

    if action == "botback":
        pending = _pending(context)
        step = pending.get("step") if pending else None
        if step in SUBSTEPS:  # guruhlar ichki ekranlaridan guruhlar ro'yxatiga
            return await _show_step(SUBSTEPS[step], pending, context, edit, states)
        if not pending or pending.get("single") or step not in STEPS[1:]:
            await edit(SESSION_LOST, _back())
            return DEV_MENU
        return await _show_step(STEPS[STEPS.index(step) - 1], pending, context, edit, states)

    if action in ("botgadd", "botgrm", "botgpick", "botgsel", "botgpg", "botgdone"):
        return await _handle_groups_action(action, arg, update, context, edit, states)

    if action == "botok":
        pending = context.user_data.pop("dev_action", None) or {}
        if pending.get("type") != "bot_wiz" or pending.get("step") != "confirm" or pending.get("single"):
            await edit(SESSION_LOST, _back())
            return DEV_MENU
        return await _confirm(pending, update, context, edit, states)

    # ---------- bitta reklama ----------
    if action in ("botview", "botpause", "botplay", "botedit", "botef", "botdel", "botdelyes"):
        ad = storage.get_bot_ad(arg(2))
        if not ad:
            return await missing()

        if action == "botview":
            text, kb = view_screen(ad)
            await edit(text, kb)
            return DEV_MENU

        if action in ("botpause", "botplay"):
            if action == "botpause":
                ad, note = pause_ad(ad["id"]), "⏸ Reklama vaqtincha to'xtatildi."
            else:
                ad, note = resume_ad(context.application, ad["id"]), "▶️ Reklama davom ettirildi."
            if not ad:
                return await missing()
            text, kb = view_screen(ad)
            await edit(note + "\n\n" + text, kb)
            return DEV_MENU

        if action == "botedit":
            text, kb = edit_screen(ad)
            await edit(text, kb)
            return DEV_MENU

        if action == "botef":
            field = arg(3)
            if field not in FIELDS:
                return await missing()
            return await _show_step(field, _new_pending("edit", ad, single=field), context, edit, states)

        if action == "botdel":
            await edit("🗑 <b>Reklamani o'chirish</b>\n\n" + _ad_summary(ad, 120) +
                       "\n\nReklama va uning taymeri butunlay o'chiriladi. Boshqa reklamalarga ta'sir qilmaydi. Davom etasizmi?",
                       _kb([[_btn("⚠️ Ha, o'chirish", f"dev:botdelyes:{ad['id']}")],
                            [_btn("⬅️ Bekor qilish", f"dev:botview:{ad['id']}")]]))
            return DEV_MENU

        delete_ad(ad["id"])  # botdelyes
        text, kb = list_screen(0)
        await edit("✅ Reklama o'chirildi.\n\n" + text, kb)
        return DEV_MENU

    return DEV_MENU


def _validate_values(v: dict) -> str | None:
    """Saqlashdan oldingi oxirgi tekshiruv: noto'g'ri vaqt/interval/akkaunt hech qachon saqlanmaydi."""
    if not is_valid_account(v.get("account_idx")):
        return "Akkaunt topilmadi."
    text = ads._plain(v.get("text") or "").strip()
    if not text or len(text) > ads.MAX_TEXT_LEN:
        return "Matn bo'sh yoki juda uzun."
    interval = v.get("interval_sec")
    if not isinstance(interval, int) or not sched.MIN_INTERVAL_SEC <= interval <= sched.MAX_INTERVAL_SEC:
        return "Interval noto'g'ri."
    if not sched.valid_window(v.get("start"), v.get("end")):
        return "Faollashish vaqti noto'g'ri."
    if not v.get("targets"):
        return "Kamida bitta guruh kerak."
    return None


async def _confirm(pending: dict, update, context, edit, states):
    v = pending["values"]
    error = _validate_values(v)
    if error:
        await edit(f"❌ <b>Saqlanmadi.</b> {_esc(error)}", _back())
        return states[0]
    if pending["mode"] == "new":
        targets = list(v["targets"])
        ad = create_ad(context.application, account_idx=v["account_idx"], text=v["text"],
                       interval_sec=v["interval_sec"], start_hhmm=v["start"], end_hhmm=v["end"],
                       created_by=int(update.effective_user.id), targets=targets)
        note = "🚀 <b>BOT reklamasi saqlandi va ishga tushdi.</b>"
    else:
        fields = {"account_idx": v["account_idx"], "text": v["text"], "interval_sec": v["interval_sec"],
                  "start": v["start"], "end": v["end"], "targets": list(v["targets"])}
        ad = apply_edit(context.application, pending["ad_id"], **fields)
        if not ad:
            await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
            return states[0]
        note = "✅ <b>Reklama yangilandi.</b>"
    text, kb = view_screen(ad)
    await edit(note + "\n\n" + text, kb)
    return states[0]


async def handle_dev_text(action, update, context, DEV_MENU, DEV_WAIT_TEXT):
    from handlers import developer as dev
    states = (DEV_MENU, DEV_WAIT_TEXT)
    if not _is_admin(update) or action.get("type") != "bot_wiz":
        if action.get("type") == "bot_wiz":
            context.user_data.pop("dev_action", None)
        return DEV_MENU

    async def edit(text, markup):
        await dev._edit_menu(context, text, markup)

    step = action.get("step")
    message = update.message
    raw = ads._msg_text(message)
    context.user_data["dev_action"] = action
    if step not in TEXT_STEPS:  # akkaunt/tasdiqlash bosqichida matn emas, tugmalar kutiladi
        return DEV_MENU

    async def reject(note):
        return await _show_step(step, action, context, edit, states, note)

    if step == "text":
        if not raw:
            return await reject("⚠️ Iltimos, reklama matnini yuboring.")
        if len(raw) > ads.MAX_TEXT_LEN:
            return await reject(f"⚠️ Matn juda uzun ({len(raw)} belgi). Chegara — {ads.MAX_TEXT_LEN}.")
        return await _after_value(action, "text", {"text": ads._msg_html(message) or raw}, context, edit, states)

    if step == "interval":
        seconds = sched.parse_interval(raw)
        if seconds is None:
            return await reject(f"⚠️ Interval noto'g'ri: «{_esc(raw[:30])}». {sched.MIN_INTERVAL_SEC}–"
                                f"{sched.MAX_INTERVAL_SEC} soniya oralig'ida kiriting. Masalan: <code>45</code>, "
                                "<code>15 daqiqa</code>, <code>2 soat</code>.")
        return await _after_value(action, "interval", {"interval_sec": seconds}, context, edit, states)

    if step == "groups_add":
        return await _add_groups_from_text(action, raw, context, edit, states)

    window = sched.parse_window(raw)  # step == "window"
    if window is None:
        return await reject(f"⚠️ Vaqt noto'g'ri: «{_esc(raw[:30])}». Format: <code>12:30 - 14:30</code> "
                            "(24 soatlik, boshlanish va tugash bir xil bo'lmasin).")
    return await _after_value(action, "window", {"start": window[0], "end": window[1]}, context, edit, states)


# ============================================================
# Guruhlar ro'yxati (faqat shu BOT reklamasi uchun)
# ============================================================

async def _save_groups(pending: dict, targets: list[dict], context) -> bool:
    """Ro'yxatni saqlaydi: bosqichli oqimda — oqim ichida; alohida tahrirda — darhol reklamaga (oddiy reklamalarga tegmaydi)."""
    pending["values"]["targets"] = targets
    if pending.get("single") == "groups":
        return apply_edit(context.application, pending["ad_id"], targets=targets) is not None
    return True


async def _add_groups_from_text(pending: dict, raw: str, context, edit, states):
    import re
    refs = [r for r in re.split(r"[\s,;]+", raw or "") if r][:MAX_REFS_PER_MESSAGE]
    if not refs:
        return await _show_step("groups_add", pending, context, edit, states, "⚠️ Guruh ID/@username/havolasini yuboring.")
    idx = pending["values"]["account_idx"]
    targets = list(pending["values"].get("targets") or [])
    known = {t["chat_id"] for t in targets}
    notes = []
    for ref in refs:
        chat, error = await ads.check_group(ref, idx)
        if error:
            notes.append(f"⚠️ <code>{_esc(ref[:40])}</code>: {error}")
            continue
        cid = int(chat.id)
        title = str(chat.title or cid)[:120]
        if cid in known:
            notes.append(f"ℹ️ Allaqachon ro'yxatda: <b>{_esc(title)}</b>")
            continue
        known.add(cid)
        targets.append({"chat_id": cid, "chat_title": title})
        notes.append(f"✅ Qo'shildi: <b>{_esc(title)}</b> (<code>{cid}</code>)")
    if not await _save_groups(pending, targets, context):
        context.user_data.pop("dev_action", None)
        await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
        return states[0]
    pending["gpage"] = max(0, (len(targets) - 1) // PAGE_SIZE)
    return await _show_step("groups", pending, context, edit, states, "\n".join(notes))


async def _handle_groups_action(action, arg, update, context, edit, states):
    pending = _pending(context)
    step = pending.get("step") if pending else None
    if step not in ("groups", "groups_add", "groups_pick"):
        await edit(SESSION_LOST, _back())
        return states[0]
    targets = list(pending["values"].get("targets") or [])

    async def persist(new_targets) -> bool:
        if await _save_groups(pending, new_targets, context):
            return True
        context.user_data.pop("dev_action", None)
        await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
        return False

    if action == "botgadd":
        return await _show_step("groups_add", pending, context, edit, states)

    if action == "botgpg":
        try:
            pending["gpage"] = int(arg(2))
        except ValueError:
            pass
        return await _show_step("groups", pending, context, edit, states)

    if action == "botgrm":
        try:
            cid = int(arg(2))
        except ValueError:
            cid = None
        left = [t for t in targets if t["chat_id"] != cid]
        if len(left) != len(targets) and not await persist(left):
            return states[0]
        removed = [t for t in targets if t["chat_id"] == cid]
        note = f"➖ Olib tashlandi: <b>{_esc(removed[0].get('chat_title') or cid)}</b>" if removed else ""
        return await _show_step("groups", pending, context, edit, states, note)

    if action == "botgpick":
        try:
            pending["dpage"] = int(arg(2) or 0)
        except ValueError:
            pending["dpage"] = 0
        if "dialogs" not in pending or arg(3) == "1":
            try:
                pending["dialogs"] = await account_dialogs(pending["values"]["account_idx"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                pending.pop("dialogs", None)
                return await _show_step("groups", pending, context, edit, states,
                                        f"⚠️ Akkaunt guruhlarini olib bo'lmadi: {_esc(ads.describe_error(exc))}")
        return await _show_step("groups_pick", pending, context, edit, states)

    if action == "botgsel":
        try:
            cid = int(arg(2))
        except ValueError:
            cid = None
        dialog = next((d for d in pending.get("dialogs") or [] if d["id"] == cid), None)
        if dialog is None:
            return await _show_step("groups_pick", pending, context, edit, states, "⚠️ Guruh topilmadi — ro'yxatni qayta yuklang.")
        if any(t["chat_id"] == cid for t in targets):
            targets = [t for t in targets if t["chat_id"] != cid]
        else:
            targets.append({"chat_id": cid, "chat_title": dialog["title"]})
        if not await persist(targets):
            return states[0]
        return await _show_step("groups_pick", pending, context, edit, states)

    # botgdone
    if not targets:
        return await _show_step("groups", pending, context, edit, states, NO_GROUPS)
    if pending.get("single"):
        context.user_data.pop("dev_action", None)
        ad = storage.get_bot_ad(pending["ad_id"])
        if not ad:
            await edit("⚠️ Bu reklama topilmadi (o'chirilgan bo'lishi mumkin).", _back())
            return states[0]
        text, kb = edit_screen(ad, f"✅ Guruhlar yangilandi: {len(targets)} ta.")
        await edit(text, kb)
        return states[0]
    return await _show_step("confirm", pending, context, edit, states)
