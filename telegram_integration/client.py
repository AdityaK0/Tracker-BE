"""Minimal Telegram Bot API client over httpx (only the methods the bot uses)."""
from __future__ import annotations

import logging
from functools import lru_cache

import httpx

from config import settings

logger = logging.getLogger(__name__)
# Bot API URLs contain the bot token, so never log request URLs.
for _name in ("httpx", "httpx2", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

API = "https://api.telegram.org"


class TelegramError(Exception):
    pass


class TelegramClient:
    def __init__(self, token: str, timeout: float = 35.0, http: httpx.Client | None = None):
        self._base = f"{API}/bot{token}"
        self._http = http or httpx.Client(timeout=timeout)

    def _call(self, method: str, **params) -> dict | list | bool:
        payload = {k: v for k, v in params.items() if v is not None}
        try:
            response = self._http.post(f"{self._base}/{method}", json=payload)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(f"{method} failed: {exc.__class__.__name__}") from exc
        if not data.get("ok"):
            # "message is not modified" is harmless when re-rendering the same keyboard.
            description = data.get("description", "unknown error")
            if "message is not modified" in description:
                return True
            raise TelegramError(f"{method}: {description}")
        return data["result"]

    def get_me(self) -> dict:
        return self._call("getMe")

    def delete_webhook(self) -> None:
        self._call("deleteWebhook", drop_pending_updates=False)

    def set_webhook(self, url: str, secret_token: str) -> None:
        self._call(
            "setWebhook", url=url, secret_token=secret_token,
            allowed_updates=["message", "callback_query"], drop_pending_updates=False,
        )

    def get_webhook_info(self) -> dict:
        return self._call("getWebhookInfo")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        return self._call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
        return self._call(
            "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=reply_markup, disable_web_page_preview=True,
        )

    def edit_message(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        self._call(
            "editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
            reply_markup=reply_markup, disable_web_page_preview=True,
        )

    def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        try:
            self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except TelegramError as exc:   # an expired callback isn't worth failing the update for
            logger.info("answerCallbackQuery: %s", exc)

    def send_typing(self, chat_id: int) -> None:
        try:
            self._call("sendChatAction", chat_id=chat_id, action="typing")
        except TelegramError:
            pass

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._call("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])


@lru_cache(maxsize=1)
def get_client() -> TelegramClient:
    if not settings.TELEGRAM_BOT_TOKEN:
        raise TelegramError("TELEGRAM_BOT_TOKEN is not set")
    return TelegramClient(settings.TELEGRAM_BOT_TOKEN)


@lru_cache(maxsize=1)
def bot_username() -> str | None:
    """The bot's @username, for t.me deep links."""
    if settings.TELEGRAM_BOT_USERNAME:
        return settings.TELEGRAM_BOT_USERNAME.lstrip("@")
    try:
        return get_client().get_me().get("username")
    except TelegramError as exc:
        logger.warning("Couldn't look up the bot username: %s", exc)
        return None
