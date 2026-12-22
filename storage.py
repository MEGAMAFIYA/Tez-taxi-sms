"""
Doimiy (persistent) saqlash — lite versiya.

Faqat quyidagilar saqlanadi:
  - 📢 ads                    — guruh reklamalari (/developer > Reklama)
  - 👥 group_jobs / group_settings — Guruh bo'limi: to'xtab qolgan ishlar va sozlamalar
  - ☁️ render_pending_deploys — tugamagan deploy kuzatuvlari

Saqlash: Upstash Redis -> Neon (Postgres) -> GitHub -> mahalliy app_data.json
(qarang: config.persist_read / persist_write). Kalit nomlari (app_data.json /
student_ai_app_data) ASL loyiha bilan BIR XIL — shuning uchun mavjud ma'lumotlar
(reklamalar va guruh sozlamalari) yo'qolmaydi. Eski versiyadagi keepalive kaliti yuklashda olib tashlanadi; qolgan noma'lum kalitlar saqlanadi.

Barcha yozish amallari _lock bilan himoyalangan va o'zgarishdan keyin tashqi
saqlashga (debounce bilan) yoziladi.
"""

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

import config

logger = logging.getLogger(__name__)

_DATA_FILENAME = "app_data.json"
_UPSTASH_KEY = "student_ai_app_data"

_lock = threading.RLock()

