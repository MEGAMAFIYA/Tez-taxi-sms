"""
🤖 BOT reklamasi — /developer > 🤖 BOT reklamasi (FAQAT adminlar).

Oqim:
  1. Admin reklama MATNINI yuboradi.
  2. Necha daqiqada (1..10) yoki soniyada (1..5) yuborilishi so'raladi.
  3. Tasdiqlash ekrani: barcha OBUNACHILAR va ularning reklamalaridagi guruhlar ko'rsatiladi
     (har guruhda obunachi akkauntida ADMIN huquqi bor/yo'qligi bilan).
  4. Tasdiqlangach shu guruhlarga matn yuboriladi — har guruhga o'sha guruhni qo'shgan
     OBUNACHINING O'Z AKKAUNTI nomidan (obuna1 guruhlariga obuna1 akkaunti, obuna2 ga obuna2 ...).
     Birinchi yuborish darhol, keyin har N daqiqada takrorlanadi, admin to'xtatguncha.

Guruhlar alohida belgilanmaydi: ular obunachilarning mavjud reklamalaridan (storage ads) olinadi.
Yuborish usuli 📢 Reklama bilan bir xil (inline + botga o'tish tugmasi), akkaunt guruhda a'zo
bo'lmasa avtomatik qo'shilish urinadi (ads._resolve_entity).
"""

import asyncio
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import config
import storage
from handlers import ads

logger = logging.getLogger(__name__)

ACTIONS = {"botads", "botnew", "botmin", "botsec", "botok", "botstop"}
CHECK_TIMEOUT_SEC = 25
CHECK_CONCURRENCY = 5
SEND_GAP_SEC = 1.0              # bitta akkauntning ketma-ket yuborishlari orasidagi pauza
RESTART_FIRST_DELAY_SEC = 60
MAX_FAILURES = 5                # bitta guruhga ketma-ket shuncha xatodan keyin guruh kampaniyadan chiqariladi
MAX_SCREEN_LEN = 3800

_task: asyncio.Task | None = None
_failures: dict[tuple, int] = {}   # (campaign_id, account_idx, chat_id) -> ketma-ket xatolar
_wait_until: dict[int, float] = {}  # account_idx -> FloodWait tugaydigan vaqt (monotonic)


def _esc(value) -> str:
    return ads._esc(value)


def _back(cb: str = "dev:botads") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Orqaga", callback_data=cb)]])


def _main_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:menu")]])


# ============================================================
# Obunachilar va ularning reklama guruhlari
# ============================================================

def _owner_label(uid: int) -> str:
    acc = config.SUBSCRIBER_ACCOUNTS.get(int(uid)) or {}
    return f"Obuna{acc.get('number', '?')}"


def subscriber_ads() -> dict[int, list[dict]]:
    """{obunachi_user_id: [reklamalar]} — faqat OBUNA akkauntlari; reklamasi yo'qlar ham ro'yxatda."""
    result: dict[int, list[dict]] = {
        uid: [] for uid in sorted(config.SUBSCRIBER_ACCOUNTS, key=lambda u: config.SUBSCRIBER_ACCOUNTS[u]["number"])
    }
    for ad in storage.get_ads():
        owner = int(ad.get("created_by", 0))
        if owner in result:
            result[owner].append(ad)
    return result


def build_targets(per_owner: dict[int, list[dict]]) -> list[dict]:
    """Yuboriladigan guruhlar: obunachilarning BARCHA reklamalari (pauzadagilar ham); bir akkaunt+guruh
    bir marta. Reklamaning o'zi o'zgarmaydi — pauzadagi reklama pauzada qoladi, faqat BOT reklamasi yuboriladi."""
    targets, seen = [], set()
    for uid, ad_list in per_owner.items():
        client_idx = int(config.SUBSCRIBER_ACCOUNTS[uid]["client_idx"])
        for ad in ad_list:
            key = (client_idx, int(ad["chat_id"]))
            if key in seen:
                continue
            seen.add(key)
            targets.append({"owner": uid, "account_idx": client_idx, "chat_id": int(ad["chat_id"]),
                            "chat_title": ad.get("chat_title") or str(ad["chat_id"]), "ad_id": ad["id"]})
    return targets


