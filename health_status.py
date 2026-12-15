"""Render/UptimeRobot uchun Telegram bot readiness tekshiruvi."""


def is_bot_ready(ready_event, application) -> bool:
    """Faqat PTB Application va Telegram updater ishlayotganida True qaytaradi."""
    updater = getattr(application, "updater", None) if application is not None else None
    return bool(
        ready_event.is_set()
        and application is not None
        and getattr(application, "running", False)
        and updater is not None
        and getattr(updater, "running", False)
    )
