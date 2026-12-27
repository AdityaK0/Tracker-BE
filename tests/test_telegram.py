"""Telegram bot: one-tap linking, chat check-ins with buttons, /today taps, notes, reviews, reminders."""
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from tests.fakes import tool
from tests.test_new_features import make_measured

CHAT = 555001


class FakeTelegram:
    def __init__(self):
        self.sent, self.edits, self.answers = [], [], []
        self._next_id = 100

    def send_message(self, chat_id, text, reply_markup=None):
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup, "message_id": self._next_id})
        return {"message_id": self._next_id}

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "markup": reply_markup})

    def answer_callback(self, callback_id, text=None):
        self.answers.append(text)

    def send_typing(self, chat_id):
        pass


@pytest.fixture
def tg(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "HabbitTestBot")
    from telegram_integration import client as client_module
    client_module.bot_username.cache_clear()
    return FakeTelegram()


@pytest.fixture
def bot(tg, session_factory, provider):
    """Run one update the way the runner does: fresh session per update."""
    from telegram_integration.handler import TelegramBot

    def run(update):
        db = session_factory()
        try:
            TelegramBot(db, tg, provider_factory=lambda: provider).handle_update(update)
        finally:
            db.close()
    return run


def text_msg(text, chat=CHAT):
    return {"update_id": 1, "message": {"message_id": 1, "chat": {"id": chat, "type": "private"},
                                        "from": {"id": chat, "username": "aditya", "first_name": "Aditya"}, "text": text}}


def tap(data, message_id=900, chat=CHAT):
    return {"update_id": 2, "callback_query": {"id": "cb", "data": data,
                                               "message": {"message_id": message_id, "chat": {"id": chat}, "text": "x"}}}


def buttons(markup):
    return [b for row in (markup or {}).get("inline_keyboard", []) for b in row]


def connect(client, headers, bot):
    url = client.post("/telegram/connect", headers=headers).json()["url"]
    code = parse_qs(urlparse(url).query)["start"][0]
    bot(text_msg(f"/start {code}"))
    return code


# ── linking ──────────────────────────────────────────────────────────────────

def test_one_tap_linking_and_status(client, alice, bot, tg):
    assert client.get("/telegram/status", headers=alice).json()["linked"] is False
    response = client.post("/telegram/connect", headers=alice).json()
    assert response["url"].startswith("https://t.me/HabbitTestBot?start=") and response["expires_in"] == 600

    code = parse_qs(urlparse(response["url"]).query)["start"][0]
    bot(text_msg(f"/start {code}"))
    assert "Connected" in tg.sent[0]["text"]
    status = client.get("/telegram/status", headers=alice).json()
    assert status["linked"] and status["link"]["telegram_username"] == "aditya"

    # The code is single use.
    bot(text_msg(f"/start {code}", chat=999))
    assert "expired or was already used" in tg.sent[-1]["text"]


def test_expired_code_and_unlinked_chat(client, alice, bot, tg, db):
    from telegram_integration.models import TelegramLinkCode
    url = client.post("/telegram/connect", headers=alice).json()["url"]
    code = parse_qs(urlparse(url).query)["start"][0]
    row = db.query(TelegramLinkCode).one()
    row.expires_at = datetime(2000, 1, 1)
    db.commit()
    bot(text_msg(f"/start {code}"))
    assert "expired" in tg.sent[-1]["text"]

    bot(text_msg("walked 5k"))
    assert "Connect Telegram" in tg.sent[-1]["text"]


def test_relinking_moves_the_chat_and_unlink(client, alice, bob, bot, tg):
    connect(client, alice, bot)
    connect(client, bob, bot)                          # same chat, other account
    assert client.get("/telegram/status", headers=alice).json()["linked"] is False
    assert client.get("/telegram/status", headers=bob).json()["linked"] is True
    bot(text_msg("/unlink"))
    assert client.get("/telegram/status", headers=bob).json()["linked"] is False


