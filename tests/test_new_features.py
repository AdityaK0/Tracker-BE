"""Measurable habits, AI day notes, natural-language check-ins, insights and weekly reviews."""
from datetime import date, timedelta

from tests.conftest import create_tracker
from tests.fakes import reply, tool
from tests.test_ai_assistant import ask, start


def make_measured(client, headers, start_date=None):
    response = client.post("/trackers", headers=headers, json={
        "name": "Wellness", "duration_days": 30, "start_date": (start_date or date.today()).isoformat(),
        "habits": [
            {"name": "Water", "position": 0, "kind": "count", "target": 8, "unit": "glasses"},
            {"name": "Meditate", "position": 1, "kind": "duration", "target": 10},
            {"name": "Journal", "position": 2},
        ],
    })
    assert response.status_code == 201, response.text
    return response.json()


def progress(client, headers, tracker_id, **body):
    return client.patch(f"/trackers/{tracker_id}/progress", headers=headers, json=body)


# ── Measurable habits ────────────────────────────────────────────────────────

def test_measurable_habits_are_done_when_value_reaches_target(client, alice):
    t = make_measured(client, alice)
    water, meditate, journal = t["habits"]
    assert (water["kind"], water["target"], water["unit"]) == ("count", 8, "glasses")
    assert (meditate["kind"], meditate["unit"]) == ("duration", "min")      # default unit
    assert (journal["kind"], journal["target"]) == ("check", None)

    partial = progress(client, alice, t["id"], day_index=0, habit_id=water["id"], value=5).json()
    assert partial == {"day_index": 0, "habit_id": water["id"], "completed": False, "value": 5}
    full = progress(client, alice, t["id"], day_index=0, habit_id=water["id"], value=9).json()
    assert full["completed"] is True and full["value"] == 9
    quick = progress(client, alice, t["id"], day_index=0, habit_id=meditate["id"], completed=True).json()
    assert quick["value"] == 10 and quick["completed"] is True           # "done" logs the target
    assert progress(client, alice, t["id"], day_index=0, habit_id=journal["id"]).status_code == 422


def test_count_habit_needs_a_target(client, alice):
    response = client.post("/trackers", headers=alice, json={
        "name": "X", "duration_days": 5, "start_date": date.today().isoformat(),
        "habits": [{"name": "Water", "kind": "count"}],
    })
    assert response.status_code == 422


def test_changing_a_target_rescores_today(client, alice):
    t = make_measured(client, alice)
    water = t["habits"][0]
    progress(client, alice, t["id"], day_index=0, habit_id=water["id"], value=6)
    habits = [{"habit_id": h["id"], "name": h["name"]} for h in t["habits"]]
    habits[0]["target"] = 6
    body = client.put(f"/trackers/{t['id']}/structure", headers=alice, json={"habits": habits}).json()
    assert body["habits"][0]["target"] == 6 and body["habits"][0]["kind"] == "count"   # kind kept
    assert next(p for p in body["progress"] if p["habit_id"] == water["id"])["completed"] is True


def test_history_records_amounts(client, alice, db):
    from trackers.models import TrackerProgress
    t = make_measured(client, alice, start_date=date.today() - timedelta(days=2))
    water = t["habits"][0]
    db.add(TrackerProgress(tracker_id=t["id"], day_index=0, habit_id=water["id"], completed=False, value=4))
    db.commit()
    progress(client, alice, t["id"], day_index=2, habit_id=water["id"], value=1)   # triggers archiving
    history = client.get(f"/trackers/{t['id']}", headers=alice).json()["history"]
    assert history["days"]["0"]["values"]["Water"] == 4


# ── AI writes day notes ──────────────────────────────────────────────────────

