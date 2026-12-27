"""Message text (Telegram HTML) and inline keyboards for the bot.

Callback data is kept under Telegram's 64-byte limit:
    ci:t:<proposal>:<i>   toggle a check-in item        ci:n:<proposal>:<i>  toggle a note
    ci:a:<proposal>       apply the check-in            ci:x:<proposal>      cancel it
    ci:q:<proposal>:<i>   answer a clarifying question
    td:c:<tracker>:<habit>         tick/untick a check habit today
    td:m:<tracker>:<habit>         open the amount keypad for a count/duration habit
    td:+:<tracker>:<habit>:<n>     add n            td:s / td:0 :<tracker>:<habit>  hit target / clear
    td:r                           back to the today list
    nt:<tracker>   save the waiting note there      nm:<tracker>   move the last note there
    rv:<tracker>                   weekly review    ra:<proposal>  apply a review's suggested change
"""
from __future__ import annotations

from html import escape

MAX_BUTTON = 60


def esc(text) -> str:
    return escape(str(text or ""), quote=False)


def clip(text: str, n: int = MAX_BUTTON) -> str:
    text = str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def button(text: str, data: str) -> dict:
    return {"text": clip(text), "callback_data": data}


def keyboard(rows: list[list[dict]]) -> dict:
    return {"inline_keyboard": [r for r in rows if r]}


def unit_of(h: dict) -> str:
    return "min" if h.get("kind") == "duration" else (h.get("unit") or "")


def amount(value, target, unit) -> str:
    return f"{value or 0}/{target} {unit}".strip()


# ── help / linking ───────────────────────────────────────────────────────────

HELP = (
    "<b>Just chat with me.</b> Tell me what you did, e.g.\n"
    "<i>walked 40 min, 5 glasses of water, skipped meditation</i>\n"
    "and I'll show what I'll log; tap <b>Apply</b>.\n\n"
    "/new – create a tracker with AI\n"
    "/trackers – your trackers: view, edit, pin, pause, delete\n"
    "/today – tap to check off today's habits\n"
    "/ask – chat with AI about a tracker (and change it)\n"
    "/note – save a note for today\n"
    "/review – AI review of your last 7 days\n"
    "/cancel – leave create/ask mode\n"
    "/unlink – disconnect this chat"
)

NOT_LINKED = (
    "👋 Hi! I'm your habit tracker bot.\n\n"
    "To connect, open the app → <b>Profile</b> → <b>Connect Telegram</b>. "
    "It opens this chat and links it to your account in one tap."
)

BAD_CODE = (
    "That connect link has expired or was already used.\n"
    "Open the app → <b>Profile</b> → <b>Connect Telegram</b> to get a fresh one."
)


def welcome(name: str) -> str:
    return f"✅ <b>Connected</b> as {esc(name)}.\n\n{HELP}"


# ── check-in ─────────────────────────────────────────────────────────────────

def _update_line(u: dict, on: bool) -> str:
    if u["kind"] != "check" and u.get("target") and not u.get("value"):
        change, mark = "<b>skipped</b>", "❌"
    elif u["kind"] != "check" and u.get("target"):
        unit = "min" if u["kind"] == "duration" else (u.get("unit") or "")
        change = f"{amount(u.get('before_value'), u['target'], unit)} → <b>{amount(u['value'], u['target'], unit)}</b>"
        mark = "✅" if u["done"] else "➕"
    else:
        change = "<b>done</b>" if u["done"] else "<b>skipped</b>"
        mark = "✅" if u["done"] else "❌"
    line = f"{mark} {esc(u['habit_name'])}: {change} · <i>{esc(u['tracker_name'])}</i>"
    return line if on else f"⬜ <s>{esc(u['habit_name'])}</s> · <i>{esc(u['tracker_name'])}</i>"


