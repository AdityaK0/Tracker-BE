from datetime import date as DateType, datetime
from pydantic import BaseModel, Field
from typing import Optional
from .models import TrackerStatus


class HabitCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    position: int = 0


class HabitResponse(BaseModel):
    id: int
    name: str
    position: int
    start_day: int = 0

    model_config = {"from_attributes": True}


class TrackerCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    duration_days: int = Field(..., ge=1, le=365)
    start_date: DateType
    habits: list[HabitCreate] = Field(default_factory=list)


class TrackerUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = None
    status: TrackerStatus | None = None


class HabitStructureItem(BaseModel):
    # None = a new habit. It counts from today, because past days are locked.
    habit_id: int | None = None
    name: str = Field(..., min_length=1, max_length=200)


class TrackerStructureUpdate(BaseModel):
    """Edit a tracker's setup: its name, description and duration, and its habits.

    `habits` is the complete ordered list of habits after the change: existing
    habits (by habit_id) are renamed or reordered, habits left out are removed,
    and items without a habit_id are added starting today.

    `start_date` can only change before the tracker starts. `duration_days` can
    grow or shrink, but never below the days that have already begun.
    """
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = Field(None, max_length=1000)
    duration_days: int | None = Field(None, ge=1, le=365)
    start_date: DateType | None = None
    habits: list[HabitStructureItem] = Field(..., min_length=1, max_length=50)


class ProgressUpdate(BaseModel):
    day_index: int = Field(..., ge=0)
    habit_id: int
    completed: bool


class ProgressResponse(BaseModel):
    day_index: int
    habit_id: int
    completed: bool

    model_config = {"from_attributes": True}


class TrackerSummary(BaseModel):
    id: int
    name: str
    description: str | None
    duration_days: int
    start_date: DateType
    end_date: DateType
    status: TrackerStatus
    is_pinned: bool = False
    habit_count: int
    completion_percent: float
    current_streak: int
    created_at: datetime

    model_config = {"from_attributes": True}


class TrackerDetail(BaseModel):
    id: int
    name: str
    description: str | None
    duration_days: int
    start_date: DateType
    end_date: DateType
    status: TrackerStatus
    is_pinned: bool = False
    habits: list[HabitResponse]
    progress: list[ProgressResponse]
    completion_percent: float
    current_streak: int
    longest_streak: int
    completed_habits: int
    missed_habits: int
    days_elapsed: int
    days_remaining: int
    created_at: datetime
    # Immutable snapshot of all archived past days.
    # Frontend reads history["days"][str(dayIndex)] for past rows.
    history: dict = {}
    # Per-day reflection notes. Keys are str(day_index), values are note text.
    day_notes: dict = {}

    model_config = {"from_attributes": True}
