"""Telegram as a full client: AI chat replies, create with AI, list/card, edit via assistant, pin/pause/delete/undo."""
from datetime import date

from tests.fakes import reply, tool
from tests.test_new_features import make_measured
from tests.test_telegram import FakeTelegram, bot, buttons, connect, tap, text_msg, tg  # noqa: F401


def datas(message):
    return [b["callback_data"] for b in buttons(message["markup"])]


def plan(**overrides):
    return {
        "name": "30-Day Hydration", "description": "Drink more water.", "duration_days": 30,
        "start_date": date.today().isoformat(),
        "habits": [
            {"name": "Drink water", "kind": "count", "target": 8, "unit": "glasses"},
            {"name": "No soda", "kind": "check", "target": None, "unit": None},
        ],
        **overrides,
    }


def test_off_topic_message_gets_a_friendly_chat_reply(client, alice, bot, tg, provider):
    make_measured(client, alice)
    connect(client, alice, bot)
    provider.queue(reply("I can only help with your habits here 🙂 Tell me what you did today, or try /today."))
    bot(text_msg("what's the weather today dude"))
    assert "only help with your habits" in tg.sent[-1]["text"]
    assert tg.sent[-1]["markup"] is None
    assert "friendly habit-tracking chat companion" in provider.requests[-1].system


def test_no_trackers_suggests_creating_one(client, alice, bot, tg):
    connect(client, alice, bot)
    bot(text_msg("walked 5k"))
    assert "no trackers running today" in tg.sent[-1]["text"] and "cr:new" in datas(tg.sent[-1])


def test_create_tracker_with_ai_in_chat(client, alice, bot, tg, provider):
    connect(client, alice, bot)
    bot(text_msg("/new"))
    assert "Describe what you want" in tg.sent[-1]["text"] and "Creating a tracker" in tg.sent[-1]["text"]

    provider.queue(reply("How many glasses do you drink now?"))
    bot(text_msg("I want to drink more water"))
    assert "How many glasses" in tg.sent[-1]["text"]
    assert any(d.startswith("cr:gen:") for d in datas(tg.sent[-1]))      # "Draft my tracker now"

    provider.queue(tool("propose_tracker", plan(), text="Here's a plan that fits."))
    bot(text_msg("about 4 a day, make it a month"))
    card = tg.sent[-1]
    assert "30-Day Hydration" in card["text"] and "Drink water: 8 glasses / day" in card["text"]
    create = next(d for d in datas(card) if d.startswith("cr:ok:"))

    bot(tap(create))
    assert tg.answers[-1] == "Tracker created 🎉"
    trackers = client.get("/trackers", headers=alice).json()
    assert [t["name"] for t in trackers] == ["30-Day Hydration"]
    assert "Your tracker is ready" in tg.sent[-1]["text"] and "tk:a:" in str(tg.sent[-1]["markup"])

    # Mode is over: plain text goes back to check-ins.
    provider.queue(reply("Nice!"))
    bot(text_msg("hello"))
    assert "<today_habits>" in provider.requests[-1].system


def test_new_with_text_and_cancel(client, alice, bot, tg, provider):
    connect(client, alice, bot)
    provider.queue(reply("Great goal! What time do you go to bed now?"))
    bot(text_msg("/new sleep earlier"))
    assert "What time" in tg.sent[-1]["text"]
    bot(text_msg("/cancel"))
    assert "Back to normal chat" in tg.sent[-1]["text"]


