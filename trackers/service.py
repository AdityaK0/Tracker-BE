from datetime import date as DateType, timedelta
from sqlalchemy.orm import Session

from .models import HabitKind, Tracker, TrackerHabit, TrackerProgress, TrackerStatus
from .repository import TrackerRepository, TrackerHabitRepository, TrackerProgressRepository
from .schema import TrackerDetail, TrackerSummary, ProgressResponse, HabitResponse
from utils.exceptions import AppException


def _status_for(start: DateType, end: DateType, today: DateType) -> TrackerStatus:
    if start > today:
        return TrackerStatus.upcoming
    if end < today:
        return TrackerStatus.completed
    return TrackerStatus.active


def _habits_on(habits, day_idx: int) -> list:
    """Habits that count on a given day (those added later start on their start_day)."""
    return [h for h in habits if (h.start_day or 0) <= day_idx]


def _cell_counts(progress_list: list[TrackerProgress], habits, days_elapsed: int) -> tuple[int, int]:
    """(total, completed) check-in cells over elapsed days, honouring habit start days."""
    starts = {h.id: h.start_day or 0 for h in habits}
    total = sum(max(0, days_elapsed - start) for start in starts.values())
    completed = sum(
        1 for p in progress_list
        if p.completed and p.habit_id in starts and starts[p.habit_id] <= p.day_index < days_elapsed
    )
    return total, completed


def _compute_streak(progress_list: list[TrackerProgress], habits, days_elapsed: int):
    """Returns (current_streak, longest_streak). A day is complete when every habit active that day is done."""
    if not habits or days_elapsed == 0:
        return 0, 0

    done_by_day: dict[int, set[int]] = {}
    for p in progress_list:
        if p.completed:
            done_by_day.setdefault(p.day_index, set()).add(p.habit_id)

    def day_complete(day_idx: int) -> bool:
        active = _habits_on(habits, day_idx)
        done = done_by_day.get(day_idx, set())
        return bool(active) and all(h.id in done for h in active)

    longest_streak = 0
    streak = 0
    for d in range(days_elapsed):
        if day_complete(d):
            streak += 1
            longest_streak = max(longest_streak, streak)
        else:
            streak = 0

    # current streak = streak from today backwards
    current_streak = 0
    for d in range(days_elapsed - 1, -1, -1):
        if day_complete(d):
            current_streak += 1
        else:
            break

    return current_streak, longest_streak


