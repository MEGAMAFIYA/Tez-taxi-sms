# Render + UptimeRobot diagnostika sozlamalari

## Render
- Service turi: **Web Service** (Background Worker emas).
- Start Command: `python bot.py`.
- `PORT` Render tomonidan avtomatik beriladi; alohida PORT kiritish shart emas.
- Restart Policy: **On Failure** (yoki mavjud bo'lsa Always). Watchdog processni exit code 1 bilan tugatganda Render qayta ishga tushirishi uchun kerak.

## UptimeRobot
- Monitor type: HTTP(s)
- URL: `https://<render-service>.onrender.com/health`
- Method: GET (HEAD ham qo'llab-quvvatlanadi)
- Interval: 5 daqiqa.

`/health` — liveness endpoint: Web Service uyg'onganini tasdiqlash uchun 200 qaytaradi. UptimeRobot aynan shuni tekshirishi kerak.
`/ready` — Telegram polling tayyor bo'lsa 200, aks holda 503 qaytaradi. Uni diagnostika uchun brauzerda ochish mumkin; UptimeRobot asosiy monitorini bunga bog'lamang, chunki sovuq start paytida polling hali ishga tushmagan bo'lishi mumkin.

## Loglar
Render Logs bo'limida quyidagi yozuvlarni qidiring:
- `PROCESS_BOOT` — yangi process ishga tushdi; instance/service/commit ma'lumotlari.
- `HTTP_HEALTH_SERVER_STARTED` — HTTP server portni tinglayapti.
- `UPTIMEROBOT_HTTP` — UptimeRobot/monitor HTTP so'rovi, URL, status, bot readiness, client va User-Agent.
- `BOT_READY` — Telegram polling ishga tushdi.
- `POLLING_STARTUP_TIMEOUT` — 180 soniyada polling ishga tushmadi.
- `POLLING_WATCHDOG_FAILURE` / `POLLING_STOPPED` — polling to'xtadi; restart chaqiriladi.
- `EVENT_LOOP_STALLED` — asyncio event loop 75 soniyadan ortiq javob bermadi; restart chaqiriladi.
- `TELEGRAM_POLLING_CONFLICT` — token boshqa process/instance'da ishlatilmoqda.
- `BOT_PROCESS_FATAL` — kutilmagan fatal xato.

`runtime_diagnostics.log` fayli ham yaratiladi (2 MB dan keyin 3 ta zaxira nusxa bilan aylantiriladi), ammo Render ephemeral disk ishlatsa redeploy/restartdan keyin fayl saqlanib qolmasligi mumkin. Doimiy tarix uchun Render Logs'dan foydalaning yoki persistent disk/log tashqi servisiga yuboring.

## Muhim cheklovlar
- Servis uxlayotgan paytda Python process ishlamaydi; shu sababli bot uxlab yotgan vaqtning o'zida ichki kod sababni loglay olmaydi. UptimeRobot yuborgan HTTP so'rovi Render'ni uyg'otgach, yangi process `PROCESS_BOOT` yozadi; so'rov ilovaga yetib kelganida `UPTIMEROBOT_HTTP` yoziladi. UptimeRobot o'z panelida ko'rsatadigan timeout/alert tafsilotlari Render ilovasi loglariga avtomatik ko'chmaydi.
- Manual Suspend, Background Worker, billing/instance-hours cheklovi, noto'g'ri URL yoki Render platformasidagi nosozlikni bot kodi chetlab o'tolmaydi.
- Polling watchdog PTB `updater.running` holati va event-loop heartbeat'ini kuzatadi. Tarmoq vaqtincha uzilganda PTB o'zining qayta urinish mexanizmidan foydalanishi mumkin; watchdog faqat polling to'xtaganini yoki event loop javob bermayotganini ko'rganda processni tugatadi.
