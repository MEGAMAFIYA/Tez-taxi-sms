"""
Sozlamalar (lite versiya): faqat /developer > Reklama / Guruh / RENDER hamda
UptimeRobot (health server) uchun kerakli qiymatlar.

Hammasi .env fayldan yoki Render > Environment Variables'dan o'qiladi:
  TELEGRAM_TOKEN, ADMIN_IDS                       — bot va adminlar
  RENDER_API_KEY[2,3...]                          — /developer > RENDER
  TG_API_ID, TG_API_HASH, TG_SESSION[_2,_3...]    — reklama / guruh (Telethon akkaunt)
  UPSTASH_* | DATABASE_URL | GITHUB_TOKEN+REPO    — doimiy saqlash (ixtiyoriy, lekin tavsiya etiladi)
"""

import json
import logging
import os
import base64
import re
import threading
import atexit
import time
import uuid
from contextlib import contextmanager
import httpx
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")

# Botning ochiq manzili (UptimeRobot shu URL ni tekshiradi) — ixtiyoriy, faqat ma'lumot uchun.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

# Bot username (get_me() ishlamay qolsa zaxira sifatida ishlatiladi).
BOT_USERNAME_FALLBACK = os.getenv("BOT_USERNAME", "Student_ai_uz_bot").lstrip("@")

# ============================================================
# ☁️ RENDER API — /developer > RENDER
# ============================================================
# Render API key Account Settings > API Keys'dan olinadi. Hech qachon
# kodga hardcode qilinmaydi yoki GitHub'ga commit qilinmaydi.
#
# Bir nechta Render hisobini ulash uchun .env (yoki Render Environment
# Variables) ichida ketma-ket raqamlangan kalitlarni qo'ying:
#   RENDER_API_KEY=...      (1-hisob, raqamsiz — orqaga moslik uchun)
#   RENDER_API_KEY2=...     (2-hisob)
#   RENDER_API_KEY3=...     (3-hisob)
#   ...                     (xohlagancha davom ettirish mumkin)
# Har bir kalitga mos ixtiyoriy sozlamalar ham xuddi shu tartibda raqamlanadi:
#   RENDER_OWNER_ID / RENDER_OWNER_ID2 / RENDER_OWNER_ID3 ...
#   RENDER_SERVICE_ID / RENDER_SERVICE_ID2 / RENDER_SERVICE_ID3 ...
#   RENDER_ACCOUNT_NAME / RENDER_ACCOUNT_NAME2 / ... (panelda ko'rinadigan nom)
RENDER_API_KEY = os.getenv("RENDER_API_KEY", "").strip()
# Ixtiyoriy: tea-... workspace ID. Bo'sh bo'lsa /developer > RENDER
# API orqali ko'rinadigan servislarning ownerId qiymatidan avtomatik aniqlaydi.
RENDER_OWNER_ID = os.getenv("RENDER_OWNER_ID", "").strip()
# Ixtiyoriy: standart servisni oldindan tanlash uchun.
RENDER_SERVICE_ID = os.getenv("RENDER_SERVICE_ID", "").strip()
# PDF uchun qancha vaqt ichidagi Render loglari olinadi. Render log retention
# workspace rejasiga bog'liq; API mavjud bo'lgan davr ichidan shu oynani oladi.
RENDER_LOG_PDF_HOURS = max(1, int(os.getenv("RENDER_LOG_PDF_HOURS", "168")))


def _load_render_accounts() -> list[dict[str, str]]:
    """RENDER_API_KEY, RENDER_API_KEY2, RENDER_API_KEY3, ... dan bir nechta
    Render hisobini o'qiydi va har biri uchun mustaqil sozlamalar to'plamini
    qaytaradi. Kalitlar tugagunga qadar (bo'sh qiymat topilguncha) davom
    ettiriladi, shuning uchun xohlagancha hisob qo'shish mumkin.
    """
    accounts: list[dict[str, str]] = []

    if RENDER_API_KEY:
        accounts.append({
            "id": "1",
            "label": os.getenv("RENDER_ACCOUNT_NAME", "").strip() or "Render #1",
            "key": RENDER_API_KEY,
            "owner_id": RENDER_OWNER_ID,
            "service_id": RENDER_SERVICE_ID,
        })

    n = 2
    while True:
        key = os.getenv(f"RENDER_API_KEY{n}", "").strip()
        if not key:
            break
        accounts.append({
            "id": str(n),
            "label": os.getenv(f"RENDER_ACCOUNT_NAME{n}", "").strip() or f"Render #{n}",
            "key": key,
            "owner_id": os.getenv(f"RENDER_OWNER_ID{n}", "").strip(),
            "service_id": os.getenv(f"RENDER_SERVICE_ID{n}", "").strip(),
        })
        n += 1

    return accounts


