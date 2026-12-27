"""
The Telegram bot worker. One process for both delivery modes:

    python -m telegram_integration.runner

TELEGRAM_MODE=polling  long-polls getUpdates and handles each update here.
TELEGRAM_MODE=webhook  registers the webhook (the backend receives updates at
                       /telegram/webhook) and re-checks it every few minutes.

In both modes it sends scheduled messages (reminders, weekly reviews) about once
a minute. If the configuration is wrong it logs why and waits, without touching
whatever is registered at Telegram.
"""
from __future__ import annotations

import logging
import time

import main  # noqa: F401 - registers every model and configures logging
from config import settings
from database import SessionLocal

from .client import TelegramClient, TelegramError, get_client
from .handler import COMMANDS, TelegramBot
from .modes import POLLING, ensure_mode, ensure_webhook
from .reminders import run_due

logger = logging.getLogger("telegram.runner")
REMINDER_INTERVAL = 60
WEBHOOK_CHECK_INTERVAL = 600
RETRY_SETUP_SECONDS = 60


def handle_one(client: TelegramClient, update: dict) -> None:
    db = SessionLocal()
    try:
        TelegramBot(db, client).handle_update(update)
    except Exception:
        db.rollback()
        logger.exception("Failed to handle Telegram update %s", update.get("update_id"))
    finally:
        db.close()


def send_scheduled(client: TelegramClient) -> None:
    db = SessionLocal()
    try:
        sent = run_due(db, TelegramBot(db, client))
        if any(sent.values()):
            logger.info("Telegram scheduled messages sent: %s", sent)
    except Exception:
        logger.exception("Telegram reminders failed")
    finally:
        db.close()


def setup(client: TelegramClient) -> bool:
    try:
        me = client.get_me()
        if not ensure_mode(client):
            return False
        client.set_commands(COMMANDS)
        logger.info("Telegram bot @%s ready (%s mode)", me.get("username"), settings.telegram_mode)
        return True
    except TelegramError as exc:
        logger.error("Telegram setup failed: %s", exc)
        return False


def poll_once(client: TelegramClient, offset: int | None) -> int | None:
    """One long poll: wait up to TELEGRAM_POLL_TIMEOUT_SECONDS, handle what arrived, return the next offset."""
    try:
        updates = client.get_updates(offset, settings.TELEGRAM_POLL_TIMEOUT_SECONDS)
    except TelegramError as exc:
        logger.warning("getUpdates failed: %s; retrying in 5s", exc)
        time.sleep(5)
        return offset
    for update in updates:
        offset = update["update_id"] + 1     # acknowledges it: Telegram won't send it again
        handle_one(client, update)
    return offset


def run() -> None:
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN is not set: the Telegram bot is idle. Add it to Tracker-BE/.env.")
        while True:
            time.sleep(3600)

    client = get_client()
    while not setup(client):
        logger.info("Fix the settings above in Tracker-BE/.env; retrying in %ss", RETRY_SETUP_SECONDS)
        time.sleep(RETRY_SETUP_SECONDS)

    offset = None
    last_reminders = 0.0
    last_webhook_check = time.monotonic()
    while True:
        if settings.telegram_mode == POLLING:
            offset = poll_once(client, offset)
        else:
            time.sleep(15)                     # webhook mode: the backend receives updates
            if time.monotonic() - last_webhook_check >= WEBHOOK_CHECK_INTERVAL:
                last_webhook_check = time.monotonic()
                try:
                    ensure_webhook(client)
                except TelegramError as exc:
                    logger.warning("Webhook check failed: %s", exc)

        if time.monotonic() - last_reminders >= REMINDER_INTERVAL:
            last_reminders = time.monotonic()
            send_scheduled(client)


if __name__ == "__main__":
    run()