def test_settings_validation(client, alice, bot, tg):
    connect(client, alice, bot)
    ok = client.patch("/telegram/settings", headers=alice, json={"timezone": "Asia/Kolkata", "reminder_time": "20:30"})
    assert ok.status_code == 200 and ok.json()["link"]["reminder_time"] == "20:30"
    assert client.patch("/telegram/settings", headers=alice, json={"reminder_time": "25:00"}).status_code == 422
    assert client.patch("/telegram/settings", headers=alice, json={"timezone": "Mars/Base"}).status_code == 422


# ── chat check-in with buttons ───────────────────────────────────────────────

def test_chat_check_in_toggle_and_apply(client, alice, bot, tg, provider):
    t = make_measured(client, alice)
    water, meditate, journal = (h["id"] for h in t["habits"])
    connect(client, alice, bot)
    provider.queue(tool("propose_check_ins", {
        "summary": "Water and a skipped journal.",
        "updates": [
            {"tracker_id": t["id"], "habit_id": water, "done": None, "value": 5},
            {"tracker_id": t["id"], "habit_id": journal, "done": False, "value": None},
        ],
        "notes": [{"tracker_id": t["id"], "text": "Busy day"}], "unmatched": [],
    }))
    bot(text_msg("5 glasses, no journal, busy day"))
    message = tg.sent[-1]
    assert "0/8 glasses → <b>5/8 glasses</b>" in message["text"] and "skipped" in message["text"]
    datas = [b["callback_data"] for b in buttons(message["markup"])]
    apply_data = next(d for d in datas if d.startswith("ci:a:"))
    proposal_id = apply_data.split(":")[2]

    bot(tap(f"ci:t:{proposal_id}:1"))                  # untick the journal
    assert "⬜" in tg.edits[-1]["text"] and "Apply (2)" in str(tg.edits[-1]["markup"])
    bot(tap(apply_data))
    assert "Logged" in tg.edits[-1]["text"]
    detail = client.get(f"/trackers/{t['id']}", headers=alice).json()
    assert [(p["habit_id"], p["value"]) for p in detail["progress"]] == [(water, 5)]
    assert detail["day_notes"]["0"] == "Busy day"

    bot(tap(apply_data))                               # double tap is harmless
    assert "already applied" in tg.edits[-1]["text"]


def test_clarifying_question_then_answer(client, alice, bot, tg, provider):
    gym = client.post("/trackers", headers=alice, json={
        "name": "Fitness", "duration_days": 10, "start_date": date.today().isoformat(),
        "habits": [{"name": "Gym 45 min"}]}).json()
    client.post("/trackers", headers=alice, json={
        "name": "Wellness", "duration_days": 10, "start_date": date.today().isoformat(),
        "habits": [{"name": "Yoga"}]}).json()
    connect(client, alice, bot)
    provider.queue(
        tool("ask_clarification", {"question": "Which workout?", "options": ["Gym 45 min (Fitness)", "Yoga (Wellness)"]}),
        tool("propose_check_ins", {"summary": "Gym done.", "updates": [
            {"tracker_id": gym["id"], "habit_id": gym["habits"][0]["id"], "done": True, "value": None}],
            "notes": [], "unmatched": []}),
    )
    bot(text_msg("did my workout"))
    question = tg.sent[-1]
    assert "Which workout?" in question["text"]
    option = next(b["callback_data"] for b in buttons(question["markup"]) if "Gym" in b["text"])
    bot(tap(option))
    assert "Clarification: Gym 45 min (Fitness)" in provider.requests[-1].messages[0].text
    assert "Gym 45 min" in tg.sent[-1]["text"] and "ci:a:" in str(tg.sent[-1]["markup"])


# ── /today taps ──────────────────────────────────────────────────────────────

