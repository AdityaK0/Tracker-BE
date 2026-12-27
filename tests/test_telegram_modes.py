"""Plug-and-play Telegram delivery: polling vs webhook, config checks, the webhook endpoint."""
import pytest

from tests.test_telegram import CHAT, FakeTelegram, text_msg

URL = "https://bot.example.com/telegram/webhook"
SECRET = "s3cret_value-1234567890"


class FakeModesClient(FakeTelegram):
    def __init__(self, registered_url=""):
        super().__init__()
        self.calls = []
        self.registered = registered_url

    def get_me(self):
        return {"username": "HabbitTestBot", "id": 1}

    def delete_webhook(self):
        self.calls.append("deleteWebhook")
        self.registered = ""

    def set_webhook(self, url, secret_token):
        self.calls.append(("setWebhook", url, secret_token))
        self.registered = url

    def get_webhook_info(self):
        return {"url": self.registered, "pending_update_count": 0}

    def set_commands(self, commands):
        self.calls.append("setMyCommands")


@pytest.fixture
def telegram_settings(monkeypatch):
    from config import settings

    def apply(**values):
        base = {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_BOT_USERNAME": "HabbitTestBot",
                "TELEGRAM_MODE": "polling", "TELEGRAM_WEBHOOK_URL": None, "TELEGRAM_WEBHOOK_SECRET": None}
        for key, value in {**base, **values}.items():
            monkeypatch.setattr(settings, key, value)
    apply()
    return apply


# ── configuration checks ─────────────────────────────────────────────────────

