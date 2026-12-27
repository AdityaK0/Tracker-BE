"""
Plug-and-play delivery modes for Telegram updates.

    TELEGRAM_MODE=polling   The bot worker long-polls getUpdates. No public URL needed.
    TELEGRAM_MODE=webhook   Telegram POSTs updates to TELEGRAM_WEBHOOK_URL (public HTTPS),
                            which the backend serves at /telegram/webhook. The worker
                            registers the webhook at startup and keeps it registered.

In both modes the bot worker runs the scheduled messages (reminders, weekly reviews),
and every update goes through the same TelegramBot.handle_update().
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from config import settings

from .client import TelegramClient

logger = logging.getLogger("telegram.modes")

POLLING, WEBHOOK = "polling", "webhook"
ALLOWED_PORTS = {None, 443, 80, 88, 8443}     # Telegram only delivers webhooks to these
WEBHOOK_PATH = "/telegram/webhook"


def config_problems() -> list[str]:
    """Human-readable reasons the configured mode can't work (empty list = OK)."""
    problems = []
    if not settings.TELEGRAM_BOT_TOKEN:
        return ["TELEGRAM_BOT_TOKEN is not set"]
    mode = settings.telegram_mode
    if mode not in (POLLING, WEBHOOK):
        return [f"TELEGRAM_MODE must be 'polling' or 'webhook', not {settings.TELEGRAM_MODE!r}"]
    if mode == WEBHOOK:
        url = settings.TELEGRAM_WEBHOOK_URL or ""
        parsed = urlparse(url)
        if not url:
            problems.append("TELEGRAM_WEBHOOK_URL is not set (e.g. https://yourdomain.com/telegram/webhook)")
        else:
            if parsed.scheme != "https":
                problems.append("TELEGRAM_WEBHOOK_URL must start with https:// (Telegram refuses plain http)")
            if parsed.hostname in ("localhost", "127.0.0.1", "0.0.0.0") or not parsed.hostname:
                problems.append("TELEGRAM_WEBHOOK_URL must be publicly reachable (use your domain or an ngrok URL)")
            try:
                port = parsed.port
            except ValueError:
                port = -1
            if port not in ALLOWED_PORTS:
                problems.append("TELEGRAM_WEBHOOK_URL port must be 443, 80, 88 or 8443")
            if parsed.path.rstrip("/") != WEBHOOK_PATH:
                problems.append(f"TELEGRAM_WEBHOOK_URL should end with {WEBHOOK_PATH}")
        secret = settings.TELEGRAM_WEBHOOK_SECRET or ""
        if len(secret) < 16 or not all(c.isalnum() or c in "_-" for c in secret):
            problems.append("TELEGRAM_WEBHOOK_SECRET must be 16-256 characters of A-Z, a-z, 0-9, _ or -")
    return problems


def ensure_mode(client: TelegramClient) -> bool:
    """Put Telegram into the configured mode. Returns False (and changes nothing) if misconfigured."""
    problems = config_problems()
    if problems:
        for problem in problems:
            logger.error("Telegram %s mode is misconfigured: %s", settings.telegram_mode, problem)
        return False
    if settings.telegram_mode == POLLING:
        client.delete_webhook()            # getUpdates is refused while a webhook is set
        logger.info("Telegram mode: polling (no webhook registered)")
        return True
    return ensure_webhook(client, force=True)


def ensure_webhook(client: TelegramClient, force: bool = False) -> bool:
    """Register the webhook if it isn't registered with our URL (self-healing)."""
    info = client.get_webhook_info()
    if force or info.get("url") != settings.TELEGRAM_WEBHOOK_URL:
        client.set_webhook(settings.TELEGRAM_WEBHOOK_URL, settings.TELEGRAM_WEBHOOK_SECRET)
        info = client.get_webhook_info()
        logger.info("Telegram mode: webhook registered at %s", info.get("url"))
    if info.get("last_error_message"):
        logger.warning(
            "Telegram reports webhook delivery errors: %s (pending updates: %s)",
            info["last_error_message"], info.get("pending_update_count"),
        )
    return info.get("url") == settings.TELEGRAM_WEBHOOK_URL


def describe(client: TelegramClient) -> dict:
    """Current state, for the CLI and logs. Never includes the token or secret."""
    info = client.get_webhook_info()
    return {
        "configured_mode": settings.telegram_mode,
        "config_problems": config_problems(),
        "telegram_side": "webhook" if info.get("url") else "polling (no webhook)",
        "webhook_url": info.get("url") or None,
        "pending_updates": info.get("pending_update_count"),
        "last_error": info.get("last_error_message"),
        "last_error_date": info.get("last_error_date"),
    }