async def _check_target(sem, ad: dict, client_idx: int) -> dict:
    """Obunachi akkauntida guruh: a'zomi va admin huquqi bormi. Hech qachon exception ko'tarmaydi."""
    res = {"member": None, "admin": None, "username": None, "title": None, "error": None}
    async with sem:
        try:
            async def work():
                client = await ads._account_client(client_idx)
                entity = await ads._find_entity(client, int(ad["chat_id"]))
                if entity is None or getattr(entity, "left", False) is True:
                    res["member"] = False
                    return
                res["member"] = True
                res["username"] = getattr(entity, "username", None)
                res["title"] = getattr(entity, "title", None)
                try:
                    perms = await client.get_permissions(entity, "me")
                    res["admin"] = bool(getattr(perms, "is_admin", False) or getattr(perms, "is_creator", False))
                except Exception as exc:
                    logger.info("🤖 Admin huquqi aniqlanmadi: %s: %s", type(exc).__name__, exc)
            await asyncio.wait_for(work(), CHECK_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            res["error"] = "vaqt tugadi"
        except Exception as exc:
            res["error"] = ads.describe_error(exc)
    return res


async def inspect_groups(per_owner: dict[int, list[dict]]) -> dict[str, dict]:
    """{ad_id: tekshiruv natijasi} — parallel (cheklangan)."""
    sem = asyncio.Semaphore(CHECK_CONCURRENCY)
    jobs, ids = [], []
    for uid, ad_list in per_owner.items():
        idx = int(config.SUBSCRIBER_ACCOUNTS[uid]["client_idx"])
        for ad in ad_list:
            ids.append(ad["id"])
            jobs.append(_check_target(sem, ad, idx))
    return dict(zip(ids, await asyncio.gather(*jobs)))


def _group_line(n: int, ad: dict, info: dict | None) -> str:
    info = info or {}
    name = f"@{info['username']}" if info.get("username") else (info.get("title") or ad.get("chat_title") or "—")
    if info.get("username") and (info.get("title") or ad.get("chat_title")):
        name += f" ({info.get('title') or ad.get('chat_title')})"
    if info.get("error"):
        status = f"⚠️ tekshirib bo'lmadi: {info['error']}"
    elif info.get("member") is False:
        status = "➖ akkaunt a'zo emas (yuborishda avtomatik qo'shilishga urinadi)"
    elif info.get("admin") is True:
        status = "👮 guruhga admin huquqi bor"
    elif info.get("admin") is False:
        status = "🚫 guruhga admin huquqi yo'q"
    else:
        status = "❔ admin huquqi noma'lum"
    if ad.get("paused"):
        status += "\n    ⏸ o'z reklamasi pauzada (o'z holicha qoladi)"
    return f"{n}) Guruh <b>{_esc(name)}</b> <code>{ad['chat_id']}</code>\n    {status}"


def groups_report(per_owner: dict[int, list[dict]], info: dict[str, dict]) -> str:
    if not per_owner:
        return "<i>Obunachilar topilmadi (OBUNA1, OBUNA2... sozlanmagan).</i>"
    blocks = []
    for uid, ad_list in per_owner.items():
        sub = storage.get_subscription(uid).get("status", "inactive")
        head = f"👤 <b>{_owner_label(uid)}</b> (<code>{uid}</code>) · obuna: {_esc(sub)}"
        if not ad_list:
            blocks.append(head + "\n    <i>Reklamalari yo'q</i>")
            continue
        lines = [head, "Reklamalari:"]
        lines += [_group_line(i, ad, info.get(ad["id"])) for i, ad in enumerate(ad_list, start=1)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ============================================================
# Ekranlar
# ============================================================

def _interval_label(rec: dict) -> str:
    return ads.interval_label(rec)


def prompt_text_screen() -> str:
    return (
        "🤖 <b>BOT reklamasi</b> — 1/2\n\n"
        "Reklama <b>matnini</b> yuboring.\n"
        "Qalin, kursiv, havola kabi formatlar saqlanadi; matn ostiga botga o'tish tugmasi qo'shiladi.\n\n"
        "<i>Guruhlarni belgilash shart emas: reklama obunachilarning o'z reklamalaridagi guruhlarga, "
        "har birining o'z akkaunti nomidan yuboriladi.</i>"
    )


def minutes_prompt_text() -> str:
    return (
        "🤖 <b>BOT reklamasi</b> — 2/2\n\n"
        "Necha daqiqada bir marta yuborilsin?\n"
        f"• <b>Daqiqa</b>: {ads.MIN_INTERVAL}–{ads.MAX_INTERVAL} (tugma yoki raqam yozing)\n"
        f"• <b>Soniya</b>: {ads.MIN_SEC}–{ads.MAX_SEC} (\"sek\" tugmasi yoki <code>3s</code> deb yozing)"
    )


def minutes_keyboard() -> InlineKeyboardMarkup:
    nums = list(range(ads.MIN_INTERVAL, ads.MAX_INTERVAL + 1))
    rows = [[InlineKeyboardButton(str(n), callback_data=f"dev:botmin:{n}") for n in nums[i:i + 5]]
            for i in range(0, len(nums), 5)]
    rows.append([InlineKeyboardButton(f"{n} sek", callback_data=f"dev:botsec:{n}")
                 for n in range(ads.MIN_SEC, ads.MAX_SEC + 1)])
    rows.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:botads")])
    return InlineKeyboardMarkup(rows)


def confirm_text(pending: dict, report: str) -> str:
    n = len(pending["targets"])
    head = (
        "✅ <b>Tasdiqlang</b> — 🤖 BOT reklamasi\n\n"
        f"⏱ Interval: <b>{_interval_label(pending)}</b>\n"
        f"💬 Matn:\n{_esc(ads._preview(pending['text'], 500))}\n\n"
    )
    tail = (
        f"\n\n📨 Jami yuboriladigan guruhlar: <b>{n}</b>\n"
        "Tasdiqlasangiz, birinchi xabar <b>darhol</b> yuboriladi (har guruhga o'z obunachisining "
        f"akkaunti nomidan), keyin {_interval_label(pending)} takrorlanadi."
    )
    room = MAX_SCREEN_LEN - len(head) - len(tail)
    if len(report) > room:
        report = report[:max(0, room - 40)].rstrip() + "\n… <i>(ro'yxat qisqartirildi)</i>"
        # kesilgan HTML teglarni yopib qo'yamiz
        for tag in ("b", "code"):
            if report.count(f"<{tag}>") > report.count(f"</{tag}>"):
                report = report.replace("\n… <i>", f"</{tag}>\n… <i>", 1)
    return head + report + tail


def confirm_keyboard(can_send: bool) -> InlineKeyboardMarkup:
    rows = []
    if can_send:
        rows.append([InlineKeyboardButton("✅ Tasdiqlash va yuborish", callback_data="dev:botok")])
    rows.append([InlineKeyboardButton("❌ Bekor qilish", callback_data="dev:botads")])
    return InlineKeyboardMarkup(rows)


def status_text(camp: dict) -> str:
    by_owner: dict[int, list[str]] = {}
    for t in camp.get("targets", []):
        by_owner.setdefault(int(t["owner"]), []).append(t.get("chat_title") or str(t["chat_id"]))
    lines = [
        "🤖 <b>BOT reklamasi</b> — ▶️ ishlayapti\n",
        f"⏱ Interval: <b>{_interval_label(camp)}</b>",
        f"💬 Matn:\n{_esc(ads._preview(camp['text'], 400))}\n",
        f"📨 Guruhlar: <b>{len(camp.get('targets', []))}</b>",
    ]
    for uid, titles in by_owner.items():
        lines.append(f"👤 <b>{_owner_label(uid)}</b>: " + ", ".join(_esc(t) for t in titles[:15])
                     + (f" …(+{len(titles) - 15})" if len(titles) > 15 else ""))
    return "\n".join(lines)


def status_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 To'xtatish", callback_data="dev:botstop")],
        [InlineKeyboardButton("➕ Yangi reklama", callback_data="dev:botnew")],
        [InlineKeyboardButton("⬅️ Orqaga", callback_data="dev:menu")],
    ])


