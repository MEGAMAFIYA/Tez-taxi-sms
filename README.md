# Student AI — lite

Faqat: /developer > 📢 Reklama, 👥 Guruh, ☁️ RENDER + UptimeRobot uchun health-server.

## Render
1. GitHub'ga yuklang. Render > New > Web Service, Python.
2. Build: `pip install -r requirements.txt`  Start: `python bot.py`
3. Environment'ga `.env.example` dagi qiymatlarni kiriting.
4. BotFather > Bot Settings > Inline Mode = ON (reklama uchun shart).

## UptimeRobot
Monitor turi HTTP(s), URL: `https://<servis>.onrender.com/health`, interval 5 daqiqa.
(HEAD ham, GET ham 200 qaytaradi.)

## Boshqarish
Telegramda `/developer` (faqat ADMIN_IDS).

## Test
`python -m unittest discover tests`


## Obunachilar uchun alohida reklama akkauntlari

Bot egasi/adminlar `ADMIN_IDS` orqali belgilanadi. Ular `/developer` orqali barcha mavjud boshqaruv funksiyalaridan foydalanadi va reklama yuborishda asosiy `TELEGRAM_SESSION` ishlatiladi.

Har bir obunachi uchun alohida ENV juftligi kiriting (raqamlar 1 dan boshlanadi):

```env
ADMIN_IDS=123456789,987654321
TELEGRAM_API_ID=123456
TELEGRAM_API_HASH=admin_api_hash
TELEGRAM_SESSION=admin_string_session

OBUNA1=8265468282
TELEGRAM_API_ID1=111111
TELEGRAM_API_HASH1=subscriber1_api_hash
TELEGRAM_SESSION1=subscriber1_string_session

OBUNA2=123123123
TELEGRAM_API_ID2=222222
TELEGRAM_API_HASH2=subscriber2_api_hash
TELEGRAM_SESSION2=subscriber2_string_session
```

`OBUNA1` qiymati obunachining Telegram user ID raqami bo'lishi shart. Har bir obunachi uchun `API_ID`, `API_HASH` va `SESSION` uchalasi ham to'liq kiritiladi. Obunachining Telethon sessiyasidagi `get_me().id` qiymati `OBUNA(n)` bilan aynan mos kelishi tekshiriladi; mos kelmasa xizmat ochilmaydi.

Obunachilar botda faqat `/reklama` buyrug'ini oladi. Ularning reklamasi faqat o'z akkaunti bilan yuboriladi va ular faqat o'z reklamalarini ko'rishi/boshqarishi mumkin. `/developer` va boshqa admin bo'limlariga kirish berilmaydi. Adminlar barcha reklamalarni ko'radi va boshqaradi. Eski saqlangan reklamalarda `account_idx` bo'lmasa, ular asosiy admin akkauntiga (`TELEGRAM_SESSION`) tegishli deb olinadi.

**Xavfsizlik:** SESSION/API qiymatlarini GitHub'ga yoki chatga yubormang. Ularni faqat Render Environment Variables yoki himoyalangan `.env` ichida saqlang.