class TrackerService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = TrackerRepository(db)
        self.habit_repo = TrackerHabitRepository(db)
        self.progress_repo = TrackerProgressRepository(db)

    def create(self, user_id: int, data) -> Tracker:
        start = data.start_date
        end = start + timedelta(days=data.duration_days - 1)
        status = _status_for(start, end, DateType.today())

        tracker = Tracker(
            user_id=user_id,
            name=data.name,
            description=data.description,
            duration_days=data.duration_days,
            start_date=start,
            end_date=end,
            status=status,
        )
        tracker = self.repo.create(tracker)

        habits = [
            TrackerHabit(
                tracker_id=tracker.id, name=h.name, position=h.position,
                kind=h.kind.value, target=h.target, unit=h.unit,
            )
            for h in data.habits
        ]
        if habits:
            self.habit_repo.create_many(habits)
        # Refresh to load relationships
        self.repo.update(tracker)
        return tracker

    def list_trackers(self, user_id: int, status: TrackerStatus | None = None) -> list[TrackerSummary]:
        trackers = self.repo.get_all(user_id, status=status)
        result = []
        for t in trackers:
            summary = self._build_summary(t)
            result.append(summary)
        return result

    def get_detail(self, tracker_id: int, user_id: int) -> TrackerDetail:
        tracker = self.repo.get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
        return self._build_detail(tracker)

    def update(self, tracker_id: int, user_id: int, data) -> Tracker:
        tracker = self.repo.get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
        if data.name is not None:
            tracker.name = data.name
        if data.description is not None:
            tracker.description = data.description
        if data.status is not None:
            tracker.status = data.status
        return self.repo.update(tracker)

    def delete(self, tracker_id: int, user_id: int) -> None:
        tracker = self.repo.get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
        self.repo.delete(tracker)

    def revise_structure(self, tracker_id: int, user_id: int, data) -> Tracker:
        """
        Apply a TrackerStructureUpdate.

        - Existing habits (by id) are renamed and reordered.
        - Habits left out are deleted with their check-ins; stats are recomputed
          over the remaining habits.
        - Items without a habit_id are added. They count from today (or day 0 if
          the tracker hasn't started), so locked past days aren't scored as misses.
        - duration_days may grow or shrink, but not below the days already begun.
        - start_date may change only while the tracker hasn't started.

        Finished days are archived into the history snapshot first, so the
        immutable record still shows what happened with removed habits.
        """
        from .history_service import TrackerHistoryService
        tracker = self.repo.get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")

        today = DateType.today()
        existing = {h.id: h for h in tracker.habits}
        keep_ids = [item.habit_id for item in data.habits if item.habit_id is not None]
        if any(habit_id not in existing for habit_id in keep_ids):
            raise AppException("Habit not found in this tracker", status_code=404, error_code="HABIT_NOT_FOUND")
        if len(set(keep_ids)) != len(keep_ids):
            raise AppException("Each habit can only appear once", status_code=422, error_code="DUPLICATE_HABIT")
        names = [item.name.strip() for item in data.habits]
        if any(not name for name in names):
            raise AppException("Habit names can't be empty", status_code=422, error_code="INVALID_HABIT_NAME")
        # History snapshots key days by habit name, so names must stay unique.
        if len({name.lower() for name in names}) != len(names):
            raise AppException("Habit names must be unique", status_code=422, error_code="DUPLICATE_HABIT_NAME")

        started = tracker.start_date <= today
        # Start date: only before the tracker begins, and never in the past.
        new_start = tracker.start_date
        if data.start_date is not None and data.start_date != tracker.start_date:
            if started:
                raise AppException(
                    "The start date can't change once the tracker has started",
                    status_code=409, error_code="START_DATE_LOCKED",
                )
            if data.start_date < today:
                raise AppException("The start date can't be in the past", status_code=422, error_code="INVALID_START_DATE")
            new_start = data.start_date

        # Duration: can't cut off days that have already begun (including today).
        new_duration = data.duration_days if data.duration_days is not None else tracker.duration_days
        today_idx = (today - new_start).days          # negative before the start
        min_duration = max(1, min(today_idx + 1, tracker.duration_days)) if today_idx >= 0 else 1
        if new_duration < min_duration:
            raise AppException(
                f"Duration can't be shorter than the {min_duration} day(s) already under way",
                status_code=422, error_code="DURATION_TOO_SHORT",
            )

        # New habits start today; there must be a today (or future) day left for them.
        new_start_day = max(0, today_idx)
        adding = len(keep_ids) != len(data.habits)
        if adding and new_start_day >= new_duration:
            raise AppException(
                "This tracker has ended, so new habits have no days left. Extend the duration first.",
                status_code=409, error_code="TRACKER_ENDED",
            )

        # Resolve each habit's type: None keeps the current kind/target/unit.
        measures = []
        for item, name in zip(data.habits, names):
            current = existing.get(item.habit_id)
            kind = item.kind or (HabitKind(current.kind) if current else HabitKind.check)
            target = item.target if item.target is not None else (current.target if current else None)
            unit = item.unit if item.unit is not None else (current.unit if current else None)
            if kind == HabitKind.check:
                target, unit = None, None
            elif not target:
                raise AppException(
                    f"'{name}' is a {kind.value} habit and needs a target",
                    status_code=422, error_code="HABIT_TARGET_REQUIRED",
                )
            elif kind == HabitKind.duration and not unit:
                unit = "min"
            measures.append((kind.value, target, unit))

        TrackerHistoryService(self.db).archive_completed_days(tracker)

        retargeted = []
        for habit_id, habit in existing.items():
            if habit_id not in keep_ids:
                self.db.delete(habit)
        for position, (item, name, (kind, target, unit)) in enumerate(zip(data.habits, names, measures)):
            if item.habit_id is None:
                self.db.add(TrackerHabit(
                    tracker_id=tracker.id, name=name, position=position, start_day=new_start_day,
                    kind=kind, target=target, unit=unit,
                ))
            else:
                habit = existing[item.habit_id]
                if (habit.kind, habit.target) != (kind, target):
                    retargeted.append(habit)
                habit.name = name
                habit.position = position
                habit.kind, habit.target, habit.unit = kind, target, unit

        # A new kind/target re-scores today and later days; locked past days keep their result.
        for habit in retargeted:
            for p in self.db.query(TrackerProgress).filter(
                TrackerProgress.habit_id == habit.id, TrackerProgress.day_index >= max(0, today_idx),
            ):
                if habit.kind == HabitKind.check.value:
                    p.value = None
                elif p.value is None:
                    p.value = habit.target if p.completed else 0
                else:
                    p.completed = p.value >= habit.target

        if data.name is not None and data.name.strip():
            tracker.name = data.name.strip()
        if data.description is not None:
            tracker.description = data.description.strip() or None
        if new_start != tracker.start_date or new_duration != tracker.duration_days:
            tracker.start_date = new_start
            tracker.duration_days = new_duration
            tracker.end_date = new_start + timedelta(days=new_duration - 1)
            # Drop check-ins past a shortened end (only future days, which can't have any; defensive).
            self.db.query(TrackerProgress).filter(
                TrackerProgress.tracker_id == tracker.id, TrackerProgress.day_index >= new_duration,
            ).delete(synchronize_session=False)
            if tracker.status != TrackerStatus.paused:
                tracker.status = _status_for(tracker.start_date, tracker.end_date, today)
        return self.repo.update(tracker)

    def update_progress(
        self, tracker_id: int, user_id: int, day_index: int, habit_id: int,
        completed: bool | None = None, value: int | None = None,
    ) -> TrackerProgress:
        from .history_service import TrackerHistoryService
        tracker = self.repo.get_by_id(tracker_id, user_id)
        if not tracker:
            raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
        habit = next((h for h in tracker.habits if h.id == habit_id), None)
        if habit is None:
            raise AppException("Habit not found in this tracker", status_code=404, error_code="HABIT_NOT_FOUND")
        if day_index < 0 or day_index >= tracker.duration_days:
            raise AppException("Invalid day index", status_code=400, error_code="INVALID_DAY")
        if day_index < (habit.start_day or 0):
            raise AppException(
                "This habit was added later and doesn't count on that day",
                status_code=409, error_code="HABIT_NOT_STARTED",
            )

        # Measurable habits are done once the logged value reaches the target.
        if habit.is_measurable:
            if value is None:
                value = habit.target if completed else 0
            completed = value >= habit.target
        else:
            if completed is None:
                completed = bool(value)
            value = None

        history_svc = TrackerHistoryService(self.db)
        # Reject attempts to modify immutable past days
        history_svc.validate_day_is_mutable(tracker, day_index)
        # Save the progress
        result = self.progress_repo.upsert(tracker_id, day_index, habit_id, completed, value)
        # Archive any newly-passed days into the snapshot
        self.db.refresh(tracker)
        history_svc.archive_completed_days(tracker)
        return result

    def _build_summary(self, tracker: Tracker) -> TrackerSummary:
        today = DateType.today()
        days_elapsed = max(0, min((today - tracker.start_date).days + 1, tracker.duration_days))
        progress_list = self.progress_repo.get_all_for_tracker(tracker.id)
        total_cells, completed_cells = _cell_counts(progress_list, tracker.habits, days_elapsed)
        completion_percent = round((completed_cells / total_cells * 100) if total_cells > 0 else 0, 1)
        current_streak, _ = _compute_streak(progress_list, tracker.habits, days_elapsed)
        return TrackerSummary(
            id=tracker.id,
            name=tracker.name,
            description=tracker.description,
            duration_days=tracker.duration_days,
            start_date=tracker.start_date,
            end_date=tracker.end_date,
            status=tracker.status,
            is_pinned=tracker.is_pinned,
            habit_count=len(tracker.habits),
            completion_percent=completion_percent,
            current_streak=current_streak,
            created_at=tracker.created_at,
        )

    def _build_detail(self, tracker: Tracker) -> TrackerDetail:
        today = DateType.today()
        days_elapsed = max(0, min((today - tracker.start_date).days + 1, tracker.duration_days))
        days_remaining = max(0, tracker.duration_days - days_elapsed)
        progress_list = self.progress_repo.get_all_for_tracker(tracker.id)
        total_cells, completed_cells = _cell_counts(progress_list, tracker.habits, days_elapsed)
        missed_cells = total_cells - completed_cells
        completion_percent = round((completed_cells / total_cells * 100) if total_cells > 0 else 0, 1)
        current_streak, longest_streak = _compute_streak(progress_list, tracker.habits, days_elapsed)
        from .history_service import TrackerHistoryService
        history = TrackerHistoryService(self.db).get_snapshot(tracker.id)
        return TrackerDetail(
            id=tracker.id,
            name=tracker.name,
            description=tracker.description,
            duration_days=tracker.duration_days,
            start_date=tracker.start_date,
            end_date=tracker.end_date,
            status=tracker.status,
            is_pinned=tracker.is_pinned,
            habits=[
                HabitResponse(
                    id=h.id, name=h.name, position=h.position, start_day=h.start_day or 0,
                    kind=h.kind or HabitKind.check.value, target=h.target, unit=h.unit,
                )
                for h in tracker.habits
            ],
            progress=[
                ProgressResponse(day_index=p.day_index, habit_id=p.habit_id, completed=p.completed, value=p.value)
                for p in progress_list
            ],
            completion_percent=completion_percent,
            current_streak=current_streak,
            longest_streak=longest_streak,
            completed_habits=completed_cells,
            missed_habits=missed_cells,
            days_elapsed=days_elapsed,
            days_remaining=days_remaining,
            created_at=tracker.created_at,
            history=history,
            day_notes=tracker.day_notes or {},
        )
