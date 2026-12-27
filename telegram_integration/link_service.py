"""Connect a Telegram chat to an app account with a one-time code (deep link)."""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ai.models import utcnow
from config import settings
from utils.exceptions import AppException

from .models import TelegramLink, TelegramLinkCode


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class TelegramLinkService:
    def __init__(self, db: Session):
        self.db = db

    # ── web side ─────────────────────────────────────────────────────────────

    def create_code(self, user_id: int) -> tuple[str, int]:
        """A fresh one-time code (128 bits, deep-link safe). Older unused codes stop working."""
        self.db.execute(delete(TelegramLinkCode).where(
            TelegramLinkCode.user_id == user_id, TelegramLinkCode.used_at.is_(None),
        ))
        code = secrets.token_urlsafe(16).replace("-", "x").replace("_", "y")   # [A-Za-z0-9], 22 chars
        ttl = settings.TELEGRAM_LINK_TTL_MINUTES
        self.db.add(TelegramLinkCode(user_id=user_id, code_hash=_hash(code), expires_at=utcnow() + timedelta(minutes=ttl)))
        self.db.commit()
        return code, ttl * 60

    def get_link(self, user_id: int) -> TelegramLink | None:
        return self.db.scalar(select(TelegramLink).where(TelegramLink.user_id == user_id))

    def unlink_user(self, user_id: int) -> bool:
        link = self.get_link(user_id)
        if not link:
            return False
        self.db.delete(link)
        self.db.commit()
        return True

    def update_settings(self, user_id: int, **changes) -> TelegramLink:
        link = self.get_link(user_id)
        if not link:
            raise AppException("Telegram isn't connected", 404, "TELEGRAM_NOT_LINKED")
        for key, value in changes.items():
            if value is not None:
                setattr(link, key, value)
        self.db.commit()
        self.db.refresh(link)
        return link

    # ── bot side ─────────────────────────────────────────────────────────────

    def get_by_chat(self, chat_id: int) -> TelegramLink | None:
        return self.db.scalar(select(TelegramLink).where(TelegramLink.chat_id == chat_id))

    def consume(self, code: str, chat_id: int, username: str | None, name: str | None) -> TelegramLink | None:
        """Link the chat if the code is valid, unexpired and unused. Returns None otherwise."""
        row = self.db.scalar(select(TelegramLinkCode).where(TelegramLinkCode.code_hash == _hash(code.strip())))
        if row is None or row.used_at is not None or row.expires_at < utcnow():
            return None
        row.used_at = utcnow()
        # One chat per user and one user per chat: drop any previous link on either side.
        self.db.execute(delete(TelegramLink).where(
            (TelegramLink.user_id == row.user_id) | (TelegramLink.chat_id == chat_id)
        ))
        self.db.flush()
        link = TelegramLink(
            user_id=row.user_id, chat_id=chat_id,
            telegram_username=(username or None) and username[:64],
            telegram_name=(name or None) and name[:128],
            state={},
        )
        self.db.add(link)
        self.db.commit()
        self.db.refresh(link)
        return link

    def unlink_chat(self, chat_id: int) -> bool:
        link = self.get_by_chat(chat_id)
        if not link:
            return False
        self.db.delete(link)
        self.db.commit()
        return True
