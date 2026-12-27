"""Editing a tracker's setup after creation: PUT /trackers/{id}/structure."""
from datetime import date, timedelta

from tests.conftest import create_tracker
from tests.test_ai_assistant import ask, change, start, tool


def structure(client, headers, tracker_id, **body):
    return client.put(f"/trackers/{tracker_id}/structure", headers=headers, json=body)


def keep(tracker, **renames):
    return [{"habit_id": h["id"], "name": renames.get(h["name"], h["name"])} for h in tracker["habits"]]


def test_rename_reorder_and_edit_details(client, alice):
    tracker = create_tracker(client, alice)
    walk, read, water = tracker["habits"]
    response = structure(client, alice, tracker["id"], name="Evening Routine", description="  New  ", habits=[
        {"habit_id": water["id"], "name": "Drink 2L water"},
        {"habit_id": walk["id"], "name": "Walk"},
        {"habit_id": read["id"], "name": "Read"},
    ])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "Evening Routine" and body["description"] == "New"
    assert [(h["name"], h["position"]) for h in body["habits"]] == [("Drink 2L water", 0), ("Walk", 1), ("Read", 2)]


def test_added_habit_counts_from_today_only(client, alice, past_tracker):
    before = client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()
    response = structure(client, alice, past_tracker["id"], habits=keep(past_tracker) + [{"habit_id": None, "name": "Meditate"}])
    assert response.status_code == 200, response.text
    after = response.json()

    meditate = next(h for h in after["habits"] if h["name"] == "Meditate")
    assert meditate["start_day"] == 13 and meditate["position"] == 3
    # Locked past days aren't scored as misses for the new habit.
    assert after["missed_habits"] == before["missed_habits"] + 1          # only today's empty cell
    assert after["longest_streak"] == before["longest_streak"]
    assert "Meditate" not in after["history"]["days"]["12"]["habits"]

    # Today can be checked; a day before the habit existed can't.
    url = f"/trackers/{past_tracker['id']}/progress"
    ok = client.patch(url, headers=alice, json={"day_index": 13, "habit_id": meditate["id"], "completed": True})
    assert ok.status_code == 200, ok.text
    early = client.patch(url, headers=alice, json={"day_index": 12, "habit_id": meditate["id"], "completed": True})
    assert early.status_code == 409 and early.json()["error_code"] == "HABIT_NOT_STARTED"


def test_removed_habit_is_deleted_but_history_kept(client, alice, past_tracker):
    walk, stretch, water = past_tracker["habits"]
    response = structure(client, alice, past_tracker["id"], habits=[
        {"habit_id": walk["id"], "name": "Walk"}, {"habit_id": water["id"], "name": "Water"},
    ])
    body = response.json()
    assert [h["name"] for h in body["habits"]] == ["Walk", "Water"]
    assert all(p["habit_id"] != stretch["id"] for p in body["progress"])
    assert body["history"]["days"]["0"]["habits"]["Stretch"] is True


def test_duration_can_grow_and_shrink_but_not_below_started_days(client, alice, past_tracker):
    habits = keep(past_tracker)
    longer = structure(client, alice, past_tracker["id"], duration_days=60, habits=habits).json()
    assert longer["duration_days"] == 60
    assert longer["end_date"] == (date.fromisoformat(longer["start_date"]) + timedelta(days=59)).isoformat()

    assert structure(client, alice, past_tracker["id"], duration_days=14, habits=habits).status_code == 200
    too_short = structure(client, alice, past_tracker["id"], duration_days=13, habits=habits)
    assert too_short.status_code == 422 and too_short.json()["error_code"] == "DURATION_TOO_SHORT"


def test_start_date_only_changes_before_start(client, alice, past_tracker):
    later = date.today() + timedelta(days=5)
    upcoming = create_tracker(client, alice, start_date=later)
    moved = structure(client, alice, upcoming["id"], start_date=(later + timedelta(days=2)).isoformat(),
                      duration_days=10, habits=keep(upcoming)).json()
    assert moved["start_date"] == (later + timedelta(days=2)).isoformat()
    assert moved["end_date"] == (later + timedelta(days=11)).isoformat()
    assert moved["status"] == "upcoming"

    locked = structure(client, alice, past_tracker["id"], start_date=later.isoformat(), habits=keep(past_tracker))
    assert locked.status_code == 409 and locked.json()["error_code"] == "START_DATE_LOCKED"


def test_finished_tracker_needs_more_days_before_adding_habits(client, alice):
    done = create_tracker(client, alice, duration_days=5, start_date=date.today() - timedelta(days=10))
    new = keep(done) + [{"habit_id": None, "name": "Journal"}]
    blocked = structure(client, alice, done["id"], habits=new)
    assert blocked.status_code == 409 and blocked.json()["error_code"] == "TRACKER_ENDED"

    extended = structure(client, alice, done["id"], duration_days=20, habits=new).json()
    assert extended["status"] == "active"
    assert next(h for h in extended["habits"] if h["name"] == "Journal")["start_day"] == 10


def test_validation_and_ownership(client, alice, bob, past_tracker):
    walk = past_tracker["habits"][0]
    dup = structure(client, alice, past_tracker["id"], habits=[
        {"habit_id": walk["id"], "name": "Walk"}, {"habit_id": None, "name": "walk"},
    ])
    assert dup.status_code == 422 and dup.json()["error_code"] == "DUPLICATE_HABIT_NAME"
    empty = structure(client, alice, past_tracker["id"], habits=[])
    assert empty.status_code == 422
    other = structure(client, bob, past_tracker["id"], habits=keep(past_tracker))
    assert other.status_code == 404


def test_assistant_can_propose_adding_a_habit_and_extending(client, alice, provider, past_tracker):
    convo = start(client, alice, past_tracker["id"])
    habits = keep(past_tracker) + [{"habit_id": None, "name": "Sleep by 11pm"}]
    provider.queue(tool("propose_tracker_changes", {**change(habits=habits), "duration_days": 45}, text="Adding sleep."))
    proposal = ask(client, alice, past_tracker["id"], convo["id"], "add a sleep habit, run it longer").json()["current_proposal"]
    assert proposal["payload"]["revision"]["duration_days"] == 45
    assert proposal["payload"]["before"]["duration_days"] == 30

    base = f"/trackers/{past_tracker['id']}/ai/conversations/{convo['id']}/proposals/{proposal['id']}"
    assert client.post(f"{base}/apply", headers=alice).status_code == 200
    tracker = client.get(f"/trackers/{past_tracker['id']}", headers=alice).json()
    assert tracker["duration_days"] == 45
    assert tracker["habits"][-1]["name"] == "Sleep by 11pm" and tracker["habits"][-1]["start_day"] == 13
