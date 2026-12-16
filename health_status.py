"""Render/UptimeRobot uchun Telegram bot readiness tekshiruvi."""

def readiness_details(ready_event, application) -> tuple[bool, str]:
    """Telegram polling haqiqatan ishga tushganini tekshiradi va sabab qaytaradi."""
    if not ready_event.is_set():
        return False, "startup_or_shutdown_in_progress"
    if application is None:
        return False, "application_missing"
    if not getattr(application, "running", False):
        return False, "application_not_running"
    updater = getattr(application, "updater", None)
    if updater is None:
        return False, "updater_missing"
    if not getattr(updater, "running", False):
        return False, "telegram_polling_not_running"
    return True, "ready"


def is_bot_ready(ready_event, application) -> bool:
    return readiness_details(ready_event, application)[0]