_DEFAULT_DATA = {
    "group_jobs": {},  # {"collect"|"add"|"transfer": {...}} — 👥 Guruh: to'xtab qolgan ishlar
    "group_settings": {},  # {"add_batch": int, "add_delay": int, "tg_primary": ..., "tg_disabled": [...]}
    "ads": {},         # {"<ad_id>": {...}} — 📢 guruh reklamalari
    "bot_ad": {},      # (eski) yagona BOT kampaniyasi — yuklashda "bot_ads" ga ko'chiriladi va tozalanadi
    "bot_ads": {},     # 🤖 BOT reklamalari: {"<id>": {...}} — cheksiz miqdor, har biri mustaqil
    "render_pending_deploys": [],  # deploy ID va servis — tugagach admin xabari uchun
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fresh_defaults() -> dict:
    return {k: (dict(v) if isinstance(v, dict) else list(v)) for k, v in _DEFAULT_DATA.items()}


def _load() -> dict:
    raw, source = config.persist_read(_DATA_FILENAME, _UPSTASH_KEY)

    if not raw:
        return _fresh_defaults()

    try:
        data = json.loads(raw)
    except Exception as e:
        logger.error(f"app_data JSON parse xato: {e} — bo'sh holatdan boshlanadi.")
        return _fresh_defaults()

    if not isinstance(data, dict):
        return _fresh_defaults()
    # Eski versiyadagi keepalive sozlamalarini ataylab tashlab ketamiz: bu
    # versiyada Render servislariga bot ichidan ping yuborish funksiyasi yo'q.
    data.pop("keepalive", None)
    for k, v in _DEFAULT_DATA.items():
        data.setdefault(k, dict(v) if isinstance(v, dict) else list(v))
    if not isinstance(data.get("bot_ads"), dict):
        data["bot_ads"] = {}
    if _migrate_legacy_bot_ad(data):
        data["_bot_ad_migrated"] = True  # vaqtinchalik bayroq: pastda olib tashlanadi va saqlanadi
    logger.info(f"{source} dan ma'lumotlar (reklama / guruh) yuklandi.")
    return data


def _migrate_legacy_bot_ad(data: dict) -> bool:
    """Eski yagona BOT kampaniyasini (bot_ad) yangi ko'p-reklamali ko'rinishga (bot_ads) ko'chiradi.

    Ma'lumot yo'qolmasligi uchun kampaniya akkaunt bo'yicha bo'linadi: har bir akkaunt uchun bitta
    reklama (shu akkauntning eski guruhlari bilan). Eski tizimda vaqt oynasi bo'lmagan (doim yoqiq),
    shuning uchun 00:00–23:59 oralig'i beriladi. Qaytaradi: ko'chirish bo'ldimi."""
    legacy = data.get("bot_ad")
    if not isinstance(legacy, dict) or not legacy.get("id"):
        return False
    try:
        interval = int(legacy.get("interval_sec") or 0) or int(legacy.get("interval_min") or 1) * 60
        by_account: dict[int, list[dict]] = {}
        for t in legacy.get("targets") or []:
            by_account.setdefault(int(t["account_idx"]), []).append(
                {"chat_id": int(t["chat_id"]), "chat_title": str(t.get("chat_title") or t["chat_id"])[:120]})
        for idx, targets in sorted(by_account.items()):
            new_id = uuid.uuid4().hex[:10]
            data["bot_ads"][new_id] = {
                "id": new_id, "account_idx": idx, "text": str(legacy.get("text") or ""),
                "interval_sec": max(1, interval), "start": "00:00", "end": "23:59",
                "paused": False, "window_active": False, "last_sent_ts": 0.0, "targets": targets,
                "created_by": int(legacy.get("created_by") or 0),
                "created_ts": float(legacy.get("created_ts") or time.time()),
                "migrated_from": str(legacy["id"]),
            }
        data["bot_ad"] = {}
        logger.info("🤖 Eski BOT kampaniyasi %d ta yangi reklamaga ko'chirildi.", len(by_account))
        return True
    except Exception as exc:  # buzilgan eski yozuv yangi tizimni to'xtatmasin; eskisi o'zgarishsiz qoladi
        logger.error("🤖 Eski BOT kampaniyasini ko'chirib bo'lmadi: %s: %s", type(exc).__name__, exc)
        return False


_data = _load()
_BOT_AD_MIGRATED = bool(_data.pop("_bot_ad_migrated", None))


def _snapshot() -> str:
    with _lock:
        return json.dumps(_data, ensure_ascii=False)


def _save() -> None:
    """Kechiktirilgan yozish: handler (event loop) tashqi bazani kutib qotmaydi.
    Bir necha o'zgarish bitta yozuvga birlashadi; chiqishda oxirgi holat yoziladi."""
    config.persist_write_deferred(_DATA_FILENAME, _UPSTASH_KEY, _snapshot,
                                  commit_message="📊 Bot ma'lumotlari yangilandi")


if _BOT_AD_MIGRATED:  # eski BOT kampaniyasi ko'chirildi — yangi ko'rinish darhol saqlansin
    _save()


# ============================================================
# 📢 Guruh reklamalari (/developer > 📢 Reklama)
# ============================================================
# Faqat reklama sozlamasi saqlanadi (guruh, matn, interval). Oxirgi yuborilgan
# vaqt ATAYLAB saqlanmaydi: har daqiqada yozuv yangilansa, GitHub/Neon
# saqlashda keraksiz yuk va commitlar paydo bo'lardi.

MAX_ADS = 50


def get_group_jobs() -> dict:
    with _lock:
        return {k: dict(v) for k, v in _data["group_jobs"].items()}


def get_group_job(kind: str) -> dict | None:
    with _lock:
        rec = _data["group_jobs"].get(kind)
        return dict(rec) if rec else None


def save_group_job(kind: str, record: dict) -> None:
    """To'xtab qolishi mumkin bo'lgan ish holatini saqlaydi (har turdan bittadan)."""
    with _lock:
        _data["group_jobs"][kind] = dict(record)
        _save()


def remove_group_job(kind: str) -> bool:
    with _lock:
        removed = _data["group_jobs"].pop(kind, None) is not None
        if removed:
            _save()
        return removed


def get_group_setting(key: str, default=None):
    with _lock:
        return _data["group_settings"].get(key, default)


def set_group_setting(key: str, value) -> None:
    with _lock:
        _data["group_settings"][key] = value
        _save()


def add_ad(chat_id: int, chat_title: str, text: str, interval_min: int, created_by: int,
           interval_sec: int | None = None, account_idx: int | None = None,
           photo_file_id: str | None = None) -> dict:
    with _lock:
        if len(_data["ads"]) >= MAX_ADS:
            raise ValueError(f"Faol reklamalar soni chegarasi ({MAX_ADS}) to'lgan.")
        ad = {
            "id": uuid.uuid4().hex[:10],
            "chat_id": int(chat_id),
            "chat_title": str(chat_title or "")[:120],
            "text": str(text),
            "photo_file_id": str(photo_file_id) if photo_file_id else None,
            "interval_min": int(interval_min),
            "interval_sec": int(interval_sec) if interval_sec else None,  # berilsa — daqiqa o'rniga soniyada
            "paused": False,                                               # ⏸ pauzada bo'lsa yuborilmaydi
            "created_by": int(created_by),
            # Eski yozuvlar account_idx'siz: adminning asosiy akkauntiga tegishli.
            "account_idx": int(account_idx) if account_idx is not None else 1,
            "created_ts": time.time(),
        }
        _data["ads"][ad["id"]] = ad
        _save()
    logger.info(f"📢 Yangi reklama qo'shildi: id={ad['id']}, chat_id={chat_id}, har {interval_min} daqiqada.")
    return dict(ad)


def get_ads() -> list[dict]:
    with _lock:
        return sorted((dict(a) for a in _data["ads"].values()), key=lambda a: a.get("created_ts", 0))


def get_ad(ad_id: str) -> dict | None:
    with _lock:
        ad = _data["ads"].get(str(ad_id))
        return dict(ad) if ad else None


def update_ad(ad_id: str, **fields) -> dict | None:
    with _lock:
        ad = _data["ads"].get(str(ad_id))
        if not ad:
            return None
        ad.update(fields)
        _save()
        return dict(ad)


def remove_ad(ad_id: str) -> bool:
    with _lock:
        removed = _data["ads"].pop(str(ad_id), None) is not None
        if removed:
            _save()
    if removed:
        logger.info(f"📢 Reklama o'chirildi: id={ad_id}.")
    return removed


# ============================================================
# 🤖 BOT reklamalari (/developer > 🤖 BOT reklamasi) — bir nechta, mustaqil
# ============================================================
# Har bir reklama alohida ID bilan saqlanadi:
#   id, account_idx, text, interval_sec, start/end ("HH:MM", Asia/Tashkent), paused (qo'lda to'xtatish),
#   window_active (taymer holati), last_sent_ts, targets [{chat_id, chat_title}], created_by, created_ts.
# Reklamalar soniga sun'iy cheklov yo'q. last_sent_ts xotirada har yuborishda yangilanadi, lekin tashqi
# saqlashga kamdan-kam yoziladi (persist=False) — har daqiqada commit/yozuv bo'lmasligi uchun.

def _copy(rec: dict) -> dict:
    return json.loads(json.dumps(rec))


def add_bot_ad(record: dict) -> dict:
    rec = _copy(record)
    with _lock:
        rec_id = str(rec.get("id") or uuid.uuid4().hex[:10])
        while rec_id in _data["bot_ads"]:
            rec_id = uuid.uuid4().hex[:10]
        rec["id"] = rec_id
        rec.setdefault("created_ts", time.time())
        rec.setdefault("paused", False)
        rec.setdefault("window_active", False)
        rec.setdefault("last_sent_ts", 0.0)
        rec.setdefault("targets", [])
        _data["bot_ads"][rec_id] = rec
        _save()
        return _copy(rec)


def get_bot_ads() -> list[dict]:
    with _lock:
        return sorted((_copy(a) for a in _data["bot_ads"].values()), key=lambda a: a.get("created_ts", 0))


def get_bot_ad(ad_id: str) -> dict | None:
    with _lock:
        rec = _data["bot_ads"].get(str(ad_id))
        return _copy(rec) if rec else None


def update_bot_ad(ad_id: str, persist: bool = True, **fields) -> dict | None:
    """Maydonlarni yangilaydi. persist=False — faqat xotirada (keyingi saqlashda o'zi yoziladi)."""
    with _lock:
        rec = _data["bot_ads"].get(str(ad_id))
        if not rec:
            return None  # o'chirilgan reklamani qayta "tiriltirmaymiz"
        rec.update(_copy(fields))
        if persist:
            _save()
        return _copy(rec)


def remove_bot_ad(ad_id: str) -> bool:
    with _lock:
        removed = _data["bot_ads"].pop(str(ad_id), None) is not None
        if removed:
            _save()
    if removed:
        logger.info(f"🤖 BOT reklamasi o'chirildi: id={ad_id}.")
    return removed


# ============================================================
# ☁️ Render deploy kuzatuvi
# ============================================================

def add_render_pending_deploy(service_id: str, deploy_id: str, service_name: str = "") -> None:
    if not service_id or not deploy_id:
        return
    with _lock:
        items = _data.setdefault("render_pending_deploys", [])
        if not any(str(x.get("deploy_id")) == str(deploy_id) for x in items):
            items.append({"service_id": str(service_id), "deploy_id": str(deploy_id),
                          "service_name": str(service_name or "Render service")[:100], "created_ts": time.time()})
            _data["render_pending_deploys"] = items[-50:]
            # Deploy botning o'zini qayta ishga tushirishi mumkin: kuzatuv yozuvi
            # restartdan oldin albatta tashqi saqlashga yetib borishi kerak.
            config.persist_write(_DATA_FILENAME, _UPSTASH_KEY, _snapshot(),
                                 commit_message="☁️ Render deploy kuzatuvi saqlandi")

def get_render_pending_deploys() -> list[dict]:
    with _lock:
        return [dict(x) for x in _data.get("render_pending_deploys", []) if isinstance(x, dict)]

def finish_render_pending_deploy(deploy_id: str) -> None:
    with _lock:
        _data["render_pending_deploys"] = [x for x in _data.get("render_pending_deploys", [])
            if str(x.get("deploy_id")) != str(deploy_id)]
        _save()


# ============================================================
# 👤 OBUNA MUDDATI — 30 kunlik faoliyat, pauza va bekor qilish
# ============================================================
SUBSCRIPTION_SECONDS = 30 * 24 * 60 * 60


def get_subscription(user_id: int) -> dict:
    """Obuna holatini qaytaradi; muddati o'tgan obunani avtomatik inactive qiladi."""
    uid = str(int(user_id))
    with _lock:
        rec = dict(_data.setdefault("subscriptions", {}).get(uid) or {})
        if rec.get("status") == "active" and float(rec.get("expires_at") or 0) <= time.time():
            rec.update(status="inactive", expires_at=0, remaining_seconds=0)
            _data["subscriptions"][uid] = rec
            _save()
        return rec


def list_subscriptions() -> dict:
    with _lock:
        ids = list(_data.setdefault("subscriptions", {}).keys())
    return {uid: get_subscription(int(uid)) for uid in ids}


def activate_subscription(user_id: int) -> dict:
    """To'liq yangidan 30 kun: eski qolgan muddat nolga tushadi."""
    rec = {"status": "active", "started_at": time.time(),
           "expires_at": time.time() + SUBSCRIPTION_SECONDS,
           "remaining_seconds": SUBSCRIPTION_SECONDS, "updated_at": time.time()}
    with _lock:
        _data.setdefault("subscriptions", {})[str(int(user_id))] = rec
        _save()
    return dict(rec)


def deactivate_subscription(user_id: int) -> dict:
    """To'liq faolsizlantirish: qolgan muddat 0 bo'ladi."""
    rec = {"status": "inactive", "started_at": 0, "expires_at": 0,
           "remaining_seconds": 0, "updated_at": time.time()}
    with _lock:
        _data.setdefault("subscriptions", {})[str(int(user_id))] = rec
        _save()
    return dict(rec)


def pause_subscription(user_id: int) -> dict:
    """Pauza: qolgan soniyalarni saqlaydi, muddat yurmaydi."""
    rec = get_subscription(user_id)
    if rec.get("status") != "active":
        return rec
    remaining = max(0, int(float(rec.get("expires_at") or 0) - time.time()))
    rec.update(status="paused", expires_at=0, remaining_seconds=remaining, updated_at=time.time())
    with _lock:
        _data.setdefault("subscriptions", {})[str(int(user_id))] = rec
        _save()
    return dict(rec)


def resume_subscription(user_id: int) -> dict:
    """Pauzadagi obunani saqlangan muddatdan davom ettiradi."""
    rec = get_subscription(user_id)
    if rec.get("status") != "paused" or int(rec.get("remaining_seconds") or 0) <= 0:
        return rec
    remaining = int(rec["remaining_seconds"])
    rec.update(status="active", expires_at=time.time() + remaining, updated_at=time.time())
    with _lock:
        _data.setdefault("subscriptions", {})[str(int(user_id))] = rec
        _save()
    return dict(rec)


def subscription_days_left(user_id: int) -> int:
    rec = get_subscription(user_id)
    if rec.get("status") == "active":
        seconds = max(0, float(rec.get("expires_at") or 0) - time.time())
    elif rec.get("status") == "paused":
        seconds = max(0, int(rec.get("remaining_seconds") or 0))
    else:
        seconds = 0
    return int((seconds + 86399) // 86400)