# Ulangan barcha Render hisoblari ro'yxati (har biri {id, label, key, owner_id,
# service_id}). Bo'sh bo'lishi ham mumkin — /developer > RENDER shuni tekshiradi.
RENDER_ACCOUNTS: list[dict[str, str]] = _load_render_accounts()


def get_render_account(account_id: str) -> dict[str, str] | None:
    """Berilgan id ('1', '2', ...) bo'yicha Render hisobini qaytaradi."""
    account_id = str(account_id)
    for account in RENDER_ACCOUNTS:
        if account["id"] == account_id:
            return account
    return None



# /developer buyrug'iga faqat shu Telegram user_id'larga ruxsat beriladi.
# .env da: ADMIN_IDS=123456789,987654321 (vergul bilan, bo'sh joysiz ham bo'ladi)
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip()
}


# Render'da yangi deploy ishga tushayotgan paytda eski instance bir necha soniya
# hali getUpdates qilayotgan bo'lishi mumkin. PTB bootstrapping bosqichida qayta
# urinish shu qisqa overlap sababli keladigan Telegram Conflict'ni yumshatadi.
try:
    POLLING_BOOTSTRAP_RETRIES = max(0, int(os.getenv("POLLING_BOOTSTRAP_RETRIES", "10")))
except (TypeError, ValueError):
    POLLING_BOOTSTRAP_RETRIES = 10

# ============================================================
# 👤 Telegram akkaunt(lar) — Telethon StringSession (reklama + guruh)
# ============================================================
TG_API_ID = os.getenv("TELEGRAM_API_ID", os.getenv("TG_API_ID", ""))
TG_API_HASH = os.getenv("TELEGRAM_API_HASH", os.getenv("TG_API_HASH", ""))
TG_SESSION = os.getenv("TELEGRAM_SESSION", os.getenv("TG_SESSION", ""))

# Obunachilar uchun alohida Telegram akkauntlar. OBUNA1=Telegram user ID,
# TELEGRAM_API_ID1 / TELEGRAM_API_HASH1 / TELEGRAM_SESSION1 shu egaga tegishli.
def _load_subscriber_accounts() -> dict[int, dict[str, str]]:
    result = {}
    pattern = re.compile(r"^OBUNA(\d+)$")
    for key, value in os.environ.items():
        match = pattern.match(key)
        if not match or not (value or "").strip():
            continue
        n = int(match.group(1))
        if n < 1:
            continue
        uid = (value or "").strip()
        try:
            uid = str(int(uid))
        except ValueError:
            logger.error("ENV %s noto'g'ri: Telegram user ID butun son bo'lishi kerak", key)
            continue
        api_id = os.getenv(f"TELEGRAM_API_ID{n}", "").strip()
        api_hash = os.getenv(f"TELEGRAM_API_HASH{n}", "").strip()
        session = os.getenv(f"TELEGRAM_SESSION{n}", "").strip()
        if not (api_id and api_hash and session):
            logger.warning("OBUNA%s (%s) uchun API_ID/API_HASH/SESSION to'liq emas", n, uid)
            continue
        if int(uid) in ADMIN_IDS:
            logger.warning("OBUNA%s admin ID bilan to'qnashdi; subscriber sifatida ro'yxatga olinmadi", n)
            continue
        result[int(uid)] = {"number": n, "api_id": api_id, "api_hash": api_hash,
                            "session": session, "client_idx": 1000 + n}
    return result

SUBSCRIBER_ACCOUNTS = _load_subscriber_accounts()
SUBSCRIBER_IDS = set(SUBSCRIBER_ACCOUNTS)

def subscriber_for_user(user_id: int):
    return SUBSCRIBER_ACCOUNTS.get(int(user_id))


def _collect_extra_tg_accounts() -> dict:
    """Qo'shimcha Telegram akkauntlar (2, 3, 4, ...): TG_SESSION_2, TG_SESSION_3 ...

    Har bir raqamli akkaunt uchun:
      TG_SESSION_<N>   (yoki TG_SESSION<N>, TELEGRAM_SESSION_<N>) — majburiy
      TG_API_ID_<N>, TG_API_HASH_<N> — ixtiyoriy; berilmasa 1-akkauntnikidan (TG_API_ID/TG_API_HASH)
          foydalaniladi (bitta my.telegram.org ilovasi bilan ko'p akkaunt ulash mumkin).
    Qaytaradi: {N: {"api_id": str, "api_hash": str, "session": str}}
    """
    import re
    pat = re.compile(r"^(?:TG|TELEGRAM)_SESSION_?(\d+)$")
    found = {}
    for key, value in os.environ.items():
        m = pat.match(key)
        if not m or not (value or "").strip():
            continue
        n = int(m.group(1))
        if n >= 2:
            found[n] = value.strip()
    extra = {}
    for n in sorted(found):
        def _env(*names):
            for name in names:
                v = os.getenv(name, "").strip()
                if v:
                    return v
            return ""
        extra[n] = {
            "session": found[n],
            "api_id": _env(f"TG_API_ID_{n}", f"TG_API_ID{n}", f"TELEGRAM_API_ID_{n}", f"TELEGRAM_API_ID{n}"),
            "api_hash": _env(f"TG_API_HASH_{n}", f"TG_API_HASH{n}", f"TELEGRAM_API_HASH_{n}", f"TELEGRAM_API_HASH{n}"),
        }
    return extra


