# Student AI — lite

Faqat: /developer > 📢 Reklama, 👥 Guruh, ☁️ RENDER + UptimeRobot health endpointi. Render ichidagi keep-alive ping funksiyasi olib tashlangan.

## Render
1. GitHub'ga yuklang. Render > New > Web Service, Python.
2. Build: `pip install -r requirements.txt`  Start: `python bot.py`
3. Environment'ga `.env.example` dagi qiymatlarni kiriting.
4. BotFather > Bot Settings > Inline Mode = ON (reklama uchun shart).

## UptimeRobot
Monitor turi HTTP(s), URL: `https://<servis>.onrender.com/health`, interval 5 daqiqa.
GET va HEAD qo'llab-quvvatlanadi. Bot ishga tushib Telegram bilan ulanishga tayyor bo'lgach 200;
startup/shutdown vaqtida yoki PTB Application/Telegram updater ishlamayotganida 503 qaytariladi. UptimeRobot alohida servis emas: u aynan botning
Render Web Service manziliga tashqi so'rov yuboradi. Render Free Web Service uxlagan bo'lsa,
kiruvchi HTTP so'rovi uni uyg'otishi mumkin; limit/suspend holatidagi servisni esa monitoring
chetlab o'ta olmaydi. `/developer > RENDER` ichida keep-alive yoqish/o'chirish tugmasi yo'q.

## Boshqarish
Telegramda `/developer` (faqat ADMIN_IDS).

## Test
`python -m unittest discover tests`


## 🤖 BOT reklamasi (`/developer` → 🤖 BOT reklamasi)

Bir nechta mustaqil reklama (soni cheklanmagan). Har biri alohida ID bilan saqlanadi: akkaunt, matn, interval (soniya),
kunlik vaqt oynasi (HH:MM–HH:MM, **Asia/Tashkent**), qo'lda to'xtatish holati, taymer holati, oxirgi yuborilgan vaqt, guruhlar.

- **Yaratish:** akkaunt (dinamik ro'yxat) → matn → interval → faollashish vaqti → guruhlar → tasdiqlash. Tasdiqlangandan keyingina saqlanadi.
- **Boshqarish:** ko'rish, tahrirlash (hammasi yoki alohida maydon), vaqtincha to'xtatish/davom ettirish, o'chirish.
- **Taymer:** oyna boshida avtomatik faollashadi, oxirida nofaollashadi, har kuni takrorlanadi; yarim tundan o'tadigan oraliq (22:00–02:00) ham ishlaydi.
- **Obuna ustuvorligi:** akkaunt OBUNA(n) ga tegishli bo'lib, shu obunaning oddiy 📢 reklamalaridan biri faol bo'lsa, shu akkauntning BOT reklamasi pauza bo'ladi; oddiy reklamalar to'xtagach avtomatik davom etadi (oraliq oxirgi yuborishdan hisoblanadi). Boshqa obunalarga ta'sir qilmaydi.
- **Guruhlar:** avtomatik olinmaydi. Har bir reklamaning o'z ro'yxati bor (Nomi · ID · Ak). Guruh ID/@username/havola bilan yoki akkaunt guruhlaridan tanlab qo'shiladi, ➖ bilan olib tashlanadi. Bu faqat shu Bot reklamasiga ta'sir qiladi, oddiy 📢 reklamalar o'zgarmaydi.
- **Saqlash:** `storage.bot_ads` (GitHub/Upstash/fayl). Bot qayta ishga tushganda faol reklamalar jadvali avtomatik tiklanadi. Eski yagona BOT kampaniyasi yuklashda yangi ko'rinishga ko'chiriladi.
- Hisob-kitob mantig'i: `bot_ad_schedule.py`; testlar: `tests/test_bot_ads.py`, `tests/test_bot_ad_schedule.py`.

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


## OBUNA(n) — 30 kunlik obuna boshqaruvi

`/developer` menyusida **👤 OBUNA boshqaruvi** bo'limi mavjud:

- **Obuna qo'shish**: Render servis tanlanadi, so'ng Telegram ID, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION` kiritiladi. Tizim keyingi bo'sh raqamni aniqlab `OBUNA<N>` va mos credential ENV'larini Render API orqali qo'shadi hamda deploy boshlaydi.
- **Obunaga ruxsat / obunachilar**: faolligi 🟢, pauzasi ⏸ yoki faolsizligi 🔴 belgilar bilan ko'rsatiladi.
- **Faollashtirish**: muddatni yangidan 30 kunga o'rnatadi.
- **Faolsizlantirish**: muddatni 0 ga tushiradi.
- **To'xtatish / davom ettirish**: qolgan soniyalarni saqlaydi va keyin shu muddatdan davom ettiradi.
- **Obunalar hisobi**: barcha ro'yxatdagi obunachilar va qolgan kunlarini ko'rsatadi.

Obunachi `OBUNA<N>` ENV'larida to'liq MTProto credential'lariga ega bo'lsa ham, obuna holati `active` bo'lmaguncha `/reklama` ishlata olmaydi. Obuna holati `app_data.json` persistent storage'ida saqlanadi. Render ENV qiymatlari Telegram chatiga qayta chiqarilmaydi.
