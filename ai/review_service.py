"""
TrackerReviewService — AI weekly review of one tracker.

Generates a structured review of the last 7 finished days: a headline, wins,
slips, patterns (each grounded in the data), one concrete suggestion and,
optionally, a tracker change that implements it. The numbers the review is
based on are computed here (not by the model) and stored with it.

The review is also saved as an assistant conversation so the user can ask
follow-up questions; a suggested change becomes a pending tracker_revision
proposal, applied with the assistant's normal Apply flow.
"""
from __future__ import annotations

import json
import logging
from datetime import date

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from trackers.repository import TrackerRepository
from utils.exceptions import AppException

from .engine import AIService
from .models import (
    AIConversation, AIMessage, AIProposal, ConversationPurpose, ConversationStatus, ProposalKind,
    ProposalStatus, TrackerReview, utcnow,
)
from .prompts import UNTRUSTED_CONTENT_RULE
from .proposals import TRACKER_CHANGE_SCHEMA, describe_validation_error
from .providers.base import AIProvider, ChatMessage, ToolCall, ToolResult, ToolSpec
from .rate_limit import enforce_ai_rate_limit
from .tools import (
    CompositeToolset, ToolOutcome, Toolset, TrackerDataToolset, TrackerScope, _error, build_change_payload,
)

logger = logging.getLogger(__name__)

TOOL = "submit_review"
PERIOD_DAYS = 7
REVIEW_REQUEST = "Review my last 7 days."


class _Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(..., min_length=1, max_length=120)
    detail: str = Field(..., min_length=1, max_length=400)


class _ReviewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    headline: str = Field(..., min_length=1, max_length=160)
    mood: str = Field(..., pattern="^(great|steady|struggling)$")
    wins: list[_Point] = Field(default_factory=list, max_length=3)
    slips: list[_Point] = Field(default_factory=list, max_length=3)
    patterns: list[_Point] = Field(default_factory=list, max_length=3)
    suggestion: _Point
    change: dict | None = None


_POINTS = {
    "type": "array",
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["title", "detail"],
        "properties": {
            "title": {"type": "string", "description": "Short label, under 60 characters."},
            "detail": {"type": "string", "description": "One or two sentences citing the actual numbers, days or notes."},
        },
    },
}

REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "mood", "wins", "slips", "patterns", "suggestion", "change"],
    "properties": {
        "headline": {"type": "string", "description": "One-line verdict on the week, e.g. 'Solid week, evenings are the weak spot'."},
        "mood": {"type": "string", "enum": ["great", "steady", "struggling"]},
        "wins": {**_POINTS, "description": "0-3 things that went well."},
        "slips": {**_POINTS, "description": "0-3 things that slipped."},
        "patterns": {**_POINTS, "description": "0-3 patterns (weekdays, habits that fail together, reasons from notes). Only what the data supports."},
        "suggestion": {
            "type": "object",
            "additionalProperties": False,
            "required": ["title", "detail"],
            "properties": {
                "title": {"type": "string", "description": "The one change to try next week, as an action."},
                "detail": {"type": "string", "description": "Why, tied to the data, in one or two sentences."},
            },
        },
        "change": {
            "anyOf": [TRACKER_CHANGE_SCHEMA, {"type": "null"}],
            "description": (
                "If the suggestion is a change to the tracker itself (rename/remove/add a habit, change a target, "
                "extend the duration), the full change in propose_tracker_changes format, using habit_id values "
                "from the data. Otherwise null."
            ),
        },
    },
}


class ReviewToolset(Toolset):
    def __init__(self, scope: TrackerScope):
        self._scope = scope

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(TOOL, "Submit the finished weekly review. Call exactly once.", REVIEW_SCHEMA)]

    def execute(self, call: ToolCall) -> ToolOutcome:
        try:
            args = _ReviewArgs.model_validate(call.arguments or {})
        except ValidationError as exc:
            return _error(call, f"Invalid review: {describe_validation_error(exc)}")
        change_payload = None
        if args.change:
            change_payload, error = build_change_payload(self._scope, args.change)
            if error:
                return _error(call, f"The change is invalid ({error}). Fix it, or set change to null.")
        content = args.model_dump(exclude={"change"})
        return ToolOutcome(
            ToolResult(call.id, "Review saved."), terminal=True,
            payload={"content": content, "change": change_payload},
        )


INSTRUCTIONS = f"""You write a weekly review of one habit tracker for its owner. The data for the review period is in <tracker_data>; you can read more with the tools if needed. Then call {TOOL} once.

How the data works: each day, each habit is done or not. Count/duration habits are done when the day's amount reaches the target. A day is complete when every habit is done. Day notes are the user's own reflections.

Write like a supportive, honest coach:
- Ground every point in the numbers, days or notes. Quote a note briefly when it explains a slip (say which day). Never invent numbers.
- wins and slips: at most 3 each, the most important ones. patterns: only what the data shows (a weekday, habits that fail together, a trend vs the previous week).
- suggestion: ONE specific, small change for next week. If it changes the tracker itself (e.g. lower a target, remove a habit that never happens, add a habit, extend the duration), also fill change; otherwise change is null.
- mood: great (mostly complete, improving), steady, or struggling (falling behind).
- Keep it short and kind. No medical advice.

{UNTRUSTED_CONTENT_RULE}"""