# 2-, 3-, ... akkauntlar (1-akkaunt — yuqoridagi TG_API_ID/TG_API_HASH/TG_SESSION).
TG_EXTRA_ACCOUNTS = _collect_extra_tg_accounts()


# ============================================================
# 💾 DOIMIY SAQLASH: Upstash -> Neon (Postgres) -> GitHub -> mahalliy fayl
# ============================================================
UPSTASH_REDIS_REST_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
USE_UPSTASH = bool(UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN)
_UPSTASH_KEY = "student_ai_runtime_config"

# ------------------------------------------------------------
# IKKINCHI VARIANT (Upstash sozlanmasa): GitHub repo'ga avtomatik yozish.
# GITHUB_TOKEN (repo yozish huquqiga ega "Fine-grained" yoki "classic"
# personal access token) va GITHUB_REPO ("username/repo" ko'rinishida)
# .env/Render Environment'da sozlansa, /developer orqali qilingan HAR BIR
# o'zgarish (kalit qo'shish, model o'zgartirish va h.k.) avtomatik ravishda
# shu GitHub repo'siga (GitHub Contents API orqali) COMMIT qilinadi —
# shuning uchun Render qayta deploy qilinganda ham (git repodan qaytadan
# tiklanganda ham) o'zgarishlar YO'QOLMAYDI, chunki ular endi repo'ning
# o'zida saqlanadi.
#
#   GITHUB_TOKEN=ghp_xxxxxxxxxxxx      (Settings > Developer settings >
#                                        Personal access tokens; "repo" yoki
#                                        "Contents: Read and write" huquqi bilan)
#   GITHUB_REPO=foydalanuvchi/repo-nomi
#   GITHUB_BRANCH=main                  (ixtiyoriy, standart "main")
#
# MUHIM: bu usul HAR BIR o'zgarishda repo'ga bitta commit qo'shadi — agar
# kalitlar juda tez-tez o'zgartirilsa, commit tarixi tez to'lishi mumkin
# (zararsiz, lekin bilib qo'ying). Ustuvorlik tartibi: Upstash sozlangan
# bo'lsa — Upstash, aks holda GitHub sozlangan bo'lsa — GitHub, aks holda
# oxirgi chora — mahalliy fayl (Render'da bu FAQAT joriy deploy davomida
# ishlaydi, qayta deployda o'chadi).
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip().strip("/")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip()
USE_GITHUB = bool(GITHUB_TOKEN and GITHUB_REPO)
# Ma'lumot fayllari GitHub repo ichida shu papkada saqlanadi (kod fayllari
# bilan aralashmasligi uchun) — repo'da avtomatik yaratiladi, qo'lda papka
# ochish shart emas.
GITHUB_DATA_DIR = os.getenv("GITHUB_DATA_DIR", "bot_data").strip().strip("/")

# ------------------------------------------------------------
# UCHINCHI VARIANT: Neon (yoki istalgan boshqa) Postgres — HAQIQIY database.
# https://neon.tech da bepul loyiha yarating -> "Connection string" ni
# nusxalang -> Render Environment'ga DATABASE_URL (yoki NEON_DATABASE_URL)
# nomi bilan qo'ying. Kod BIRINCHI ishlatilganda avtomatik ravishda kerakli
# jadvalni ("student_ai_kv") o'zi yaratadi — qo'lda SQL yozish shart emas.
#
#   DATABASE_URL=postgresql://user:pass@ep-xxxx.neon.tech/dbname?sslmode=require
#
# (Ko'p hostinglar, jumladan Render'ning o'z Postgres qo'shimchasi ham, shu
# DATABASE_URL nomini avtomatik beradi — shuning uchun ikkala nom ham
# qo'llab-quvvatlanadi.)
NEON_DATABASE_URL = os.getenv("DATABASE_URL", "") or os.getenv("NEON_DATABASE_URL", "")
USE_NEON = bool(NEON_DATABASE_URL)
_neon_table_ready = False



_neon_conn = None
_neon_conn_lock = threading.RLock()


