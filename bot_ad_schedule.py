"""
🕒 BOT reklamasi jadvali — sof (Telegram/IO'siz) yordamchilar.

Bu modul faqat hisob-kitob qiladi (shuning uchun oson testlanadi):
  • vaqt oralig'ini ("12:30 - 14:30") o'qish va 24 soatlik formatda tekshirish;
  • yarim tundan o'tadigan oraliq (22:00–02:00) ni to'g'ri hisoblash;
  • yuborish oralig'ini (soniya) o'qish va tekshirish;
  • "hozir nima qilish kerak" qarori: send / wait / outside / gated.

Vaqt zonasi: Asia/Tashkent (UTC+5, yozgi vaqt yo'q). Serverda tzdata bo'lmasa, aynan shu
siljish bilan qat'iy zonaga o'tiladi, shuning uchun jadval hech qachon noto'g'ri zonada ishlamaydi.
"""

import re
from datetime import datetime, timedelta, timezone

TZ_NAME = "Asia/Tashkent"

MIN_INTERVAL_SEC = 1
MAX_INTERVAL_SEC = 24 * 60 * 60
GATE_POLL_SEC = 5.0       # obuna reklamasi faol paytda — qanchada bir tekshiriladi
MAX_SLEEP_SEC = 300.0     # uzoq kutishlar ham shu qadar bo'laklanadi (soat siljishi/o'zgarishlar uchun)
_EPS = 0.05               # chegaradan "sal o'tib" uyg'onish (aniq chegarada ikkilanmaslik uchun)

try:  # pragma: no cover - muhitga bog'liq
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(TZ_NAME)
except Exception:  # tzdata yo'q
    _TZ = timezone(timedelta(hours=5), TZ_NAME)


def now_local(ts: float | None = None) -> datetime:
    """Toshkent vaqtidagi hozirgi (yoki berilgan epoch) vaqt."""
    if ts is None:
        return datetime.now(_TZ)
    return datetime.fromtimestamp(ts, _TZ)


def format_ts(ts: float | None) -> str:
    """Epoch -> 'YYYY-MM-DD HH:MM:SS' (Toshkent). Bo'sh/0 bo'lsa — 'hali yuborilmagan'."""
    if not ts:
        return "hali yuborilmagan"
    return now_local(float(ts)).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------
# Vaqt (HH:MM)
# ------------------------------------------------------------

_HHMM_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")
_WINDOW_RE = re.compile(r"^\s*(\d{1,2}[:.]\d{2})\s*(?:-|–|—|dan|to)\s*(\d{1,2}[:.]\d{2})\s*(?:gacha)?\s*$", re.I)