def _render_markdown(content: dict) -> str:
    """The review as assistant-message text, so follow-up questions have context."""
    lines = [f"**{content['headline']}**", ""]
    for label, key in (("What went well", "wins"), ("What slipped", "slips"), ("Patterns", "patterns")):
        if content.get(key):
            lines.append(f"**{label}**")
            lines += [f"- **{p['title']}**: {p['detail']}" for p in content[key]]
            lines.append("")
    s = content["suggestion"]
    lines += ["**Try next week**", f"- **{s['title']}**: {s['detail']}"]
    return "\n".join(lines).strip()


class TrackerReviewService:
    def __init__(self, db: Session, provider: AIProvider | None = None):
        self.db = db
        self._provider = provider

    def _tracker(self, user_id: int, tracker_id: int):
        tracker = TrackerRepository(self.db).get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", 404, "TRACKER_NOT_FOUND")
        return tracker

    def list(self, user_id: int, tracker_id: int, limit: int = 10) -> list[TrackerReview]:
        self._tracker(user_id, tracker_id)
        return list(self.db.scalars(
            select(TrackerReview)
            .where(TrackerReview.user_id == user_id, TrackerReview.tracker_id == tracker_id)
            .order_by(TrackerReview.created_at.desc(), TrackerReview.id.desc())
            .limit(limit)
        ).all())

    def generate(self, user_id: int, tracker_id: int) -> TrackerReview:
        if self._provider is None:
            raise AppException("The AI assistant isn't set up on this server.", 503, "AI_NOT_CONFIGURED")
        tracker = self._tracker(user_id, tracker_id)
        scope = TrackerScope(self.db, user_id, tracker_id)
        analytics = scope.analytics()
        period = analytics.finished[-PERIOD_DAYS:]
        if not period:
            raise AppException(
                "There's nothing to review yet. Come back after the first full day.", 409, "NOT_ENOUGH_DATA",
            )
        enforce_ai_rate_limit(self.db, user_id)

        first, last = period[0].index + 1, period[-1].index + 1
        trend = analytics.trend(PERIOD_DAYS)
        stats = {
            "period": trend["recent"],
            "previous": trend["previous"],
            "change_points": trend["change_points"],
            "current_streak": analytics.detail.current_streak,
            "longest_streak": analytics.detail.longest_streak,
        }
        data = {
            "tracker": analytics.overview()["tracker"],
            "review_period": {"first_day": first, "last_day": last, **trend["recent"]},
            "previous_period": trend["previous"],
            "change_points_vs_previous": trend["change_points"],
            "days": analytics.daily(first, last)["days"],
            "habits_this_period": analytics.habit_stats(len(period))["habits"],
            "weekday_pattern_all_time": analytics.weekday_pattern(),
            "notes_this_period": [
                {"day": i + 1, "date": d.isoformat(), "text": t[:500]}
                for i, d, t in analytics.note_entries() if first <= i + 1 <= last
            ],
        }
        user_turn = "\n".join([
            REVIEW_REQUEST,
            "<tracker_data>", json.dumps(data, ensure_ascii=False, default=str), "</tracker_data>",
        ])
        toolset = CompositeToolset(TrackerDataToolset(scope), ReviewToolset(scope))
        system = "\n".join([INSTRUCTIONS, "", f"Today is {date.today().isoformat()} ({date.today():%A})."])
        turn = AIService(self._provider).generate_structured_output(system, [ChatMessage("user", text=user_turn)], toolset, TOOL)

        content, change = turn.outcome.payload["content"], turn.outcome.payload["change"]
        label = f"{period[0].date:%b %d} – {period[-1].date:%b %d}"
        conversation = AIConversation(
            user_id=user_id, tracker_id=tracker_id, purpose=ConversationPurpose.tracker_assistant.value,
            status=ConversationStatus.active.value, title=f"Weekly review · {label}",
        )
        conversation.messages.append(AIMessage(role="user", content=REVIEW_REQUEST))
        assistant = AIMessage(
            role="assistant", content=_render_markdown(content), tool_calls=turn.tool_calls or None,
            model=turn.model, input_tokens=turn.input_tokens, output_tokens=turn.output_tokens,
        )
        conversation.messages.append(assistant)
        proposal = None
        if change:
            proposal = AIProposal(
                kind=ProposalKind.tracker_revision.value, version=1, source="assistant",
                status=ProposalStatus.pending.value, payload=change,
            )
            conversation.proposals.append(proposal)
        self.db.add(conversation)
        self.db.flush()
        if proposal is not None:
            assistant.proposal_id = proposal.id

        review = TrackerReview(
            user_id=user_id, tracker_id=tracker.id, conversation_id=conversation.id,
            proposal_id=proposal.id if proposal else None,
            period_start=period[0].date, period_end=period[-1].date,
            content=content, stats=stats, model=turn.model, created_at=utcnow(),
        )
        self.db.add(review)
        self.db.commit()
        self.db.refresh(review)
        return review
