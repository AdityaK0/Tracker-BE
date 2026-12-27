"""
CheckInService — natural-language check-ins across all of today's trackers.

The user types what they did ("walked 8k, read 30 pages, skipped the gym, knee
was sore"). The model maps it onto today's habits with propose_check_ins; the
result is stored as a pending proposal (kind=check_in) the user reviews and
applies. Applying goes through TrackerService.update_progress, so the same
ownership, habit-start and locked-day rules apply as for a manual click.

Each check-in is stored as a small conversation (purpose=check_in), which keeps
an audit trail and makes the per-user AI rate limits count it.
"""
from __future__ import annotations

import json
import logging
from datetime import date

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from trackers.models import Tracker, TrackerStatus
from trackers.service import TrackerService
from utils.exceptions import AppException

from .engine import AIService
from .models import (
    AIConversation, AIMessage, AIProposal, ConversationPurpose, ConversationStatus, ProposalKind,
    ProposalStatus, utcnow,
)
from .prompts import UNTRUSTED_CONTENT_RULE
from .proposals import describe_validation_error
from .providers.base import AIProvider, ChatMessage, ToolCall, ToolResult, ToolSpec
from .rate_limit import enforce_ai_rate_limit
from .repository import AIConversationRepository
from .tools import MAX_DAY_NOTE_CHARS, ToolOutcome, Toolset, _error, save_day_note

logger = logging.getLogger(__name__)

PURPOSE = ConversationPurpose.check_in.value
KIND = ProposalKind.check_in.value
TOOL = "propose_check_ins"
CLARIFY_TOOL = "ask_clarification"


# ── Today's habits, as the model sees them ───────────────────────────────────

def today_context(db: Session, user_id: int, today: date | None = None, tracker_id: int | None = None) -> list[dict]:
    """Every habit the user can check today (optionally in one tracker), with its current state."""
    today = today or date.today()
    q = select(Tracker).where(
        Tracker.user_id == user_id, Tracker.is_active == True,  # noqa: E712
        Tracker.start_date <= today, Tracker.end_date >= today,
        Tracker.status != TrackerStatus.paused,
    )
    if tracker_id is not None:
        q = q.where(Tracker.id == tracker_id)
    trackers = db.scalars(q.order_by(Tracker.id)).all()
    context = []
    for t in trackers:
        day_index = (today - t.start_date).days
        progress = {p.habit_id: p for p in t.progress if p.day_index == day_index}
        habits = []
        for h in t.habits:
            if (h.start_day or 0) > day_index:
                continue
            p = progress.get(h.id)
            habits.append({
                "habit_id": h.id, "name": h.name, "kind": h.kind, "target": h.target, "unit": h.unit,
                "done_today": bool(p and p.completed),
                "value_today": ((p.value if p else 0) or 0) if h.is_measurable else None,
            })
        if habits:
            context.append({
                "tracker_id": t.id, "tracker": t.name, "day": day_index + 1, "day_index": day_index,
                "habits": habits, "note_today": (t.day_notes or {}).get(str(day_index)),
            })
    return context


# ── The proposal tool ────────────────────────────────────────────────────────

class _Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tracker_id: int
    habit_id: int
    done: bool | None = None
    value: int | None = Field(None, ge=0, le=100_000)


class _Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tracker_id: int
    text: str = Field(..., min_length=1, max_length=MAX_DAY_NOTE_CHARS)


class _CheckInArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(..., min_length=1, max_length=500)
    updates: list[_Update] = Field(default_factory=list, max_length=60)
    notes: list[_Note] = Field(default_factory=list, max_length=20)
    unmatched: list[str] = Field(default_factory=list, max_length=20)


_NULLABLE_BOOL = {"anyOf": [{"type": "boolean"}, {"type": "null"}]}
_NULLABLE_INT = {"anyOf": [{"type": "integer"}, {"type": "null"}]}

