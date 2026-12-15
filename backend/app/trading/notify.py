"""Push notifications (optional). NOTIFY_URL may be any ntfy-compatible endpoint,
e.g. https://ntfy.sh/<long-random-topic> — install the ntfy app and subscribe to it —
or a local receiver such as life-agent. Besides the ntfy headers (Title, Priority, Tags)
each message carries X-NestLeap-Kind/-Level/-Mode and, for run events, X-NestLeap-Run,
so a receiver can act on it (e.g. offer Approve/Reject for kind "proposed").
NOTIFY_TOKEN, if set, is sent as "Authorization: Bearer <token>"."""

import logging

import httpx

from ..config import settings

logger = logging.getLogger(__name__)


def notify(title: str, message: str, level: str = "info", kind: str | None = None,
           details: dict | None = None, mode: str | None = None) -> bool:
    """True if the receiver accepted it; False if it failed or NOTIFY_URL is unset."""
    log = logger.error if level == "error" else logger.warning if level == "warning" else logger.info
    log(f"[notify] {title}: {message}")
    if not settings.notify_url:
        return False
    headers = {
        "Title": f"NestLeap: {title}",
        "Priority": "high" if level == "error" else "default",
        "Tags": {"error": "rotating_light", "warning": "warning"}.get(level, "chart_with_upwards_trend"),
        "X-NestLeap-Kind": kind or title.replace(" ", "_"),
        "X-NestLeap-Level": level,
    }
    if mode:
        headers["X-NestLeap-Mode"] = mode
    if details and details.get("run_id") is not None:
        headers["X-NestLeap-Run"] = str(details["run_id"])
    if settings.notify_token:
        headers["Authorization"] = f"Bearer {settings.notify_token}"
    try:
        r = httpx.post(settings.notify_url, content=message.encode(), headers=headers, timeout=10)
        if r.status_code >= 400:
            logger.warning(f"Notification failed: HTTP {r.status_code}")
            return False
        return True
    except Exception as e:  # never let a notification failure break trading logic
        logger.warning(f"Notification failed: {e}")
        return False
