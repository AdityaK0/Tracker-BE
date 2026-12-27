"""
TelegramBot — turns one Telegram update into app actions.

Who is talking is decided only by Telegram's chat_id → TelegramLink → user.
Everything the bot does goes through the same services as the web app
(CheckInService, TrackerService, TrackerReviewService, ...), so ownership,
locked days and AI rate limits apply exactly as they do in the browser.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ai.checkin_service import CheckInService, today_context
from ai.models import TrackerReview
from ai.providers.base import AIProvider
from ai.tools import MAX_DAY_NOTE_CHARS, save_day_note
from trackers.models import Tracker, TrackerStatus
from trackers.service import TrackerService
from users.models import User
from utils.exceptions import AppException

from . import render
from .client import TelegramClient, TelegramError
from .link_service import TelegramLinkService
from .models import TelegramLink

logger = logging.getLogger(__name__)

COMMANDS = [
    ("new", "Create a tracker with AI"),
    ("trackers", "View and manage your trackers"),
    ("today", "Check off today's habits"),
    ("ask", "Chat with AI about a tracker"),
    ("note", "Save a note for today"),
    ("review", "AI review of your last 7 days"),
    ("cancel", "Leave create / ask mode"),
    ("help", "What I can do"),
    ("unlink", "Disconnect this chat"),
]


_STOPWORDS = {
    "the", "and", "for", "with", "today", "done", "did", "was", "were", "have", "had", "day", "daily", "minutes",
    "min", "mins", "my", "this", "that", "not", "but", "very", "felt", "feel", "good", "bad", "got", "just", "some",
    "complete", "completed", "finish", "finished",
}


def _words(text: str) -> set[str]:
    import re
    out = set()
    for word in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(word) < 3 or word in _STOPWORDS or word.isdigit():
            continue
        out.add(word[:-1] if word.endswith("s") and len(word) > 3 else word)   # quants → quant
    return out


def guess_tracker(context: list[dict], text: str) -> dict | None:
    """The tracker a note is clearly about, from overlap with tracker and habit names; None if unclear."""
    note = _words(text)
    if not note:
        return None
    scored = []
    for t in context:
        vocab = _words(t["tracker"]) | {w for h in t["habits"] for w in _words(h["name"])}
        hits = note & vocab
        partial = {n for n in note - hits for v in vocab if len(n) >= 4 and (v.startswith(n) or n.startswith(v))}
        scored.append((len(hits) + 0.5 * len(partial), t))      # partial: "quant" ~ "quantitative"
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def _default_provider() -> AIProvider:
    from ai.providers.factory import get_ai_provider
    return get_ai_provider()


class TelegramBot:
    def __init__(self, db: Session, client: TelegramClient,
                 provider_factory: Callable[[], AIProvider] = _default_provider):
        self.db = db
        self.client = client
        self._provider_factory = provider_factory
        self.links = TelegramLinkService(db)

    # ── entry point ──────────────────────────────────────────────────────────

    def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            self._on_callback(update["callback_query"])
        elif "message" in update:
            self._on_message(update["message"])

    def _send(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        self.client.send_message(chat_id, text, markup)

    def _provider(self, chat_id: int) -> AIProvider | None:
        try:
            return self._provider_factory()
        except AppException:
            self._send(chat_id, "The AI isn't set up on the server, so I can't read messages yet. Use /today to tap habits.")
            return None

    # ── messages ─────────────────────────────────────────────────────────────

    def _on_message(self, message: dict) -> None:
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return                                  # only one-to-one chats are linked to accounts
        chat_id = chat["id"]
        text = (message.get("text") or "").strip()
        if not text:
            self._send(chat_id, "I can read text messages. Tell me what you did today.")
            return

        command, _, arg = text.partition(" ")
        command = command.split("@")[0].lower() if command.startswith("/") else ""
        arg = arg.strip()
        sender = message.get("from", {})

        if command in ("/start", "/link"):
            if arg:
                self._link(chat_id, arg, sender)
                return
            link = self.links.get_by_chat(chat_id)
            self._send(chat_id, render.HELP if link else render.NOT_LINKED)
            return

        link = self.links.get_by_chat(chat_id)
        if link is None:
            self._send(chat_id, render.NOT_LINKED)
            return

        handlers = {
            "/help": lambda: self._send(chat_id, render.HELP),
            "/new": lambda: self._start_create(link, arg),
            "/trackers": lambda: self._trackers(link),
            "/ask": lambda: self._ask(link, arg),
            "/cancel": lambda: self._leave_mode(link),
            "/done": lambda: self._leave_mode(link),
            "/today": lambda: self._today(link),
            "/note": lambda: self._note(link, arg),
            "/review": lambda: self._review(link, arg),
            "/unlink": lambda: self._unlink(chat_id),
        }
        if command in handlers:
            handlers[command]()
        elif command:
            self._send(chat_id, "I don't know that command.\n\n" + render.HELP)
        else:
            mode = (link.state or {}).get("mode")
            if mode == "create":
                self._create_message(link, text)
            elif mode == "ask":
                self._ask_message(link, text)
            else:
                self._check_in(link, text)

    def _link(self, chat_id: int, code: str, sender: dict) -> None:
        name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or None
        link = self.links.consume(code, chat_id, sender.get("username"), name)
        if link is None:
            self._send(chat_id, render.BAD_CODE)
            return
        user = self.db.get(User, link.user_id)
        display = (user.fullname or user.username) if user else "your account"
        self._send(chat_id, render.welcome(display))
        self._today(link)

    def _unlink(self, chat_id: int) -> None:
        self.links.unlink_chat(chat_id)
        self._send(chat_id, "Disconnected. You can reconnect any time from the app (Profile → Connect Telegram).")

    # ── check-in ─────────────────────────────────────────────────────────────

    def _check_in(self, link: TelegramLink, text: str, clarification: str | None = None) -> None:
        provider = self._provider(link.chat_id)
        if provider is None:
            return
        self.client.send_typing(link.chat_id)
        try:
            conversation = CheckInService(self.db, provider).create(
                link.user_id, text[:2000], clarification=clarification, chat=True,
            )
        except AppException as exc:
            if exc.error_code == "NO_TRACKERS_TODAY":
                self._send(link.chat_id, "You have no trackers running today. Want to create one? Send /new and describe your goal.",
                           render.keyboard([[render.button("🆕 Create a tracker with AI", "cr:new")]]))
                return
            self._send(link.chat_id, f"⚠️ {render.esc(exc.message)}")
            return
        proposal = next((p for p in conversation.proposals if p.status == "pending"), None)
        if proposal is None:                           # a chat reply (greeting, question, off-topic)
            reply = next((m for m in reversed(conversation.messages) if m.role == "assistant"), None)
            self._send(link.chat_id, render.md_to_html(reply.content if reply else "🙂"))
            return
        body, markup = render.check_in_message(proposal.id, proposal.payload)
        self._send(link.chat_id, body, markup)

    def _check_in_callback(self, link: TelegramLink, msg: dict, parts: list[str]) -> str | None:
        action, proposal_id = parts[1], int(parts[2])
        service = CheckInService(self.db)
        proposal = service.get_proposal(link.user_id, proposal_id)
        if proposal.status != "pending":
            self.client.edit_message(link.chat_id, msg["message_id"], f"This check-in was already {proposal.status}.")
            return None
        payload = proposal.payload

        if action in ("t", "n"):
            key = "excluded" if action == "t" else "excluded_notes"
            current = set(payload.get(key, []))
            index = int(parts[3])
            current.symmetric_difference_update({index})
            proposal = service.set_excluded(link.user_id, proposal_id, **{key: sorted(current)})
            body, markup = render.check_in_message(proposal_id, proposal.payload)
            self.client.edit_message(link.chat_id, msg["message_id"], body, markup)
            return None

        conversation_id = service.conversation_for_proposal(link.user_id, proposal_id)
        if action == "x":
            service.dismiss(link.user_id, conversation_id, proposal_id)
            self.client.edit_message(link.chat_id, msg["message_id"], "✖ Cancelled. Nothing was logged.")
            return "Cancelled"

        if action == "q":
            option = payload["clarify"]["options"][int(parts[3])]
            service.dismiss(link.user_id, conversation_id, proposal_id)
            self.client.edit_message(
                link.chat_id, msg["message_id"],
                f"🤔 {render.esc(payload['clarify']['question'])}\n→ <b>{render.esc(option)}</b>",
            )
            self._check_in(link, payload.get("text") or "", clarification=option)
            return None

        if action == "a":
            excluded = set(payload.get("excluded", []))
            excluded_notes = set(payload.get("excluded_notes", []))
            include = [i for i in range(len(payload.get("updates", []))) if i not in excluded]
            include_notes = [i for i in range(len(payload.get("notes", []))) if i not in excluded_notes]
            result = service.apply(link.user_id, conversation_id, proposal_id, include, include_notes)
            text = render.check_in_done(payload, result["applied"], result["notes_saved"], result["failed"])
            self.client.edit_message(
                link.chat_id, msg["message_id"], text,
                render.keyboard([[render.button("📋 Show today", "td:r")]]),
            )
            return "Logged ✅"
        return None

    # ── today (tap to check) ─────────────────────────────────────────────────

    def _context(self, link: TelegramLink) -> list[dict]:
        """Today's habits across all of the user's trackers."""
        return today_context(self.db, link.user_id, date.today())

    def _today(self, link: TelegramLink, edit_message_id: int | None = None) -> None:
        body, markup = render.today_message(self._context(link))
        if edit_message_id:
            self.client.edit_message(link.chat_id, edit_message_id, body, markup)
        else:
            self._send(link.chat_id, body, markup)

    def _today_callback(self, link: TelegramLink, msg: dict, parts: list[str]) -> str | None:
        action = parts[1]
        if action == "r":
            self._today(link, msg["message_id"])
            return None
        tracker_id, habit_id = int(parts[2]), int(parts[3])
        context = {t["tracker_id"]: t for t in today_context(self.db, link.user_id, date.today(), tracker_id=tracker_id)}
        tracker = context.get(tracker_id)
        habit = next((h for h in tracker["habits"] if h["habit_id"] == habit_id), None) if tracker else None
        if habit is None:
            self._today(link, msg["message_id"])
            return "That habit isn't available today"

        if action == "m":
            body, markup = render.amount_keypad(tracker, habit)
            self.client.edit_message(link.chat_id, msg["message_id"], body, markup)
            return None

        service = TrackerService(self.db)
        try:
            if action == "c":
                service.update_progress(tracker_id, link.user_id, tracker["day_index"], habit_id, completed=not habit["done_today"])
                toast = f"{habit['name']}: {'undone' if habit['done_today'] else 'done ✅'}"
            else:
                current = habit["value_today"] or 0
                value = {"+": current + int(parts[4]) if len(parts) > 4 else current, "s": habit["target"], "0": 0}[action]
                service.update_progress(tracker_id, link.user_id, tracker["day_index"], habit_id, value=value)
                toast = f"{habit['name']}: {render.amount(value, habit['target'], render.unit_of(habit))}"
        except AppException as exc:
            return exc.message[:190]

        if action in ("+", "s", "0"):
            fresh = today_context(self.db, link.user_id, date.today(), tracker_id=tracker_id)[0]
            fresh_habit = next(h for h in fresh["habits"] if h["habit_id"] == habit_id)
            if action == "+" and not fresh_habit["done_today"]:
                body, markup = render.amount_keypad(fresh, fresh_habit)
                self.client.edit_message(link.chat_id, msg["message_id"], body, markup)
                return toast
        self._today(link, msg["message_id"])
        return toast

    def _running_trackers(self, user_id: int) -> list[Tracker]:
        today = date.today()
        return list(self.db.scalars(
            select(Tracker).where(
                Tracker.user_id == user_id, Tracker.is_active == True,  # noqa: E712
                Tracker.start_date <= today, Tracker.end_date >= today, Tracker.status != TrackerStatus.paused,
            ).order_by(Tracker.id)
        ).all())

    # ── notes ────────────────────────────────────────────────────────────────

    def _note(self, link: TelegramLink, text: str) -> None:
        if not text:
            self._send(link.chat_id, "Write the note after the command, e.g. <code>/note knee was sore, took it easy</code>")
            return
        context = self._context(link)
        if not context:
            self._send(link.chat_id, "No trackers are running today, so there's no day to add a note to.")
            return
        target = context[0] if len(context) == 1 else guess_tracker(context, text)
        if target is not None:
            self._save_note(link, target, text, others=[t for t in context if t is not target])
            return
        link.state = {**(link.state or {}), "pending_note": text[:MAX_DAY_NOTE_CHARS]}
        self.db.commit()
        self._send(link.chat_id, f"📝 “{render.esc(text[:200])}”\nWhich tracker is this note for?",
                   render.tracker_picker([(t["tracker_id"], t["tracker"]) for t in context], "nt"))

    def _save_note(self, link: TelegramLink, tracker: dict, text: str, message_id: int | None = None,
                   others: list[dict] | None = None) -> None:
        existing = (tracker.get("note_today") or "").strip()
        note = f"{existing}\n{text}" if existing else text
        save_day_note(self.db, link.user_id, tracker["tracker_id"], tracker["day_index"], note[:MAX_DAY_NOTE_CHARS])
        # Remember it so a wrong guess can be moved with one tap.
        link.state = {**{k: v for k, v in (link.state or {}).items() if k != "pending_note"},
                      "last_note": {"tracker_id": tracker["tracker_id"], "text": text[:MAX_DAY_NOTE_CHARS]}}
        self.db.commit()
        reply = f"📝 Saved to today's note in <b>{render.esc(tracker['tracker'])}</b>:\n“{render.esc(text[:300])}”"
        markup = None
        if others:
            markup = render.keyboard([[render.button(f"↪ Move to {t['tracker']}", f"nm:{t['tracker_id']}")] for t in others[:4]])
        if message_id:
            self.client.edit_message(link.chat_id, message_id, reply, markup)
        else:
            self._send(link.chat_id, reply, markup)

    def _move_note(self, link: TelegramLink, msg: dict, to_tracker_id: int) -> str | None:
        last = (link.state or {}).get("last_note")
        context = {t["tracker_id"]: t for t in today_context(self.db, link.user_id, date.today())}
        source, target = (context.get(last["tracker_id"]) if last else None), context.get(to_tracker_id)
        if not last or source is None or target is None:
            return "That note can't be moved any more"
        remaining = [line for line in (source.get("note_today") or "").split("\n") if line.strip() != last["text"].strip()]
        save_day_note(self.db, link.user_id, source["tracker_id"], source["day_index"], "\n".join(remaining).strip())
        self._save_note(link, target, last["text"], msg.get("message_id"),
                        others=[t for t in context.values() if t["tracker_id"] != to_tracker_id])
        return f"Moved to {target['tracker']}"

    # ── weekly review ────────────────────────────────────────────────────────

    def _review(self, link: TelegramLink, arg: str = "") -> None:
        trackers = self._running_trackers(link.user_id)
        if arg:
            trackers = [t for t in trackers if arg.lower() in t.name.lower()] or trackers
        if not trackers:
            self._send(link.chat_id, "You have no running trackers to review.")
        elif len(trackers) == 1:
            self.send_review(link, trackers[0].id)
        else:
            self._send(link.chat_id, "Review which tracker?", render.tracker_picker([(t.id, t.name) for t in trackers], "rv"))

    def send_review(self, link: TelegramLink, tracker_id: int) -> bool:
        from ai.review_service import TrackerReviewService
        provider = self._provider(link.chat_id)
        if provider is None:
            return False
        self.client.send_typing(link.chat_id)
        try:
            review = TrackerReviewService(self.db, provider).generate(link.user_id, tracker_id)
        except AppException as exc:
            self._send(link.chat_id, f"⚠️ {render.esc(exc.message)}")
            return False
        tracker = self.db.get(Tracker, tracker_id)
        body, markup = render.review_message(review, tracker.name if tracker else "")
        self._send(link.chat_id, body, markup)
        return True

    def _apply_review_change(self, link: TelegramLink, msg: dict, proposal_id: int) -> str:
        from ai.assistant_service import TrackerAssistantService
        review = self.db.scalar(select(TrackerReview).where(
            TrackerReview.proposal_id == proposal_id, TrackerReview.user_id == link.user_id,
        ))
        if review is None or review.conversation_id is None:
            return "That suggestion is no longer available"
        try:
            TrackerAssistantService(self.db).apply_proposal(link.user_id, review.tracker_id, review.conversation_id, proposal_id)
        except AppException as exc:
            return exc.message[:190]
        self.client.edit_message(link.chat_id, msg["message_id"], render.esc(msg.get("text", "Weekly review")[:3900]) + "\n\n✅ Change applied.")
        return "Tracker updated ✅"

    # ── chat modes ───────────────────────────────────────────────────────────

    def _set_mode(self, link: TelegramLink, **state) -> None:
        keep = {k: v for k, v in (link.state or {}).items() if k == "pending_note"}
        link.state = {**keep, **state}
        self.db.commit()

    def _leave_mode(self, link: TelegramLink, silent: bool = False) -> None:
        from ai.creation_service import TrackerCreationService
        state = link.state or {}
        if state.get("mode") == "create" and state.get("conversation_id"):
            try:
                TrackerCreationService(self.db).abandon(link.user_id, state["conversation_id"])
            except AppException:
                pass
        had_mode = bool(state.get("mode"))
        self._set_mode(link)
        if not silent:
            self._send(link.chat_id, "👍 Back to normal chat. Tell me what you did today, or /help." if had_mode
                       else "Nothing to cancel. Tell me what you did today, or /help.")

    # ── create a tracker with AI ─────────────────────────────────────────────

    def _start_create(self, link: TelegramLink, first_text: str = "") -> None:
        from ai.creation_service import TrackerCreationService
        provider = self._provider(link.chat_id)
        if provider is None:
            return
        if (link.state or {}).get("mode"):
            self._leave_mode(link, silent=True)
        conversation = TrackerCreationService(self.db, provider).start(link.user_id)
        self._set_mode(link, mode="create", conversation_id=conversation.id)
        if first_text:
            self._create_message(link, first_text)
            return
        self._send(
            link.chat_id,
            "🆕 <b>Let's create a tracker.</b>\nDescribe what you want to achieve, e.g. "
            "<i>“drink more water and sleep earlier for a month”</i>. I'll ask a couple of questions, then propose a plan."
            + render.mode_footer("create"),
            render.keyboard([[render.button("✖ Cancel", f"cr:x:{conversation.id}")]]),
        )

    def _create_reply(self, link: TelegramLink, conversation, message_id: int | None = None) -> None:
        from ai.schema import conversation_out
        out = conversation_out(conversation)
        last = next((m for m in reversed(out.messages) if m.role == "assistant"), None)
        show = bool(out.current_proposal and last and last.proposal_id == out.current_proposal.id)
        body, markup = render.creation_reply(out, show)
        if message_id:
            self.client.edit_message(link.chat_id, message_id, body, markup)
        else:
            self._send(link.chat_id, body, markup)

    def _create_message(self, link: TelegramLink, text: str) -> None:
        from ai.creation_service import TrackerCreationService
        provider = self._provider(link.chat_id)
        if provider is None:
            return
        self.client.send_typing(link.chat_id)
        try:
            conversation = TrackerCreationService(self.db, provider).send_message(
                link.user_id, link.state["conversation_id"], text[:2000],
            )
        except AppException as exc:
            if exc.error_code in ("CONVERSATION_CLOSED", "CONVERSATION_NOT_FOUND"):
                self._set_mode(link)
                self._send(link.chat_id, "That planning chat has ended. Send /new to start again.")
                return
            self._send(link.chat_id, f"⚠️ {render.esc(exc.message)}" + render.mode_footer("create"))
            return
        self._create_reply(link, conversation)

    def _create_callback(self, link: TelegramLink, msg: dict, parts: list[str]) -> str | None:
        from ai.creation_service import TrackerCreationService
        action = parts[1]
        if action == "new":
            self._start_create(link)
            return None
        conversation_id = int(parts[2])
        if action == "x":
            try:
                TrackerCreationService(self.db).abandon(link.user_id, conversation_id)
            except AppException:
                pass
            if (link.state or {}).get("conversation_id") == conversation_id:
                self._set_mode(link)
            self.client.edit_message(link.chat_id, msg["message_id"], "✖ Tracker creation cancelled.")
            return "Cancelled"
        provider = self._provider(link.chat_id) if action == "gen" else None
        service = TrackerCreationService(self.db, provider)
        if action == "gen":
            if provider is None:
                return None
            self.client.send_typing(link.chat_id)
            conversation = service.generate_proposal(link.user_id, conversation_id)
            self._create_reply(link, conversation)
            return None
        if action == "ok":
            tracker_id, _ = service.confirm(link.user_id, conversation_id, int(parts[3]))
            if (link.state or {}).get("conversation_id") == conversation_id:
                self._set_mode(link)
            self.client.edit_message(link.chat_id, msg["message_id"], render.esc((msg.get("text") or "")[:3500]) + "\n\n✅ <b>Created!</b>")
            self._send_tracker_card(link, tracker_id, intro="🎉 Your tracker is ready. Tell me what you did any time, or tap below.")
            return "Tracker created 🎉"
        return None

    # ── trackers: list and card ──────────────────────────────────────────────

    def _trackers(self, link: TelegramLink, message_id: int | None = None) -> None:
        service = TrackerService(self.db)
        service.repo.sync_statuses()
        body, markup = render.trackers_list(service.list_trackers(link.user_id))
        if message_id:
            self.client.edit_message(link.chat_id, message_id, body, markup)
        else:
            self._send(link.chat_id, body, markup)

    def _card(self, link: TelegramLink, tracker_id: int) -> tuple[str, dict]:
        from trackers.analytics_service import TrackerAnalyticsService
        detail = TrackerService(self.db).get_detail(tracker_id, link.user_id)
        try:
            insights = TrackerAnalyticsService(self.db).load(tracker_id, link.user_id).insights()
        except AppException:
            insights = None
        return render.tracker_card(detail, insights)

    def _send_tracker_card(self, link: TelegramLink, tracker_id: int, message_id: int | None = None, intro: str = "") -> None:
        body, markup = self._card(link, tracker_id)
        if intro:
            body = f"{intro}\n\n{body}"
        if message_id:
            self.client.edit_message(link.chat_id, message_id, body, markup)
        else:
            self._send(link.chat_id, body, markup)

    def _tracker_callback(self, link: TelegramLink, msg: dict, parts: list[str]) -> str | None:
        from trackers.analytics_service import TrackerAnalyticsService
        from trackers.schema import TrackerUpdate
        from trash.service import TrashService
        action = parts[1]
        mid = msg.get("message_id")
        if action == "l":
            self._trackers(link, mid)
            return None
        tracker_id = int(parts[2])
        service = TrackerService(self.db)

        if action == "u":                                 # undo delete (restore from trash)
            TrashService(self.db).restore_tracker(tracker_id, link.user_id)
            self._send_tracker_card(link, tracker_id, mid, intro="↩ Restored.")
            return "Restored"
        tracker = service.repo.get_by_id(tracker_id, link.user_id)
        if tracker is None:
            self._trackers(link, mid)
            return "That tracker no longer exists"

        if action == "o":
            self._send_tracker_card(link, tracker_id, mid)
        elif action == "t":
            context = today_context(self.db, link.user_id, date.today(), tracker_id=tracker_id)
            body, markup = render.today_message(context, tracker.name)
            self.client.edit_message(link.chat_id, mid, body, markup or render.keyboard([[render.button("← Back", f"tk:o:{tracker_id}")]]))
        elif action == "i":
            insights = TrackerAnalyticsService(self.db).load(tracker_id, link.user_id).insights()
            self._send(link.chat_id, render.insights_text(tracker.name, insights),
                       render.keyboard([[render.button(f"← {tracker.name}", f"tk:o:{tracker_id}")]]))
        elif action == "a":
            self._start_ask(link, tracker_id)
        elif action == "p":
            tracker.is_pinned = not tracker.is_pinned
            service.repo.update(tracker)
            self._send_tracker_card(link, tracker_id, mid)
            return "Pinned 📌" if tracker.is_pinned else "Unpinned"
        elif action == "z":
            paused = tracker.status == TrackerStatus.paused
            service.update(tracker_id, link.user_id, TrackerUpdate(status=TrackerStatus.active if paused else TrackerStatus.paused))
            if paused:
                service.repo.sync_statuses()             # back to active/upcoming/completed by date
            self._send_tracker_card(link, tracker_id, mid)
            return "Resumed ▶️" if paused else "Paused ⏸"
        elif action == "d":
            self.client.edit_message(
                link.chat_id, mid,
                f"🗑 Move <b>{render.esc(tracker.name)}</b> to trash?\nYou can restore it later from Trash in the app.",
                render.keyboard([[render.button("Yes, delete", f"tk:D:{tracker_id}"), render.button("Cancel", f"tk:o:{tracker_id}")]]),
            )
        elif action == "D":
            name = tracker.name
            service.delete(tracker_id, link.user_id)
            if (link.state or {}).get("tracker_id") == tracker_id:
                self._set_mode(link)
            self.db.commit()
            self.client.edit_message(
                link.chat_id, mid, f"🗑 Moved <b>{render.esc(name)}</b> to trash.",
                render.keyboard([[render.button("↩ Undo", f"tk:u:{tracker_id}"), render.button("All trackers", "tk:l")]]),
            )
            return "Moved to trash"
        return None

    # ── ask / edit a tracker with AI ─────────────────────────────────────────

    def _ask(self, link: TelegramLink, arg: str = "") -> None:
        trackers = [t for t in self._all_trackers(link.user_id)]
        if arg:
            match = [t for t in trackers if arg.lower() in t.name.lower()]
            if len(match) == 1:
                self._start_ask(link, match[0].id)
                return
        if len(trackers) == 1:
            self._start_ask(link, trackers[0].id)
        elif not trackers:
            self._send(link.chat_id, "You don't have any trackers yet. Send /new to create one.")
        else:
            self._send(link.chat_id, "Which tracker do you want to talk about?",
                       render.tracker_picker([(t.id, t.name) for t in trackers], "ak"))

    def _all_trackers(self, user_id: int) -> list[Tracker]:
        return list(self.db.scalars(
            select(Tracker).where(Tracker.user_id == user_id, Tracker.is_active == True).order_by(Tracker.id)  # noqa: E712
        ).all())

    def _start_ask(self, link: TelegramLink, tracker_id: int) -> None:
        from ai.assistant_service import TrackerAssistantService
        provider = self._provider(link.chat_id)
        if provider is None:
            return
        if (link.state or {}).get("mode"):
            self._leave_mode(link, silent=True)
        try:
            conversation = TrackerAssistantService(self.db, provider).start(link.user_id, tracker_id)
        except AppException as exc:
            self._send(link.chat_id, f"⚠️ {render.esc(exc.message)}")
            return
        tracker = self.db.get(Tracker, tracker_id)
        self._set_mode(link, mode="ask", tracker_id=tracker_id, conversation_id=conversation.id)
        self._send(
            link.chat_id,
            f"🤖 <b>{render.esc(tracker.name)}</b>\nAsk me anything about it, e.g. <i>how am I doing?</i>, "
            "<i>why do I miss Mondays?</i>, or change it: <i>rename water to Hydrate</i>, <i>add a 10 min stretch</i>, "
            "<i>make it 60 days</i>." + render.mode_footer("ask", tracker.name),
        )

    def _ask_message(self, link: TelegramLink, text: str) -> None:
        from ai.assistant_service import TrackerAssistantService
        provider = self._provider(link.chat_id)
        if provider is None:
            return
        state = link.state or {}
        tracker_id, conversation_id = state.get("tracker_id"), state.get("conversation_id")
        self.client.send_typing(link.chat_id)
        try:
            conversation = TrackerAssistantService(self.db, provider).send_message(
                link.user_id, tracker_id, conversation_id, text[:2000],
            )
        except AppException as exc:
            if exc.error_code in ("TRACKER_NOT_FOUND", "CONVERSATION_NOT_FOUND", "CONVERSATION_CLOSED", "CONVERSATION_LIMIT_REACHED"):
                self._set_mode(link)
                self._send(link.chat_id, f"⚠️ {render.esc(exc.message)} Send /ask to start again.")
                return
            self._send(link.chat_id, f"⚠️ {render.esc(exc.message)}")
            return
        tracker = self.db.get(Tracker, tracker_id)
        body, markup = render.assistant_reply(conversation, tracker_id, tracker.name if tracker else "")
        self._send(link.chat_id, body, markup)

    def _assistant_callback(self, link: TelegramLink, msg: dict, parts: list[str]) -> str | None:
        from ai.assistant_service import TrackerAssistantService
        action, tracker_id, conversation_id, proposal_id = parts[1], int(parts[2]), int(parts[3]), int(parts[4])
        service = TrackerAssistantService(self.db)
        original = (msg.get("text") or "")[:3500]
        if action == "a":
            service.apply_proposal(link.user_id, tracker_id, conversation_id, proposal_id)
            self.client.edit_message(link.chat_id, msg["message_id"], f"{render.esc(original)}\n\n✅ <b>Applied.</b>",
                                     render.keyboard([[render.button("📋 View tracker", f"tk:o:{tracker_id}")]]))
            return "Tracker updated ✅"
        service.dismiss_proposal(link.user_id, tracker_id, conversation_id, proposal_id)
        self.client.edit_message(link.chat_id, msg["message_id"], f"{render.esc(original)}\n\n✖ Dismissed.")
        return "Dismissed"

    # ── callbacks ────────────────────────────────────────────────────────────

    def _on_callback(self, query: dict) -> None:
        msg = query.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        data = query.get("data") or ""
        toast = None
        link = self.links.get_by_chat(chat_id) if chat_id else None
        try:
            if link is None:
                toast = "This chat isn't connected"
            elif data == "noop":
                pass
            else:
                parts = data.split(":")
                if parts[0] == "ci":
                    toast = self._check_in_callback(link, msg, parts)
                elif parts[0] == "td":
                    toast = self._today_callback(link, msg, parts)
                elif parts[0] == "nt":
                    pending = (link.state or {}).get("pending_note")
                    context = {t["tracker_id"]: t for t in self._context(link)}
                    tracker = context.get(int(parts[1]))
                    if pending and tracker:
                        self._save_note(link, tracker, pending, msg.get("message_id"))
                    else:
                        toast = "That note expired. Send /note again"
                elif parts[0] == "nm":
                    toast = self._move_note(link, msg, int(parts[1]))
                elif parts[0] == "rv":
                    tracker = self.db.get(Tracker, int(parts[1]))
                    if tracker and tracker.user_id == link.user_id:
                        self.client.edit_message(link.chat_id, msg["message_id"], f"Reviewing <b>{render.esc(tracker.name)}</b>…")
                        self.send_review(link, tracker.id)
                elif parts[0] == "ra":
                    toast = self._apply_review_change(link, msg, int(parts[1]))
                elif parts[0] == "cr":
                    toast = self._create_callback(link, msg, parts)
                elif parts[0] == "tk":
                    toast = self._tracker_callback(link, msg, parts)
                elif parts[0] == "as":
                    toast = self._assistant_callback(link, msg, parts)
                elif parts[0] == "ak":
                    tracker = self.db.get(Tracker, int(parts[1]))
                    if tracker and tracker.user_id == link.user_id:
                        self._start_ask(link, tracker.id)
        except AppException as exc:
            self.db.rollback()
            toast = exc.message[:190]
        except (TelegramError, ValueError, IndexError, KeyError) as exc:
            self.db.rollback()
            logger.warning("Telegram callback %r failed: %s", data, exc)
            toast = "Something went wrong. Try again."
        self.client.answer_callback(query.get("id"), toast)