def check_in_message(proposal_id: int, payload: dict) -> tuple[str, dict | None]:
    if payload.get("clarify"):
        q = payload["clarify"]
        rows = [[button(opt, f"ci:q:{proposal_id}:{i}")] for i, opt in enumerate(q["options"])]
        rows.append([button("✖ Cancel", f"ci:x:{proposal_id}")])
        return f"🤔 {esc(q['question'])}", keyboard(rows)

    excluded = set(payload.get("excluded", []))
    excluded_notes = set(payload.get("excluded_notes", []))
    updates, notes = payload.get("updates", []), payload.get("notes", [])
    lines = [f"<b>Here's what I'll log for today</b>", f"<i>{esc(payload.get('summary'))}</i>", ""]
    lines += [_update_line(u, i not in excluded) for i, u in enumerate(updates)]
    for i, n in enumerate(notes):
        mark = "📝" if i not in excluded_notes else "⬜"
        lines.append(f"{mark} Note · <i>{esc(n['tracker_name'])}</i>: “{esc(n['text'])}”")
    if payload.get("unmatched"):
        lines += ["", f"<i>Not matched to a habit: {esc(', '.join(payload['unmatched']))}</i>"]
    if not updates and not notes:
        lines.append("Nothing matched today's habits. Try naming the habit, or use /today.")
        return "\n".join(lines), None

    rows = []
    for i, u in enumerate(updates):
        on = i not in excluded
        rows.append([button(f"{'✅' if on else '⬜'} {u['habit_name']} · {u['tracker_name']}", f"ci:t:{proposal_id}:{i}")])
    for i, n in enumerate(notes):
        on = i not in excluded_notes
        rows.append([button(f"{'✅' if on else '⬜'} 📝 Note · {n['tracker_name']}", f"ci:n:{proposal_id}:{i}")])
    count = len(updates) - len(excluded) + len(notes) - len(excluded_notes)
    rows.append([button(f"✅ Apply ({count})", f"ci:a:{proposal_id}"), button("✖ Cancel", f"ci:x:{proposal_id}")])
    lines += ["", "<i>Tap an item to untick it, then Apply.</i>"]
    return "\n".join(lines), keyboard(rows)


def check_in_done(payload: dict, applied: list[int], notes_saved: list[int], failed: list[dict]) -> str:
    lines = ["✅ <b>Logged</b>"]
    for i in applied:
        u = payload["updates"][i]
        lines.append(_update_line(u, True))
    for i in notes_saved:
        n = payload["notes"][i]
        lines.append(f"📝 Note saved · <i>{esc(n['tracker_name'])}</i>")
    for f in failed:
        lines.append(f"⚠️ {esc(f['message'])}")
    if len(lines) == 1:
        lines.append("Nothing was selected.")
    return "\n".join(lines)


# ── today ────────────────────────────────────────────────────────────────────

def today_message(context: list[dict], title: str | None = None) -> tuple[str, dict | None]:
    if not context:
        return "No trackers are running today.", None
    total = sum(len(t["habits"]) for t in context)
    done = sum(1 for t in context for h in t["habits"] if h["done_today"])
    header = f"<b>Today</b> · {done} of {total} done" + (" 🎉" if done == total else "")
    if title:
        header = f"<b>{esc(title)}</b> · today · {done} of {total} done"
    lines, rows = [header], []
    for t in context:
        lines.append(f"\n<b>{esc(t['tracker'])}</b> · day {t['day']}")
        rows.append([button(f"— {t['tracker']} —", "noop")])
        row = []
        for h in t["habits"]:
            measurable = h["kind"] != "check" and h.get("target")
            if measurable:
                label = f"{'✅' if h['done_today'] else '▫️'} {h['name']} {amount(h['value_today'], h['target'], unit_of(h))}"
                data = f"td:m:{t['tracker_id']}:{h['habit_id']}"
                lines.append(f"{'✅' if h['done_today'] else '▫️'} {esc(h['name'])} {amount(h['value_today'], h['target'], unit_of(h))}")
            else:
                label = f"{'✅' if h['done_today'] else '⬜'} {h['name']}"
                data = f"td:c:{t['tracker_id']}:{h['habit_id']}"
                lines.append(f"{'✅' if h['done_today'] else '⬜'} {esc(h['name'])}")
            row.append(button(label, data))
            if len(row) == 2:
                rows.append(row)
                row = []
        rows.append(row)
    lines.append("\n<i>Tap to check off, or just tell me what you did.</i>")
    return "\n".join(lines), keyboard(rows)


