"""Scheduled Telegram messages: the evening "still open" reminder and the Sunday weekly review.

run_due() is called about once a minute by the runner. Each linked user gets at
most one reminder per local day (and one review per Sunday): the local date is
recorded on the link, so restarts and overlapping runs don't send duplicates.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from ai.checkin_service import today_context

from . import render
from .models import TelegramLink

logger = logging.getLogger(__name__)
MAX_REVIEWS_PER_RUN = 3


def local_now(link: TelegramLink, now_utc: datetime) -> datetime:
    try:
        tz = ZoneInfo(link.timezone or "UTC")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")
    return now_utc.astimezone(tz)


def run_due(db: Session, bot, now_utc: datetime | None = None) -> dict:
    """Send any reminders/reviews that are due. `bot` is a TelegramBot."""
    now_utc = now_utc or datetime.now(timezone.utc)
    sent = {"reminders": 0, "reviews": 0}
    links = db.scalars(select(TelegramLink)).all()
    for link in links:
        try:
            local = local_now(link, now_utc)
            today_key = local.date().isoformat()
            past_time = local.strftime("%H:%M") >= (link.reminder_time or "21:00")
            if not past_time:
                continue

            if link.reminders_enabled and link.last_reminder_on != today_key:
                link.last_reminder_on = today_key
                db.commit()
                context = today_context(db, link.user_id, date.today())
                open_count = sum(1 for t in context for h in t["habits"] if not h["done_today"])
                if open_count:
                    body, markup = render.today_message(context)
                    nudge = f"⏰ <b>{open_count} habit{'s' if open_count != 1 else ''} still open today.</b> Tap to check off, or tell me what you did.\n\n"
                    bot.client.send_message(link.chat_id, nudge + body, markup)
                    sent["reminders"] += 1

            if (link.weekly_review_enabled and local.weekday() == 6
                    and link.last_review_on != today_key and sent["reviews"] < MAX_REVIEWS_PER_RUN):
                link.last_review_on = today_key
                db.commit()
                trackers = bot._running_trackers(link.user_id)[:3]
                for tracker in trackers:
                    if bot.send_review(link, tracker.id):
                        sent["reviews"] += 1
        except Exception:   # one user's failure must not stop the others
            db.rollback()
            logger.exception("Telegram reminder for link %s failed", link.id)
    return sent
