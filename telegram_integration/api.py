import hmac
import logging
import re
from collections import OrderedDict
from datetime import datetime
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from config import settings
from database import SessionLocal, get_db
from users.dependencies import get_current_user
from utils.exceptions import AppException

from .client import bot_username, get_client
from .handler import TelegramBot
from .link_service import TelegramLinkService
from .modes import WEBHOOK

logger = logging.getLogger("telegram.webhook")
telegram_router = APIRouter(prefix="/telegram", tags=["Telegram"])

# Background webhook processing uses its own session (the request's closes first).
session_factory = SessionLocal


class TelegramLinkOut(BaseModel):
    telegram_username: str | None
    telegram_name: str | None
    linked_at: datetime
    timezone: str
    reminders_enabled: bool
    reminder_time: str
    weekly_review_enabled: bool

    model_config = {"from_attributes": True}


class TelegramStatusOut(BaseModel):
    enabled: bool                     # the server has a bot token
    mode: str = "polling"             # how updates arrive: polling | webhook
    bot_username: str | None
    linked: bool
    link: TelegramLinkOut | None = None


class TelegramConnectOut(BaseModel):
    url: str
    expires_in: int
    bot_username: str


class TelegramSettingsIn(BaseModel):
    timezone: str | None = Field(None, max_length=64)
    reminders_enabled: bool | None = None
    reminder_time: str | None = None
    weekly_review_enabled: bool | None = None

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value):
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown timezone")
        return value

    @field_validator("reminder_time")
    @classmethod
    def _time(cls, value):
        if value is not None and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("Use HH:MM (24h)")
        return value


def _status(db: Session, user_id: int) -> TelegramStatusOut:
    link = TelegramLinkService(db).get_link(user_id)
    return TelegramStatusOut(
        enabled=settings.telegram_enabled,
        mode=settings.telegram_mode,
        bot_username=bot_username() if settings.telegram_enabled else None,
        linked=link is not None,
        link=TelegramLinkOut.model_validate(link) if link else None,
    )


@telegram_router.get("/status", response_model=TelegramStatusOut)
def telegram_status(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return _status(db, current_user.id)


@telegram_router.post("/connect", response_model=TelegramConnectOut)
def telegram_connect(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """A one-time t.me deep link. Opening it and tapping Start links the chat to this account."""
    if not settings.telegram_enabled:
        raise AppException("Telegram isn't set up on this server.", 503, "TELEGRAM_NOT_CONFIGURED")
    username = bot_username()
    if not username:
        raise AppException("Couldn't reach Telegram. Try again in a moment.", 502, "TELEGRAM_UNAVAILABLE")
    code, expires_in = TelegramLinkService(db).create_code(current_user.id)
    return TelegramConnectOut(url=f"https://t.me/{username}?start={code}", expires_in=expires_in, bot_username=username)


@telegram_router.patch("/settings", response_model=TelegramStatusOut)
def telegram_settings(body: TelegramSettingsIn, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    TelegramLinkService(db).update_settings(current_user.id, **body.model_dump())
    return _status(db, current_user.id)


@telegram_router.delete("/link", status_code=204)
def telegram_unlink(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    link = TelegramLinkService(db).get_link(current_user.id)
    chat_id = link.chat_id if link else None
    TelegramLinkService(db).unlink_user(current_user.id)
    if chat_id and settings.telegram_enabled:
        try:
            get_client().send_message(chat_id, "This chat was disconnected from the app.")
        except Exception:
            pass


class _RecentUpdates:
    """update_ids seen recently, so a webhook retry of the same update is handled once."""

    def __init__(self, size: int = 2000):
        self._ids: OrderedDict[int, None] = OrderedDict()
        self._size = size
        self._lock = Lock()

    def first_time(self, update_id) -> bool:
        if update_id is None:
            return True
        with self._lock:
            if update_id in self._ids:
                return False
            self._ids[update_id] = None
            if len(self._ids) > self._size:
                self._ids.popitem(last=False)
            return True


recent_updates = _RecentUpdates()


def _process_update(update: dict) -> None:
    db = session_factory()
    try:
        TelegramBot(db, get_client()).handle_update(update)
    except Exception:
        db.rollback()
        logger.exception("Failed to handle Telegram webhook update %s", update.get("update_id"))
    finally:
        db.close()


@telegram_router.post("/webhook", include_in_schema=False)
async def telegram_webhook(
    request: Request,
    background: BackgroundTasks,
    secret: str | None = Header(None, alias="X-Telegram-Bot-Api-Secret-Token"),
):
    """
    Webhook mode: Telegram POSTs each update here (registered by the bot worker with
    setWebhook). Only active when TELEGRAM_MODE=webhook, and only for requests carrying
    our secret. Answers 200 at once and handles the update in the background, so slow
    AI calls never make Telegram retry; a retried update_id is ignored.
    """
    expected = settings.TELEGRAM_WEBHOOK_SECRET or ""
    if (settings.telegram_mode != WEBHOOK or not settings.telegram_enabled or not expected
            or not secret or not hmac.compare_digest(secret, expected)):
        raise AppException("Not found", 404, "NOT_FOUND")
    try:
        update = await request.json()
    except ValueError:
        return {"ok": True}                       # malformed body: acknowledge and drop
    if isinstance(update, dict) and recent_updates.first_time(update.get("update_id")):
        background.add_task(_process_update, update)
    return {"ok": True}
