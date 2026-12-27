"""
Telegram account linking.

TelegramLinkCode — a one-time code behind the "Connect Telegram" button. Only
                   its SHA-256 hash is stored; it expires after a few minutes
                   and can be used once.
TelegramLink     — the connection: one Telegram chat per user and one user per
                   chat. The bot identifies the sender by Telegram's chat_id,
                   never by anything the user types.
"""
from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from ai.models import utcnow
from database import Base


class TelegramLinkCode(Base):
    __tablename__ = "telegram_link_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class TelegramLink(Base):
    __tablename__ = "telegram_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    telegram_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    telegram_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # Preferences
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    reminders_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    reminder_time: Mapped[str] = mapped_column(String(5), nullable=False, default="21:00")   # HH:MM local
    weekly_review_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Bot state
    state: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)   # e.g. a note waiting for a tracker choice
    last_reminder_on: Mapped[str | None] = mapped_column(String(10), nullable=True)   # local YYYY-MM-DD
    last_review_on: Mapped[str | None] = mapped_column(String(10), nullable=True)