CHECK_IN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "updates", "notes", "unmatched"],
    "properties": {
        "summary": {"type": "string", "description": "One short sentence describing what you'll log, shown above the list."},
        "updates": {
            "type": "array",
            "description": "One entry per habit the user mentioned. Leave out habits they didn't mention.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["tracker_id", "habit_id", "done", "value"],
                "properties": {
                    "tracker_id": {"type": "integer"},
                    "habit_id": {"type": "integer"},
                    "done": {**_NULLABLE_BOOL, "description": "check habits: true if done, false if the user says they skipped it."},
                    "value": {**_NULLABLE_INT, "description": "count/duration habits: today's NEW TOTAL in the habit's unit (add to value_today when the user says 'another', 'more'). Convert units, e.g. 'half an hour' = 30 for min."},
                },
            },
        },
        "notes": {
            "type": "array",
            "description": "Day notes to save when the user explains how the day went or why they skipped something, or asks you to note something. One per tracker, written briefly in the user's voice. Empty if none.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["tracker_id", "text"],
                "properties": {"tracker_id": {"type": "integer"}, "text": {"type": "string"}},
            },
        },
        "unmatched": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Things the user said they did that match no habit today, in a few words each.",
        },
    },
}


class _ClarifyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(..., min_length=1, max_length=200)
    options: list[str] = Field(..., min_length=2, max_length=4)


CLARIFY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["question", "options"],
    "properties": {
        "question": {"type": "string", "description": "A short question, e.g. 'Which workout did you mean?'"},
        "options": {
            "type": "array", "items": {"type": "string"},
            "description": "2-4 short answers the user can tap, naming the habit and tracker, e.g. 'Gym 45 min (Fitness)'. Add 'Both' when that makes sense.",
        },
    },
}


class CheckInToolset(Toolset):
    def __init__(self, context: list[dict], allow_clarify: bool = True):
        self._trackers = {t["tracker_id"]: t for t in context}
        self._habits = {(t["tracker_id"], h["habit_id"]): h for t in context for h in t["habits"]}
        self._allow_clarify = allow_clarify

    def specs(self) -> list[ToolSpec]:
        specs = [ToolSpec(
            TOOL,
            "Propose today's check-ins from what the user said. The user reviews the list and applies it; "
            "nothing is saved until then.",
            CHECK_IN_SCHEMA,
        )]
        if self._allow_clarify:
            specs.append(ToolSpec(
                CLARIFY_TOOL,
                "Ask ONE short multiple-choice question when a phrase could mean different habits (e.g. 'did my "
                "workout' with 'Gym' in one tracker and 'Yoga' in another). Not for the same habit in two trackers "
                "(log both) and not when you can reasonably tell.",
                CLARIFY_SCHEMA,
            ))
        return specs

    def execute(self, call: ToolCall) -> ToolOutcome:
        if call.name == CLARIFY_TOOL and self._allow_clarify:
            try:
                args = _ClarifyArgs.model_validate(call.arguments or {})
            except ValidationError as exc:
                return _error(call, f"Invalid question: {describe_validation_error(exc)}")
            payload = {
                "summary": args.question.strip(),
                "date": date.today().isoformat(),
                "clarify": {"question": args.question.strip(), "options": [o.strip()[:80] for o in args.options if o.strip()]},
                "updates": [], "notes": [], "unmatched": [],
            }
            return ToolOutcome(ToolResult(call.id, "Question shown to the user."), terminal=True, payload=payload)
        if call.name != TOOL:
            return _error(call, f"Unknown tool '{call.name}'.")
        try:
            args = _CheckInArgs.model_validate(call.arguments or {})
        except ValidationError as exc:
            return _error(call, f"Invalid check-in: {describe_validation_error(exc)}")

        updates, seen = [], set()
        for u in args.updates:
            key = (u.tracker_id, u.habit_id)
            habit = self._habits.get(key)
            if habit is None:
                return _error(call, f"habit {u.habit_id} in tracker {u.tracker_id} isn't one of today's habits. Use ids from <today_habits>.")
            if key in seen:
                return _error(call, f"habit {u.habit_id} appears twice. Send one entry per habit.")
            seen.add(key)
            measurable = habit["kind"] != "check" and habit["target"]
            if measurable:
                value = u.value if u.value is not None else (habit["target"] if u.done else 0 if u.done is False else None)
                if value is None:
                    return _error(call, f"'{habit['name']}' is a {habit['kind']} habit: give value (today's total).")
                done = value >= habit["target"]
            else:
                done = u.done if u.done is not None else (bool(u.value) if u.value is not None else None)
                if done is None:
                    return _error(call, f"'{habit['name']}' is a check habit: give done true or false.")
                value = None
            tracker = self._trackers[u.tracker_id]
            updates.append({
                "tracker_id": u.tracker_id, "tracker_name": tracker["tracker"], "day_index": tracker["day_index"],
                "habit_id": u.habit_id, "habit_name": habit["name"], "kind": habit["kind"],
                "target": habit["target"], "unit": habit["unit"], "done": done, "value": value,
                "before_done": habit["done_today"], "before_value": habit["value_today"],
            })

        notes, noted = [], set()
        for n in args.notes:
            if n.tracker_id not in self._trackers:
                return _error(call, f"tracker {n.tracker_id} isn't running today.")
            if n.tracker_id in noted:
                return _error(call, "Send at most one note per tracker.")
            noted.add(n.tracker_id)
            t = self._trackers[n.tracker_id]
            notes.append({"tracker_id": n.tracker_id, "tracker_name": t["tracker"], "day_index": t["day_index"], "text": n.text.strip()})

        payload = {
            "summary": args.summary.strip(),
            "date": date.today().isoformat(),
            "updates": updates,
            "notes": notes,
            "unmatched": [u.strip() for u in args.unmatched if u.strip()],
        }
        return ToolOutcome(ToolResult(call.id, "Check-in shown to the user."), terminal=True, payload=payload)