def test_trackers_list_card_pin_pause_delete_undo(client, alice, bot, tg):
    t = make_measured(client, alice)
    connect(client, alice, bot)
    bot(text_msg("/trackers"))
    assert "Wellness" in tg.sent[-1]["text"]
    bot(tap(f"tk:o:{t['id']}"))
    card = tg.edits[-1]
    assert "Water: 8 glasses / day" in card["text"]

    bot(tap(f"tk:p:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=alice).json()["is_pinned"] is True
    bot(tap(f"tk:z:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=alice).json()["status"] == "paused"
    bot(tap(f"tk:z:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=alice).json()["status"] == "active"

    bot(tap(f"tk:d:{t['id']}"))
    assert "Move <b>Wellness</b> to trash?" in tg.edits[-1]["text"]
    bot(tap(f"tk:D:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=alice).status_code == 404
    bot(tap(f"tk:u:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=alice).status_code == 200


def test_insights_from_card(client, alice, bot, tg, past_tracker):
    connect(client, alice, bot)
    bot(tap(f"tk:i:{past_tracker['id']}"))
    text = tg.sent[-1]["text"]
    assert "Insights · Fitness" in text and "By weekday" in text and "█" in text


def test_ask_and_edit_tracker_in_chat(client, alice, bot, tg, provider, past_tracker):
    walk, stretch, water = (h["id"] for h in past_tracker["habits"])
    connect(client, alice, bot)
    bot(tap(f"tk:a:{past_tracker['id']}"))
    assert "Ask me anything" in tg.sent[-1]["text"] and "/done to leave" in tg.sent[-1]["text"]

    change = {"summary": "Rename water and add stretching.", "name": None, "description": None, "duration_days": None,
              "habits": [
                  {"habit_id": walk, "name": "Walk", "kind": None, "target": None, "unit": None},
                  {"habit_id": stretch, "name": "Stretch", "kind": None, "target": None, "unit": None},
                  {"habit_id": water, "name": "Hydrate", "kind": None, "target": None, "unit": None},
                  {"habit_id": None, "name": "Plank 2 min", "kind": "duration", "target": 2, "unit": None},
              ]}
    provider.queue(tool("propose_tracker_changes", change, text="Here's the change."))
    bot(text_msg("rename water to Hydrate and add a 2 min plank"))
    message = tg.sent[-1]
    assert "<s>Water</s> → <b>Hydrate</b>" in message["text"] and "➕ <b>Plank 2 min: 2 min / day</b>" in message["text"]
    apply = next(d for d in datas(message) if d.startswith("as:a:"))
    bot(tap(apply))
    assert tg.answers[-1] == "Tracker updated ✅"
    names = [h["name"] for h in client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()["habits"]]
    assert names == ["Walk", "Stretch", "Hydrate", "Plank 2 min"]

    provider.queue(reply("You're at 82% overall."))
    bot(text_msg("how am I doing?"))
    assert "82%" in tg.sent[-1]["text"]
    bot(text_msg("/done"))
    assert "Back to normal chat" in tg.sent[-1]["text"]


def test_cannot_touch_someone_elses_tracker(client, alice, bob, bot, tg):
    t = make_measured(client, bob)
    connect(client, alice, bot)
    bot(tap(f"tk:D:{t['id']}"))
    assert client.get(f"/trackers/{t['id']}", headers=bob).status_code == 200
    bot(tap(f"tk:u:{t['id']}"))
    assert tg.answers[-1] != "Restored"


# ── notes go to the tracker they're about ─────────────────────────────────────

def two_trackers(client, headers):
    quant = client.post("/trackers", headers=headers, json={
        "name": "30-Day Quantitative Finance Foundations", "duration_days": 30, "start_date": date.today().isoformat(),
        "habits": [{"name": "Read 30 minutes on quant theory or finance"}, {"name": "Complete 1 coding exercise"}]}).json()
    fitness = client.post("/trackers", headers=headers, json={
        "name": "Fitness Kickstart Plan", "duration_days": 30, "start_date": date.today().isoformat(),
        "habits": [{"name": "Go to the gym"}, {"name": "Walk 10,000 steps", "kind": "count", "target": 10000, "unit": "steps"}]}).json()
    return quant, fitness


def test_note_goes_to_the_tracker_it_is_about(client, alice, bot, tg):
    quant, fitness = two_trackers(client, alice)
    connect(client, alice, bot)
    bot(text_msg("/note quants done"))
    assert "Quantitative Finance" in tg.sent[-1]["text"]
    assert client.get(f"/trackers/{quant['id']}", headers=alice).json()["day_notes"]["0"] == "quants done"
    assert client.get(f"/trackers/{fitness['id']}", headers=alice).json()["day_notes"] == {}


def test_wrong_note_can_be_moved_with_one_tap(client, alice, bot, tg):
    quant, fitness = two_trackers(client, alice)
    connect(client, alice, bot)
    bot(text_msg("/note gym was packed"))
    message = tg.sent[-1]
    assert "Fitness Kickstart Plan" in message["text"]
    assert f"nm:{quant['id']}" in datas(message)
    bot(tap(f"nm:{quant['id']}"))
    assert tg.answers[-1].startswith("Moved to 30-Day")
    assert client.get(f"/trackers/{fitness['id']}", headers=alice).json()["day_notes"] == {}
    assert client.get(f"/trackers/{quant['id']}", headers=alice).json()["day_notes"]["0"] == "gym was packed"


def test_unclear_note_asks(client, alice, bot, tg):
    two_trackers(client, alice)
    connect(client, alice, bot)
    bot(text_msg("/note felt tired"))
    assert "Which tracker is this note for?" in tg.sent[-1]["text"]