def parse_hhmm(raw: str) -> str | None:
    """'9:05' / '09.05' / '12:30' -> '09:05' (24 soatlik). Noto'g'ri bo'lsa None (24:00, 12:60, 'abc')."""
    m = _HHMM_RE.match((raw or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return f"{h:02d}:{mi:02d}"


def parse_window(raw: str) -> tuple[str, str] | None:
    """'12:30 - 14:30' -> ('12:30', '14:30'). Boshlanish == tugash (0 uzunlik) yoki noto'g'ri vaqt -> None."""
    m = _WINDOW_RE.match(raw or "")
    if not m:
        return None
    start, end = parse_hhmm(m.group(1)), parse_hhmm(m.group(2))
    if not start or not end or start == end:
        return None
    return start, end


def _sec_of_day(hhmm: str) -> int:
    return int(hhmm[:2]) * 3600 + int(hhmm[3:5]) * 60


def _now_sec_of_day(now_dt: datetime) -> float:
    return now_dt.hour * 3600 + now_dt.minute * 60 + now_dt.second + now_dt.microsecond / 1e6


def valid_window(start, end) -> bool:
    if not isinstance(start, str) or not isinstance(end, str):
        return False
    return parse_hhmm(start) == start and parse_hhmm(end) == end and start != end


def in_window(start: str, end: str, now_dt: datetime) -> bool:
    """Hozir [start, end) oralig'idami. start > end bo'lsa oraliq yarim tundan o'tadi (22:00–02:00)."""
    s, e, t = _sec_of_day(start), _sec_of_day(end), _now_sec_of_day(now_dt)
    if s == e:
        return False
    if s < e:
        return s <= t < e
    return t >= s or t < e


def seconds_to_boundary(start: str, end: str, now_dt: datetime) -> float:
    """Holat (ichkarida/tashqarida) o'zgarishigacha soniyalar: ichkarida — tugashgacha, tashqarida — boshlanishgacha."""
    t = _now_sec_of_day(now_dt)
    target = _sec_of_day(end) if in_window(start, end, now_dt) else _sec_of_day(start)
    delta = (target - t) % 86400
    return delta if delta > 0 else 86400.0


def window_label(start: str, end: str) -> str:
    return f"{start}–{end}" + (" (yarim tundan o'tadi)" if _sec_of_day(start) > _sec_of_day(end) else "")


# ------------------------------------------------------------
# Interval (soniya)
# ------------------------------------------------------------

_UNIT_SEC = {
    **dict.fromkeys(("soat", "h"), 3600),
    **dict.fromkeys(("daqiqa", "daq", "minut", "min", "m"), 60),
    **dict.fromkeys(("soniya", "sekund", "sek", "sec", "s"), 1),
}
_PART = r"(\d{1,6})\s*(" + "|".join(sorted(_UNIT_SEC, key=len, reverse=True)) + r")(?![a-z])"
_PART_RE = re.compile(_PART, re.I)
_PARTS_RE = re.compile(rf"(?:{_PART}\s*)+", re.I)


def parse_interval(raw: str) -> int | None:
    """'60' / '60 sek' -> 60; '2m' -> 120; '2 soat' -> 7200; '1 daq 30 sek' -> 90.
    0, manfiy, juda katta yoki tushunarsiz matn -> None."""
    text = (raw or "").strip()
    if re.fullmatch(r"\d{1,6}", text):
        seconds = int(text)
    elif _PARTS_RE.fullmatch(text):
        seconds = sum(int(n) * _UNIT_SEC[u.lower()] for n, u in _PART_RE.findall(text))
    else:
        return None
    return seconds if MIN_INTERVAL_SEC <= seconds <= MAX_INTERVAL_SEC else None


def interval_label(seconds: int) -> str:
    seconds = int(seconds)
    if seconds % 3600 == 0:
        return f"har {seconds // 3600} soatda"
    if seconds % 60 == 0 and seconds >= 120:
        return f"har {seconds // 60} daqiqada"
    return f"har {seconds} soniyada"


# ------------------------------------------------------------
# Qaror
# ------------------------------------------------------------

def decide(ad: dict, now_ts: float, gated: bool, not_before: float = 0.0) -> tuple[str, float]:
    """Reklama hozir nima qilishi kerak.

    Qaytaradi (harakat, kutish soniyasi):
      ("outside", s) — faollashish oynasidan tashqarida; s soniyadan keyin oyna boshlanadi;
      ("gated", s)   — oyna ichida, lekin obunaning oddiy reklamasi faol (pauza); s soniyadan keyin qayta tekshiriladi;
      ("wait", s)    — oyna ichida, keyingi yuborishgacha s soniya (oyna tugashidan oshmaydi);
      ("send", 0)    — hozir yuborish kerak.

    Yuborish oralig'i `last_sent_ts + interval_sec` bo'yicha hisoblanadi, shuning uchun pauza/oynadan tashqari
    vaqtdan keyin jadval buzilmaydi: oraliq o'tgan bo'lsa BIR marta yuboriladi (qo'shimcha "qarz" yuborishlar yo'q).
    `not_before` — FloodWait / qayta ishga tushish / xatodan keyingi eng erta ruxsat etilgan vaqt."""
    start, end = ad["start"], ad["end"]
    now_dt = now_local(now_ts)
    to_boundary = seconds_to_boundary(start, end, now_dt) + _EPS
    if not in_window(start, end, now_dt):
        return "outside", min(to_boundary, MAX_SLEEP_SEC)
    if gated:
        return "gated", GATE_POLL_SEC
    interval = max(MIN_INTERVAL_SEC, int(ad.get("interval_sec") or MIN_INTERVAL_SEC))
    due = max(float(ad.get("last_sent_ts") or 0.0) + interval, float(not_before or 0.0))
    remaining = due - now_ts
    if remaining <= 0:
        return "send", 0.0
    return "wait", min(remaining, to_boundary, MAX_SLEEP_SEC)