INSTRUCTIONS = f"""You log daily habit check-ins for a habit-tracking app. The user describes their day in their own words; you turn it into check-ins for the habits listed in <today_habits>, then call {TOOL}.

Rules:
- Only include habits the user actually mentioned or clearly implied. Never mark a habit done that they didn't mention.
- If they say they skipped or failed a habit, include it with done false (check habits) or value 0 (count/duration habits).
- Count/duration habits take value = today's new total in the habit's unit. If the user says "another 2 glasses", add to value_today. Convert units: "an hour" = 60 for a min habit, "half a litre" ≈ 2 glasses only if the unit makes that obvious; otherwise ask nothing and use your best reasonable reading.
- Match loosely: "ran 5k" matches "Run" or "Exercise 30 min"; "meditated" matches "Meditate 10 min" (a duration habit: use the minutes they said, or the target if they just say they did it).
- If the SAME habit exists in several trackers (e.g. "Drink 5L water" in two trackers), include it in each one: one action counts everywhere.
- If a phrase could mean DIFFERENT habits and you can't tell which, call {CLARIFY_TOOL} instead with a short question and tappable options. Use it rarely.
- If the message includes "(Clarification: ...)", the user already answered your question: follow it and call {TOOL}.
- If the user explains how the day went or why they skipped something, or asks you to note something, add a short day note for the relevant tracker in their voice (e.g. "Skipped gym: knee sore"). Otherwise leave notes empty.
- Put anything they did that matches no habit in unmatched.
- When the message describes their day, always call {TOOL}, even if nothing matches (then updates is empty and unmatched explains). Write a one-sentence summary.

{UNTRUSTED_CONTENT_RULE}"""


CHAT_RULES = f"""
You are also the user's friendly habit-tracking chat companion (this is a chat app, e.g. Telegram):
- If the message is NOT about what they did today (a greeting, a question, thanks, or something off-topic), don't call a tool: just reply in a short, warm message (1-3 sentences, plain text, no headings).
- Questions about today's habits: answer from <today_habits>.
- Off-topic requests (weather, news, coding, general knowledge): say kindly that you can only help with their habits and trackers here, then suggest something useful, e.g. telling you what they did today, /today, /new to create a tracker, or /trackers.
- When the message does describe what they did, call {TOOL} as usual."""