def amount_keypad(tracker: dict, habit: dict) -> tuple[str, dict]:
    unit = unit_of(habit)
    steps = (5, 10, 15, 30) if habit["kind"] == "duration" else (1, 2, 3, 5)
    t, h = tracker["tracker_id"], habit["habit_id"]
    text = (
        f"<b>{esc(habit['name'])}</b> · <i>{esc(tracker['tracker'])}</i>\n"
        f"Today: <b>{amount(habit['value_today'], habit['target'], unit)}</b>\nAdd:"
    )
    rows = [
        [button(f"+{n} {unit}".strip(), f"td:+:{t}:{h}:{n}") for n in steps],
        [button("🎯 Hit target", f"td:s:{t}:{h}"), button("↺ Clear", f"td:0:{t}:{h}")],
        [button("← Back to today", "td:r")],
    ]
    return text, keyboard(rows)


# ── notes / review ───────────────────────────────────────────────────────────

def tracker_picker(trackers: list[tuple[int, str]], prefix: str, extra: list[dict] | None = None) -> dict:
    rows = [[button(name, f"{prefix}:{tid}")] for tid, name in trackers]
    if extra:
        rows.append(extra)
    return keyboard(rows)


def review_message(review, tracker_name: str) -> tuple[str, dict | None]:
    c = review.content
    mood = {"great": "🌟 Great week", "steady": "👍 Steady", "struggling": "💪 Tough week"}.get(c.get("mood"), "")
    stats = review.stats or {}
    lines = [f"<b>Weekly review · {esc(tracker_name)}</b>", f"{mood} · {review.period_start:%b %d}–{review.period_end:%b %d}"]
    if stats.get("period"):
        delta = stats.get("change_points")
        trend = f" ({'+' if delta and delta > 0 else ''}{delta} pts)" if delta is not None else ""
        lines.append(f"<b>{stats['period']['completion_percent']}%</b> done{trend}")
    lines += ["", f"<b>{esc(c['headline'])}</b>"]
    for title, key, icon in (("What went well", "wins", "✅"), ("What slipped", "slips", "⚠️"), ("Patterns", "patterns", "🔎")):
        if c.get(key):
            lines += ["", f"<b>{title}</b>"]
            lines += [f"{icon} <b>{esc(p['title'])}</b>: {esc(p['detail'])}" for p in c[key]]
    s = c["suggestion"]
    lines += ["", "<b>💡 Try next week</b>", f"<b>{esc(s['title'])}</b>: {esc(s['detail'])}"]
    markup = None
    if review.proposal is not None and review.proposal.status == "pending":
        lines += ["", f"<i>Suggested change: {esc(review.proposal.payload.get('summary', ''))}</i>"]
        markup = keyboard([[button("✅ Apply this change", f"ra:{review.proposal.id}")]])
    text = "\n".join(lines)
    return text[:4000], markup


# ── AI chat text ─────────────────────────────────────────────────────────────