def test_assistant_saves_todays_note(client, alice, provider, past_tracker):
    convo = start(client, alice, past_tracker["id"])
    provider.queue(
        tool("save_day_note", {"text": "Couldn't train today", "mode": "append"}),
        reply("Saved that in today's note."),
    )
    ask(client, alice, past_tracker["id"], convo["id"], "note that I couldn't train today")
    tracker = client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()
    assert tracker["day_notes"]["13"] == "Couldn't train today"

    provider.queue(tool("save_day_note", {"text": "Knee sore", "mode": "append"}), reply("Added."))
    ask(client, alice, past_tracker["id"], convo["id"], "also my knee is sore")
    tracker = client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()
    assert tracker["day_notes"]["13"] == "Couldn't train today\nKnee sore"


def test_note_tool_refuses_when_tracker_not_running(client, alice, provider):
    ended = create_tracker(client, alice, duration_days=3, start_date=date.today() - timedelta(days=10))
    convo = start(client, alice, ended["id"])
    provider.queue(tool("save_day_note", {"text": "hi", "mode": "append"}), reply("It has ended."))
    ask(client, alice, ended["id"], convo["id"], "note hi")
    assert provider.tool_results(-1)[-1].is_error


# ── Natural-language check-in ────────────────────────────────────────────────

def test_check_in_proposes_then_applies(client, alice, provider):
    t = make_measured(client, alice)
    water, meditate, journal = (h["id"] for h in t["habits"])
    context = client.get("/ai/check-ins/today", headers=alice).json()["trackers"]
    assert [h["name"] for h in context[0]["habits"]] == ["Water", "Meditate", "Journal"]

    provider.queue(tool("propose_check_ins", {
        "summary": "Logging water, meditation and a skipped journal.",
        "updates": [
            {"tracker_id": t["id"], "habit_id": water, "done": None, "value": 6},
            {"tracker_id": t["id"], "habit_id": meditate, "done": True, "value": None},
            {"tracker_id": t["id"], "habit_id": journal, "done": False, "value": None},
        ],
        "notes": [{"tracker_id": t["id"], "text": "Long day at work"}],
        "unmatched": ["played guitar"],
    }))
    body = client.post("/ai/check-ins", headers=alice, json={"content": "6 glasses, meditated, no journal, long day, played guitar"})
    assert body.status_code == 201, body.text
    proposal = body.json()["current_proposal"]
    assert proposal["kind"] == "check_in"
    updates = proposal["payload"]["updates"]
    assert [(u["habit_name"], u["done"], u["value"]) for u in updates] == [
        ("Water", False, 6), ("Meditate", True, 10), ("Journal", False, None),
    ]
    # Nothing saved yet.
    assert client.get(f"/trackers/{t['id']}", headers=alice).json()["progress"] == []

    url = f"/ai/check-ins/{body.json()['id']}/proposals/{proposal['id']}/apply"
    applied = client.post(url, headers=alice, json={"include": [0, 1]}).json()
    assert applied["applied"] == [0, 1] and applied["notes_saved"] == [0]
    detail = client.get(f"/trackers/{t['id']}", headers=alice).json()
    assert {(p["habit_id"], p["completed"], p["value"]) for p in detail["progress"]} == {
        (water, False, 6), (meditate, True, 10),
    }
    assert detail["day_notes"]["0"] == "Long day at work"
    assert client.post(url, headers=alice, json={}).status_code == 409


def test_check_in_rejects_unknown_habits_and_needs_trackers(client, alice, bob, provider):
    assert client.post("/ai/check-ins", headers=bob, json={"content": "walked"}).json()["error_code"] == "NO_TRACKERS_TODAY"
    t = make_measured(client, alice)
    provider.queue(
        tool("propose_check_ins", {"summary": "x", "updates": [{"tracker_id": t["id"], "habit_id": 999, "done": True, "value": None}], "notes": [], "unmatched": []}),
        tool("propose_check_ins", {"summary": "Nothing matched.", "updates": [], "notes": [], "unmatched": ["walked"]}),
    )
    body = client.post("/ai/check-ins", headers=alice, json={"content": "walked"}).json()
    assert body["current_proposal"]["payload"]["unmatched"] == ["walked"]
    assert provider.tool_results(-1)[-1].is_error