# ============================================================
# Yuborish va fon rejasi
# ============================================================

async def _notify(application, camp: dict, text: str) -> None:
    try:
        await application.bot.send_message(chat_id=camp["created_by"], text=text, parse_mode="HTML")
    except Exception as exc:
        logger.info("🤖 Adminni xabardor qilib bo'lmadi: %s: %s", type(exc).__name__, exc)


async def _send_account(camp: dict, idx: int, targets: list[dict], report: dict) -> None:
    """Bitta akkaunt o'z guruhlariga ketma-ket yuboradi. Hech qachon exception ko'tarmaydi."""
    cid = camp["id"]
    ad_key = f"{ads.BOT_AD_PREFIX}{cid}"
    wait = _wait_until.get(idx, 0) - time.monotonic()
    if wait > 0:
        report["deferred"] += len(targets)
        return
    try:
        client = await ads._account_client(idx)
    except Exception as exc:
        for t in targets:
            report["failed"].append((t, ads.describe_error(exc), ads._is_permanent(exc)))
        return
    for i, t in enumerate(targets):
        if i:
            await asyncio.sleep(SEND_GAP_SEC)
        key = (cid, idx, t["chat_id"])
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
                report["deferred"] += len(targets) - i
                logger.warning("BOT_AD_RATE_LIMIT account=%s wait=%.0fs", idx, secs)
                return
            permanent = ads._is_permanent(exc)
            if not permanent:
                _failures[key] = _failures.get(key, 0) + 1
                permanent = _failures[key] >= MAX_FAILURES
            report["failed"].append((t, ads.describe_error(exc), permanent))
            logger.error("BOT_AD_SEND_FAILED camp=%s account=%s chat=%s %s: %s", cid, idx, t["chat_id"], name, exc)