def _neon_connect():
    """Yangi Postgres ulanishi ochadi (autocommit, TCP keepalive bilan).
    psycopg2 o'rnatilmagan yoki ulanib bo'lmasa — None qaytaradi."""
    try:
        import psycopg2
    except ImportError:
        logger.error(
            "❌ DATABASE_URL sozlangan, lekin 'psycopg2-binary' o'rnatilmagan! "
            "requirements.txt faylida borligini va Render qayta deploy qilinganini tekshiring."
        )
        return None
    try:
        conn = psycopg2.connect(
            NEON_DATABASE_URL,
            connect_timeout=8,
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
            options="-c statement_timeout=15000",
        )
        conn.autocommit = True   # ochiq (idle-in-transaction) tranzaksiya qolmasin
        return conn
    except Exception as e:
        logger.error(f"❌ Neon/Postgres'ga ulanib bo'lmadi: {type(e).__name__}: {e}")
        return None


def _neon_run(fn):
    """`fn(conn)` ni BITTA umumiy (qayta ishlatiladigan) ulanishda bajaradi.

    Avval har chaqiriqda yangi TCP+TLS ulanish ochilardi (Render -> Neon,
    har safar yuzlab ms, Neon "uxlab qolgan" bo'lsa soniyalar) — endi ulanish
    qayta ishlatiladi, uzilgan bo'lsa (Neon 5 daqiqa bo'sh turib uxlaganda
    yoki tarmoq uzilganda) bir marta avtomatik qayta ulanadi.
    Qaytaradi: (muvaffaqiyatli_mi, natija)."""
    global _neon_conn
    try:
        import psycopg2
        conn_errors = (psycopg2.OperationalError, psycopg2.InterfaceError)
    except ImportError:
        _neon_connect()  # xatoni logga yozadi
        return False, None
    with _neon_conn_lock:
        for attempt in (1, 2):
            if _neon_conn is None or getattr(_neon_conn, "closed", 1):
                _neon_conn = _neon_connect()
                if _neon_conn is None:
                    return False, None
            try:
                return True, fn(_neon_conn)
            except conn_errors as e:
                logger.warning(f"Neon ulanishi uzilgan ({type(e).__name__}) — qayta ulanilmoqda (urinish {attempt}/2).")
                try:
                    _neon_conn.close()
                except Exception:
                    pass
                _neon_conn = None
        return False, None


def _neon_ensure_table(conn) -> None:
    global _neon_table_ready
    if _neon_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS student_ai_kv ("
            "  key TEXT PRIMARY KEY,"
            "  value TEXT NOT NULL,"
            "  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"
            ")"
        )
    _neon_table_ready = True


def _neon_get(key: str) -> str | None:
    def _do(conn):
        _neon_ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM student_ai_kv WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else None
    try:
        ok, val = _neon_run(_do)
    except Exception as e:
        logger.error(f"❌ Neon/Postgres'dan '{key}' o'qishda xato: {type(e).__name__}: {e}")
        return None
    return val if ok else None


def _neon_set(key: str, value: str) -> bool:
    def _do(conn):
        _neon_ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO student_ai_kv (key, value, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                (key, value),
            )
        return True
    try:
        ok, _ = _neon_run(_do)
    except Exception as e:
        logger.error(f"❌ Neon/Postgres'ga '{key}' yozishda xato: {type(e).__name__}: {e}")
        return False
    return ok


def _upstash_request(command: list) -> dict | None:
    """Upstash Redis REST API'ga bitta buyruq yuboradi (masalan
    ["GET", key] yoki ["SET", key, value]). Xato bo'lsa None qaytaradi —
    chaqiruvchi kod bunga qarab mahalliy faylga qaytishi mumkin."""
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=command,
            )
            r.raise_for_status()
            return r.json()
    except Exception as e:
        logger.error(f"Upstash Redis so'rovida xato ({command[0] if command else '?'}): {e}")
        return None


def _github_headers() -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_path(filename: str) -> str:
    return f"{GITHUB_DATA_DIR}/{filename}" if GITHUB_DATA_DIR else filename


def _github_contents_url(path: str) -> str:
    return f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"


# GitHub Contents API uchun jarayonlararo (distributed) lease-lock.
# threading.RLock faqat bitta Python process ichida ishlaydi; Render deploy
# overlapida eski va yangi process alohida bo'lgani uchun GitHub'dagi lock
# fayli orqali barcha instance'lar o'zaro navbat kutadi.
_GITHUB_LOCK_ROOT = ".bot_runtime_locks"

def _github_lock_url(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(name))
    return _github_contents_url(f"{_GITHUB_LOCK_ROOT}/{safe}.json")