# ── Insights ─────────────────────────────────────────────────────────────────

def test_insights_endpoint(client, alice, bob, past_tracker):
    body = client.get(f"/trackers/{past_tracker['id']}/insights", headers=alice).json()
    assert len(body["series"]) == 14 and body["series"][-1]["in_progress"] is True
    assert body["series"][0]["completion_percent"] == 100.0
    assert len(body["weekdays"]["weekdays"]) == 7 and body["weekdays"]["best"]
    assert {h["name"] for h in body["habits"]} == {"Walk", "Stretch", "Water"}
    assert body["trend"]["change_points"] is not None
    kinds = {h["kind"] for h in body["highlights"]}
    assert {"trend", "top_habit", "low_habit"} <= kinds
    assert client.get(f"/trackers/{past_tracker['id']}/insights", headers=bob).status_code == 404


# ── Weekly review ────────────────────────────────────────────────────────────

def review_args(change=None):
    return {
        "headline": "Good week, stretching slipped mid-week",
        "mood": "steady",
        "wins": [{"title": "Walk every day", "detail": "Walk was done on 7 of 7 days."}],
        "slips": [{"title": "Stretch", "detail": "Missed on days 9 and 10."}],
        "patterns": [],
        "suggestion": {"title": "Stretch right after the walk", "detail": "Pairing it may help."},
        "change": change,
    }


def test_weekly_review_with_applicable_change(client, alice, provider, past_tracker):
    walk, stretch, water = (h["id"] for h in past_tracker["habits"])
    change = {
        "summary": "Rename Stretch to a smaller habit.", "name": None, "description": None, "duration_days": None,
        "habits": [
            {"habit_id": walk, "name": "Walk", "kind": None, "target": None, "unit": None},
            {"habit_id": stretch, "name": "Stretch 5 min", "kind": None, "target": None, "unit": None},
            {"habit_id": water, "name": "Water", "kind": None, "target": None, "unit": None},
        ],
    }
    provider.queue(tool("submit_review", review_args(change)))
    response = client.post(f"/trackers/{past_tracker['id']}/ai/reviews", headers=alice)
    assert response.status_code == 201, response.text
    review = response.json()
    assert review["content"]["headline"].startswith("Good week")
    assert review["stats"]["period"]["days"] == 7
    assert review["proposal"]["status"] == "pending"
    # The data bundle is sent to the model, wrapped as data.
    assert "<tracker_data>" in provider.requests[0].messages[0].text

    listed = client.get(f"/trackers/{past_tracker['id']}/ai/reviews", headers=alice).json()
    assert [r["id"] for r in listed] == [review["id"]]

    # Apply through the assistant's normal flow.
    url = f"/trackers/{past_tracker['id']}/ai/conversations/{review['conversation_id']}/proposals/{review['proposal']['id']}/apply"
    assert client.post(url, headers=alice).status_code == 200
    tracker = client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()
    assert tracker["habits"][1]["name"] == "Stretch 5 min"
    assert client.get(f"/trackers/{past_tracker['id']}/ai/reviews", headers=alice).json()[0]["proposal"]["status"] == "applied"


def test_review_invalid_change_goes_back_to_model_and_new_tracker_has_no_data(client, alice, provider, past_tracker):
    bad = {"summary": "x", "name": None, "description": None, "duration_days": None,
           "habits": [{"habit_id": 99999, "name": "X", "kind": None, "target": None, "unit": None}]}
    provider.queue(tool("submit_review", review_args(bad)), tool("submit_review", review_args(None)))
    review = client.post(f"/trackers/{past_tracker['id']}/ai/reviews", headers=alice).json()
    assert review["proposal"] is None
    assert provider.tool_results(-1)[-1].is_error

    fresh = create_tracker(client, alice)
    response = client.post(f"/trackers/{fresh['id']}/ai/reviews", headers=alice)
    assert response.status_code == 409 and response.json()["error_code"] == "NOT_ENOUGH_DATA"