async def run_cycle(application, camp: dict) -> dict:
    """Bir davr: har akkaunt o'z guruhlariga PARALLEL (akkauntlar orasida), akkaunt ichida ketma-ket."""
    report = {"ok": [], "failed": [], "deferred": 0}
    groups: dict[int, list[dict]] = {}
    for t in camp.get("targets", []):
        groups.setdefault(int(t["account_idx"]), []).append(t)
    await asyncio.gather(*(_send_account(camp, idx, ts, report) for idx, ts in groups.items()))
    return report


def _cycle_text(camp: dict, report: dict, first: bool) -> str:
    total = len(report["ok"]) + len(report["failed"]) + report["deferred"]
    lines = []
    if first:
        lines.append(f"🤖 <b>BOT reklamasi yuborildi</b>: {len(report['ok'])}/{total} guruh.")
    for t, why, permanent in report["failed"]:
        mark = "⛔ chiqarildi" if permanent else "⚠️"
        lines.append(f"{mark} {_owner_label(t['owner'])} · {_esc(t.get('chat_title'))}: {_esc(why)}")
    if report["deferred"]:
        lines.append(f"⏳ {report['deferred']} ta guruh Telegram cheklovi tufayli keyingi davrga qoldi.")
    return "\n".join(lines)


async def _loop(application, cid: str, first_delay: float):
    delay, first = first_delay, True
    while True:
        await asyncio.sleep(max(0.0, delay))
        camp = storage.get_bot_ad()
        if not camp or camp.get("id") != cid:
            return
        report = await run_cycle(application, camp)
        removed = {(t["account_idx"], t["chat_id"]) for t, _, permanent in report["failed"] if permanent}
        if removed:
            targets = [t for t in camp["targets"] if (t["account_idx"], t["chat_id"]) not in removed]
            camp = storage.update_bot_ad(targets=targets) or camp
        text = _cycle_text(camp, report, first)
        if text and (first or report["failed"] or report["deferred"]):
            await _notify(application, camp, text)
        if removed and not camp.get("targets"):
            storage.clear_bot_ad()
            await _notify(application, camp, "⛔ <b>BOT reklamasi to'xtatildi</b>: yuboriladigan guruh qolmadi.")
            return
        first = False
        delay = ads.interval_seconds(camp)