def _github_lock_read(url: str):
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.get(url, headers=_github_headers(), params={"ref": GITHUB_BRANCH})
        if response.status_code == 404:
            return None, None
        response.raise_for_status()
        item = response.json()
        encoded = item.get("content", "")
        payload = json.loads(base64.b64decode(encoded).decode("utf-8"))
        return item.get("sha"), payload if isinstance(payload, dict) else {}
    except Exception as exc:
        logger.warning("GitHub distributed lock o'qilmadi: %s: %s", type(exc).__name__, exc)
        return None, None

def _github_lock_put(url: str, payload: dict, sha: str | None, message: str) -> bool:
    body = {
        "message": message,
        "content": base64.b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii"),
        "branch": GITHUB_BRANCH,
    }
    if sha:
        body["sha"] = sha
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.put(url, headers=_github_headers(), json=body)
        return response.status_code in (200, 201)
    except Exception as exc:
        logger.warning("GitHub distributed lock yozilmadi: %s: %s", type(exc).__name__, exc)
        return False

def _github_lock_delete(url: str, owner: str) -> None:
    sha, payload = _github_lock_read(url)
    if not sha or not payload or payload.get("owner") != owner:
        return
    try:
        with httpx.Client(timeout=15.0) as client:
            # httpx.Client.delete() ayrim httpx versiyalarida json= parametrini
            # qabul qilmaydi; request() esa DELETE body'ni qo'llab-quvvatlaydi.
            response = client.request(
                "DELETE", url, headers=_github_headers(),
                json={"message": "chore: release bot runtime lock", "sha": sha, "branch": GITHUB_BRANCH},
            )
        if response.status_code not in (200, 204, 404):
            logger.warning("GitHub lock bo'shatilmadi: HTTP %s", response.status_code)
    except Exception as exc:
        logger.warning("GitHub lock bo'shatishda xato: %s: %s", type(exc).__name__, exc)

def _github_lock_renew(url: str, owner: str, lease_seconds: int) -> bool:
    sha, payload = _github_lock_read(url)
    if not sha or not payload or payload.get("owner") != owner:
        return False
    payload["expires_at"] = time.time() + lease_seconds
    return _github_lock_put(url, payload, sha, "chore: renew bot runtime lease")