@pytest.mark.parametrize("values, expected", [
    ({}, []),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": URL, "TELEGRAM_WEBHOOK_SECRET": SECRET}, []),
    ({"TELEGRAM_MODE": "carrier-pigeon"}, ["must be 'polling' or 'webhook'"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_SECRET": SECRET}, ["TELEGRAM_WEBHOOK_URL is not set"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": "http://bot.example.com/telegram/webhook", "TELEGRAM_WEBHOOK_SECRET": SECRET}, ["https://"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": "https://localhost/telegram/webhook", "TELEGRAM_WEBHOOK_SECRET": SECRET}, ["publicly reachable"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": "https://bot.example.com:8000/telegram/webhook", "TELEGRAM_WEBHOOK_SECRET": SECRET}, ["port must be"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": "https://bot.example.com/hook", "TELEGRAM_WEBHOOK_SECRET": SECRET}, ["should end with /telegram/webhook"]),
    ({"TELEGRAM_MODE": "webhook", "TELEGRAM_WEBHOOK_URL": URL, "TELEGRAM_WEBHOOK_SECRET": "short"}, ["TELEGRAM_WEBHOOK_SECRET"]),
])
def test_config_problems(telegram_settings, values, expected):
    from telegram_integration.modes import config_problems
    telegram_settings(**values)
    problems = config_problems()
    assert len(problems) == len(expected)
    for problem, fragment in zip(problems, expected):
        assert fragment in problem


# ── switching modes at startup ───────────────────────────────────────────────

def test_polling_mode_removes_any_webhook(telegram_settings):
    from telegram_integration.runner import setup
    client = FakeModesClient(registered_url=URL)
    assert setup(client) is True
    assert client.calls == ["deleteWebhook", "setMyCommands"] and client.registered == ""


def test_webhook_mode_registers_itself(telegram_settings):
    from telegram_integration.runner import setup
    telegram_settings(TELEGRAM_MODE="webhook", TELEGRAM_WEBHOOK_URL=URL, TELEGRAM_WEBHOOK_SECRET=SECRET)
    client = FakeModesClient()
    assert setup(client) is True
    assert ("setWebhook", URL, SECRET) in client.calls and client.registered == URL


def test_misconfigured_webhook_changes_nothing(telegram_settings):
    from telegram_integration.runner import setup
    telegram_settings(TELEGRAM_MODE="webhook", TELEGRAM_WEBHOOK_URL="http://localhost:8000/x")
    client = FakeModesClient(registered_url="https://old.example.com/telegram/webhook")
    assert setup(client) is False
    assert client.calls == [] and client.registered == "https://old.example.com/telegram/webhook"


def test_webhook_self_heals_when_url_changes(telegram_settings):
    from telegram_integration.modes import ensure_webhook
    telegram_settings(TELEGRAM_MODE="webhook", TELEGRAM_WEBHOOK_URL=URL, TELEGRAM_WEBHOOK_SECRET=SECRET)
    client = FakeModesClient(registered_url=URL)
    assert ensure_webhook(client) is True and client.calls == []          # already right: no call
    client.registered = "https://someone-else.example.com/telegram/webhook"
    assert ensure_webhook(client) is True and client.calls == [("setWebhook", URL, SECRET)]


def test_describe_never_leaks_secrets(telegram_settings):
    from telegram_integration.modes import describe
    telegram_settings(TELEGRAM_MODE="webhook", TELEGRAM_WEBHOOK_URL=URL, TELEGRAM_WEBHOOK_SECRET=SECRET)
    info = describe(FakeModesClient(registered_url=URL))
    assert info["configured_mode"] == "webhook" and info["webhook_url"] == URL
    assert SECRET not in str(info) and "test-token" not in str(info)


# ── polling loop ─────────────────────────────────────────────────────────────

def test_poll_once_handles_updates_and_acknowledges(telegram_settings, monkeypatch, session_factory):
    from telegram_integration import runner
    handled = []
    monkeypatch.setattr(runner, "handle_one", lambda client, update: handled.append(update["update_id"]))

    class Polling(FakeModesClient):
        def get_updates(self, offset, timeout):
            self.calls.append(("getUpdates", offset, timeout))
            return [{"update_id": 41, "message": {}}, {"update_id": 42, "message": {}}]

    client = Polling()
    assert runner.poll_once(client, None) == 43                  # next request acknowledges 41 and 42
    assert handled == [41, 42] and client.calls[0] == ("getUpdates", None, 25)


# ── webhook endpoint ─────────────────────────────────────────────────────────

@pytest.fixture
def webhook(client, telegram_settings, monkeypatch, session_factory, provider):
    from telegram_integration import api, handler
    telegram_settings(TELEGRAM_MODE="webhook", TELEGRAM_WEBHOOK_URL=URL, TELEGRAM_WEBHOOK_SECRET=SECRET)
    fake = FakeTelegram()
    monkeypatch.setattr(api, "get_client", lambda: fake)
    monkeypatch.setattr(api, "session_factory", session_factory)
    monkeypatch.setattr(api, "recent_updates", api._RecentUpdates())
    monkeypatch.setattr(handler, "_default_provider", lambda: provider)

    def post(update, secret=SECRET):
        headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
        return client.post("/telegram/webhook", json=update, headers=headers)
    post.fake = fake
    return post


def test_webhook_rejects_wrong_or_missing_secret(webhook):
    assert webhook(text_msg("/help"), secret="nope").status_code == 404
    assert webhook(text_msg("/help"), secret=None).status_code == 404
    assert webhook.fake.sent == []


def test_webhook_is_off_in_polling_mode(webhook, telegram_settings):
    telegram_settings(TELEGRAM_MODE="polling", TELEGRAM_WEBHOOK_SECRET=SECRET)
    assert webhook(text_msg("/help")).status_code == 404


def test_webhook_processes_update_once(webhook, client, alice):
    url = client.post("/telegram/connect", headers=alice).json()["url"]
    code = url.split("start=")[1]
    update = {**text_msg(f"/start {code}"), "update_id": 777}
    assert webhook(update).status_code == 200
    assert "Connected" in webhook.fake.sent[0]["text"]
    sent = len(webhook.fake.sent)
    assert webhook(update).status_code == 200              # Telegram retry of the same update
    assert len(webhook.fake.sent) == sent
    assert client.get("/telegram/status", headers=alice).json()["mode"] == "webhook"
    assert CHAT == webhook.fake.sent[0]["chat_id"]