def start(application, camp: dict, first_delay: float = 0) -> None:
    global _task
    stop_task()
    _task = asyncio.create_task(_loop(application, camp["id"], first_delay))


def stop_task() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
    _task = None


def reschedule(application) -> None:
    """Bot ishga tushganda (post_init): saqlangan kampaniya tiklanadi."""
    camp = storage.get_bot_ad()
    if camp:
        start(application, camp, first_delay=min(ads.interval_seconds(camp), RESTART_FIRST_DELAY_SEC))
        logger.info("🤖 BOT reklamasi qayta rejalashtirildi: %d guruh.", len(camp.get("targets", [])))


# ============================================================
# /developer ga ulanish
# ============================================================

async def _preview(context, edit_fn, base: dict):
    """Obunachilar/guruhlar tekshiruvi va tasdiqlash ekrani. edit_fn(text, markup)."""
    await edit_fn("🔎 Obunachilar va guruhlar tekshirilmoqda...", _back())
    per_owner = subscriber_ads()
    info = await inspect_groups(per_owner)
    targets = build_targets(per_owner)
    pending = {**base, "type": "bot_confirm", "targets": targets}
    context.user_data["dev_action"] = pending
    report = groups_report(per_owner, info)
    if not targets:
        report += "\n\n⚠️ <b>Yuboriladigan guruh yo'q</b> — obunachilar hali reklama qo'shmagan."
    await edit_fn(confirm_text(pending, report), confirm_keyboard(bool(targets)))


