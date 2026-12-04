"""
🧭 Bot username yordamchisi (lite versiya).

Reklama tugmasi ("🤖 Talaba AI") va akkaunt orqali yuboriladigan inline so'rov
("@Bot ad:<id>") botning haqiqiy username'iga muhtoj. bot.py > _post_init ichida
`application.bot.get_me()` natijasi shu yerga yoziladi; shu vaqtgacha
config.BOT_USERNAME_FALLBACK (env: BOT_USERNAME) ishlatiladi.
"""

import logging

logger = logging.getLogger(__name__)

_bot_username: str = ""


def set_bot_username(username: str) -> None:
    global _bot_username
    _bot_username = (username or "").lstrip("@")
    logger.info("🧭 Bot username o'rnatildi -> @%s", _bot_username)


def get_bot_username() -> str:
    if _bot_username:
        return _bot_username
    import config
    return config.BOT_USERNAME_FALLBACK