def md_to_html(text: str) -> str:
    """The assistant's small Markdown subset (**bold**, '-' bullets, '#' headings) as Telegram HTML."""
    import re
    out = []
    for raw in (text or "").splitlines():
        line = esc(raw.rstrip())
        heading = re.match(r"^#{1,6}\s+(.*)$", line)
        if heading:
            line = f"<b>{heading.group(1)}</b>"
        line = re.sub(r"^\s*[-*•]\s+", "• ", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        out.append(line)
    return "\n".join(out).strip()[:3800]


MODE_FOOTER = {
    "create": "\n\n<i>🆕 Creating a tracker · /cancel to stop</i>",
    "ask": "\n\n<i>🤖 Chatting about {name} · /done to leave</i>",
}


def mode_footer(mode: str | None, name: str = "") -> str:
    footer = MODE_FOOTER.get(mode or "")
    return footer.format(name=esc(name)) if footer else ""


# ── create with AI ───────────────────────────────────────────────────────────

def habit_label(h: dict) -> str:
    if h.get("kind") and h["kind"] != "check" and h.get("target"):
        unit = "min" if h["kind"] == "duration" else (h.get("unit") or "")
        return f"{h['name']}: {h['target']} {unit} / day".replace("  ", " ")
    return h["name"]


def creation_reply(conversation, show_proposal: bool) -> tuple[str, dict | None]:
    """The assistant's latest message, plus the proposal card and buttons when one is on screen."""
    last = next((m for m in reversed(conversation.messages) if m.role == "assistant"), None)
    text = md_to_html(last.content) if last else ""
    proposal = conversation.current_proposal if hasattr(conversation, "current_proposal") else None
    rows = []
    if show_proposal and proposal is not None:
        p = proposal.payload
        habits = "\n".join(f"  ▫️ {esc(habit_label(h))}" for h in p.get("habits", []))
        text += (
            f"\n\n📋 <b>{esc(p.get('name'))}</b>\n"
            + (f"<i>{esc(p.get('description'))}</i>\n" if p.get("description") else "")
            + f"🗓 {p.get('duration_days')} days from {esc(p.get('start_date'))}\n{habits}\n\n"
            "<i>Want changes? Just type them, e.g. “make it 21 days”.</i>"
        )
        rows.append([button("✅ Create tracker", f"cr:ok:{conversation.id}:{proposal.version}")])
    elif sum(1 for m in conversation.messages if m.role == "user") >= 1:
        rows.append([button("🪄 Draft my tracker now", f"cr:gen:{conversation.id}")])
    rows.append([button("✖ Cancel", f"cr:x:{conversation.id}")])
    return text + mode_footer("create"), keyboard(rows)


# ── trackers: list, card, insights ───────────────────────────────────────────

STATUS_ICON = {"active": "🟢", "upcoming": "🕒", "completed": "🏁", "paused": "⏸"}


def trackers_list(summaries: list) -> tuple[str, dict | None]:
    if not summaries:
        return "You don't have any trackers yet. Send /new to create one with AI.", keyboard(
            [[button("🆕 Create a tracker with AI", "cr:new")]])
    lines = ["<b>Your trackers</b>"]
    rows = []
    for t in summaries:
        pin = "📌 " if t.is_pinned else ""
        streak = f" · 🔥 {t.current_streak}d" if t.current_streak else ""
        lines.append(f"{STATUS_ICON.get(t.status.value, '')} {pin}<b>{esc(t.name)}</b> · {t.completion_percent}%{streak}")
        rows.append([button(f"{pin}{t.name}", f"tk:o:{t.id}")])
    rows.append([button("🆕 New tracker with AI", "cr:new")])
    return "\n".join(lines), keyboard(rows)


def tracker_card(detail, insights: dict | None) -> tuple[str, dict]:
    d = detail
    status = d.status.value
    lines = [
        f"{STATUS_ICON.get(status, '')} <b>{esc(d.name)}</b>" + (" 📌" if d.is_pinned else ""),
        f"<i>{esc(d.description)}</i>" if d.description else None,
        f"Day {min(d.days_elapsed, d.duration_days)} of {d.duration_days} · {status}",
        f"<b>{d.completion_percent}%</b> done · 🔥 {d.current_streak}d · best {d.longest_streak}d",
    ]
    if insights:
        trend = insights["trend"]
        if trend.get("change_points") is not None:
            ch = trend["change_points"]
            lines.append(f"Last 7 days: {trend['recent']['completion_percent']}% ({'+' if ch > 0 else ''}{ch} pts)")
        wd = insights["weekdays"]
        if wd.get("best") and wd["best"] != wd.get("worst"):
            lines.append(f"Strongest: {wd['best']} · Toughest: {wd['worst']}")
    lines += ["", "<b>Habits</b>"] + [f"▫️ {esc(habit_label(h.model_dump() if hasattr(h, 'model_dump') else h))}" for h in d.habits]
    t = d.id
    paused = status == "paused"
    rows = [
        [button("📋 Today", f"tk:t:{t}"), button("📊 Insights", f"tk:i:{t}")],
        [button("🤖 Ask AI / Edit", f"tk:a:{t}")],
        [button("📌 Unpin" if d.is_pinned else "📌 Pin", f"tk:p:{t}"),
         button("▶️ Resume" if paused else "⏸ Pause", f"tk:z:{t}"),
         button("🗑 Delete", f"tk:d:{t}")],
        [button("← All trackers", "tk:l")],
    ]
    text = "\n".join(line for line in lines if line is not None)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text, keyboard(rows)


def insights_text(name: str, insights: dict) -> str:
    lines = [f"📊 <b>Insights · {esc(name)}</b>"]
    for h in insights.get("highlights", [])[:6]:
        icon = "✅" if h["tone"] == "positive" else "⚠️" if h["tone"] == "negative" else "•"
        lines.append(f"{icon} <b>{esc(h['title'])}</b>: {esc(h['detail'])}")
    habits = insights.get("habits", [])
    if habits:
        lines += ["", "<b>Habits</b> (done on % of days)"]
        for h in habits:
            filled = round(h["completion_rate"] / 10)
            bar = "█" * filled + "░" * (10 - filled)
            lines.append(f"<code>{bar}</code> {h['completion_rate']}% · {esc(h['name'])}")
    wd = insights.get("weekdays", {}).get("weekdays", [])
    if any(w["days_counted"] for w in wd):
        lines += ["", "<b>By weekday</b>"]
        lines.append(" ".join(f"{w['short']} {round(w['completion_percent'])}%" for w in wd if w["days_counted"]))
    if len(lines) == 1:
        lines.append("Not enough finished days yet. Check back tomorrow.")
    return "\n".join(lines)[:4000]


# ── assistant (ask / edit) ───────────────────────────────────────────────────

def change_card(proposal) -> str:
    p = proposal.payload
    rev, before = p["revision"], p["before"]
    lines = ["", f"✏️ <b>Suggested change</b>: {esc(p.get('summary'))}"]
    if rev.get("name"):
        lines.append(f"Name: <s>{esc(before['name'])}</s> → <b>{esc(rev['name'])}</b>")
    if rev.get("duration_days"):
        lines.append(f"Duration: <s>{before['duration_days']} days</s> → <b>{rev['duration_days']} days</b>")
    if rev.get("description") is not None:
        lines.append(f"Description: {esc(rev['description']) or '(removed)'}")
    names = {h["habit_id"]: h["name"] for h in before["habits"]}
    kept = {h["habit_id"] for h in rev["habits"] if h.get("habit_id") is not None}
    for h in rev["habits"]:
        if h.get("habit_id") is None:
            lines.append(f"➕ <b>{esc(habit_label(h))}</b> (counts from today)")
        elif names.get(h["habit_id"]) != h["name"]:
            lines.append(f"✏️ <s>{esc(names.get(h['habit_id']))}</s> → <b>{esc(h['name'])}</b>")
    for hid, name in names.items():
        if hid not in kept:
            lines.append(f"➖ <s>{esc(name)}</s> (removed)")
    return "\n".join(lines)


def assistant_reply(conversation, tracker_id: int, tracker_name: str) -> tuple[str, dict | None]:
    last = next((m for m in reversed(conversation.messages) if m.role == "assistant"), None)
    text = md_to_html(last.content) if last else ""
    markup = None
    if last is not None and last.proposal_id:
        proposal = next((p for p in conversation.proposals if p.id == last.proposal_id), None)
        if proposal is not None and proposal.status == "pending":
            text += "\n" + change_card(proposal)
            markup = keyboard([[button("✅ Apply", f"as:a:{tracker_id}:{conversation.id}:{proposal.id}"),
                                button("✖ Dismiss", f"as:d:{tracker_id}:{conversation.id}:{proposal.id}")]])
    return text[:3900] + mode_footer("ask", tracker_name), markup