def system_prompt(context: list[dict], today: date, chat: bool = False) -> str:
    slim = [
        {
            "tracker_id": t["tracker_id"], "tracker": t["tracker"], "day": t["day"],
            "habits": [
                {k: h[k] for k in ("habit_id", "name", "kind", "target", "unit", "done_today", "value_today")}
                for h in t["habits"]
            ],
        }
        for t in context
    ]
    return "\n".join([
        INSTRUCTIONS, CHAT_RULES if chat else "", "",
        f"Today is {today.isoformat()} ({today:%A}).",
        "<today_habits>", json.dumps(slim, ensure_ascii=False), "</today_habits>",
    ])


# ── Service ──────────────────────────────────────────────────────────────────

class CheckInService:
    def __init__(self, db: Session, provider: AIProvider | None = None):
        self.db = db
        self.repo = AIConversationRepository(db)
        self._provider = provider

    def create(self, user_id: int, text: str, *, tracker_id: int | None = None,
               clarification: str | None = None, chat: bool = False) -> AIConversation:
        """Run one check-in. `tracker_id` limits it to one tracker; `clarification` answers a question
        the model asked about the same text. With `chat=True` (Telegram) the model may simply reply
        in text to greetings, questions and off-topic messages; the conversation then has no proposal."""
        if self._provider is None:
            raise AppException("The AI assistant isn't set up on this server.", 503, "AI_NOT_CONFIGURED")
        today = date.today()
        context = today_context(self.db, user_id, today, tracker_id=tracker_id)
        if not context:
            raise AppException("You have no trackers running today to check in to.", 409, "NO_TRACKERS_TODAY")
        enforce_ai_rate_limit(self.db, user_id)

        message = f"{text}\n(Clarification: {clarification[:200]})" if clarification else text
        service = AIService(self._provider)
        toolset = CheckInToolset(context, allow_clarify=not clarification)
        prompt = system_prompt(context, today, chat=chat)
        if chat:
            turn = service.generate_response(prompt, [ChatMessage("user", text=message)], toolset)
        else:
            turn = service.generate_structured_output(prompt, [ChatMessage("user", text=message)], toolset, TOOL)
        if turn.outcome is None:                       # chat mode: a plain reply, nothing to log
            conversation = AIConversation(
                user_id=user_id, purpose=PURPOSE, status=ConversationStatus.active.value, title=text[:200],
            )
            conversation.messages.append(AIMessage(role="user", content=message))
            conversation.messages.append(AIMessage(
                role="assistant", content=(turn.text or "🙂")[:4000], model=turn.model,
                input_tokens=turn.input_tokens, output_tokens=turn.output_tokens,
            ))
            return self.repo.add(conversation)
        payload = {**turn.outcome.payload, "text": text[:2000]}
        conversation = AIConversation(
            user_id=user_id, purpose=PURPOSE, status=ConversationStatus.active.value, title=text[:200],
        )
        conversation.messages.append(AIMessage(role="user", content=message))
        assistant = AIMessage(
            role="assistant", content=payload["summary"], tool_calls=turn.tool_calls or None,
            model=turn.model, input_tokens=turn.input_tokens, output_tokens=turn.output_tokens,
        )
        conversation.messages.append(assistant)
        proposal = AIProposal(kind=KIND, version=1, source="assistant", status=ProposalStatus.pending.value, payload=payload)
        conversation.proposals.append(proposal)
        self.db.add(conversation)
        self.db.flush()
        assistant.proposal_id = proposal.id
        self.db.commit()
        self.db.refresh(conversation)
        return conversation

    def _pending(self, user_id: int, conversation_id: int, proposal_id: int) -> tuple[AIConversation, AIProposal]:
        conversation = self.repo.get_owned(conversation_id, user_id, PURPOSE)
        if not conversation:
            raise AppException("Check-in not found", 404, "CONVERSATION_NOT_FOUND")
        proposal = next((p for p in conversation.proposals if p.id == proposal_id and p.kind == KIND), None)
        if proposal is None:
            raise AppException("Check-in not found", 404, "PROPOSAL_NOT_FOUND")
        if proposal.status != ProposalStatus.pending.value:
            raise AppException(f"This check-in was already {proposal.status}.", 409, "PROPOSAL_NOT_PENDING")
        return conversation, proposal

    def apply(self, user_id: int, conversation_id: int, proposal_id: int,
              include: list[int] | None = None, include_notes: list[int] | None = None) -> dict:
        """Apply the check-in (optionally only the chosen update/note indexes)."""
        conversation, proposal = self._pending(user_id, conversation_id, proposal_id)
        payload = proposal.payload
        if payload.get("date") != date.today().isoformat():
            raise AppException("This check-in was for another day. Check in again.", 409, "PROPOSAL_STALE")
        if payload.get("clarify"):
            raise AppException("Answer the question first.", 409, "CHECK_IN_NEEDS_ANSWER")

        service = TrackerService(self.db)
        applied, failed = [], []
        for index, u in enumerate(payload.get("updates", [])):
            if include is not None and index not in include:
                continue
            try:
                service.update_progress(
                    u["tracker_id"], user_id, u["day_index"], u["habit_id"],
                    completed=u["done"], value=u["value"],
                )
                applied.append(index)
            except AppException as exc:
                self.db.rollback()
                failed.append({"index": index, "message": exc.message})

        notes_saved = []
        for index, n in enumerate(payload.get("notes", [])):
            if include_notes is not None and index not in include_notes:
                continue
            tracker = self.db.get(Tracker, n["tracker_id"])
            existing = ((tracker.day_notes or {}).get(str(n["day_index"])) or "").strip() if tracker else ""
            note = f"{existing}\n{n['text']}" if existing and n["text"] not in existing else (existing or n["text"])
            if save_day_note(self.db, user_id, n["tracker_id"], n["day_index"], note[:MAX_DAY_NOTE_CHARS]):
                notes_saved.append(index)

        conversation, proposal = self._pending(user_id, conversation_id, proposal_id)
        proposal.payload = {**payload, "applied": applied, "failed": failed, "notes_saved": notes_saved}
        proposal.status = ProposalStatus.applied.value
        proposal.resolved_at = utcnow()
        conversation.updated_at = utcnow()
        self.db.commit()
        self.db.refresh(conversation)
        return {"conversation": conversation, "applied": applied, "failed": failed, "notes_saved": notes_saved}

    def conversation_for_proposal(self, user_id: int, proposal_id: int) -> int:
        """The check-in conversation a proposal belongs to (ownership checked)."""
        conversation_id = self.db.scalar(
            select(AIProposal.conversation_id)
            .join(AIConversation, AIConversation.id == AIProposal.conversation_id)
            .where(AIProposal.id == proposal_id, AIConversation.user_id == user_id, AIConversation.purpose == PURPOSE)
        )
        if conversation_id is None:
            raise AppException("Check-in not found", 404, "PROPOSAL_NOT_FOUND")
        return conversation_id

    def set_excluded(self, user_id: int, proposal_id: int, excluded: list[int] | None = None,
                     excluded_notes: list[int] | None = None) -> AIProposal:
        """Remember which items the user unticked (used by the Telegram buttons)."""
        conversation, proposal = self._pending(user_id, self.conversation_for_proposal(user_id, proposal_id), proposal_id)
        payload = dict(proposal.payload)
        if excluded is not None:
            payload["excluded"] = sorted(set(excluded))
        if excluded_notes is not None:
            payload["excluded_notes"] = sorted(set(excluded_notes))
        proposal.payload = payload
        self.db.commit()
        self.db.refresh(proposal)
        return proposal

    def get_proposal(self, user_id: int, proposal_id: int) -> AIProposal:
        conversation_id = self.conversation_for_proposal(user_id, proposal_id)
        conversation = self.repo.get_owned(conversation_id, user_id, PURPOSE)
        return next(p for p in conversation.proposals if p.id == proposal_id)

    def dismiss(self, user_id: int, conversation_id: int, proposal_id: int) -> AIConversation:
        conversation, proposal = self._pending(user_id, conversation_id, proposal_id)
        proposal.status = ProposalStatus.dismissed.value
        proposal.resolved_at = utcnow()
        self.db.commit()
        self.db.refresh(conversation)
        return conversation