def test_today_buttons_tick_and_add_amounts(client, alice, bot, tg):
    t = make_measured(client, alice)
    water, meditate, journal = (h["id"] for h in t["habits"])
    connect(client, alice, bot)
    bot(text_msg("/today"))
    today = tg.sent[-1]
    assert "0 of 3 done" in today["text"]
    datas = [b["callback_data"] for b in buttons(today["markup"])]
    assert f"td:c:{t['id']}:{journal}" in datas and f"td:m:{t['id']}:{water}" in datas

    bot(tap(f"td:c:{t['id']}:{journal}"))
    assert "1 of 3 done" in tg.edits[-1]["text"]
    bot(tap(f"td:m:{t['id']}:{water}"))
    assert "Add:" in tg.edits[-1]["text"]
    bot(tap(f"td:+:{t['id']}:{water}:3"))
    assert "3/8 glasses" in tg.edits[-1]["text"]
    bot(tap(f"td:s:{t['id']}:{water}"))                 # hit target → back to today list
    assert "2 of 3 done" in tg.edits[-1]["text"]
    values = {p["habit_id"]: p for p in client.get(f"/trackers/{t['id']}", headers=alice).json()["progress"]}
    assert values[water]["value"] == 8 and values[journal]["completed"] is True


# ── notes, review ─────────────────────────────────────────────────────────────

def test_notes_ask_when_unclear_and_today_shows_every_tracker(client, alice, bot, tg):
    make_measured(client, alice)
    b = client.post("/trackers", headers=alice, json={
        "name": "Study", "duration_days": 10, "start_date": date.today().isoformat(), "habits": [{"name": "Read"}]}).json()
    connect(client, alice, bot)

    bot(text_msg("/note knee was sore"))
    picker = tg.sent[-1]
    assert "Which tracker" in picker["text"]
    bot(tap(f"nt:{b['id']}"))
    assert client.get(f"/trackers/{b['id']}", headers=alice).json()["day_notes"]["0"] == "knee was sore"

    bot(text_msg("/today"))
    assert "Wellness" in tg.sent[-1]["text"] and "Study" in tg.sent[-1]["text"]
    bot(text_msg("/focus study"))                      # the command no longer exists
    assert "don't know that command" in tg.sent[-1]["text"]


def test_review_command_with_apply_button(client, alice, bot, tg, provider, past_tracker):
    from tests.test_new_features import review_args
    walk, stretch, water = (h["id"] for h in past_tracker["habits"])
    change = {"summary": "Shorter stretch.", "name": None, "description": None, "duration_days": None, "habits": [
        {"habit_id": walk, "name": "Walk", "kind": None, "target": None, "unit": None},
        {"habit_id": stretch, "name": "Stretch 5 min", "kind": None, "target": None, "unit": None},
        {"habit_id": water, "name": "Water", "kind": None, "target": None, "unit": None}]}
    connect(client, alice, bot)
    provider.queue(tool("submit_review", review_args(change)))
    bot(text_msg("/review"))
    review = tg.sent[-1]
    assert "Weekly review · Fitness" in review["text"] and "Try next week" in review["text"]
    apply = next(b["callback_data"] for b in buttons(review["markup"]) if b["callback_data"].startswith("ra:"))
    bot(tap(apply))
    assert tg.answers[-1] == "Tracker updated ✅"
    assert client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()["habits"][1]["name"] == "Stretch 5 min"


# ── reminders ────────────────────────────────────────────────────────────────

def test_evening_reminder_once_per_day(client, alice, bot, tg, session_factory, provider):
    from telegram_integration.handler import TelegramBot
    from telegram_integration.reminders import run_due
    make_measured(client, alice)
    connect(client, alice, bot)
    client.patch("/telegram/settings", headers=alice, json={"timezone": "UTC", "reminder_time": "20:00", "weekly_review_enabled": False})

    def run(at):
        db = session_factory()
        try:
            return run_due(db, TelegramBot(db, tg, provider_factory=lambda: provider), at)
        finally:
            db.close()

    day = datetime.now(timezone.utc).replace(hour=19, minute=0)
    assert run(day)["reminders"] == 0                       # before reminder time
    assert run(day.replace(hour=20, minute=1))["reminders"] == 1
    assert "3 habits still open" in tg.sent[-1]["text"]
    assert run(day.replace(hour=21))["reminders"] == 0      # once per day
    assert run(day + timedelta(days=1, hours=1, minutes=1))["reminders"] == 1