async def handle_dev_callback(action, parts, update, context, query, DEV_MENU, DEV_WAIT_TEXT):
    from handlers import developer as dev
    edit = dev._safe_edit_query

    if action in ("botads", "botnew"):
        context.user_data.pop("dev_action", None)
        camp = storage.get_bot_ad()
        if action == "botads" and camp:
            await edit(query, status_text(camp), reply_markup=status_keyboard(), parse_mode="HTML")
            return DEV_MENU
        context.user_data["dev_action"] = {"type": "bot_text"}
        await edit(query, prompt_text_screen(), reply_markup=_main_back() if action == "botads" else _back(),
                   parse_mode="HTML")
        return DEV_WAIT_TEXT

    if action in ("botmin", "botsec"):
        unit = "sec" if action == "botsec" else "min"
        lo, hi = (ads.MIN_SEC, ads.MAX_SEC) if unit == "sec" else (ads.MIN_INTERVAL, ads.MAX_INTERVAL)
        pending = context.user_data.get("dev_action") or {}
        if pending.get("type") != "bot_minutes":
            await edit(query, "⚠️ Sessiya topilmadi. Qaytadan boshlang.\n\n" + prompt_text_screen(),
                       reply_markup=_main_back(), parse_mode="HTML")
            context.user_data["dev_action"] = {"type": "bot_text"}
            return DEV_WAIT_TEXT
        try:
            n = int(parts[2])
        except (IndexError, ValueError):
            n = 0
        if not (lo <= n <= hi):
            await edit(query, "⚠️ Qiymat noto'g'ri.\n\n" + minutes_prompt_text(),
                       reply_markup=minutes_keyboard(), parse_mode="HTML")
            return DEV_WAIT_TEXT
        base = {"text": pending["text"], **ads.interval_fields(unit, n)}

        async def edit_fn(text, markup):
            await edit(query, text, reply_markup=markup, parse_mode="HTML")
        await _preview(context, edit_fn, base)
        return DEV_MENU

    if action == "botok":
        pending = context.user_data.pop("dev_action", None) or {}
        if pending.get("type") != "bot_confirm" or not pending.get("targets"):
            await edit(query, "⚠️ Sessiya topilmadi (allaqachon tasdiqlangan bo'lishi mumkin).",
                       reply_markup=_main_back(), parse_mode="HTML")
            return DEV_MENU
        stop_task()
        camp = storage.set_bot_ad({
            "text": pending["text"], "interval_min": pending["interval_min"],
            "interval_sec": pending.get("interval_sec"), "targets": pending["targets"],
            "created_by": int(update.effective_user.id), "created_ts": time.time(),
        })
        _failures.clear()
        _wait_until.clear()
        start(context.application, camp, first_delay=0)
        await edit(query,
                   f"🚀 <b>BOT reklamasi boshlandi.</b>\n\n📨 Guruhlar: <b>{len(camp['targets'])}</b> · "
                   f"⏱ {_interval_label(camp)}\nBirinchi xabar hozir yuborilmoqda, natija alohida xabarda keladi.",
                   reply_markup=status_keyboard(), parse_mode="HTML")
        return DEV_MENU

    if action == "botstop":
        stop_task()
        had = storage.clear_bot_ad()
        await edit(query, "🛑 BOT reklamasi to'xtatildi." if had else "ℹ️ Faol BOT reklamasi yo'q.",
                   reply_markup=_main_back(), parse_mode="HTML")
        return DEV_MENU

    return DEV_MENU


async def handle_dev_text(action, update, context, DEV_MENU, DEV_WAIT_TEXT):
    from handlers import developer as dev
    kind = action.get("type")
    message = update.message
    raw = ads._msg_text(message)

    if kind == "bot_text":
        if not raw:
            await dev._edit_menu(context, "⚠️ Iltimos, reklama matnini yuboring.\n\n" + prompt_text_screen(), _back())
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        if len(raw) > ads.MAX_TEXT_LEN:
            await dev._edit_menu(
                context, f"⚠️ Matn juda uzun ({len(raw)} belgi). Chegara — {ads.MAX_TEXT_LEN}.\n\n"
                + prompt_text_screen(), _back())
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT
        context.user_data["dev_action"] = {"type": "bot_minutes", "text": ads._msg_html(message) or raw}
        await dev._edit_menu(context, minutes_prompt_text(), minutes_keyboard())
        return DEV_WAIT_TEXT

    if kind == "bot_minutes":
        parsed = ads.parse_interval(raw)
        if not parsed:
            await dev._edit_menu(
                context,
                f"⚠️ Daqiqa uchun {ads.MIN_INTERVAL}–{ads.MAX_INTERVAL}, soniya uchun {ads.MIN_SEC}–{ads.MAX_SEC} "
                "(masalan <code>3s</code>) kiriting.\n\n" + minutes_prompt_text(), minutes_keyboard())
            context.user_data["dev_action"] = action
            return DEV_WAIT_TEXT

        async def edit_fn(text, markup):
            await dev._edit_menu(context, text, markup)
        await _preview(context, edit_fn, {"text": action["text"], **ads.interval_fields(*parsed)})
        return DEV_MENU

    context.user_data["dev_action"] = action  # bot_confirm holatida matn yozilsa — tugmalar kutiladi
    return DEV_MENU