@contextmanager
def github_distributed_lock(name: str, lease_seconds: int = 120, wait_timeout: int = 180, heartbeat: bool = False):
    """GitHub'da CAS orqali distributed lock. Render'dagi bir nechta process/
    deploy overlapida bir xil resursni faqat bitta instance ishlatishini ta'minlaydi.
    GitHub sozlanmagan lokal muhitda lock talab qilinmaydi (True qaytariladi)."""
    if not USE_GITHUB:
        logger.warning("GITHUB_TOKEN/GITHUB_REPO yo'q: distributed lock o'chirilgan (%s)", name)
        yield True
        return

    url = _github_lock_url(name)
    owner = uuid.uuid4().hex
    deadline = time.monotonic() + max(1, wait_timeout)
    acquired = False
    while time.monotonic() < deadline:
        sha, current = _github_lock_read(url)
        now = time.time()
        if current is None:
            candidate = {"owner": owner, "expires_at": now + lease_seconds, "created_at": now}
            acquired = _github_lock_put(url, candidate, None, f"chore: acquire {name} runtime lock")
        elif float(current.get("expires_at", 0) or 0) <= now:
            candidate = {"owner": owner, "expires_at": now + lease_seconds, "created_at": now}
            acquired = bool(sha) and _github_lock_put(url, candidate, sha, f"chore: take over expired {name} lock")
        if acquired:
            break
        time.sleep(1.5)

    if not acquired:
        logger.error("GitHub distributed lock olinmadi: %s (wait_timeout=%ss)", name, wait_timeout)
        yield False
        return

    stop_heartbeat = threading.Event()
    heartbeat_thread = None
    if heartbeat:
        def _heartbeat_loop():
            interval = max(10, lease_seconds // 3)
            while not stop_heartbeat.wait(interval):
                if not _github_lock_renew(url, owner, lease_seconds):
                    logger.critical("Distributed lock lease yangilanmadi (%s); boshqa instance lockni olishi mumkin", name)
        heartbeat_thread = threading.Thread(target=_heartbeat_loop, name=f"github-lock-{name}", daemon=True)
        heartbeat_thread.start()
    try:
        yield True
    finally:
        stop_heartbeat.set()
        if heartbeat_thread:
            heartbeat_thread.join(timeout=3)
        _github_lock_delete(url, owner)


def _github_get_sha(url: str) -> str | None:
    """Contents API orqali faylning JORIY "sha" qiymatini o'qiydi (PUT
    qilishdan OLDIN chaqiriladi — mavjud faylni yangilash uchun GitHub
    aynan shu "sha"ni talab qiladi, aks holda 409 Conflict qaytaradi).
    Fayl mavjud bo'lmasa (404 — hali yaratilmagan) yoki boshqa xato
    bo'lsa None qaytaradi (chaqiruvchi buni "yangi fayl" deb talqin
    qiladi — 404 uchun bu to'g'ri, boshqa xatolar uchun ham xavfsiz
    tomonga og'ish, chunki keyingi PUT baribir xatoni ko'rsatadi)."""
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(url, headers=_github_headers(), params={"ref": GITHUB_BRANCH})
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json().get("sha")
    except Exception as e:
        logger.error(f"GitHub'dan 'sha' o'qishda xato ({url}): {type(e).__name__}: {e}")
        return None


def _github_put_content_unlocked(path: str, content_bytes: bytes, message: str, max_attempts: int = 3) -> bool:
    """GitHub Contents API orqali BITTA fayl yozadigan YAGONA umumiy
    funksiya — barcha GitHub'ga yozuvchi joylar (`_github_write_file`,
    `github_upload_binary`, `github_write_text_file`) shu orqali ishlaydi,
    409 Conflict xatosi FAQAT shu bitta joyda tuzatiladi.

    Mantiq (fayl mavjud bo'lsa/bo'lmasa ikkalasi uchun ham):
      1. Avval GET bilan faylning JORIY "sha"sini olamiz (mavjud bo'lsa).
      2. PUT so'rovida: fayl mavjud bo'lsa "sha" YUBORILADI (YANGILASH),
         mavjud bo'lmasa "sha" YUBORILMAYDI (YANGI FAYL YARATISH).
      3. Agar GitHub 409 Conflict qaytarsa — bu SHA ESKIRGANI (masalan
         parallel ikkita so'rov bir vaqtda yozganda) degani. Bunday holda
         faylni QAYTA GET qilib YANGI "sha" olamiz va PUT'ni qayta
         urinamiz (`max_attempts` marta, so'nggisida ham 409 bo'lsa xato
         qaytariladi va log yoziladi)."""
    if not USE_GITHUB:
        return False
    url = _github_contents_url(path)
    encoded_content = base64.b64encode(content_bytes).decode("ascii")

    import random
    import time
    effective_attempts = max(6, max_attempts)
    for attempt in range(1, effective_attempts + 1):
        sha = _github_get_sha(url)
        body = {
            "message": message,
            "content": encoded_content,
            "branch": GITHUB_BRANCH,
        }
        if sha:
            body["sha"] = sha
        try:
            with httpx.Client(timeout=30.0) as client:
                r = client.put(url, headers=_github_headers(), json=body)
            if r.status_code == 409:
                delay = min(0.25 * (2 ** min(attempt - 1, 4)), 4.0) + random.uniform(0.05, 0.25)
                logger.warning(
                    f"⚠️ GitHub 409 Conflict ('{path}') — SHA eskirgan yoki parallel yozuv bor. "
                    f"Yangi SHA olinib {delay:.2f}s dan keyin qayta uriniladi "
                    f"({attempt}/{effective_attempts})..."
                )
                time.sleep(delay)
                continue
            r.raise_for_status()
            return True
        except httpx.HTTPStatusError as e:
            logger.error(
                f"❌ GitHub'ga '{path}' yozishda xato: {e.response.status_code} "
                f"{e.response.text[:300]}"
            )
            return False
        except Exception as e:
            logger.error(f"❌ GitHub'ga '{path}' yozishda kutilmagan xato: {type(e).__name__}: {e}")
            return False

    logger.error(
        f"❌ GitHub'ga '{path}' yozib bo'lmadi — {effective_attempts} urinishdan keyin ham "
        "409 Conflict davom etmoqda (SHA doimo eskirib qolmoqda, ehtimol bir nechta "
        "so'rov juda tez-tez yozmoqda)."
    )
    return False


# Bir xil JSON faylga parallel PUT so‘rovlari yuborilsa GitHub eski SHA sabab
# 409 Conflict qaytaradi. Bitta Render processida har bir path yozuvini ketma-ket qilamiz.
_GITHUB_WRITE_LOCKS = {}
_GITHUB_WRITE_LOCKS_GUARD = threading.Lock()

def _github_put_content(path: str, content_bytes: bytes, message: str, max_attempts: int = 3) -> bool:
    with _GITHUB_WRITE_LOCKS_GUARD:
        lock = _GITHUB_WRITE_LOCKS.setdefault(path, threading.RLock())
    with lock:
        # Global lock branch ref update'larining ham parallel ketishini oldini oladi;
        # per-path thread lock esa shu processdagi read-modify-write tartibini saqlaydi.
        with github_distributed_lock("github_contents_writes", lease_seconds=180, wait_timeout=240) as acquired:
            if not acquired:
                logger.error("GitHub write lock olinmadi; '%s' saqlanmadi", path)
                return False
            return _github_put_content_unlocked(path, content_bytes, message, max_attempts)


def _github_read_file(filename: str) -> str | None:
    """GitHub Contents API orqali repo'dagi faylni o'qiydi. Fayl mavjud
    bo'lmasa (404 — birinchi marta ishga tushirilyapti) yoki xato bo'lsa
    None qaytaradi."""
    url = _github_contents_url(_github_path(filename))
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(url, headers=_github_headers(), params={"ref": GITHUB_BRANCH})
            if r.status_code == 404:
                logger.info(f"GitHub'da '{filename}' hali mavjud emas (birinchi marta ishga tushirilyapti).")
                return None
            r.raise_for_status()
            data = r.json()
            return base64.b64decode(data["content"]).decode("utf-8")
    except Exception as e:
        logger.error(f"GitHub'dan '{filename}' o'qishda xato: {type(e).__name__}: {e}")
        return None


def _github_write_file(filename: str, content: str, message: str) -> bool:
    """GitHub Contents API orqali repo'ga fayl yozadi (mavjud bo'lsa
    YANGILAYDI, aks holda YARATADI) — bitta YANGI COMMIT sifatida.
    409 Conflict kelsa `_github_put_content` avtomatik qayta urinadi
    (qarang: yuqoridagi funksiya izohi)."""
    return _github_put_content(_github_path(filename), content.encode("utf-8"), message)


def persist_read(local_filename: str, upstash_key: str) -> tuple[str | None, str]:
    """Umumiy o'qish funksiyasi — config.py (AI sozlamalari) VA storage.py
    (fayllar tarixi/statistika/eslatmalar) shu orqali ishlaydi. Ustuvorlik:
    Upstash -> Neon (Postgres) -> GitHub -> mahalliy fayl. Qaytaradi:
    (xom matn yoki None, manba nomi)."""
    if USE_UPSTASH:
        resp = _upstash_request(["GET", upstash_key])
        if resp is not None and resp.get("result"):
            return resp["result"], "Upstash Redis"
        if resp is None:
            logger.error(f"Upstash Redis'ga ulanib bo'lmadi ('{local_filename}') — boshqa manbaga o'tilmoqda.")
        else:
            logger.info(f"Upstash Redis'da hali '{local_filename}' uchun ma'lumot yo'q.")

    if USE_NEON:
        raw = _neon_get(upstash_key)
        if raw:
            return raw, "Neon (Postgres)"
        logger.info(f"Neon/Postgres'da hali '{local_filename}' uchun ma'lumot yo'q (yoki ulanish xatosi — yuqoridagi logga qarang).")

    if USE_GITHUB:
        raw = _github_read_file(local_filename)
        if raw:
            return raw, f"GitHub ({GITHUB_REPO})"

    local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), local_filename)
    if os.path.exists(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f:
                return f.read(), "mahalliy fayl"
        except Exception as e:
            logger.error(f"'{local_filename}' mahalliy fayldan o'qishda xato: {e}")
    return None, ""


def persist_write(local_filename: str, upstash_key: str, raw: str, commit_message: str = "") -> bool:
    """Umumiy yozish funksiyasi — xuddi shu ustuvorlik bilan (Upstash ->
    Neon -> GitHub -> mahalliy fayl) ma'lumotni saqlaydi."""
    if USE_UPSTASH:
        resp = _upstash_request(["SET", upstash_key, raw])
        if resp is None or resp.get("result") != "OK":
            logger.error(f"❌ Upstash Redis'ga '{local_filename}' yozib bo'lmadi — o'zgarish DOIMIY saqlanmagan bo'lishi mumkin!")
            return False
        return True

    if USE_NEON:
        ok = _neon_set(upstash_key, raw)
        if ok:
            logger.info(f"✅ '{local_filename}' Neon/Postgres'ga muvaffaqiyatli yozildi.")
        else:
            logger.error(f"❌ '{local_filename}' Neon/Postgres'ga yozilmadi — o'zgarish DOIMIY saqlanmagan bo'lishi mumkin! Mahalliy faylga zaxira sifatida yozib qo'yiladi.")
            _write_local_fallback(local_filename, raw)
        return bool(ok)

    if USE_GITHUB:
        ok = _github_write_file(local_filename, raw, commit_message or f"Auto-update {local_filename}")
        if ok:
            logger.info(f"✅ '{local_filename}' GitHub repo'ga ({GITHUB_REPO}, branch={GITHUB_BRANCH}) muvaffaqiyatli yozildi.")
        else:
            logger.error(f"❌ '{local_filename}' GitHub'ga yozilmadi — o'zgarish DOIMIY saqlanmagan bo'lishi mumkin! Mahalliy faylga zaxira sifatida yozib qo'yiladi.")
            _write_local_fallback(local_filename, raw)
        return bool(ok)

    _write_local_fallback(local_filename, raw)
    return False


# ------------------------------------------------------------
# ⏱ Kechiktirilgan (debounce) yozish — tez-tez o'zgaradigan holat uchun
# (o'yin xonalari, statistika). Muammo: har bir yurish/signal/xabarda BUTUN
# JSON sinxron ravishda tashqi bazaga yozilar, bu vaqt davomida global lock
# ushlab turilar va barcha polling so'rovlari (har 180-650 ms) navbatda
# qotib qolardi. Endi `persist_write_deferred` faqat "iflos" deb belgilaydi;
# alohida fon thread'i bir necha yozuvni BITTAGA birlashtirib (coalesce),
# lock OLDIDA emas, tashqarisida yozadi. Chiqishda (SIGTERM/deploy) `atexit`
# oxirgi holatni yozib ketadi. Pul/to'lov ma'lumotlari (wallet, pro obuna)
# bunga O'TMAYDI — ular oldingidek darhol (write-through) yoziladi.
# PERSIST_DEFERRED=0 qo'yilsa — hamma narsa oldingidek sinxron.
# ------------------------------------------------------------
PERSIST_DEFERRED = os.getenv("PERSIST_DEFERRED", "1").strip() not in ("0", "false", "no")
PERSIST_DEBOUNCE_SEC = float(os.getenv("PERSIST_DEBOUNCE_SEC", "1.5") or 1.5)
if USE_GITHUB and not USE_UPSTASH and not USE_NEON:
    # GitHub'ga har yozuv = bitta commit; tez-tez commit qilmaslik uchun.
    PERSIST_DEBOUNCE_SEC = max(PERSIST_DEBOUNCE_SEC, 15.0)

_deferred: dict = {}              # upstash_key -> (local_filename, supplier, commit_message)
_deferred_cv = threading.Condition()
_deferred_busy = False
_deferred_thread = None


def _deferred_worker() -> None:
    global _deferred_busy
    while True:
        with _deferred_cv:
            while not _deferred:
                _deferred_cv.wait()
        # Debounce: shu oraliqda kelgan boshqa o'zgarishlar ham bitta yozuvga qo'shiladi.
        time.sleep(PERSIST_DEBOUNCE_SEC)
        with _deferred_cv:
            if not _deferred:      # flush_deferred() allaqachon yozib yuborgan
                continue
            batch = dict(_deferred)
            _deferred.clear()
            _deferred_busy = True
        try:
            _flush_batch(batch)
        finally:
            with _deferred_cv:
                _deferred_busy = False
                _deferred_cv.notify_all()


def _flush_batch(batch: dict) -> None:
    for key, (local_filename, supplier, commit_message) in batch.items():
        try:
            raw = supplier()   # supplier o'z lock'i ostida JSON'ni tayyorlaydi (tarmoqsiz, ms)
            persist_write(local_filename, key, raw, commit_message=commit_message)
        except Exception as e:
            logger.error(f"❌ Kechiktirilgan yozuv xatosi ('{local_filename}'): {type(e).__name__}: {e}")


def persist_write_deferred(local_filename: str, upstash_key: str, supplier, commit_message: str = "") -> None:
    """`supplier()` -> JSON matn qaytaradigan funksiya (o'z lock'i ostida).
    Chaqiruvchini bloklamaydi; bir kalit uchun ketma-ket chaqiruvlar birlashtiriladi."""
    global _deferred_thread
    if not PERSIST_DEFERRED:
        persist_write(local_filename, upstash_key, supplier(), commit_message=commit_message)
        return
    with _deferred_cv:
        _deferred[upstash_key] = (local_filename, supplier, commit_message)
        if _deferred_thread is None or not _deferred_thread.is_alive():
            _deferred_thread = threading.Thread(target=_deferred_worker, name="persist-writer", daemon=True)
            _deferred_thread.start()
        _deferred_cv.notify_all()


def flush_deferred(timeout: float = 15.0) -> bool:
    """Kutilayotgan barcha yozuvlarni DARHOL yozadi (chiqishda / testlarda)."""
    deadline = time.monotonic() + timeout
    with _deferred_cv:
        batch = dict(_deferred)
        _deferred.clear()
    if batch:
        _flush_batch(batch)
    with _deferred_cv:
        while _deferred_busy and time.monotonic() < deadline:
            _deferred_cv.wait(timeout=0.2)
        return not _deferred and not _deferred_busy


atexit.register(flush_deferred)


def _write_local_fallback(local_filename: str, raw: str) -> None:
    local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), local_filename)
    try:
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(raw)
    except Exception as e:
        logger.error(f"'{local_filename}' mahalliy faylga yozishda xato: {e}")

