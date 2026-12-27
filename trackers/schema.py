from datetime import date as DateType, datetime
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional
from .models import HabitKind, TrackerStatus

MAX_TARGET = 100_000
DEFAULT_UNITS = {HabitKind.duration: "min"}


def _clean_unit(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


class HabitCreate(BaseModel):
    """A new habit. `check` habits are done/not done; `count` and `duration`
    habits are done on a day once the logged value reaches `target`."""
    name: str = Field(..., min_length=1, max_length=200)
    position: int = 0
    kind: HabitKind = HabitKind.check
    target: int | None = Field(None, ge=1, le=MAX_TARGET)
    unit: str | None = Field(None, max_length=20)

    _unit = field_validator("unit", mode="before")(_clean_unit)

    @model_validator(mode="after")
    def _check_target(self):
        if self.kind == HabitKind.check:
            self.target = None
            self.unit = None
        else:
            if self.target is None:
                raise ValueError(f"a {self.kind.value} habit needs a target")
            self.unit = self.unit or DEFAULT_UNITS.get(self.kind)
        return self


class HabitResponse(BaseModel):
    id: int
    name: str
    position: int
    start_day: int = 0
    kind: HabitKind = HabitKind.check
    target: int | None = None
    unit: str | None = None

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
    # None = keep the existing value (a new habit defaults to a check habit).
    kind: HabitKind | None = None
    target: int | None = Field(None, ge=1, le=MAX_TARGET)
    unit: str | None = Field(None, max_length=20)

    _unit = field_validator("unit", mode="before")(_clean_unit)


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
    """Check a habit off. For count/duration habits send `value` (the amount
    logged that day); `completed: true` alone logs the full target."""
    day_index: int = Field(..., ge=0)
    habit_id: int
    completed: bool | None = None
    value: int | None = Field(None, ge=0, le=MAX_TARGET)

    @model_validator(mode="after")
    def _one_of(self):
        if self.completed is None and self.value is None:
            raise ValueError("send completed or value")
        return self


class ProgressResponse(BaseModel):
    day_index: int
    habit_id: int
    completed: bool
    value: int | None = None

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
